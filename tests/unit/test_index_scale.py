"""Unit tests for CodeIndex monorepo scale features: .gitignore, max_files cap, polyglot symbols."""

from __future__ import annotations

from pathlib import Path

from forge.context.index import CodeIndex


def test_code_index_respects_gitignore_and_max_files_cap(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("generated/\n*.log\n!keep.log\n", encoding="utf-8")
    (tmp_path / "generated").mkdir()
    (tmp_path / "generated" / "skip.py").write_text("def skip_me(): pass\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("def alpha(): pass\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def beta(): pass\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("def gamma(): pass\n", encoding="utf-8")

    with CodeIndex(tmp_path, max_files=2) as idx:
        stats = idx.sync()
        assert stats["total_files"] == 2
        assert stats["truncated"] == 1
        assert idx.find_definition("skip_me") == []


def test_code_index_extracts_polyglot_declarations_pure_python(tmp_path: Path) -> None:
    (tmp_path / "app.ts").write_text(
        "export interface InvoiceItem { sku: string }\n"
        "export async function computeTotal(x: number): Promise<number> { return x; }\n",
        encoding="utf-8",
    )
    (tmp_path / "server.go").write_text(
        "type Server struct{}\nfunc (s *Server) HandleHealth() {}\n",
        encoding="utf-8",
    )
    (tmp_path / "lib.rs").write_text(
        "pub struct CacheEntry {}\npub async fn lookup_key() {}\n",
        encoding="utf-8",
    )
    with CodeIndex(tmp_path) as idx:
        stats = idx.sync()
        assert stats["indexed"] == 3
        assert idx.find_definition("InvoiceItem")[0]["path"] == "app.ts"
        assert idx.find_definition("computeTotal")[0]["path"] == "app.ts"
        assert idx.find_definition("HandleHealth")[0]["path"] == "server.go"
        assert idx.find_definition("lookup_key")[0]["path"] == "lib.rs"
