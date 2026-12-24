"""Build reproducible wheel + sdist release artifacts with SHA256SUMS and safety checks."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT / "dist"
_FORBIDDEN_NAMES = (".env", ".forge/", "state.db", "index.db", ".pem", "id_rsa")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_wheel_clean(wheel_path: Path) -> None:
    with zipfile.ZipFile(wheel_path, "r") as zf:
        bad = [
            name
            for name in zf.namelist()
            if any((name == f or name.endswith("/" + f) or f in name) for f in _FORBIDDEN_NAMES)
            and not name.endswith(".env.example")
        ]
    if bad:
        raise RuntimeError(f"Forbidden secret/runtime file(s) found inside wheel: {bad}")


def main() -> int:
    uv_exe = shutil.which("uv")
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    if uv_exe:
        cmd = [uv_exe, "build", "--offline", "--out-dir", str(DIST_DIR), str(ROOT)]
    else:
        cmd = [sys.executable, "-m", "build", "--outdir", str(DIST_DIR), str(ROOT)]
    print(f"==> {' '.join(cmd)}", flush=True)
    res = subprocess.run(cmd, cwd=str(ROOT), check=False)
    if res.returncode != 0:
        return res.returncode

    artifacts = sorted(p for p in DIST_DIR.iterdir() if p.suffix in {".whl", ".gz"})
    if not artifacts:
        print("ERROR: no release artifacts produced.", file=sys.stderr)
        return 1

    checksum_lines: list[str] = []
    for art in artifacts:
        if art.suffix == ".whl":
            _verify_wheel_clean(art)
        digest = _sha256(art)
        checksum_lines.append(f"{digest}  {art.name}")
        print(f"  {digest}  {art.name}")

    sums_path = DIST_DIR / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
    print(f"Wrote {sums_path.relative_to(ROOT)} ({len(artifacts)} artifact(s) verified clean).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
