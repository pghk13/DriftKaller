#!/usr/bin/env python3
"""Look up bug_id + distro -> target_tag (or upstream vulnerable commit) in dataset/dataset.json.

Prints one line per target that has a tag/commit:

    <distro> <arch> <target_tag>

Downstream distros: ubuntu, debian, fedora, suse.
Upstream target:    linux (resolves to <fix_commit>~1, the vulnerable version preceding fix_commit).

checkout.sh reads these lines and checks out that kernel tree. This script does not touch git.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DATASET_DIR = Path(__file__).resolve().parent
TABLE = DATASET_DIR / "dataset.json"
ASSETS_ROOT = DATASET_DIR / "assets"

DOWNSTREAM_DISTROS = ("ubuntu", "debian", "fedora", "suse")
ALL_TARGETS = ("ubuntu", "debian", "fedora", "suse", "linux")
DISTROS = DOWNSTREAM_DISTROS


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
    if name in ALL_TARGETS:
        return name
    die(f"unknown distro {name!r} (choose: {' '.join(ALL_TARGETS)})")
    return ""


def infer_upstream_arch(rec: dict, bug_id: str) -> str:
    meta_path = ASSETS_ROOT / bug_id / "metadata.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text())
            arch = (meta.get("arch") or "").strip()
            if arch in ("amd64", "arm64"):
                return arch
        except (OSError, json.JSONDecodeError):
            pass
    for distro in DOWNSTREAM_DISTROS:
        cell = rec.get(distro)
        if isinstance(cell, dict):
            arch = (cell.get("arch") or "").strip()
            if arch in ("amd64", "arm64"):
                return arch
    return "amd64"


def lookup(bugs: dict, distro: str, bug_id: str) -> tuple[str, str] | None:
    """Return (arch, target_ref), or None when this target has no tag/commit."""
    rec = bugs.get(bug_id)
    if not isinstance(rec, dict):
        die(f"unknown bug_id {bug_id}")
    cell = rec.get(distro)
    if not isinstance(cell, dict):
        return None
    if distro == "linux":
        fix = cell.get("fix_commit")
        if not isinstance(fix, str) or not fix.strip():
            return None
        arch = (cell.get("arch") or "").strip() or infer_upstream_arch(rec, bug_id)
        return arch, f"{fix.strip()}~1"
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
    ap.add_argument(
        "--include-upstream",
        action="store_true",
        help="when distro is omitted, also output the upstream linux vulnerable commit (<fix_commit>~1)",
    )
    ap.add_argument("distro", nargs="?", help="ubuntu, debian, fedora, suse, or linux")
    ap.add_argument("bug_id", nargs="?", help="20-hex bug id")
    args = ap.parse_args(argv)
    if args.distro is None:
        ap.error("give a bug_id, or a distro and a bug_id")
    if args.bug_id is None:
        args.bug_id = args.distro
        args.distros = list(ALL_TARGETS if args.include_upstream else DOWNSTREAM_DISTROS)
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
