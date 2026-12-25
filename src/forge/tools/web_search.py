"""Optional web_search tool (disabled unless WEB_SEARCH_ENABLED=true)."""

from __future__ import annotations

import html
from html.parser import HTMLParser
from typing import Any

import httpx

from forge.tools.base import Tool, ToolContext
from forge.types import ToolResult


def _search_tavily(query: str, api_key: str, max_results: int) -> list[dict[str, str]]:
    with httpx.Client(timeout=15.0, trust_env=False) as client:
        resp = client.post(
            "https://api.tavily.com/search",
            json={"api_key": api_key, "query": query, "max_results": max_results},
        )
        resp.raise_for_status()
        payload = resp.json()
    results: list[dict[str, str]] = []
    for item in payload.get("results", [])[:max_results]:
        results.append(
            {
                "title": str(item.get("title", "")),
                "url": str(item.get("url", "")),
                "snippet": str(item.get("content", ""))[:400],
            }
        )
    return results


def _search_firecrawl(query: str, api_key: str, max_results: int) -> list[dict[str, str]]:
    with httpx.Client(timeout=15.0, trust_env=False) as client:
        resp = client.post(
            "https://api.firecrawl.dev/v1/search",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"query": query, "limit": max_results},
        )
        resp.raise_for_status()
        payload = resp.json()
    results: list[dict[str, str]] = []
    for item in payload.get("data", [])[:max_results]:
        results.append(
            {
                "title": str(item.get("title", "")),
                "url": str(item.get("url", "")),
                "snippet": str(item.get("description", ""))[:400],
            }
        )
    return results


MAX_DDG_BYTES = 512_000


class _DDGResultParser(HTMLParser):
    """Single-pass O(N) DuckDuckGo HTML result link extractor (avoids regex ReDoS)."""

    def __init__(self, max_results: int) -> None:
        super().__init__(convert_charrefs=True)
        self.max_results = max_results
        self.results: list[dict[str, str]] = []
        self._in_link = False
        self._href = ""
        self._title_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if len(self.results) >= self.max_results:
            return
        if tag.lower() != "a":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = attr_map.get("class", "").split()
        href = attr_map.get("href", "")
        if "result__a" in classes and href:
            self._in_link = True
            self._href = html.unescape(href)
            self._title_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_link and data:
            self._title_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._in_link and tag.lower() == "a":
            title = " ".join("".join(self._title_parts).split())
            self.results.append({"title": title, "url": self._href, "snippet": ""})
            self._in_link = False
            self._href = ""
            self._title_parts = []


def _search_duckduckgo(query: str, max_results: int) -> list[dict[str, str]]:
    with (
        httpx.Client(timeout=15.0, follow_redirects=True, trust_env=False) as client,
        client.stream(
            "GET",
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers={"User-Agent": "forge-agent/0.1"},
        ) as resp,
    ):
        resp.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_bytes():
            total += len(chunk)
            if total > MAX_DDG_BYTES:
                chunks.append(chunk[: MAX_DDG_BYTES - (total - len(chunk))])
                break
            chunks.append(chunk)
        body = b"".join(chunks).decode("utf-8", errors="replace")
    parser = _DDGResultParser(max_results=max_results)
    parser.feed(body)
    parser.close()
    return parser.results


class WebSearchTool(Tool):
    name = "web_search"
    description = "Search the web (requires WEB_SEARCH_ENABLED=true). Fallback: Tavily -> Firecrawl -> DuckDuckGo."
    mutating = False

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
            },
            "required": ["query"],
        }

    def _execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        if not ctx.config.web_search_enabled:
            return ToolResult(
                ok=False, error="web_search is disabled (set WEB_SEARCH_ENABLED=true to enable)."
            )
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolResult(ok=False, error="query is required")
        max_results = max(1, min(int(args.get("max_results") or 5), 10))

        errors: list[str] = []
        if ctx.config.tavily_api_key and ctx.config.tavily_api_key.get_secret_value().strip():
            try:
                res = _search_tavily(
                    query, ctx.config.tavily_api_key.get_secret_value(), max_results
                )
                return ToolResult(ok=True, data={"provider": "tavily", "results": res})
            except Exception as exc:
                errors.append(f"tavily: {exc}")

        if ctx.config.firecrawl_api_key and ctx.config.firecrawl_api_key.get_secret_value().strip():
            try:
                res = _search_firecrawl(
                    query, ctx.config.firecrawl_api_key.get_secret_value(), max_results
                )
                return ToolResult(ok=True, data={"provider": "firecrawl", "results": res})
            except Exception as exc:
                errors.append(f"firecrawl: {exc}")

        try:
            res = _search_duckduckgo(query, max_results)
            return ToolResult(ok=True, data={"provider": "duckduckgo", "results": res})
        except Exception as exc:
            errors.append(f"duckduckgo: {exc}")

        return ToolResult(ok=False, error="All web search providers failed: " + "; ".join(errors))
