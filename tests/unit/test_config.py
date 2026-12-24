"""Unit tests for config loading, precedence (CLI > env > .env > default), and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from forge.config import load_config
from forge.errors import ConfigError
from forge.types import RunMode


def test_config_precedence(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("MAX_STEPS=25\nMAX_REPAIRS=4\nFORGE_MODE=auto\n", encoding="utf-8")

    # env overrides .env; CLI override beats env.
    cfg = load_config(
        env={"MAX_STEPS": "12", "GROQ_API_KEY": "gsk_test_example_secret_123456"},
        overrides={"max_steps": 7, "forge_mode": "edit"},
        env_file=env_file,
    )
    assert cfg.max_steps == 7  # CLI wins
    assert cfg.max_repairs == 4  # from .env
    assert cfg.forge_mode == RunMode.EDIT  # CLI wins over .env
    assert "groq" in cfg.configured_providers()
    # Secret value must NOT appear in safe_summary().
    assert "gsk_test_example_secret_123456" not in str(cfg.safe_summary())


def test_config_validation_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(
            env={"FORGE_MODE": "invalid_mode"},
            env_file=tmp_path / "missing.env",
        )
    with pytest.raises(ConfigError):
        load_config(
            env={"MAX_STEPS": "0"},
            env_file=tmp_path / "missing.env",
        )
