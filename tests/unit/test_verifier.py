"""Unit tests for verifier detection and honest verdict mapping."""

from __future__ import annotations

import sys
from pathlib import Path

from forge.types import VerdictStatus
from forge.verify.runner import Verifier


def test_verifier_pass_fail_unverified(tmp_path: Path) -> None:
    verifier = Verifier(timeout_seconds=30)

    # Empty repo -> UNVERIFIED
    res_empty = verifier.run(tmp_path)
    assert res_empty.status == VerdictStatus.UNVERIFIED

    # Passing explicit check -> VERIFIED_PASS
    pass_cmd = f'"{sys.executable}" -c "assert 1 + 1 == 2"'
    res_pass = verifier.run(tmp_path, explicit_command=pass_cmd)
    assert res_pass.status == VerdictStatus.VERIFIED_PASS

    # Failing explicit check -> FAILED
    fail_cmd = f'"{sys.executable}" -c "import sys; sys.exit(1)"'
    res_fail = verifier.run(tmp_path, explicit_command=fail_cmd)
    assert res_fail.status == VerdictStatus.FAILED

    # Missing executable -> UNVERIFIED
    res_missing = verifier.run(tmp_path, explicit_command="nonexistent_forge_binary_xyz --version")
    assert res_missing.status == VerdictStatus.UNVERIFIED

    # Chained passing command -> VERIFIED_PASS
    chained = f'"{sys.executable}" -c "assert 1==1" && "{sys.executable}" -c "assert 2==2"'
    res_chain = verifier.run(tmp_path, explicit_command=chained)
    assert res_chain.status == VerdictStatus.VERIFIED_PASS
