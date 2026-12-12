#!/usr/bin/env python3
"""
Nuova versione in un comando (Semantic Versioning).

  python scripts/bump_version.py patch "Fix download Instagram"
  python scripts/bump_version.py minor "Aggiunto supporto Reddit" --added "Downloader Reddit"
  python scripts/bump_version.py major "Nuova API" --changed "API v3" --tag

Aggiorna VERSION e pyproject.toml (Poetry), aggiunge la release in cima a CHANGELOG.json e (con --tag)
crea commit + tag git vX.Y.Z.
"""
from __future__ import annotations

import argparse
import re
import subprocess
from datetime import date
from pathlib import Path

import orjson

ROOT = Path(__file__).resolve().parent.parent
VERSION = ROOT / "VERSION"
CHANGELOG = ROOT / "CHANGELOG.json"
PYPROJECT = ROOT / "pyproject.toml"


def bump(current: str, part: str) -> str:
    major, minor, patch = (int(x) for x in current.split("."))
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("part", choices=["major", "minor", "patch"])
    ap.add_argument("summary")
    for kind in ("added", "changed", "fixed", "removed", "security"):
        ap.add_argument(f"--{kind}", action="append", default=[], metavar="TESTO")
    ap.add_argument("--tag", action="store_true", help="crea commit e tag git")
    args = ap.parse_args()

    new = bump(VERSION.read_text().strip(), args.part)
    log = orjson.loads(CHANGELOG.read_bytes())
    changes = {k: getattr(args, k) for k in ("added", "changed", "fixed", "removed", "security") if getattr(args, k)}
    log["releases"].insert(0, {"version": new, "date": date.today().isoformat(), "type": args.part,
                               "summary": args.summary, "changes": changes})
    VERSION.write_text(new + "\n")
    if PYPROJECT.exists():   # stessa versione anche per Poetry
        text = PYPROJECT.read_text(encoding="utf-8")
        PYPROJECT.write_text(re.sub(r'(?m)^version = ".*?"', f'version = "{new}"', text, count=1), encoding="utf-8")
    CHANGELOG.write_bytes(orjson.dumps(log, option=orjson.OPT_INDENT_2) + b"\n")
    print(f"✅ Versione {new}")

    if args.tag:
        subprocess.run(["git", "add", "-A"], cwd=ROOT, check=True)
        subprocess.run(["git", "commit", "-m", f"release: v{new} — {args.summary}"], cwd=ROOT, check=True)
        subprocess.run(["git", "tag", "-a", f"v{new}", "-m", args.summary], cwd=ROOT, check=True)
        print(f"🏷  Tag v{new} creato (git push --follow-tags per pubblicarlo)")


if __name__ == "__main__":
    main()
