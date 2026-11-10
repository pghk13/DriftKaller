#!/usr/bin/env python3
"""Look up bug_id + distro -> target_tag in dataset/dataset.json.

Prints one line per distro that has a tag:

    <distro> <arch> <target_tag>

checkout.sh reads these lines and checks out that downstream tree. This script does not touch git. 
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

TABLE = Path(__file__).resolve().parent.parent / "dataset" / "dataset.json"

# Same strings as the keys under each bug in dataset.json.
DISTROS = ("ubuntu", "debian", "fedora", "suse")


def die(msg: str) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(1)


def load_bugs(table: Path) -> dict:
    try:
        data = json.loads(table.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        die(f"cannot read {table}: {exc}")
    bugs = data.get("bug_id") if isinstance(data, dict) else None
    if not isinstance(bugs, dict):
        die(f"{table} has no bug_id object")
    return bugs


def normalize_distro(name: str) -> str:
    if name in DISTROS:
        return name
    die(f"unknown distro {name!r} (choose: {' '.join(DISTROS)})")
    return ""


def lookup(bugs: dict, distro: str, bug_id: str) -> tuple[str, str] | None:
    """Return (arch, target_tag), or None when this distro has no tag."""
    rec = bugs.get(bug_id)
    if not isinstance(rec, dict):
        die(f"unknown bug_id {bug_id}")
    cell = rec.get(distro)
    if not isinstance(cell, dict):
        return None
    tag = cell.get("target_tag")
    if not isinstance(tag, str) or not tag.strip():
        return None
    arch = cell.get("arch")
    if not isinstance(arch, str) or not arch.strip():
        die(f"{distro}: {bug_id} has target_tag but no arch")
    return arch.strip(), tag.strip()


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Print target_tag for a bug id and distro.")
    ap.add_argument(
        "--dataset",
        type=Path,
        default=TABLE,
        help="bug table (default: dataset/dataset.json)",
    )
    ap.add_argument("distro", nargs="?", help="ubuntu, debian, fedora, or suse")
    ap.add_argument("bug_id", nargs="?", help="20-hex bug id")
    args = ap.parse_args(argv)
    if args.distro is None:
        ap.error("give a bug_id, or a distro and a bug_id")
    if args.bug_id is None:
        args.bug_id = args.distro
        args.distros = list(DISTROS)
        args.required = False
    else:
        args.distros = [normalize_distro(args.distro)]
        args.required = True
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    bugs = load_bugs(args.dataset)
    if args.bug_id not in bugs:
        die(f"unknown bug_id {args.bug_id}")
    printed = 0
    for distro in args.distros:
        found = lookup(bugs, distro, args.bug_id)
        if found is None:
            msg = f"{distro}: no target_tag for {args.bug_id}"
            if args.required:
                die(msg)
            print(f"skip {msg}", file=sys.stderr)
            continue
        arch, tag = found
        print(f"{distro} {arch} {tag}")
        printed += 1
    if printed == 0:
        die(f"no target_tag for {args.bug_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
