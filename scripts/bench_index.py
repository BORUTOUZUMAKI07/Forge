"""Pure-Python CodeIndex scale benchmark (measures real cold/warm/edit sync & query times)."""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path

from forge.context.index import CodeIndex


def _generate_monorepo(root: Path, file_count: int) -> None:
    pkgs = max(1, file_count // 100)
    for idx in range(file_count):
        pkg_dir = root / f"pkg_{idx % pkgs:03d}"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        py_file = pkg_dir / f"mod_{idx:05d}.py"
        target = (idx - 1) if idx > 0 else 0
        py_file.write_text(
            f'"""Synthetic module {idx}."""\n\n'
            f"def compute_{idx}(value: int) -> int:\n"
            f'    """Compute billing offset for module {idx}."""\n'
            f"    return value + {idx % 17}\n\n"
            f"def orchestrate_{idx}(value: int) -> int:\n"
            f"    return compute_{target}(value)\n",
            encoding="utf-8",
        )


def run_benchmark(file_count: int) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="forge_idx_bench_") as tmp:
        root = Path(tmp) / "repo"
        root.mkdir()
        _generate_monorepo(root, file_count)

        with CodeIndex(root, max_files=max(file_count + 100, 10_000)) as idx:
            t0 = time.perf_counter()
            cold = idx.sync()
            cold_ms = round((time.perf_counter() - t0) * 1000, 1)

            t1 = time.perf_counter()
            warm = idx.sync()
            warm_ms = round((time.perf_counter() - t1) * 1000, 1)

            edited = root / "pkg_000" / "mod_00000.py"
            edited.write_text(
                edited.read_text(encoding="utf-8") + "\n# updated marker\n", encoding="utf-8"
            )
            t2 = time.perf_counter()
            inc = idx.sync()
            inc_ms = round((time.perf_counter() - t2) * 1000, 1)

            t3 = time.perf_counter()
            defs = idx.find_definition(f"compute_{file_count // 2}")
            def_ms = round((time.perf_counter() - t3) * 1000, 2)

            t4 = time.perf_counter()
            callers = idx.find_callers("compute_0")
            caller_ms = round((time.perf_counter() - t4) * 1000, 2)

            t5 = time.perf_counter()
            hits = idx.semantic_search("billing offset module")
            search_ms = round((time.perf_counter() - t5) * 1000, 2)

            db_mb = round(idx.db_path.stat().st_size / (1024 * 1024), 2)

        return {
            "files": file_count,
            "fts_enabled": idx.fts_enabled,
            "cold_sync_ms": cold_ms,
            "warm_sync_ms": warm_ms,
            "incremental_1_file_ms": inc_ms,
            "find_definition_ms": def_ms,
            "find_callers_ms": caller_ms,
            "semantic_search_ms": search_ms,
            "defs_found": len(defs),
            "callers_found": len(callers),
            "search_hits": len(hits),
            "db_size_mb": db_mb,
            "cold_stats": cold,
            "warm_stats": warm,
            "inc_stats": inc,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark Forge CodeIndex performance.")
    parser.add_argument("--files", type=int, default=2000, help="Number of Python files to index.")
    args = parser.parse_args()
    result = run_benchmark(max(10, args.files))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
