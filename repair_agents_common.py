#!/usr/bin/env python3
"""Shared parallel multi-agent orchestrator for DriftKaller (Claude Code SDK & Codex SDK).

Coordinates the full three-module DriftKaller workflow per bug within `--timeout`
(default 5400s = 90 minutes / 1.5 hours, Paper Sec. 5):
  - Dataset Prep (`dataset/checkout.sh`): Extract downstream kernel project & distro `.config`.
  - Module 1 (`module1/tools/compile.py`): Configuration Options Adaptation
    (Online PoC Requirement Inference from Global Resource-Config Mapping M + compilation).
  - Module 2 (`module2/tools/qemu_adapter.py`): QEMU Settings Adaptation
    (Initial QEMU Execution + Refine Agent + Trajectory Pool + Skill Evolution Agent).
  - Module 3 (`module3/tools/migrate_loop.py`): Iterative Runtime State Driven PoC Migration
    (ftrace Divergence Identification + printk Runtime State Diagnosis + Syzlang PoC Repair,
     looping back to Module 1 & Module 2 whenever new kernel resources are introduced).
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
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "module1" / "tools"))
sys.path.insert(0, str(ROOT / "module2" / "tools"))
sys.path.insert(0, str(ROOT / "module3" / "tools"))

from llm_agent import AgentConfig  # noqa: E402
import compile as m1_compile  # noqa: E402
import qemu_adapter as m2_adapter  # noqa: E402
from crash_matcher import extract_kasan_report, verify_crash_reproduction  # noqa: E402
from migrate_loop import run_module3_migration  # noqa: E402

DEFAULT_TIMEOUT = 90 * 60
DISTROS = ("ubuntu", "debian", "fedora", "suse")
BUG_ID_RE = re.compile(r"^[0-9a-f]{20}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")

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
            lines.append(f"{DIM}waiting for the next migration task…{RESET}")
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
    rows: Dict[str, Dict[str, str]] = {}
    # Read legacy module2 ledger if present, then overlay primary module3 ledger
    for mod_name in ("module2", "module3"):
        path = ROOT / mod_name / "runs" / distro / "summary.csv"
        if not path.is_file():
            continue
        with path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                bug = (row.get("bug_id") or "").strip().lower()
                if bug:
                    rows[bug] = row
    return rows


def should_skip(spec: Spec, mode: str, rows: Dict[str, Dict[str, str]]) -> Optional[str]:
    if mode in ("never", "running"):
        return None
    row = rows.get(spec.bug_id)
    if row is None:
        return None
    success = (row.get("adaptation_success") or "").strip().upper()
    if mode == "success" and success == "TRUE":
        return "already TRUE in module3 summary.csv"
    if mode == "any":
        return f"already in module3 summary.csv ({success or 'empty'})"
    return None


def budget_phrase(seconds: int) -> str:
    if seconds > 0 and seconds % 3600 == 0:
        hours = seconds // 3600
        return f"{hours} {'hour' if hours == 1 else 'hours'}"
    if seconds > 0 and seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} {'minute' if minutes == 1 else 'minutes'}"
    return f"{seconds} seconds"


def checkout_tree(spec: Spec, dataset: Optional[Path] = None) -> None:
    script = ROOT / "dataset" / "checkout.sh"
    cmd = ["bash", str(script), spec.distro, spec.bug_id]
    if dataset is not None:
        cmd.extend(["--dataset", str(dataset)])
    proc = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(tail[-1] if tail else f"checkout exit {proc.returncode}")


def log_dir_for(distro: str, explicit: Optional[Path]) -> Path:
    path = explicit.expanduser().resolve() if explicit else ROOT / "module3" / "runs" / distro / "agent-logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def agent_deadline(started: float, timeout: int) -> Optional[float]:
    return None if timeout <= 0 else started + timeout


def ledger_success(spec: Spec) -> str:
    row = ledger_rows(spec.distro).get(spec.bug_id) or {}
    return (row.get("adaptation_success") or "").strip().upper()


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def archive_success(spec: Spec) -> str:
    """Assemble the final Downstream Vulnerability Report (`repro/`) on verified KASAN reproduction."""
    bug_dir = ROOT / "module3" / "runs" / spec.distro / spec.bug_id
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
    m2_res = ROOT / "module2" / "runs" / spec.distro / spec.bug_id / "result.json"

    if not _inside(bug_dir, run_dir) or not _inside(bug_dir, poc):
        return refuse("run_id or poc escapes the bug directory")
    if not run_dir.is_dir():
        return refuse(f"run directory does not exist: {run_id}")
    missing = [str(path.relative_to(ROOT)) for path in (poc, config, console, argv, boot) if not path.is_file()]
    if missing:
        return refuse("missing " + ", ".join(missing))

    console_text = console.read_text(encoding="utf-8", errors="replace")
    ref_path = ROOT / "dataset" / "assets" / spec.bug_id / "inputs" / "report.reference"
    ref_text = ref_path.read_text(encoding="utf-8", errors="replace") if ref_path.is_file() else ""
    verdict = verify_crash_reproduction(console_text, ref_text)
    stack = verdict.get("stack") or extract_kasan_report(console_text)
    if not stack:
        return refuse(f"{console.relative_to(ROOT)} has no KASAN crash report")
    if not verdict["matched"]:
        return refuse(verdict["reason"])

    if repro.exists():
        shutil.rmtree(repro)
    repro.mkdir()
    shutil.copy2(poc, repro / poc.name)
    shutil.copy2(config, repro / "config")
    shutil.copy2(argv, repro / "qemu-argv.txt")
    shutil.copy2(boot, repro / "boot.json")
    shutil.copy2(console, repro / "console.log")
    if m2_res.is_file():
        m2_doc = json.loads(m2_res.read_text(encoding="utf-8"))
        rcfg = Path(m2_doc["runner_config"]) if m2_doc.get("runner_config") else None
        if rcfg and rcfg.is_file():
            shutil.copy2(rcfg, repro / "runner_config.json")
    meta = run_dir / "meta.txt"
    if meta.is_file():
        shutil.copy2(meta, repro / "meta.txt")
    (repro / "stack.txt").write_text(stack, encoding="utf-8")
    (repro / "success.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (repro / "report.json").write_text(
        json.dumps(
            {
                "bug_id": spec.bug_id,
                "distro": spec.distro,
                "arch": spec.arch,
                "target_tag": spec.tag,
                "migrated_poc": poc.name,
                "run_id": run_id,
                "crash_verification": {
                    "matched": verdict["matched"],
                    "reason": verdict["reason"],
                    "downstream": verdict["downstream"],
                    "upstream": verdict["upstream"],
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return f"repro copied from {run_id}"


def run_driftkaller_one(
    index: int,
    spec: Spec,
    args: argparse.Namespace,
    board: LiveBoard,
    logs: Path,
    backend: str = "claude",
) -> BugResult:
    """Run dataset checkout -> Module 1 -> Module 2 -> Module 3 for one `(bug_id, distro)` pair."""
    prep_started = time.time()
    board.begin_bug(index, spec)
    if stop_event.is_set():
        res = BugResult(spec, "interrupted", time.time() - prep_started, "stopped before checkout")
        board.finish_bug(res)
        return res

    # Dataset preparation: extract downstream kernel project & distro .config
    try:
        board.update(spec.key, phase="dataset:checkout", tool="dataset/checkout.sh")
        checkout_tree(spec, args.dataset)
    except Exception as exc:  # noqa: BLE001
        res = BugResult(spec, "error", time.time() - prep_started, clip(str(exc), 200))
        board.finish_bug(res)
        return res

    if stop_event.is_set():
        res = BugResult(spec, "interrupted", time.time() - prep_started, "stopped after checkout")
        board.finish_bug(res)
        return res

    # Clock starts after source extraction (covering Module 1 compile + Module 2 boot + Module 3 migration)
    started = time.time()
    deadline = agent_deadline(started, args.timeout)
    traj_dir = logs / spec.bug_id

    def _on_agent_progress(tool_name: str, text_tail: str) -> None:
        board.update(spec.key, tool=tool_name, tail=text_tail)

    agent_cfg = AgentConfig(
        backend=backend,
        model=args.model,
        cwd=ROOT,
        deadline=deadline,
        stop_event=stop_event,
        trajectory_dir=traj_dir,
        on_progress=_on_agent_progress,
    )

    try:
        # --- Module 1: Configuration Options Adaptation ---
        board.update(
            spec.key,
            phase="m1:config-compile",
            tool="compile.py" + (" (--no-poc-inference)" if args.no_m1 else " (PoC inference + build)"),
        )
        m1_argv = ["--distro", spec.distro, "--bug-id", spec.bug_id]
        if args.no_m1:
            m1_argv.append("--no-poc-inference")
        rc_m1 = m1_compile.main(m1_argv)
        if rc_m1 != 0:
            cj = ROOT / "module1" / "runs" / spec.distro / spec.bug_id / "compile.json"
            reason = "Module 1 compilation failed"
            if cj.is_file():
                reason = json.loads(cj.read_text(encoding="utf-8")).get("reason") or reason
            res = BugResult(spec, "fail", time.time() - started, clip(reason, 180), "FALSE")
            board.finish_bug(res)
            return res

        # --- Module 2: QEMU Settings Adaptation ---
        board.update(
            spec.key,
            phase="m2:qemu-adapt",
            tool="qemu_adapter.py" + (" (w/o Skill Bank)" if args.no_m2_skills else " (Skill Bank + Refine)"),
        )
        m2_res = m2_adapter.adapt_qemu_settings(
            distro=spec.distro,
            bug_id=spec.bug_id,
            use_skill_bank=not args.no_m2_skills,
            reuse_validated=True,
            agent_cfg=agent_cfg,
        )
        if not m2_res.get("ssh_ready"):
            reason = f"Module 2 QEMU boot failed ({m2_res.get('status')}: {m2_res.get('failure_type_hint')})"
            res = BugResult(spec, "fail", time.time() - started, clip(reason, 180), "FALSE")
            board.finish_bug(res)
            return res

        # --- Module 3: Iterative Runtime State Driven PoC Migration ---
        board.update(spec.key, phase="m3:poc-migrate", tool="migrate_loop.py")

        def _m3_progress(phase: str, detail: str) -> None:
            board.update(spec.key, phase=phase, tail=detail)

        m3_out = run_module3_migration(
            distro=spec.distro,
            bug_id=spec.bug_id,
            arch=spec.arch,
            timeout_seconds=args.timeout,
            enable_m1=not args.no_m1,
            enable_m2_skills=not args.no_m2_skills,
            enable_m3=not args.no_m3,
            dataset_path=args.dataset,
            agent_cfg=agent_cfg,
            progress_cb=_m3_progress,
        )
        note = clip(str(m3_out.get("reason") or m3_out.get("poc") or ""), 160)
        ok_process = True
    except ImportError as exc:
        note = f"{backend} SDK is not installed ({exc})"
        res = BugResult(spec, "error", time.time() - started, clip(note, 200))
        board.finish_bug(res)
        return res
    except Exception as exc:  # noqa: BLE001
        note = clip(str(exc), 200)
        ok_process = False

    return finish_from_ledger(spec, started, board, note, ok_process)


def finish_from_ledger(spec: Spec, started: float, board: LiveBoard, note: str, ok_process: bool) -> BugResult:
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
            note or ("migration failed before ledger update" if not ok_process else "finished without ledger row"),
            success,
        )
    board.finish_bug(result)
    return result


Runner = Callable[[int, Spec, argparse.Namespace, LiveBoard, Path], BugResult]


def parse_args(
    argv: Optional[List[str]],
    description: str,
    allow_backend_flag: bool = False,
    default_backend: str = "claude",
) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=description)
    p.add_argument("dataset", type=Path, help="dataset/dataset.json")
    p.add_argument("--distro", choices=DISTROS, required=True)
    p.add_argument("--bug-id", default="", help="only this 20-hex id; dataset.json stays unchanged")
    p.add_argument("--jobs", type=int, default=2, help="how many migration tasks at once")
    p.add_argument(
        "--skip",
        choices=("success", "running", "any", "never"),
        default="success",
        help=(
            "success: skip ledger TRUE; "
            "any: skip any existing ledger row; "
            "running: do not skip from the ledger; "
            "never: run every bug that has a target_tag"
        ),
    )
    p.add_argument("--limit", type=int, default=0, help="only the first N bugs after skip")
    p.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help="per-task budget in seconds covering M1 + M2 + M3 (default 5400, 90 minutes). 0 means no limit",
    )
    if allow_backend_flag:
        p.add_argument("--backend", choices=("claude", "codex"), default=default_backend)
    p.add_argument("--model", default=os.environ.get("AGENT_MODEL") or "")
    p.add_argument("--log-dir", type=Path, default=None)
    p.add_argument("--no-m1", action="store_true", help="Ablation w/o M1: disable Configuration Options Adaptation")
    p.add_argument("--no-m2-skills", action="store_true", help="Ablation w/o M2: disable QEMU Skill Bank & Skill Evolution")
    p.add_argument("--no-m3", action="store_true", help="Ablation w/o M3: disable Iterative Runtime State Driven PoC Migration")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    if not hasattr(args, "backend"):
        args.backend = default_backend
    if args.jobs < 1:
        raise SystemExit("--jobs must be >= 1")
    if args.timeout < 0:
        raise SystemExit("--timeout must be >= 0")
    if args.bug_id:
        args.bug_id = args.bug_id.strip().lower()
        if not BUG_ID_RE.match(args.bug_id):
            raise SystemExit(f"--bug-id must be 20 hex, got {args.bug_id!r}")
    return args


def print_plan(
    title: str,
    args: argparse.Namespace,
    planned: List[Spec],
    skipped: List[Tuple[Spec, str]],
    listed: int,
) -> None:
    ablations = []
    if args.no_m1:
        ablations.append("w/o_M1")
    if args.no_m2_skills:
        ablations.append("w/o_M2")
    if args.no_m3:
        ablations.append("w/o_M3")
    print(f"=== {title} ===", flush=True)
    print(f"dataset   : {args.dataset}", flush=True)
    print(f"distro    : {args.distro}", flush=True)
    print(f"backend   : {args.backend}", flush=True)
    print(f"jobs      : {args.jobs}", flush=True)
    print(f"timeout   : {budget_phrase(args.timeout) if args.timeout else 'none'}", flush=True)
    print(f"skip      : {args.skip}", flush=True)
    print(f"model     : {args.model or '(SDK default / DeepSeek-V4-Flash)'}", flush=True)
    print(f"modules   : {'full (M1 + M2 + M3)' if not ablations else 'ablated (' + ', '.join(ablations) + ')'}", flush=True)
    print(f"listed    : {listed}  RUN: {len(planned)}  SKIP: {len(skipped)}", flush=True)
    for spec in planned:
        print(f"{'RUN':<8}{spec.bug_id:<22}{spec.distro:<10}{spec.arch}", flush=True)
    for spec, reason in skipped:
        print(f"{'SKIP':<8}{spec.bug_id:<22}{spec.distro:<10}{reason}", flush=True)
    if args.dry_run:
        print("dry-run: no checkout, no compilation, no QEMU, no agent", flush=True)


def run_batch(
    title: str,
    argv: Optional[List[str]],
    runner: Optional[Runner] = None,
    *,
    allow_backend_flag: bool = False,
    default_backend: str = "claude",
) -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    args = parse_args(argv, title, allow_backend_flag=allow_backend_flag, default_backend=default_backend)
    dataset = args.dataset.expanduser()
    if not dataset.is_file():
        raise SystemExit(f"dataset not found: {dataset}")
    args.dataset = dataset.resolve()

    specs = load_bugs(args.dataset, args.distro)
    if args.bug_id:
        specs = [spec for spec in specs if spec.bug_id == args.bug_id]
        if not specs:
            raise SystemExit(f"{args.bug_id} has no {args.distro} target_tag in {args.dataset}")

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

    eff_runner: Runner = runner or (
        lambda idx, sp, a, b, lg: run_driftkaller_one(idx, sp, a, b, lg, backend=a.backend)
    )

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
        with ThreadPoolExecutor(max_workers=args.jobs, thread_name_prefix="driftkaller") as pool:
            pending = {
                pool.submit(eff_runner, idx, spec, args, board, logs): spec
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
