"""Sandbox entrypoint: copy PREDICTED.json to /output (stdlib only, offline)."""
import os, shutil, sys
from pathlib import Path

def main() -> int:
    src = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / "PREDICTED.json"
    if not src.exists():
        src = Path(__file__).resolve().parent / "PREDICTED.json"
    out = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(src, out / "PREDICTED.json")
    except OSError as exc:
        print(f"PREDICTED.json copy failed: {exc}", file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
