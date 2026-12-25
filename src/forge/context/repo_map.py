"""Lightweight repository map builder (tree, languages, configs, test commands)."""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

from pydantic import BaseModel, Field

from forge.safety.path_policy import is_sensitive_read_path
from forge.tools.base import IGNORED_DIRS
from forge.verify.detectors import detect_verification_commands

_EXT_LANG_MAP: dict[str, str] = {
    ".py": "Python",
    ".pyi": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    ".kt": "Kotlin",
    ".c": "C",
    ".h": "C/C++",
    ".cc": "C++",
    ".cpp": "C++",
    ".hpp": "C++",
    ".cs": "C#",
    ".swift": "Swift",
    ".rb": "Ruby",
    ".php": "PHP",
    ".ex": "Elixir",
    ".exs": "Elixir",
    ".sql": "SQL",
    ".sh": "Shell",
    ".ps1": "PowerShell",
    ".yaml": "YAML",
    ".yml": "YAML",
    ".toml": "TOML",
    ".json": "JSON",
    ".md": "Markdown",
}

_KEY_CONFIG_NAMES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "pytest.ini",
        "ruff.toml",
        "mypy.ini",
        "requirements.txt",
        "package.json",
        "tsconfig.json",
        "pnpm-lock.yaml",
        "go.mod",
        "Cargo.toml",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "CMakeLists.txt",
        "Gemfile",
        "composer.json",
        "Package.swift",
        "mix.exs",
        "Makefile",
        "AGENTS.md",
        "README.md",
        ".env.example",
    }
)


class RepoMap(BaseModel):
    root: str
    total_files_scanned: int
    truncated: bool = False
    top_level: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    languages: dict[str, int] = Field(default_factory=dict)
    key_configs: list[str] = Field(default_factory=list)
    detected_checks: list[str] = Field(default_factory=list)

    def to_compact_text(self, max_files: int = 80) -> str:
        lines: list[str] = [f"Repo root: {self.root}"]
        if self.languages:
            langs = ", ".join(f"{k}({v})" for k, v in list(self.languages.items())[:8])
            lines.append(f"Languages: {langs}")
        if self.key_configs:
            lines.append(f"Key configs: {', '.join(self.key_configs[:12])}")
        if self.detected_checks:
            lines.append(f"Detected checks: {', '.join(self.detected_checks)}")
        if self.top_level:
            lines.append(f"Top-level entries: {', '.join(self.top_level[:30])}")
        shown = self.files[:max_files]
        if shown:
            lines.append(f"Files ({len(shown)}/{self.total_files_scanned}):")
            lines.extend(f"  - {p}" for p in shown)
        if self.total_files_scanned > len(shown):
            lines.append(f"  ... ({self.total_files_scanned - len(shown)} more files omitted)")
        return "\n".join(lines)


def build_repo_map(repo_root: Path, *, max_files: int = 400) -> RepoMap:
    """Scan repository metadata quickly without reading file contents."""
    root = repo_root.resolve()
    top_level: list[str] = []
    try:
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name in IGNORED_DIRS:
                continue
            top_level.append(f"{entry.name}/" if entry.is_dir() else entry.name)
    except OSError:
        pass

    files: list[str] = []
    lang_counts: Counter[str] = Counter()
    key_configs: list[str] = []
    truncated = False

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for fname in sorted(filenames):
            full_str = os.path.join(dirpath, fname)
            rel = os.path.relpath(full_str, root).replace("\\", "/")
            if is_sensitive_read_path(rel):
                continue
            files.append(rel)
            if fname in _KEY_CONFIG_NAMES or fname.upper() in {"AGENTS.MD", "README.MD"}:
                key_configs.append(rel)
            _, ext = os.path.splitext(fname)
            lang = _EXT_LANG_MAP.get(ext.lower())
            if lang:
                lang_counts[lang] += 1
            if len(files) >= max_files:
                truncated = True
                break
        if truncated:
            break

    detected = [c.command for c in detect_verification_commands(root)]
    return RepoMap(
        root=str(root),
        total_files_scanned=len(files),
        truncated=truncated,
        top_level=top_level,
        files=files,
        languages=dict(lang_counts.most_common(12)),
        key_configs=sorted(set(key_configs)),
        detected_checks=detected,
    )
