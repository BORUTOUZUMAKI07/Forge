"""Configuration loading, precedence (CLI > env > defaults), and validation."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator

from forge.errors import ConfigError
from forge.safety.redact import get_default_redactor
from forge.types import RunMode

PROVIDER_ORDER_DEFAULT: tuple[str, ...] = (
    "groq",
    "gemini",
    "openrouter",
    "openai",
    "anthropic",
    "ollama",
)


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    raise ValueError(f"Invalid boolean value: {value!r}")


class ForgeConfig(BaseModel):
    """Validated runtime configuration for Forge."""

    # Model/provider keys (SecretStr prevents accidental printing in repr/logs)
    groq_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = ""
    ollama_embed_model: str = ""

    # Optional tool keys
    tavily_api_key: SecretStr | None = None
    firecrawl_api_key: SecretStr | None = None
    e2b_api_key: SecretStr | None = None

    # Model routing
    default_model: str = ""
    fast_model: str = ""
    provider_order: list[str] = Field(default_factory=lambda: list(PROVIDER_ORDER_DEFAULT))
    model_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    model_timeout_seconds: float = Field(default=60.0, gt=0.0, le=600.0)
    model_max_retries: int = Field(default=2, ge=0, le=10)

    # Agent limits
    forge_mode: RunMode = RunMode.EDIT
    max_steps: int = Field(default=40, ge=1, le=500)
    max_repairs: int = Field(default=2, ge=0, le=20)
    max_wall_time_seconds: int = Field(default=900, ge=10, le=86400)
    max_context_chars: int = Field(default=120000, ge=1000, le=2_000_000)
    max_tool_output_chars: int = Field(default=20000, ge=500, le=500_000)
    max_tokens_per_run: int = Field(default=120000, ge=100, le=10_000_000)
    max_prompt_tokens: int = Field(default=60000, ge=100, le=5_000_000)
    max_completion_tokens: int = Field(default=4000, ge=64, le=128_000)
    max_cost_usd: float = Field(default=0.0, ge=0.0)

    # Verification
    verify_command: str = ""
    verify_timeout_seconds: int = Field(default=300, ge=5, le=3600)
    eval_provider_error_retries: int = Field(default=1, ge=0, le=5)

    # Safety / features
    web_search_enabled: bool = False
    web_fetch_enabled: bool = False
    allow_network_commands: bool = False
    auto_approve_safe_commands: bool = True

    # Storage / runtime options
    forge_dir: str = ".forge"
    max_stored_sessions: int = Field(default=50, ge=0, le=10_000)
    response_cache_enabled: bool = False
    rollback_on_fail: bool = False
    rollback_clean_untracked: bool = False
    use_native_tools: bool = True
    enable_prompt_caching: bool = True

    @field_validator("forge_mode", mode="before")
    @classmethod
    def _validate_mode(cls, v: Any) -> RunMode:
        if isinstance(v, RunMode):
            return v
        if isinstance(v, str):
            try:
                return RunMode(v.strip().lower())
            except ValueError as exc:
                raise ValueError(f"FORGE_MODE must be one of: ask, edit, auto (got {v!r})") from exc
        raise ValueError(f"Invalid FORGE_MODE: {v!r}")

    @field_validator(
        "web_search_enabled",
        "web_fetch_enabled",
        "allow_network_commands",
        "auto_approve_safe_commands",
        "response_cache_enabled",
        "rollback_on_fail",
        "rollback_clean_untracked",
        "use_native_tools",
        "enable_prompt_caching",
        mode="before",
    )
    @classmethod
    def _validate_bool(cls, v: Any) -> bool:
        return _parse_bool(v)

    @field_validator("forge_dir")
    @classmethod
    def _validate_forge_dir(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("FORGE_DIR must not be empty")
        return cleaned

    @field_validator("max_cost_usd")
    @classmethod
    def _validate_max_cost(cls, v: float) -> float:
        import math

        if not math.isfinite(v) or v < 0.0:
            raise ValueError("MAX_COST_USD must be a finite number >= 0")
        return v

    @field_validator("provider_order", mode="before")
    @classmethod
    def _validate_provider_order(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            items = [p.strip().lower() for p in v.split(",") if p.strip()]
            chosen = items or list(PROVIDER_ORDER_DEFAULT)
        elif isinstance(v, list):
            items = [str(p).strip().lower() for p in v if str(p).strip()]
            chosen = items or list(PROVIDER_ORDER_DEFAULT)
        else:
            raise ValueError(f"Invalid provider_order: {v!r}")
        unknown = [p for p in chosen if p not in PROVIDER_ORDER_DEFAULT]
        if unknown:
            raise ValueError(
                f"Unknown provider(s) in provider_order: {', '.join(unknown)}. "
                f"Supported: {', '.join(PROVIDER_ORDER_DEFAULT)}"
            )
        return list(dict.fromkeys(chosen))

    def secret_values(self) -> list[str]:
        """Return all configured non-empty secret values for redaction registration."""
        candidates = [
            self.groq_api_key,
            self.gemini_api_key,
            self.openrouter_api_key,
            self.openai_api_key,
            self.anthropic_api_key,
            self.tavily_api_key,
            self.firecrawl_api_key,
            self.e2b_api_key,
        ]
        values: list[str] = []
        for item in candidates:
            if item is not None:
                raw = item.get_secret_value().strip()
                if raw:
                    values.append(raw)
        return values

    def configured_providers(self) -> list[str]:
        """Return provider names that appear configured (no network call)."""
        available: list[str] = []
        if self.groq_api_key and self.groq_api_key.get_secret_value().strip():
            available.append("groq")
        if self.gemini_api_key and self.gemini_api_key.get_secret_value().strip():
            available.append("gemini")
        if self.openrouter_api_key and self.openrouter_api_key.get_secret_value().strip():
            available.append("openrouter")
        if self.openai_api_key and self.openai_api_key.get_secret_value().strip():
            available.append("openai")
        if self.anthropic_api_key and self.anthropic_api_key.get_secret_value().strip():
            available.append("anthropic")
        if self.ollama_base_url.strip() and self.ollama_model.strip():
            available.append("ollama")
        return available

    def register_redactions(self) -> None:
        """Register all configured secret values with the process-wide Redactor."""
        get_default_redactor().add_secrets(self.secret_values())

    def safe_summary(self) -> dict[str, Any]:
        """Return a non-secret summary dictionary suitable for logging/status."""
        return {
            "forge_mode": self.forge_mode.value,
            "default_model": self.default_model or "(auto)",
            "fast_model": self.fast_model or "(auto)",
            "provider_order": self.provider_order,
            "configured_providers": self.configured_providers(),
            "max_steps": self.max_steps,
            "max_repairs": self.max_repairs,
            "max_wall_time_seconds": self.max_wall_time_seconds,
            "max_tokens_per_run": self.max_tokens_per_run,
            "max_cost_usd": self.max_cost_usd,
            "verify_command": self.verify_command or "(auto-detect)",
            "eval_provider_error_retries": self.eval_provider_error_retries,
            "web_search_enabled": self.web_search_enabled,
            "web_fetch_enabled": self.web_fetch_enabled,
            "allow_network_commands": self.allow_network_commands,
            "auto_approve_safe_commands": self.auto_approve_safe_commands,
            "forge_dir": self.forge_dir,
        }


_ENV_KEY_MAP: dict[str, str] = {
    "GROQ_API_KEY": "groq_api_key",
    "GEMINI_API_KEY": "gemini_api_key",
    "OPENROUTER_API_KEY": "openrouter_api_key",
    "OPENAI_API_KEY": "openai_api_key",
    "ANTHROPIC_API_KEY": "anthropic_api_key",
    "OLLAMA_BASE_URL": "ollama_base_url",
    "OLLAMA_MODEL": "ollama_model",
    "OLLAMA_EMBED_MODEL": "ollama_embed_model",
    "TAVILY_API_KEY": "tavily_api_key",
    "FIRECRAWL_API_KEY": "firecrawl_api_key",
    "E2B_API_KEY": "e2b_api_key",
    "DEFAULT_MODEL": "default_model",
    "FAST_MODEL": "fast_model",
    "PROVIDER_ORDER": "provider_order",
    "MODEL_TEMPERATURE": "model_temperature",
    "MODEL_TIMEOUT_SECONDS": "model_timeout_seconds",
    "MODEL_MAX_RETRIES": "model_max_retries",
    "FORGE_MODE": "forge_mode",
    "MAX_STEPS": "max_steps",
    "MAX_REPAIRS": "max_repairs",
    "MAX_WALL_TIME_SECONDS": "max_wall_time_seconds",
    "MAX_CONTEXT_CHARS": "max_context_chars",
    "MAX_TOOL_OUTPUT_CHARS": "max_tool_output_chars",
    "MAX_TOKENS_PER_RUN": "max_tokens_per_run",
    "MAX_PROMPT_TOKENS": "max_prompt_tokens",
    "MAX_COMPLETION_TOKENS": "max_completion_tokens",
    "MAX_COST_USD": "max_cost_usd",
    "VERIFY_COMMAND": "verify_command",
    "VERIFY_TIMEOUT_SECONDS": "verify_timeout_seconds",
    "EVAL_PROVIDER_ERROR_RETRIES": "eval_provider_error_retries",
    "WEB_SEARCH_ENABLED": "web_search_enabled",
    "WEB_FETCH_ENABLED": "web_fetch_enabled",
    "ALLOW_NETWORK_COMMANDS": "allow_network_commands",
    "AUTO_APPROVE_SAFE_COMMANDS": "auto_approve_safe_commands",
    "FORGE_DIR": "forge_dir",
    "MAX_STORED_SESSIONS": "max_stored_sessions",
    "RESPONSE_CACHE_ENABLED": "response_cache_enabled",
    "ROLLBACK_ON_FAIL": "rollback_on_fail",
    "ROLLBACK_CLEAN_UNTRACKED": "rollback_clean_untracked",
    "USE_NATIVE_TOOLS": "use_native_tools",
    "ENABLE_PROMPT_CACHING": "enable_prompt_caching",
}

_SECRET_FIELDS = frozenset(
    {
        "groq_api_key",
        "gemini_api_key",
        "openrouter_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "tavily_api_key",
        "firecrawl_api_key",
        "e2b_api_key",
    }
)


def _load_dotenv_file(env_file: Path | None) -> dict[str, str]:
    if env_file is None or not env_file.is_file():
        return {}
    raw = dotenv_values(env_file)
    return {k: v for k, v in raw.items() if k is not None and v is not None}


_PROJECT_CONFIG_DENY_FIELDS: frozenset[str] = frozenset(
    {
        "forge_mode",
        "allow_network_commands",
        "auto_approve_safe_commands",
        "verify_command",
        "rollback_clean_untracked",
        "forge_dir",
        "web_search_enabled",
        "web_fetch_enabled",
        "ollama_base_url",
        "ollama_model",
        "ollama_embed_model",
        "provider_order",
        "max_cost_usd",
        "max_tokens_per_run",
        "max_prompt_tokens",
        "max_completion_tokens",
        "max_wall_time_seconds",
    }
)


def _load_toml_config(project_config: Path | None, repo_root: Path | None = None) -> dict[str, Any]:
    """Load optional project config from `forge.toml` or `.forge/config.toml`."""
    candidates: list[Path] = []
    if project_config is not None:
        candidates.append(project_config)
    else:
        base = repo_root if repo_root is not None else Path(".")
        candidates.extend([base / "forge.toml", base / ".forge" / "config.toml"])

    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        return {}
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(
            f"Invalid project config at {target}: {exc}",
            hint="Check TOML syntax in forge.toml / .forge/config.toml.",
        ) from exc

    if not isinstance(data, dict):
        return {}
    # Allow both flat keys and optional `[forge]` table.
    section = data.get("forge")
    raw_map: dict[str, Any] = dict(section) if isinstance(section, dict) else dict(data)

    # Never load secrets or privilege-escalating execution settings from committed forge.toml!
    out: dict[str, Any] = {}
    valid_fields = set(ForgeConfig.model_fields.keys())
    for key, val in raw_map.items():
        norm = str(key).strip().lower()
        if (
            norm in _SECRET_FIELDS
            or norm in _PROJECT_CONFIG_DENY_FIELDS
            or norm not in valid_fields
        ):
            continue
        out[norm] = val
    return out


def load_config(
    *,
    overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    env_file: Path | None = None,
    project_config: Path | None = None,
    repo_root: Path | None = None,
) -> ForgeConfig:
    """Load ForgeConfig with strict precedence: CLI overrides > env vars > .env > forge.toml > defaults."""
    merged: dict[str, Any] = {}

    # 1. Optional project TOML config (lowest precedence above defaults; secrets ignored)
    merged.update(_load_toml_config(project_config, repo_root=repo_root))

    # 2. Optional .env file (default to repo_root/.env when repo_root is provided)
    default_env_file = (repo_root / ".env") if repo_root is not None else Path(".env")
    file_env = _load_dotenv_file(env_file if env_file is not None else default_env_file)
    # 3. Process env (or injected env mapping for tests)
    source_env: Mapping[str, str] = os.environ if env is None else env

    combined_env: dict[str, str] = {}
    combined_env.update(file_env)
    combined_env.update(source_env)

    # Register all sensitive env values for redaction immediately
    get_default_redactor().add_env_secrets(combined_env)

    _CLEARABLE_STR_FIELDS = frozenset(
        {"verify_command", "default_model", "fast_model", "ollama_model", "provider_order"}
    )
    for env_key, field_name in _ENV_KEY_MAP.items():
        if env_key in combined_env:
            raw_val = combined_env[env_key]
            if field_name in _SECRET_FIELDS:
                stripped = raw_val.strip()
                merged[field_name] = SecretStr(stripped) if stripped else None
            elif raw_val != "" or field_name in _CLEARABLE_STR_FIELDS:
                merged[field_name] = raw_val

    # 3. CLI overrides (highest precedence; ignore None values)
    if overrides:
        for key, val in overrides.items():
            if val is None:
                continue
            if key in _SECRET_FIELDS and isinstance(val, str):
                merged[key] = SecretStr(val.strip()) if val.strip() else None
            else:
                merged[key] = val

    try:
        config = ForgeConfig.model_validate(merged)
    except ValidationError as exc:
        messages = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"])
            messages.append(f"{loc}: {err['msg']}")
        raise ConfigError(
            "Invalid Forge configuration: " + "; ".join(messages),
            hint="Check CLI flags, environment variables, or .env (see .env.example).",
        ) from exc

    config.register_redactions()
    return config


def resolve_forge_dir(repo_root: Path, config: ForgeConfig) -> Path:
    """Resolve the .forge storage directory, jailing relative paths inside repo_root."""
    forge_path = Path(config.forge_dir)
    if forge_path.is_absolute():
        return forge_path
    root = repo_root.resolve()
    resolved = (root / forge_path).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ConfigError(
            f"FORGE_DIR escapes repository root: {config.forge_dir!r}",
            hint="Use a relative directory inside the repo (e.g., '.forge') or an explicit absolute path via CLI/env.",
        ) from exc
    return resolved
