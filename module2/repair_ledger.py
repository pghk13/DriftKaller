#!/usr/bin/env python3
"""Atomic upsert for the poc-migration-repair ledger.

Multiple repair agents (run_repair_agents.py --jobs N) may finish the same
distro's bugs at once and race on module2/runs/<distro>/summary.csv +
summary.md. This helper does the whole read-modify-write under an exclusive
flock and swaps both files into place atomically (tmp file + os.replace), so a
concurrent or crashing job can never lose a row or leave a torn file.

Usage
-----
  # upsert one bug row (the ONLY supported way to touch summary.csv/summary.md)
  repair_ledger.py upsert --distro suse --bug 30754ca335e6fb7e3092 \
      --success TRUE \
      [--writeup 30754ca335e6fb7e3092/summary.md]

  # How it succeeded or failed is not a CSV field. The per-bug summary.md
  # names the PoC on success, or one short reason on failure. The time
  # budget belongs to the orchestrator outside this module; if that budget
  # stops the bug, summary.md says it did not succeed within 2 hours.

  # rebuild summary.md from summary.csv (no row change)
  repair_ledger.py render --distro ubuntu

  # print one row as JSON (or exit 3 if absent)
  repair_ledger.py get --distro ubuntu --bug <bug-id>

The per-bug module2/runs/<distro>/<bug-id>/summary.md is written by the agent itself (no
cross-job race). This tool only owns the shared summary.csv + summary.md.
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

RUNS_ROOT = Path(__file__).resolve().parent / "runs"
DISTROS = ("ubuntu", "debian", "fedora", "suse")

COLS = ["bug_id", "adaptation_success", "writeup"]
BUG_ID_LEN = 20


def repair_root(distro: str) -> Path:
    return RUNS_ROOT / distro


def summary_csv(distro: str) -> Path:
    return repair_root(distro) / "summary.csv"


def summary_md(distro: str) -> Path:
    return repair_root(distro) / "summary.md"


def ledger_lock(distro: str) -> Path:
    return repair_root(distro) / ".ledger.lock"


def _read_rows(path: Path) -> List[Dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        rows = []
        for row in csv.DictReader(fh):
            bid = (row.get("bug_id") or "").strip()
            if not bid:
                continue
            rows.append({c: (row.get(c) or "") for c in COLS})
        return rows


def _atomic_write(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _render_csv(rows: List[Dict[str, str]]) -> str:
    import io

    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLS)
    w.writeheader()
    for r in rows:
        w.writerow({c: r.get(c, "") for c in COLS})
    return buf.getvalue()


def _render_md(distro: str, rows: List[Dict[str, str]]) -> str:
    root = repair_root(distro)
    n_true = sum(1 for r in rows if (r.get("adaptation_success") or "").strip().upper() == "TRUE")
    n_false = sum(1 for r in rows if (r.get("adaptation_success") or "").strip().upper() == "FALSE")
    lines: List[str] = [
        "# PoC repair ledger",
        "",
        f"Root: `{root}/`",
        "",
        "- Ledger: `summary.csv` (one row per bug-id; refresh that row, do not keep a stale one)",
        "- Per-bug writeup: **`<bug-id>/summary.md`**, in English",
        "- This file is only an index. TRUE means the adapted C printed the reference KASAN on the downstream console.",
        "",
        "| bug-id | adapted | writeup |",
        "| --- | --- | --- |",
    ]
    for r in rows:
        bug = r["bug_id"]
        succ = (r.get("adaptation_success") or "").strip()
        writeup = (r.get("writeup") or f"{bug}/summary.md").strip()
        lines.append(f"| `{bug}` | {succ} | [{writeup}]({writeup}) |")
    lines.append("")
    lines.append(f"Counts: TRUE={n_true}, FALSE={n_false}.")
    lines.append("")
    return "\n".join(lines)


def _write_both(distro: str, rows: List[Dict[str, str]]) -> None:
    _atomic_write(summary_csv(distro), _render_csv(rows))
    _atomic_write(summary_md(distro), _render_md(distro, rows))


def _with_lock(distro: str):
    lock_path = ledger_lock(distro)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "w")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def _validate_bug(bug: str) -> str:
    bug = bug.strip().lower()
    if len(bug) != BUG_ID_LEN or any(c not in "0123456789abcdef" for c in bug):
        raise SystemExit(f"bad bug-id (need 20 hex): {bug!r}")
    return bug


def cmd_upsert(args: argparse.Namespace) -> int:
    bug = _validate_bug(args.bug)
    succ = args.success.strip().upper()
    if succ not in ("TRUE", "FALSE"):
        raise SystemExit(f"--success must be TRUE or FALSE, got {args.success!r}")
    writeup = args.writeup.strip() if args.writeup else f"{bug}/summary.md"
    new_row = {
        "bug_id": bug,
        "adaptation_success": succ,
        "writeup": writeup,
    }
    lock = _with_lock(args.distro)
    try:
        rows = _read_rows(summary_csv(args.distro))
        idx = next((i for i, r in enumerate(rows) if r["bug_id"] == bug), None)
        if idx is None:
            rows.append(new_row)
            action = "append"
        else:
            rows[idx] = new_row
            action = "update"
        _write_both(args.distro, rows)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    n_true = sum(1 for r in rows if r["adaptation_success"].upper() == "TRUE")
    n_false = sum(1 for r in rows if r["adaptation_success"].upper() == "FALSE")
    print(f"{action} {bug} [{args.distro}] {succ}  "
          f"(rows={len(rows)} TRUE={n_true} FALSE={n_false})")
    print(f"  csv: {summary_csv(args.distro)}")
    print(f"  md : {summary_md(args.distro)}")
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    lock = _with_lock(args.distro)
    try:
        rows = _read_rows(summary_csv(args.distro))
        if not rows:
            raise SystemExit(f"no rows in {summary_csv(args.distro)}")
        _write_both(args.distro, rows)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    print(f"rendered {summary_md(args.distro)} from {len(rows)} rows")
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    bug = _validate_bug(args.bug)
    rows = _read_rows(summary_csv(args.distro))
    row = next((r for r in rows if r["bug_id"] == bug), None)
    if row is None:
        print(f"no row for {bug} in {summary_csv(args.distro)}", file=sys.stderr)
        return 3
    print(json.dumps(row, ensure_ascii=False))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Atomic upsert for the poc-migration-repair ledger.")
    sub = p.add_subparsers(dest="cmd", required=True)

    up = sub.add_parser("upsert", help="atomically upsert one bug row + re-render summary.md")
    up.add_argument("--distro", choices=DISTROS, required=True)
    up.add_argument("--bug", required=True, help="20-hex bug-id")
    up.add_argument("--success", required=True, help="TRUE or FALSE")
    up.add_argument("--writeup", default="", help="default <bug-id>/summary.md")
    up.set_defaults(func=cmd_upsert)

    rd = sub.add_parser("render", help="rebuild summary.md from summary.csv")
    rd.add_argument("--distro", choices=DISTROS, required=True)
    rd.set_defaults(func=cmd_render)

    gt = sub.add_parser("get", help="print one bug row as JSON (exit 3 if absent)")
    gt.add_argument("--distro", choices=DISTROS, required=True)
    gt.add_argument("--bug", required=True)
    gt.set_defaults(func=cmd_get)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
