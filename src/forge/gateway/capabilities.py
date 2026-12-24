"""Explicit provider capability matrix driving routing, tool calling, and streaming."""

from __future__ import annotations

from pydantic import BaseModel


class ProviderCapabilities(BaseModel):
    """Declared runtime capabilities for a model provider adapter."""

    provider: str
    supports_tools: bool
    supports_stream: bool
    supports_json_schema: bool
    supports_vision: bool
    max_context_tokens: int


PROVIDER_CAPABILITIES: dict[str, ProviderCapabilities] = {
    "openai": ProviderCapabilities(
        provider="openai",
        supports_tools=True,
        supports_stream=True,
        supports_json_schema=True,
        supports_vision=True,
        max_context_tokens=128_000,
    ),
    "anthropic": ProviderCapabilities(
        provider="anthropic",
        supports_tools=True,
        supports_stream=True,
        supports_json_schema=False,
        supports_vision=True,
        max_context_tokens=200_000,
    ),
    "groq": ProviderCapabilities(
        provider="groq",
        supports_tools=True,
        supports_stream=True,
        supports_json_schema=True,
        supports_vision=False,
        max_context_tokens=128_000,
    ),
    "openrouter": ProviderCapabilities(
        provider="openrouter",
        supports_tools=True,
        supports_stream=True,
        supports_json_schema=True,
        supports_vision=True,
        max_context_tokens=128_000,
    ),
    "gemini": ProviderCapabilities(
        provider="gemini",
        supports_tools=True,
        supports_stream=False,
        supports_json_schema=True,
        supports_vision=True,
        max_context_tokens=1_000_000,
    ),
    "ollama": ProviderCapabilities(
        provider="ollama",
        supports_tools=True,
        supports_stream=False,
        supports_json_schema=True,
        supports_vision=False,
        max_context_tokens=32_768,
    ),
}


def get_capabilities(provider_name: str) -> ProviderCapabilities:
    """Return declared capabilities for provider_name (conservative defaults if unknown)."""
    key = provider_name.strip().lower()
    if key in PROVIDER_CAPABILITIES:
        return PROVIDER_CAPABILITIES[key]
    return ProviderCapabilities(
        provider=key,
        supports_tools=False,
        supports_stream=False,
        supports_json_schema=False,
        supports_vision=False,
        max_context_tokens=16_384,
    )
