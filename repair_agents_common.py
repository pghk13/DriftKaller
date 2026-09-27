#!/usr/bin/env python3
"""Shared parallel repair orchestrator for Codex and Claude Code.

Each bug is checked out before the agent starts. The agent compiles and boots
the kernel, then repairs the PoC. --timeout (default 2 hours) covers that
whole agent run. There is no max_turns cap.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent
DEFAULT_TIMEOUT = 2 * 60 * 60
DISTROS = ("ubuntu", "debian", "fedora", "suse")
BUG_ID_RE = re.compile(r"^[0-9a-f]{20}$")

ANSI_HIDE = "\033[?25l"
ANSI_SHOW = "\033[?25h"
ANSI_CLEAR_DOWN = "\033[J"
ANSI_HOME = "\033[H"
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"

stop_event = threading.Event()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_dur(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, remnant = divmod(seconds, 3600)
    m, s = divmod(remnant, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


@dataclass
class Spec:
    bug_id: str
    distro: str
    arch: str
    tag: str

    @property
    def label(self) -> str:
        return f"{self.bug_id} {self.distro}"

    @property
    def key(self) -> str:
        return f"{self.distro}:{self.bug_id}"


@dataclass
class BugResult:
    spec: Spec
    status: str
    duration_s: float = 0.0
    note: str = ""
    ledger: str = ""


@dataclass
class Slot:
    index: int
    spec: Spec
    phase: str = "checkout"
    started: float = field(default_factory=time.time)
    tool: str = ""
    assistant_tail: str = ""


class LiveBoard:
    def __init__(self, total: int, jobs: int, title: str) -> None:
        self.total = total
        self.jobs = jobs
        self.title = title
        self.tty = sys.stdout.isatty()
        self.lock = threading.Lock()
        self.slots: Dict[str, Slot] = {}
        self.batch_started = time.time()
        self.finished_ok = 0
        self.finished_fail = 0
        self.skipped = 0
        self.done_count = 0
        self._last_draw = 0.0
        self._last_nontty = 0.0

    def begin_bug(self, index: int, spec: Spec) -> Slot:
        slot = Slot(index=index, spec=spec)
        with self.lock:
            self.slots[spec.key] = slot
        self.draw(force=True)
        return slot

    def update(self, key: str, phase: str = "", tool: str = "", tail: str = "") -> None:
        with self.lock:
            slot = self.slots.get(key)
            if slot is None:
                return
            if phase:
                slot.phase = phase
            if tool:
                slot.tool = tool
            if tail:
                slot.assistant_tail = tail[-400:]
        self.draw(force=False)

    def finish_bug(self, result: BugResult) -> None:
        with self.lock:
            self.slots.pop(result.spec.key, None)
            self.done_count += 1
            if result.status == "skipped":
                self.skipped += 1
            elif result.status == "ok":
                self.finished_ok += 1
            else:
                self.finished_fail += 1
        self.draw(force=True)

    def note_pre_skips(self, n: int) -> None:
        with self.lock:
            self.skipped += n
        self.draw(force=True)

    def draw(self, force: bool) -> None:
        now = time.time()
        if not force and now - self._last_draw < 0.15:
            return
        self._last_draw = now
        with self.lock:
            processed = self.done_count
            elapsed = now - self.batch_started
            slots = sorted(self.slots.values(), key=lambda s: s.index)
            ok, fail, skipped = self.finished_ok, self.finished_fail, self.skipped
            jobs, total, title = self.jobs, self.total, self.title
        pct = int(100 * processed / total) if total else 0
        lines = [
            f"{BOLD}{title}{RESET}  {processed}/{total}  "
            f"jobs={jobs}  "
            f"ok={GREEN}{ok}{RESET}  "
            f"fail={RED}{fail}{RESET}  "
            f"skip={YELLOW}{skipped}{RESET}  "
            f"running={CYAN}{len(slots)}{RESET}  "
            f"{pct}%  elapsed {fmt_dur(elapsed)}",
        ]
        if not slots:
            lines.append(f"{DIM}waiting for the next agent…{RESET}")
        for slot in slots:
            lines.append(
                f"{CYAN}[{slot.index}/{total}] {slot.spec.label}{RESET}  "
                f"{slot.phase} {fmt_dur(now - slot.started)}  "
                f"{DIM}{clip(slot.tool, 88)}{RESET}"
            )
            tail = clip(slot.assistant_tail.replace("\n", " / "), 160)
            if tail:
                lines.append(f"         {DIM}{tail}{RESET}")
        body = "\n".join(lines)
        if self.tty:
            sys.stdout.write(ANSI_HOME + body + "\n" + ANSI_CLEAR_DOWN)
            sys.stdout.flush()
            return
        if force or now - self._last_nontty >= 15:
            self._last_nontty = now
            running = ",".join(s.spec.label for s in slots) or "-"
            sys.stdout.write(
                f"[{iso(utc_now())}] {processed}/{total} running={running} ok={ok} fail={fail}\n"
            )
            sys.stdout.flush()

    def enter(self) -> None:
        if self.tty:
            sys.stdout.write(ANSI_HIDE + "\033[2J" + ANSI_HOME)
            sys.stdout.flush()

    def leave(self) -> None:
        if self.tty:
            sys.stdout.write(ANSI_SHOW + "\n")
            sys.stdout.flush()


def load_bugs(dataset: Path, distro: str) -> List[Spec]:
    data = json.loads(dataset.read_text())
    bugs = data.get("bug_id")
    if not isinstance(bugs, dict):
        raise SystemExit(f"{dataset} has no bug_id object")
    specs: List[Spec] = []
    for bug_id, rec in bugs.items():
        if not BUG_ID_RE.match(bug_id) or not isinstance(rec, dict):
            continue
        cell = rec.get(distro)
        if not isinstance(cell, dict):
            continue
        tag = cell.get("target_tag")
        arch = cell.get("arch")
        if not isinstance(tag, str) or not tag.strip():
            continue
        if not isinstance(arch, str) or arch.strip() not in ("amd64", "arm64"):
            continue
        specs.append(Spec(bug_id.lower(), distro, arch.strip(), tag.strip()))
    return specs


def ledger_rows(distro: str) -> Dict[str, Dict[str, str]]:
    path = ROOT / "module2" / "runs" / distro / "summary.csv"
    if not path.is_file():
        return {}
    rows: Dict[str, Dict[str, str]] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            bug = (row.get("bug_id") or "").strip().lower()
            if bug:
                rows[bug] = row
    return rows


def should_skip(spec: Spec, mode: str, rows: Dict[str, Dict[str, str]]) -> Optional[str]:
    if mode == "never":
        return None
    row = rows.get(spec.bug_id)
    if mode == "running":
        return None
    if row is None:
        return None
    success = (row.get("adaptation_success") or "").strip().upper()
    if mode == "success" and success == "TRUE":
        return "already TRUE in module2 summary.csv"
    if mode == "any":
        return f"already in module2 summary.csv ({success or 'empty'})"
    return None


def budget_phrase(seconds: int) -> str:
    if seconds > 0 and seconds % 3600 == 0:
        hours = seconds // 3600
        unit = "hour" if hours == 1 else "hours"
        return f"{hours} {unit}"
    return f"{seconds} seconds"


def build_prompt(spec: Spec, timeout: int) -> str:
    skill = ROOT / "module2" / "SKILL.md"
    repair = ROOT / "module2" / "references" / "repair.md"
    tree = ROOT / "dataset" / spec.distro / f"{spec.bug_id}_{spec.arch}"
    phrase = budget_phrase(timeout)
    return (
        f"Repair bug-id {spec.bug_id} on distro {spec.distro}.\n\n"
        f"You have {phrase}. Module 1 compile and boot are inside this budget.\n"
        f"Read {skill} and {repair} first. Handle only this bug and this distro.\n"
        f"The downstream tree is already at {tree} "
        f"(tag {spec.tag}, arch {spec.arch}). Do not run module0/checkout.sh again.\n"
        "If Module 1 has not already booted this kernel to SSH, compile it with "
        "module1/tools/compile.py and boot it with module1/tools/qemu_run.py before any PoC run.\n"
        f"The upstream fix patch is dataset/assets/{spec.bug_id}/inputs/fix.diff. Use that file.\n"
        "Run the original repro before any rebuild. "
        "Ask Module 1 to rebuild only after console.log shows the vulnerable path's module or config is missing. "
        "That later rebuild may use compile.py --set-builtin and stays inside this budget.\n"
        "Do not instrument the kernel. Do not edit kernel source or .config yourself.\n"
        "Write only under module2/runs/<distro>/<bug-id>/ and, via compile.py or "
        "qemu_run.py, module1/runs/<distro>/<bug-id>/. Do not create files in the "
        "repo root or beside qemu/. No hand-written init, initrd, cpio, or busybox "
        "tree. A boot repair is a catalog YAML passed to qemu_run.py --config; "
        "the tool stores it in qemu/attempt-NN/. The only initrd is boot-dev.cpio "
        "inside that attempt directory.\n"
        "Write module2/runs/"
        f"{spec.distro}/{spec.bug_id}/summary.md in English when you stop. "
        "On success, name the PoC path and run-id, then upsert TRUE.\n"
        "STRUCTURAL_IMPOSSIBLE still requires at least 10 C versions, and only when the logs and .config prove it. "
        "Do not stop after one or two versions unless the crash is already there.\n"
        f"If {phrase} runs out and there is still no downstream crash, "
        f"write: Did not succeed within {phrase}. "
        "Then upsert FALSE.\n"
        "Do not write FALSE before the time is spent, unless STRUCTURAL_IMPOSSIBLE applies.\n"
        "python3 module2/repair_ledger.py upsert "
        f"--distro {spec.distro} --bug {spec.bug_id} --success TRUE|FALSE\n"
    )


def closing_prompt(spec: Spec, timeout: int) -> str:
    phrase = budget_phrase(timeout)
    return (
        f"The {phrase} repair budget is spent for bug-id {spec.bug_id} on {spec.distro}, "
        "and the ledger is not TRUE.\n"
        "Do not compile, boot, or try another PoC.\n"
        "Write module2/runs/"
        f"{spec.distro}/{spec.bug_id}/summary.md in English with this sentence: "
        f"Did not succeed within {phrase}.\n"
        "Then upsert FALSE:\n"
        "python3 module2/repair_ledger.py upsert "
        f"--distro {spec.distro} --bug {spec.bug_id} --success FALSE\n"
    )


def checkout_tree(spec: Spec) -> None:
    script = ROOT / "module0" / "checkout.sh"
    proc = subprocess.run(
        ["bash", str(script), spec.distro, spec.bug_id],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(tail[-1] if tail else f"checkout exit {proc.returncode}")


def log_dir_for(distro: str, explicit: Optional[Path]) -> Path:
    path = explicit.expanduser().resolve() if explicit else ROOT / "module2" / "runs" / distro / "agent-logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


Runner = Callable[[int, Spec, argparse.Namespace, LiveBoard, Path], BugResult]


def parse_args(argv: Optional[List[str]], description: str) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=description)
    p.add_argument("dataset", type=Path, help="dataset/dataset.json")
    p.add_argument("--distro", choices=DISTROS, required=True)
    p.add_argument("--bug-id", default="", help="only this 20-hex id; dataset.json stays unchanged")
    p.add_argument("--jobs", type=int, default=2, help="how many agents at once")
    p.add_argument(
        "--skip",
        choices=("success", "running", "any", "never"),
        default="success",
        help=(
            "success: skip ledger TRUE; "
            "any: skip any existing ledger row; "
            "running: do not skip from the ledger (no long-lived job to detect); "
            "never: run every bug that has a target_tag"
        ),
    )
    p.add_argument("--limit", type=int, default=0, help="only the first N bugs after skip")
    p.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help="agent seconds, including compile and boot (default 7200). 0 means no limit",
    )
    p.add_argument("--model", default=os.environ.get("AGENT_MODEL") or "")
    p.add_argument("--log-dir", type=Path, default=None)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    if args.jobs < 1:
        raise SystemExit("--jobs must be >= 1")
    if args.timeout < 0:
        raise SystemExit("--timeout must be >= 0")
    if args.bug_id:
        args.bug_id = args.bug_id.strip().lower()
        if not BUG_ID_RE.match(args.bug_id):
            raise SystemExit(f"--bug-id must be 20 hex, got {args.bug_id!r}")
    return args


def print_plan(title: str, args: argparse.Namespace, planned: List[Spec], skipped: List[Tuple[Spec, str]], listed: int) -> None:
    print(f"=== {title} ===", flush=True)
    print(f"dataset   : {args.dataset}", flush=True)
    print(f"distro    : {args.distro}", flush=True)
    print(f"jobs      : {args.jobs}", flush=True)
    print(f"timeout   : {budget_phrase(args.timeout) if args.timeout else 'none'}", flush=True)
    print(f"skip      : {args.skip}", flush=True)
    print(f"model     : {args.model or '(SDK default)'}", flush=True)
    print(f"listed    : {listed}  RUN: {len(planned)}  SKIP: {len(skipped)}", flush=True)
    for spec in planned:
        print(f"{'RUN':<8}{spec.bug_id:<22}{spec.distro:<10}{spec.arch}", flush=True)
    for spec, reason in skipped:
        print(f"{'SKIP':<8}{spec.bug_id:<22}{spec.distro:<10}{reason}", flush=True)
    if args.dry_run:
        print("dry-run: no checkout, no agent", flush=True)


def run_batch(title: str, argv: Optional[List[str]], runner: Runner) -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    args = parse_args(argv, title)
    dataset = args.dataset.expanduser()
    if not dataset.is_file():
        raise SystemExit(f"dataset not found: {dataset}")
    args.dataset = dataset.resolve()

    specs = load_bugs(args.dataset, args.distro)
    if args.bug_id:
        specs = [spec for spec in specs if spec.bug_id == args.bug_id]
        if not specs:
            raise SystemExit(
                f"{args.bug_id} has no {args.distro} target_tag in {args.dataset}"
            )
    if args.limit and args.limit > 0:
        # limit applies after skip, below
        pass
    rows = ledger_rows(args.distro)
    planned: List[Spec] = []
    skipped: List[Tuple[Spec, str]] = []
    for spec in specs:
        reason = should_skip(spec, args.skip, rows)
        if reason:
            skipped.append((spec, reason))
        else:
            planned.append(spec)
    listed = len(planned) + len(skipped)
    if args.limit and args.limit > 0:
        planned = planned[: args.limit]
    print_plan(title, args, planned, skipped, listed)
    if args.dry_run or not planned:
        if not planned and not args.dry_run:
            print("nothing to run", flush=True)
        return 0

    logs = log_dir_for(args.distro, args.log_dir)
    board = LiveBoard(total=len(planned), jobs=args.jobs, title=title)
    if skipped:
        board.note_pre_skips(len(skipped))
    results: List[BugResult] = [
        BugResult(spec=spec, status="skipped", note=reason) for spec, reason in skipped
    ]

    def _on_sigint(_signum, _frame) -> None:
        stop_event.set()

    old_int = signal.signal(signal.SIGINT, _on_sigint)
    old_term = signal.signal(signal.SIGTERM, _on_sigint)
    board.enter()
    interrupted = False
    try:
        with ThreadPoolExecutor(max_workers=args.jobs, thread_name_prefix="repair") as pool:
            pending = {
                pool.submit(runner, idx, spec, args, board, logs): spec
                for idx, spec in enumerate(planned, start=1)
            }
            while pending:
                done, _ = wait(list(pending.keys()), timeout=0.5, return_when=FIRST_COMPLETED)
                board.draw(force=False)
                for fut in done:
                    spec = pending.pop(fut)
                    try:
                        result = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        result = BugResult(spec=spec, status="error", note=clip(str(exc), 200))
                        board.finish_bug(result)
                    results.append(result)
                    if result.status == "interrupted":
                        interrupted = True
                if stop_event.is_set():
                    interrupted = True
                    break
    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)
        board.leave()

    print()
    nok = sum(1 for r in results if r.status == "ok")
    nfail = sum(1 for r in results if r.status not in ("ok", "skipped"))
    nskip = sum(1 for r in results if r.status == "skipped")
    print(f"ok={nok}  fail={nfail}  skipped={nskip}")
    for result in results:
        if result.status == "skipped":
            continue
        print(f"  {result.spec.label}  {result.status}  {fmt_dur(result.duration_s)}  {result.note}")
    if interrupted:
        return 130
    if nfail:
        return 2
    return 0


def prepare_and_check(spec: Spec, args: argparse.Namespace, board: LiveBoard, index: int) -> None:
    """Checkout the downstream tree. The agent compiles and boots it."""
    board.begin_bug(index, spec)
    if stop_event.is_set():
        raise InterruptedError("stopped before checkout")
    board.update(spec.key, phase="checkout")
    checkout_tree(spec)
    board.update(spec.key, phase="agent", tool="agent")


def ledger_success(spec: Spec) -> str:
    row = ledger_rows(spec.distro).get(spec.bug_id) or {}
    return (row.get("adaptation_success") or "").strip().upper()


def finish_from_ledger(spec: Spec, started: float, board: LiveBoard, note: str, ok_process: bool) -> BugResult:
    """ok is a repaired PoC (ledger TRUE). FALSE and a crashed agent are fail."""
    success = ledger_success(spec)
    if success == "TRUE":
        result = BugResult(spec, "ok", time.time() - started, note or success, success)
    elif success == "FALSE":
        result = BugResult(spec, "fail", time.time() - started, note or success, success)
    elif stop_event.is_set():
        result = BugResult(spec, "interrupted", time.time() - started, "interrupted", success)
    else:
        result = BugResult(
            spec,
            "error",
            time.time() - started,
            note or ("agent failed before a ledger row" if not ok_process else "agent finished without a ledger row"),
            success,
        )
    board.finish_bug(result)
    return result
