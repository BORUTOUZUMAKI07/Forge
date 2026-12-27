"""Stress benchmark measuring Forge indexing, search, and tree walk on a 10,000-file monorepo.

Usage:
    python scripts/bench_scale_10k.py [--files 10000]
"""

from __future__ import annotations

import argparse
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from forge.context.embeddings import LocalEmbeddingStore
from forge.context.index import CodeIndex
from forge.web.fs_utils import _IGNORED_TREE_DIRS, list_repo_tree


def _generate_monorepo(root: Path, total_files: int) -> None:
    pkgs = 50
    per_pkg = max(1, total_files // pkgs)
    created = 0
    for p in range(pkgs):
        pdir = root / "packages" / f"svc_{p:02d}"
        pdir.mkdir(parents=True, exist_ok=True)
        for i in range(per_pkg):
            if created >= total_files:
                return
            mod = i % 5
            if mod == 0:
                (pdir / f"handler_{i:03d}.py").write_text(
                    f"from __future__ import annotations\n\n"
                    f"class ServiceHandler_{p}_{i}:\n"
                    f"    def process_order(self, order_id: int) -> dict[str, int]:\n"
                    f"        return compute_total_{p}(order_id)\n\n"
                    f"def compute_total_{p}(order_id: int) -> dict[str, int]:\n"
                    f"    return {{'id': order_id, 'pkg': {p}}}\n",
                    encoding="utf-8",
                )
            elif mod == 1:
                (pdir / f"client_{i:03d}.ts").write_text(
                    f"import {{ fetchJson }} from './net';\n"
                    f"export class ApiClient_{p}_{i} {{\n"
                    f"  async getOrder(id: string) {{\n"
                    f"    return fetchJson(`/orders/${{id}}?svc={p}`);\n"
                    f"  }}\n"
                    f"}}\n",
                    encoding="utf-8",
                )
            elif mod == 2:
                (pdir / f"worker_{i:03d}.go").write_text(
                    f"package svc{p}\n"
                    f'import "fmt"\n'
                    f"type Worker_{i} struct {{ ID int }}\n"
                    f'func (w *Worker_{i}) RunJob() {{ fmt.Println("svc_{p}") }}\n',
                    encoding="utf-8",
                )
            elif mod == 3:
                (pdir / f"util_{i:03d}.js").write_text(
                    f"export function formatLabel_{p}_{i}(name) {{\n"
                    f"  return `svc-{p}-${{name}}`;\n"
                    f"}}\n",
                    encoding="utf-8",
                )
            else:
                (pdir / f"README_{i:03d}.md").write_text(
                    f"# Service {p} Module {i}\n\nHandles order billing and queue dispatch.\n",
                    encoding="utf-8",
                )
            created += 1


def run_benchmark(total_files: int = 10_000) -> dict[str, Any]:
    tmp = Path(tempfile.mkdtemp(prefix="forge_scale_10k_"))
    try:
        t0 = time.perf_counter()
        _generate_monorepo(tmp, total_files)
        gen_s = time.perf_counter() - t0

        t1 = time.perf_counter()
        tree = list_repo_tree(tmp, max_files=2_000)
        tree_ms = (time.perf_counter() - t1) * 1000.0

        with CodeIndex(tmp, max_files=total_files) as idx:
            t2 = time.perf_counter()
            cold = idx.sync()
            cold_s = time.perf_counter() - t2

            t3 = time.perf_counter()
            warm = idx.sync()
            warm_ms = (time.perf_counter() - t3) * 1000.0

            t4 = time.perf_counter()
            defs = idx.find_definition("ServiceHandler_25_0", limit=10)
            def_ms = (time.perf_counter() - t4) * 1000.0

            t5 = time.perf_counter()
            refs = idx.find_references("compute_total_25", limit=50)
            ref_ms = (time.perf_counter() - t5) * 1000.0

            t6 = time.perf_counter()
            fts = idx.semantic_search("billing dispatch", limit=15)
            fts_ms = (time.perf_counter() - t6) * 1000.0

            idx_db_mb = idx.db_path.stat().st_size / (1024 * 1024)

        emb_db = tmp / ".forge" / "embeddings.db"
        with LocalEmbeddingStore(emb_db) as store:
            t7 = time.perf_counter()
            emb_cold = store.index_repo_incremental(
                tmp, ignored_dirs=_IGNORED_TREE_DIRS, max_files=total_files
            )
            emb_cold_s = time.perf_counter() - t7

            t8 = time.perf_counter()
            emb_warm = store.index_repo_incremental(
                tmp, ignored_dirs=_IGNORED_TREE_DIRS, max_files=total_files
            )
            emb_warm_ms = (time.perf_counter() - t8) * 1000.0

            t9 = time.perf_counter()
            emb_hits = store.search("order billing queue dispatch", limit=10)
            emb_search_ms = (time.perf_counter() - t9) * 1000.0

            emb_db_mb = emb_db.stat().st_size / (1024 * 1024)

        return {
            "files": total_files,
            "gen_s": round(gen_s, 2),
            "tree_2k_ms": round(tree_ms, 2),
            "tree_count": len(tree),
            "index_cold_s": round(cold_s, 2),
            "index_cold": cold,
            "index_warm_ms": round(warm_ms, 2),
            "index_warm": warm,
            "index_db_mb": round(idx_db_mb, 2),
            "find_def_ms": round(def_ms, 2),
            "find_def_hits": len(defs),
            "find_ref_ms": round(ref_ms, 2),
            "find_ref_hits": len(refs),
            "fts_ms": round(fts_ms, 2),
            "fts_hits": len(fts),
            "emb_cold_s": round(emb_cold_s, 2),
            "emb_cold": emb_cold,
            "emb_warm_ms": round(emb_warm_ms, 2),
            "emb_warm": emb_warm,
            "emb_search_ms": round(emb_search_ms, 2),
            "emb_hits": len(emb_hits),
            "emb_db_mb": round(emb_db_mb, 2),
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", type=int, default=10_000)
    args = parser.parse_args()
    res = run_benchmark(args.files)
    for k, v in res.items():
        print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
