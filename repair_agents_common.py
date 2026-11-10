#!/usr/bin/env python3
"""Shared parallel repair orchestrator for Codex and Claude Code.

Each bug is checked out before the agent starts. The agent compiles and boots
the kernel, then repairs the PoC. --timeout (default 90 minutes) covers that
whole agent run. There is no max_turns cap.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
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
DEFAULT_TIMEOUT = 90 * 60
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
    if seconds > 0 and seconds % 60 == 0:
        minutes = seconds // 60
        unit = "minute" if minutes == 1 else "minutes"
        return f"{minutes} {unit}"
    return f"{seconds} seconds"


# Constraints that stay in force for the whole session, including the closing turn.
# Per-bug facts (id, tree, budget, ledger command) stay in build_prompt.
# The procedure stays in module2/SKILL.md and module2/references/repair.md.
AGENT_RULES = """\
Other repairs are running on this same machine. These rules apply for the whole session, including the final ledger turn.

Do not run pkill, killall, kill -1, or kill a PID you did not start in this session. `pkill python3` and `killall qemu-system-x86_64` abort every repair, including this one. Stop only a QEMU whose command line contains this bug-id.

Do not modify dataset/images, including the rootfs disks and SSH private keys. They are shared.

Write only under module2/runs/<distro>/<bug-id>/ and, through compile.py or qemu_run.py, module1/runs/<distro>/<bug-id>/. Do not create files in the repository root, under /tmp to copy back, or beside qemu/. No hand-written init, initrd, cpio, or busybox tree. A boot repair is a catalog YAML passed to qemu_run.py --config. The only initrd is boot-dev.cpio inside that attempt directory.

Do not instrument the kernel. Do not edit kernel source or .config yourself. A rebuild belongs to Module 1, and only after a console.log shows the vulnerable path's module or config is missing.

TRUE only when this bug's downstream console.log prints a KASAN title for the same bug as report.reference, or clearly the same kind of bug. The call stack should be broadly similar; it does not have to match frame for frame. No KASAN title is FALSE. On TRUE, write success.json and do not copy files into repro/. The orchestrator copies the bundle after it sees a KASAN title in that console.log.

Do not record FALSE until the orchestrator says the time budget is spent, unless STRUCTURAL_IMPOSSIBLE applies: at least 10 C versions, and the logs and .config prove userspace cannot build the state. Do not stop after one or two versions unless that KASAN title is already there.
"""


def build_prompt(spec: Spec, timeout: int) -> str:
    skill = ROOT / "module2" / "SKILL.md"
    repair = ROOT / "module2" / "references" / "repair.md"
    tree = ROOT / "dataset" / spec.distro / f"{spec.bug_id}_{spec.arch}"
    phrase = budget_phrase(timeout)
    return (
        f"Repair bug-id {spec.bug_id} on distro {spec.distro}.\n\n"
        f"You have {phrase}. Module 1 compile and boot are inside this budget. "
        "A later compile.py --set-builtin rebuild stays inside it too.\n"
        f"Read {skill} and {repair} first, and follow them. Handle only this bug and this distro.\n"
        f"The downstream tree is already at {tree} "
        f"(tag {spec.tag}, arch {spec.arch}). Do not run module0/checkout.sh again.\n"
        "If Module 1 has not already booted this kernel to SSH, compile it with "
        "module1/tools/compile.py and boot it with module1/tools/qemu_run.py before any PoC run.\n"
        f"The upstream fix patch is dataset/assets/{spec.bug_id}/inputs/fix.diff. Use that file.\n"
        "Run the original repro before any rebuild.\n"
        "When you stop, write module2/runs/"
        f"{spec.distro}/{spec.bug_id}/summary.md in English.\n"
        "On TRUE, also write module2/runs/"
        f"{spec.distro}/{spec.bug_id}/success.json as "
        '{"run_id":"<run-id>","poc":"<poc path relative to the bug directory>"}. '
        "That run-id directory must already contain console.log.\n"
        f"If the budget runs out with no KASAN title, summary.md must say why this migration failed "
        f"and include: Did not succeed within {phrase}.\n"
        "Then upsert the ledger:\n"
        "python3 module2/repair_ledger.py upsert "
        f"--distro {spec.distro} --bug {spec.bug_id} --success TRUE|FALSE\n"
    )


def closing_prompt(spec: Spec, timeout: int) -> str:
    phrase = budget_phrase(timeout)
    return (
        f"The orchestrator is ending the budget: {phrase} is spent for bug-id {spec.bug_id} "
        f"on {spec.distro}, and the ledger is not TRUE.\n"
        "Do not compile, boot, or try another PoC.\n"
        "Write module2/runs/"
        f"{spec.distro}/{spec.bug_id}/summary.md in English. Include this sentence: "
        f"Did not succeed within {phrase}. "
        "Also write why the migration failed: what the last console.log showed, and why the "
        "upstream KASAN path was not reproduced.\n"
        "Then upsert FALSE:\n"
        "python3 module2/repair_ledger.py upsert "
        f"--distro {spec.distro} --bug {spec.bug_id} --success FALSE\n"
    )


def checkout_tree(spec: Spec, dataset: Optional[Path] = None) -> None:
    script = ROOT / "module0" / "checkout.sh"
    cmd = ["bash", str(script), spec.distro, spec.bug_id]
    if dataset is not None:
        cmd.extend(["--dataset", str(dataset)])
    proc = subprocess.run(
        cmd,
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
        help="agent seconds, including compile and boot (default 5400, 90 minutes). 0 means no limit",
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
    checkout_tree(spec, args.dataset)
    board.update(spec.key, phase="agent", tool="agent")


_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_KASAN_RE = re.compile(r"KASAN:", re.IGNORECASE)


def append_trajectory(path: Path, record: dict) -> None:
    """Append one JSON object and flush it. A crash keeps the lines already written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": time.time(), **record}, ensure_ascii=False, default=str) + "\n"
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def jsonable(obj, depth: int = 0):
    """Best-effort conversion for SDK events that are not plain JSON."""
    if depth > 6:
        return str(obj)[:2000]
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(key): jsonable(value, depth + 1) for key, value in list(obj.items())[:40]}
    if isinstance(obj, (list, tuple)):
        return [jsonable(value, depth + 1) for value in list(obj)[:40]]
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        try:
            return jsonable(dump(), depth + 1)
        except Exception:
            pass
    if hasattr(obj, "__dict__"):
        raw = {key: value for key, value in vars(obj).items() if not str(key).startswith("_")}
        return jsonable(raw, depth + 1)
    return str(obj)[:2000]


def _kasan_stack(text: str) -> str:
    match = _KASAN_RE.search(text)
    if match is None:
        return ""
    lines = text[match.start():].splitlines()
    kept: list[str] = []
    for line in lines[:80]:
        if kept and not line.strip():
            break
        kept.append(line)
    return "\n".join(kept).rstrip() + "\n"


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def archive_success(spec: Spec) -> str:
    """Copy the winning run into repro/ only when every check passes.

    Returns a short note. On any mismatch, writes repro/NOT_COPIED.txt and
    copies nothing else, so a wrong run is never presented as the bundle.
    """
    bug_dir = ROOT / "module2" / "runs" / spec.distro / spec.bug_id
    repro = bug_dir / "repro"
    claim = bug_dir / "success.json"

    def refuse(reason: str) -> str:
        repro.mkdir(parents=True, exist_ok=True)
        for child in list(repro.iterdir()):
            if child.name == "NOT_COPIED.txt":
                continue
            if child.is_file():
                child.unlink()
        (repro / "NOT_COPIED.txt").write_text(reason + "\n", encoding="utf-8")
        return "repro not copied: " + reason

    if not claim.is_file():
        return refuse("success.json is missing")
    try:
        data = json.loads(claim.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return refuse("success.json is not JSON")
    run_id = data.get("run_id") if isinstance(data, dict) else None
    poc_rel = data.get("poc") if isinstance(data, dict) else None
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        return refuse(f"run_id is not a single path segment: {run_id!r}")
    if not isinstance(poc_rel, str) or poc_rel.startswith("/") or ".." in Path(poc_rel).parts:
        return refuse(f"poc is not a relative path inside the bug directory: {poc_rel!r}")

    run_dir = bug_dir / run_id
    poc = bug_dir / poc_rel
    config = ROOT / "dataset" / spec.distro / f"{spec.bug_id}_{spec.arch}" / ".config"
    console = run_dir / "console.log"
    argv = run_dir / "qemu-argv.txt"
    boot = run_dir / "boot.json"
    if not _inside(bug_dir, run_dir) or not _inside(bug_dir, poc):
        return refuse("run_id or poc escapes the bug directory")
    if not run_dir.is_dir():
        return refuse(f"run directory does not exist: {run_id}")
    missing = [str(path.relative_to(ROOT)) for path in (poc, config, console, argv, boot) if not path.is_file()]
    if missing:
        return refuse("missing " + ", ".join(missing))
    console_text = console.read_text(encoding="utf-8", errors="replace")
    stack = _kasan_stack(console_text)
    if not stack:
        return refuse(f"{console.relative_to(ROOT)} has no KASAN title")

    if repro.exists():
        shutil.rmtree(repro)
    repro.mkdir()
    shutil.copy2(poc, repro / poc.name)
    shutil.copy2(config, repro / "config")
    shutil.copy2(argv, repro / "qemu-argv.txt")
    shutil.copy2(boot, repro / "boot.json")
    shutil.copy2(console, repro / "console.log")
    meta = run_dir / "meta.txt"
    if meta.is_file():
        shutil.copy2(meta, repro / "meta.txt")
    (repro / "stack.txt").write_text(stack, encoding="utf-8")
    (repro / "success.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return f"repro copied from {run_id}"


def ledger_success(spec: Spec) -> str:
    row = ledger_rows(spec.distro).get(spec.bug_id) or {}
    return (row.get("adaptation_success") or "").strip().upper()


def agent_deadline(started: float, timeout: int) -> Optional[float]:
    return None if timeout <= 0 else started + timeout


def should_close_ledger(spec: Spec) -> bool:
    """The budget ran out and the agent has not recorded TRUE."""
    return ledger_success(spec) != "TRUE" and not stop_event.is_set()


def write_prose_log(path: Path, body: str) -> None:
    """Best-effort transcript. The trajectory file is the durable record."""
    if not body:
        return
    try:
        path.write_text(body, encoding="utf-8")
    except OSError:
        pass


def _stopped_before_agent(spec: Spec, started: float, board: LiveBoard, note: str) -> BugResult:
    result = BugResult(spec, "interrupted", time.time() - started, note)
    board.finish_bug(result)
    return result


def run_one_agent(
    index: int,
    spec: Spec,
    args: argparse.Namespace,
    board: LiveBoard,
    logs: Path,
    agent: str,
    drive: Callable[[Path, float], Tuple[str, bool]],
) -> BugResult:
    """Checkout, open the trajectory, then let drive() talk to one SDK.

    drive(traj_path, started) returns (note, process_finished). Checkout
    failures and a missing SDK return here, so the two runners cannot
    disagree about those paths.
    """
    prep_started = time.time()
    try:
        prepare_and_check(spec, args, board, index)
    except InterruptedError:
        return _stopped_before_agent(spec, prep_started, board, "stopped before agent")
    except Exception as exc:  # noqa: BLE001
        result = BugResult(spec, "error", time.time() - prep_started, clip(str(exc), 200))
        board.finish_bug(result)
        return result
    if stop_event.is_set():
        return _stopped_before_agent(spec, prep_started, board, "stopped before agent")

    started = time.time()
    traj_path = logs / f"{spec.bug_id}.trajectory.jsonl"
    append_trajectory(traj_path, {"kind": "start", "agent": agent, "bug_id": spec.bug_id})
    try:
        note, ok_process = drive(traj_path, started)
    except ImportError as exc:
        note = f"{agent} SDK is not installed ({exc})"
        append_trajectory(traj_path, {"kind": "error", "text": note})
        result = BugResult(spec, "error", time.time() - started, clip(note, 200))
        board.finish_bug(result)
        return result
    except Exception as exc:  # noqa: BLE001
        note = clip(str(exc), 200)
        append_trajectory(traj_path, {"kind": "error", "text": note})
        ok_process = False
    else:
        note = clip(note, 160)
    return finish_from_ledger(spec, started, board, note, ok_process)


def finish_from_ledger(spec: Spec, started: float, board: LiveBoard, note: str, ok_process: bool) -> BugResult:
    """ok is a repaired PoC (ledger TRUE). FALSE and a crashed agent are fail."""
    success = ledger_success(spec)
    if success == "TRUE":
        archived = archive_success(spec)
        note = f"{note} | {archived}".strip(" |") if note else archived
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
