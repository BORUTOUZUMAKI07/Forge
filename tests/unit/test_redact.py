"""Unit tests for secret redaction."""

from __future__ import annotations

from forge.safety.redact import REDACTED, Redactor


def test_redacts_known_and_pattern_secrets() -> None:
    fake_custom = "my_super_private_value_987654"
    redactor = Redactor([fake_custom])

    sample = (
        f"custom={fake_custom}\n"
        "GROQ_API_KEY=gsk_abcdefghijklmnopqrstuvwxyz123456\n"  # secret-scan: allow
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc\n"
        "GEMINI_API_KEY=AIzaSyA1234567890abcdefghijklmno\n"
        "password='my_db_password_here'\n"
    )
    masked = redactor.redact_text(sample)
    assert fake_custom not in masked
    assert "gsk_abcdefghijklmnopqrstuvwxyz123456" not in masked  # secret-scan: allow
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in masked
    assert "AIzaSyA1234567890abcdefghijklmno" not in masked
    assert "my_db_password_here" not in masked
    assert REDACTED in masked


def test_redacts_nested_objects_and_private_keys() -> None:
    redactor = Redactor()
    pem_header = "-----BEGIN "
    pem_kind = "RSA PRIVATE KEY-----"
    data = {
        "api_key": "placeholder_secret_1234",
        "safe_count": 42,
        "nested": [{"note": f"{pem_header}{pem_kind}\nabc\n-----END {pem_kind}"}],
    }
    out = redactor.redact_obj(data)
    assert out["api_key"] == REDACTED
    assert out["safe_count"] == 42
    assert f"BEGIN {pem_kind.rstrip('-')}" not in out["nested"][0]["note"]


def test_preserves_numeric_token_counts_but_redacts_secret_tokens() -> None:
    redactor = Redactor()
    data = {
        "prompt_tokens": 1200,
        "completion_tokens": 345,
        "total_tokens": 1545,
        "prompt_tokens_str": "sk-" + "not-a-count-1234567890",
        "access_token": "secret_value_abc",
        "auth_token": 987654,
        "nested": {"total_tokens": 42, "prompt_tokens": "should_redact"},
    }
    out = redactor.redact_obj(data)
    assert out["prompt_tokens"] == 1200
    assert out["completion_tokens"] == 345
    assert out["total_tokens"] == 1545
    assert out["prompt_tokens_str"] == REDACTED
    assert out["access_token"] == REDACTED
    assert out["auth_token"] == REDACTED
    assert out["nested"]["total_tokens"] == 42
    assert out["nested"]["prompt_tokens"] == REDACTED
