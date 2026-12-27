"""Model gateway router with fallback order, jittered exponential retries, and budget guard."""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from forge.config import ForgeConfig
from forge.errors import ConfigError, ProviderError
from forge.gateway.anthropic import AnthropicProvider
from forge.gateway.base import (
    ModelProvider,
    count_tokens_estimate,
    parse_token_limit_from_413,
    redact_messages,
)
from forge.gateway.budget import BudgetGuard
from forge.gateway.cache import ResponseCache
from forge.gateway.capabilities import get_capabilities
from forge.gateway.cooldown import ProviderCooldown
from forge.gateway.gemini import GeminiProvider
from forge.gateway.groq import GroqProvider
from forge.gateway.ollama import OllamaProvider
from forge.gateway.openai import OpenAIProvider
from forge.gateway.openrouter import OpenRouterProvider
from forge.gateway.tools import (
    ToolCall,
    parse_anthropic_tool_calls,
    parse_openai_tool_calls,
    to_anthropic_tools,
    to_openai_tools,
)
from forge.types import Message, ModelResponse


def _aggregate_error_kind(
    errors_meta: list[tuple[str, int | None, bool]],
) -> tuple[str, int | None]:
    """Return `(error_kind, status_code)` distinguishing permanent failures from outages."""
    availability_kinds = {
        "rate_limit",
        "quota",
        "server_error",
        "not_found",
        "model_not_found",
        "provider_unavailable",
        "timeout",
        "connection_error",
    }
    if not errors_meta:
        return "provider_unavailable", None
    if any(
        kind in availability_kinds
        or retryable
        or (status is not None and (status == 429 or status >= 500))
        for kind, status, retryable in errors_meta
    ):
        return "provider_unavailable", None
    # All failures were non-availability (e.g. auth 401/403, 400, 413); preserve the first specific kind.
    first_kind, first_status, _ = errors_meta[0]
    return (first_kind if first_kind and first_kind != "unknown" else "http_error"), first_status


def _default_sleep(seconds: float) -> None:
    time.sleep(seconds)


def _compact_provider_error(exc: ProviderError, *, max_chars: int = 240) -> str:
    """Collapse multi-line provider JSON bodies into a readable single-line summary."""
    collapsed = " ".join(exc.message.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3] + "..."


_TRIM_MARKER = "\n\n[... context trimmed to fit provider token limit ...]\n\n"


def _trim_middle(text: str, max_chars: int) -> str:
    """Preserve head (instructions) and tail (latest context/errors) when shrinking."""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRIM_MARKER) + 40:
        return text[: max(0, max_chars)]
    usable = max_chars - len(_TRIM_MARKER)
    head = int(usable * 0.55)
    tail = usable - head
    return text[:head] + _TRIM_MARKER + text[-tail:]


def _shrink_messages_for_token_limit(
    messages: Sequence[Message],
    *,
    target_tokens: int,
    tool_overhead_tokens: int = 0,
) -> list[Message]:
    """Return a compacted copy of `messages` sized for a low-TPM provider limit.

    Never drops messages or changes role/tool_call_id structure; only trims oversized
    message bodies (starting with the largest non-system messages).
    """
    sys_tokens = sum(count_tokens_estimate(m.content) for m in messages if m.role == "system")
    # Reserve headroom for output/JSON overhead and use conservative chars/token (~2.2) so a 413 retry fits.
    budget_tokens = max(400, int(target_tokens * 0.72) - tool_overhead_tokens - sys_tokens)
    total_char_budget = max(1200, budget_tokens * 3)
    out = list(messages)
    non_sys_indices = [i for i, m in enumerate(out) if m.role != "system"]
    if not non_sys_indices:
        return out
    current_chars = sum(len(out[i].content) for i in non_sys_indices)
    if current_chars <= total_char_budget:
        # Even if chars look small, apply a strict 50% trim so a 413 retry actually shrinks.
        total_char_budget = max(800, int(current_chars * 0.5))
    overage = current_chars - total_char_budget
    # Trim largest messages first while preserving a readable floor per message.
    by_size = sorted(non_sys_indices, key=lambda i: len(out[i].content), reverse=True)
    for i in by_size:
        if overage <= 0:
            break
        orig = out[i].content
        if len(orig) <= 400:
            continue
        cut = min(overage, len(orig) - 400)
        new_text = _trim_middle(orig, len(orig) - cut)
        out[i] = out[i].model_copy(update={"content": new_text})
        overage -= max(0, len(orig) - len(new_text))
    return out


class ModelGateway:
    """Routes completion requests across configured providers with retries, fallback, and budget checks."""

    def __init__(
        self,
        providers: Mapping[str, ModelProvider],
        *,
        provider_order: Sequence[str] = (
            "groq",
            "gemini",
            "openrouter",
            "openai",
            "anthropic",
            "ollama",
        ),
        default_model: str = "",
        fast_model: str = "",
        temperature: float = 0.2,
        timeout_seconds: float = 60.0,
        max_retries: int = 2,
        budget_guard: BudgetGuard | None = None,
        cache: ResponseCache | None = None,
        sleep_fn: Callable[[float], None] = _default_sleep,
        backoff_base_seconds: float = 0.5,
        max_backoff_seconds: float = 20.0,
        cooldown: ProviderCooldown | None = None,
    ) -> None:
        self.providers = dict(providers)
        self.provider_order = [p.lower() for p in provider_order]
        self.default_model = default_model.strip()
        self.fast_model = fast_model.strip()
        self.temperature = temperature
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.budget_guard = budget_guard
        self.cache = cache
        self.cooldown = cooldown
        self._sleep = sleep_fn
        self._backoff_base = backoff_base_seconds
        self._max_backoff = max_backoff_seconds

    def close(self) -> None:
        """Close any lazily pooled HTTP clients across all registered providers."""
        for prov in self.providers.values():
            close_fn = getattr(prov, "close", None)
            if callable(close_fn):
                close_fn()

    def count_tokens(self, text: str, model: str = "") -> int:
        return count_tokens_estimate(text, model)

    @staticmethod
    def native_tools_for(
        provider_name: str, tool_specs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Serialize Forge tool specs into the provider's native tool-calling schema."""
        if provider_name.lower() == "anthropic":
            return to_anthropic_tools(tool_specs)
        return to_openai_tools(tool_specs)

    @staticmethod
    def parse_native_tool_calls(
        provider_name: str, response_json: dict[str, Any]
    ) -> list[ToolCall]:
        """Parse native tool calls returned by OpenAI-compatible or Anthropic APIs."""
        if provider_name.lower() == "anthropic":
            return parse_anthropic_tool_calls(response_json)
        return parse_openai_tool_calls(response_json)

    def configured_providers(self) -> list[str]:
        return [
            name
            for name in self.provider_order
            if name in self.providers and self.providers[name].is_configured()
        ]

    def _resolve_model(
        self,
        provider: ModelProvider,
        requested: str | None,
        *,
        fast: bool,
        is_primary: bool,
    ) -> str:
        """Resolve model name safely across fallback providers.

        - Supports unambiguous `<provider>:<model>` syntax (only applied to that provider).
        - Supports `<provider>/<model>` prefix stripping for the matching provider
          (e.g. `groq/openai/gpt-oss-120b` -> `openai/gpt-oss-120b` on Groq).
        - Preserves OpenRouter `<vendor>/<model>` IDs (e.g. `openai/gpt-4o-mini`) when
          OpenRouter is the primary provider.
        - Fallback providers always use their own default/fast model when given an
          unqualified model ID or another provider's prefixed model ID.
        """
        raw = requested or (self.fast_model if fast else self.default_model)
        if raw:
            if ":" in raw:
                prefix, rest = raw.split(":", 1)
                if prefix.lower() in self.providers and rest.strip():
                    if prefix.lower() == provider.name:
                        return rest.strip()
                    return provider.fast_model if fast else provider.default_model
            if "/" in raw:
                prefix, rest = raw.split("/", 1)
                prefix_l = prefix.lower()
                if prefix_l == provider.name and rest.strip():
                    return rest.strip()
                if provider.name == "openrouter" and is_primary and rest.strip():
                    return raw
                if prefix_l in self.providers and rest.strip():
                    return provider.fast_model if fast else provider.default_model
            if is_primary:
                return raw
        return provider.fast_model if fast else provider.default_model

    def _ordered_candidates(self) -> list[ModelProvider]:
        candidates: list[ModelProvider] = []
        for name in self.provider_order:
            prov = self.providers.get(name)
            if prov is not None and prov.is_configured():
                candidates.append(prov)
        return candidates

    def _backoff_delay(self, exc: ProviderError, attempt: int, *, has_fallback: bool) -> float:
        """Return seconds to wait before retry, or -1.0 to move to the next provider."""
        if not exc.retryable or attempt >= self.max_retries:
            return -1.0
        # Daily/hard quota exhaustion or long Retry-After (>60s) will not recover within
        # a short retry window; skip retrying immediately.
        if exc.status_code == 429 and (
            exc.error_kind == "quota"
            or (exc.retry_after_seconds is not None and exc.retry_after_seconds > 60.0)
        ):
            return -1.0
        if exc.status_code == 429 and has_fallback and attempt >= 1:
            return -1.0
        cap = 4.0 if has_fallback else self._max_backoff
        advertised = exc.retry_after_seconds
        if advertised is not None and advertised > 0:
            return min(advertised, cap) + random.uniform(0.0, 0.25)
        base = (
            max(self._backoff_base * (2**attempt), 2.0)
            if exc.status_code == 429
            else self._backoff_base * (2**attempt)
        )
        return min(base + random.uniform(0.0, 0.25), cap)

    def _record_failure(
        self,
        exc: ProviderError,
        provider: str,
        model: str,
        *,
        retries_exhausted: bool,
    ) -> None:
        """Mark temporary cooldowns for rate-limited/quota/broken endpoints."""
        if self.cooldown is None:
            return
        status = exc.status_code
        kind = exc.error_kind
        if status == 429 and (retries_exhausted or kind == "quota"):
            advertised = exc.retry_after_seconds
            seconds = (
                min(max(advertised, 5.0), 3600.0)
                if advertised is not None
                else (120.0 if kind == "quota" else 20.0)
            )
            self.cooldown.mark(provider, seconds=seconds, reason=kind, model=None)
        elif status in (401, 402, 403):
            self.cooldown.mark(provider, seconds=300.0, reason=kind, model=None)
        elif status == 404:
            self.cooldown.mark(provider, seconds=60.0, reason=kind, model=model)
        elif retries_exhausted and (status is None or status >= 500 or exc.retryable):
            self.cooldown.mark(provider, seconds=15.0, reason=kind or "transient", model=None)

    def has_tool_capable_provider(self) -> bool:
        """Return True if at least one configured provider supports native tool calling."""
        for prov in self._ordered_candidates():
            overrides_tools = (
                type(prov).complete_with_tools is not ModelProvider.complete_with_tools
            )
            if overrides_tools and (
                get_capabilities(prov.name).supports_tools
                or prov.name.lower() not in {"ollama", "gemini"}
            ):
                return True
        return False

    def complete(
        self,
        messages: Sequence[Message],
        *,
        model: str | None = None,
        fast: bool = False,
        temperature: float | None = None,
        max_tokens: int = 4000,
        timeout_seconds: float | None = None,
    ) -> ModelResponse:
        return self._dispatch(
            messages,
            model=model,
            fast=fast,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            on_delta=None,
            on_reset=None,
            stream=False,
        )

    def complete_stream(
        self,
        messages: Sequence[Message],
        *,
        on_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        model: str | None = None,
        fast: bool = False,
        temperature: float | None = None,
        max_tokens: int = 4000,
        timeout_seconds: float | None = None,
    ) -> ModelResponse:
        return self._dispatch(
            messages,
            model=model,
            fast=fast,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            on_delta=on_delta,
            on_reset=on_reset,
            stream=True,
        )

    def complete_with_tools(
        self,
        messages: Sequence[Message],
        tool_specs: list[dict[str, Any]],
        *,
        on_delta: Callable[[str], None] | None = None,
        on_reset: Callable[[], None] | None = None,
        model: str | None = None,
        fast: bool = False,
        temperature: float | None = None,
        max_tokens: int = 4000,
        timeout_seconds: float | None = None,
    ) -> tuple[ModelResponse, list[ToolCall]]:
        """Route a native tool-calling request across tool-capable providers (streaming when on_delta is set)."""
        safe_messages = redact_messages(messages)
        import json as _json

        est_prompt = sum(
            count_tokens_estimate(m.content)
            + (count_tokens_estimate(_json.dumps(m.tool_calls)) if m.tool_calls else 0)
            for m in safe_messages
        ) + (count_tokens_estimate(_json.dumps(tool_specs)) if tool_specs else 0)

        if self.budget_guard is not None:
            self.budget_guard.check_before_model_call(estimated_prompt_tokens=est_prompt)

        candidates = [
            p
            for p in self._ordered_candidates()
            if type(p).complete_with_tools is not ModelProvider.complete_with_tools
            and (
                get_capabilities(p.name).supports_tools
                or p.name.lower() not in {"ollama", "gemini"}
            )
        ]
        if not candidates:
            raise ConfigError(
                "No configured provider supports native tool calling.",
                hint="Configure openai, anthropic, groq, or openrouter in .env.",
            )

        temp = self.temperature if temperature is None else temperature
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        errors: list[str] = []
        errors_meta: list[tuple[str, int | None, bool]] = []
        prior_partial_emitted = False

        tool_overhead = count_tokens_estimate(_json.dumps(tool_specs)) if tool_specs else 0
        for idx, provider in enumerate(candidates):
            chosen_model = self._resolve_model(provider, model, fast=fast, is_primary=(idx == 0))
            if self.cooldown is not None:
                remaining, reason = self.cooldown.status(provider.name, chosen_model)
                if remaining > 0:
                    errors.append(
                        f"{provider.name}({chosen_model}): provider unavailable, "
                        f"cooldown {remaining:.0f}s" + (f" ({reason})" if reason else "")
                    )
                    errors_meta.append((reason or "provider_unavailable", None, True))
                    continue
            provider_messages = safe_messages
            shrunk_for_provider = False
            for attempt in range(self.max_retries + 2):
                attempt_emitted = False
                if on_delta is not None:
                    if prior_partial_emitted:
                        if on_reset is not None:
                            on_reset()
                            prior_partial_emitted = False
                        else:
                            # Suppress duplicate partial text from a retry/fallback when caller has no reset hook.
                            active_delta: Callable[[str], None] | None = None
                        if not prior_partial_emitted:

                            def _emit(piece: str) -> None:
                                nonlocal attempt_emitted
                                attempt_emitted = True
                                on_delta(piece)

                            active_delta = _emit
                    else:

                        def _emit(piece: str) -> None:
                            nonlocal attempt_emitted
                            attempt_emitted = True
                            on_delta(piece)

                        active_delta = _emit
                else:
                    active_delta = None
                try:
                    if on_delta is not None:
                        response, tool_calls = provider.complete_stream_with_tools(
                            provider_messages,
                            tool_specs,
                            on_delta=active_delta,
                            model=chosen_model,
                            temperature=temp,
                            max_tokens=max_tokens,
                            timeout_seconds=timeout,
                        )
                    else:
                        response, tool_calls = provider.complete_with_tools(
                            provider_messages,
                            tool_specs,
                            model=chosen_model,
                            temperature=temp,
                            max_tokens=max_tokens,
                            timeout_seconds=timeout,
                        )
                    if self.cooldown is not None:
                        self.cooldown.clear(provider.name, chosen_model)
                    if self.budget_guard is not None:
                        self.budget_guard.record_model_response(response)
                    return response, tool_calls
                except ProviderError as exc:
                    if attempt_emitted:
                        prior_partial_emitted = True
                    errors.append(
                        f"{provider.name}({chosen_model}): {_compact_provider_error(exc)}"
                    )
                    errors_meta.append((exc.error_kind, exc.status_code, exc.retryable))
                    if (
                        (exc.status_code == 413 or exc.error_kind == "request_too_large")
                        and not shrunk_for_provider
                        and not attempt_emitted
                    ):
                        target = parse_token_limit_from_413(exc.message) or max(
                            3000, int(est_prompt * 0.5)
                        )
                        shrunk = _shrink_messages_for_token_limit(
                            provider_messages,
                            target_tokens=target,
                            tool_overhead_tokens=tool_overhead,
                        )
                        if sum(len(m.content) for m in shrunk) < sum(
                            len(m.content) for m in provider_messages
                        ):
                            provider_messages = shrunk
                            shrunk_for_provider = True
                            continue
                    if attempt >= self.max_retries:
                        self._record_failure(
                            exc, provider.name, chosen_model, retries_exhausted=True
                        )
                        break
                    delay = self._backoff_delay(exc, attempt, has_fallback=len(candidates) > 1)
                    if delay >= 0:
                        self._record_failure(
                            exc, provider.name, chosen_model, retries_exhausted=False
                        )
                        self._sleep(delay)
                        continue
                    self._record_failure(exc, provider.name, chosen_model, retries_exhausted=True)
                    break

        agg_kind, agg_status = _aggregate_error_kind(errors_meta)
        raise ProviderError(
            "All tool-capable providers failed: " + " | ".join(errors),
            provider="router",
            status_code=agg_status,
            retryable=False,
            error_kind=agg_kind,
            hint="Run `forge doctor` to inspect provider connectivity and keys.",
        )

    def _dispatch(
        self,
        messages: Sequence[Message],
        *,
        model: str | None,
        fast: bool,
        temperature: float | None,
        max_tokens: int,
        timeout_seconds: float | None,
        on_delta: Callable[[str], None] | None,
        on_reset: Callable[[], None] | None,
        stream: bool,
    ) -> ModelResponse:
        safe_messages = redact_messages(messages)
        import json as _json

        est_prompt = sum(
            count_tokens_estimate(m.content)
            + (count_tokens_estimate(_json.dumps(m.tool_calls)) if m.tool_calls else 0)
            for m in safe_messages
        )

        # Mandatory budget choke point before EVERY model call.
        if self.budget_guard is not None:
            self.budget_guard.check_before_model_call(estimated_prompt_tokens=est_prompt)

        candidates = self._ordered_candidates()
        if not candidates:
            raise ConfigError(
                "No LLM provider is configured.",
                hint="Set GROQ_API_KEY, GEMINI_API_KEY, OPENROUTER_API_KEY, or OLLAMA_MODEL in .env and run `forge doctor`.",
            )

        temp = self.temperature if temperature is None else temperature
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        errors: list[str] = []
        errors_meta: list[tuple[str, int | None, bool]] = []
        prior_partial_emitted = False

        for idx, provider in enumerate(candidates):
            chosen_model = self._resolve_model(provider, model, fast=fast, is_primary=(idx == 0))
            if self.cooldown is not None:
                remaining, reason = self.cooldown.status(provider.name, chosen_model)
                if remaining > 0:
                    errors.append(
                        f"{provider.name}({chosen_model}): provider unavailable, "
                        f"cooldown {remaining:.0f}s" + (f" ({reason})" if reason else "")
                    )
                    errors_meta.append((reason or "provider_unavailable", None, True))
                    continue
            if self.cache is not None:
                cached = self.cache.get(
                    provider=provider.name,
                    model=chosen_model,
                    messages=safe_messages,
                    temperature=temp,
                    max_tokens=max_tokens,
                )
                if cached is not None:
                    if self.budget_guard is not None:
                        self.budget_guard.record_model_response(cached)
                    if stream and on_delta is not None and cached.text:
                        on_delta(cached.text)
                    return cached

            provider_messages = safe_messages
            shrunk_for_provider = False
            for attempt in range(self.max_retries + 2):
                attempt_emitted = False
                active_delta: Callable[[str], None] | None = None
                if stream and on_delta is not None:
                    if prior_partial_emitted and on_reset is not None:
                        on_reset()
                        prior_partial_emitted = False
                    if not prior_partial_emitted:

                        def _emit(piece: str) -> None:
                            nonlocal attempt_emitted
                            attempt_emitted = True
                            on_delta(piece)

                        active_delta = _emit
                try:
                    if stream:
                        response = provider.complete_stream(
                            provider_messages,
                            on_delta=active_delta,
                            model=chosen_model,
                            temperature=temp,
                            max_tokens=max_tokens,
                            timeout_seconds=timeout,
                        )
                    else:
                        response = provider.complete(
                            provider_messages,
                            model=chosen_model,
                            temperature=temp,
                            max_tokens=max_tokens,
                            timeout_seconds=timeout,
                        )
                    if self.cooldown is not None:
                        self.cooldown.clear(provider.name, chosen_model)
                    if self.budget_guard is not None:
                        self.budget_guard.record_model_response(response)
                    if self.cache is not None and not shrunk_for_provider:
                        self.cache.put(
                            provider=provider.name,
                            model=chosen_model,
                            messages=safe_messages,
                            temperature=temp,
                            max_tokens=max_tokens,
                            response=response,
                        )
                    return response
                except ProviderError as exc:
                    if attempt_emitted:
                        prior_partial_emitted = True
                    errors.append(
                        f"{provider.name}({chosen_model}): {_compact_provider_error(exc)}"
                    )
                    errors_meta.append((exc.error_kind, exc.status_code, exc.retryable))
                    if (
                        (exc.status_code == 413 or exc.error_kind == "request_too_large")
                        and not shrunk_for_provider
                        and not attempt_emitted
                    ):
                        target = parse_token_limit_from_413(exc.message) or max(
                            3000, int(est_prompt * 0.5)
                        )
                        shrunk = _shrink_messages_for_token_limit(
                            provider_messages,
                            target_tokens=target,
                            tool_overhead_tokens=0,
                        )
                        if sum(len(m.content) for m in shrunk) < sum(
                            len(m.content) for m in provider_messages
                        ):
                            provider_messages = shrunk
                            shrunk_for_provider = True
                            continue
                    if attempt >= self.max_retries:
                        self._record_failure(
                            exc, provider.name, chosen_model, retries_exhausted=True
                        )
                        break
                    delay = self._backoff_delay(exc, attempt, has_fallback=len(candidates) > 1)
                    if delay >= 0:
                        self._record_failure(
                            exc, provider.name, chosen_model, retries_exhausted=False
                        )
                        self._sleep(delay)
                        continue
                    # Non-retryable or retries exhausted: move to next fallback provider.
                    self._record_failure(exc, provider.name, chosen_model, retries_exhausted=True)
                    break

        agg_kind, agg_status = _aggregate_error_kind(errors_meta)
        raise ProviderError(
            "All configured providers failed: " + " | ".join(errors),
            provider="router",
            status_code=agg_status,
            retryable=False,
            error_kind=agg_kind,
            hint="Run `forge doctor` to inspect provider connectivity and keys.",
        )


def build_gateway(
    config: ForgeConfig,
    *,
    budget_guard: BudgetGuard | None = None,
    cache: ResponseCache | None = None,
    cooldown: ProviderCooldown | None = None,
) -> ModelGateway:
    """Build a ModelGateway configured from ForgeConfig."""
    providers: dict[str, ModelProvider] = {
        "groq": GroqProvider(
            api_key=config.groq_api_key.get_secret_value() if config.groq_api_key else None
        ),
        "gemini": GeminiProvider(
            api_key=config.gemini_api_key.get_secret_value() if config.gemini_api_key else None
        ),
        "openrouter": OpenRouterProvider(
            api_key=config.openrouter_api_key.get_secret_value()
            if config.openrouter_api_key
            else None
        ),
        "openai": OpenAIProvider(
            api_key=config.openai_api_key.get_secret_value() if config.openai_api_key else None
        ),
        "anthropic": AnthropicProvider(
            api_key=config.anthropic_api_key.get_secret_value()
            if config.anthropic_api_key
            else None,
            enable_prompt_caching=config.enable_prompt_caching,
        ),
        "ollama": OllamaProvider(
            base_url=config.ollama_base_url,
            model=config.ollama_model,
        ),
    }
    return ModelGateway(
        providers,
        provider_order=config.provider_order,
        default_model=config.default_model,
        fast_model=config.fast_model,
        temperature=config.model_temperature,
        timeout_seconds=config.model_timeout_seconds,
        max_retries=config.model_max_retries,
        budget_guard=budget_guard,
        cache=cache,
        cooldown=cooldown,
    )
