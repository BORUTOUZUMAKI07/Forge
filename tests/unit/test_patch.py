"""Unit tests for atomic unified-diff patching."""

from __future__ import annotations

from pathlib import Path

import pytest

from forge.errors import PatchError, WorkspaceEscapeError
from forge.safety.workspace import WorkspaceJail
from forge.tools.patch import apply_unified_diff_atomic


def test_apply_patch_success(tmp_path: Path) -> None:
    target = tmp_path / "calc.py"
    target.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    diff = """--- a/calc.py
+++ b/calc.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
"""
    changed = apply_unified_diff_atomic(diff, WorkspaceJail(tmp_path))
    assert changed == ["calc.py"]
    assert "return a + b" in target.read_text(encoding="utf-8")


def test_apply_patch_atomic_no_partial_corruption(tmp_path: Path) -> None:
    good = tmp_path / "good.py"
    bad = tmp_path / "bad.py"
    good.write_text("x = 1\n", encoding="utf-8")
    bad.write_text("y = 2\n", encoding="utf-8")

    diff = """--- a/good.py
+++ b/good.py
@@ -1,1 +1,1 @@
-x = 1
+x = 99
--- a/bad.py
+++ b/bad.py
@@ -1,1 +1,1 @@
-y = DOES_NOT_MATCH
+y = 100
"""
    with pytest.raises(PatchError):
        apply_unified_diff_atomic(diff, WorkspaceJail(tmp_path))

    # Neither file should be modified!
    assert good.read_text(encoding="utf-8") == "x = 1\n"
    assert bad.read_text(encoding="utf-8") == "y = 2\n"


def test_apply_patch_new_file_and_escape_block(tmp_path: Path) -> None:
    jail = WorkspaceJail(tmp_path)
    create_diff = """--- /dev/null
+++ b/hello.py
@@ -0,0 +1,2 @@
+def greet():
+    return "hi"
"""
    changed = apply_unified_diff_atomic(create_diff, jail)
    assert changed == ["hello.py"]
    assert (tmp_path / "hello.py").is_file()

    escape_diff = """--- /dev/null
+++ b/../evil.py
@@ -0,0 +1,1 @@
+print("nope")
"""
    with pytest.raises(WorkspaceEscapeError):
        apply_unified_diff_atomic(escape_diff, jail)
