#!/usr/bin/env python3
"""Module 3(a) helper: PoC execution under ftrace and trace alignment (Paper Sec. 4.4, Fig. 9a).

Executes a PoC on a Ready QEMU Environment via `module3/run_c_once.sh` with
`ENABLE_FTRACE=1`, parses kernel function execution traces F^up and F^down_i,
and aligns them to identify where the upstream and downstream execution paths
first diverge.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
MODULE3_ROOT = TOOLS_DIR.parent
REPO_ROOT = MODULE3_ROOT.parent
RUN_C_ONCE = MODULE3_ROOT / "run_c_once.sh"

sys.path.insert(0, str(TOOLS_DIR))
from crash_matcher import clean_symbol_name, parse_crash_signature  # noqa: E402

# Linux function tracer format:
#   repro.bin-312   [001] ....    12.345678: ntfs_iget <-ntfs_lookup
_FTRACE_FUNC_RE = re.compile(r":\s+([a-zA-Z_][a-zA-Z0-9_.]*)\s*(?:<-\s*([a-zA-Z_][a-zA-Z0-9_.]*))?")
# Linux function_graph format:
#   1)               |  ntfs_iget() {
_FGRAPH_FUNC_RE = re.compile(r"\|\s+([a-zA-Z_][a-zA-Z0-9_.]*)\s*\(\)")
_DIFF_FUNC_HEADER_RE = re.compile(r"^@@[^@]*@@\s*(?:[a-zA-Z_][a-zA-Z0-9_\s\*]*\s+)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", re.M)

_NOISE_PREFIXES = (
    "ftrace_",
    "trace_",
    "tracing_",
    "ring_buffer_",
    "__ftrace_",
    "rcu_",
    "preempt_count_",
    "migrate_",
    "__rcu_",
    "lock_acquire",
    "lock_release",
    "debug_smp_processor_id",
    "__sanitizer_cov_",
    "check_kcov_mode",
    "write_comp_data",
    "__asan_",
    "kasan_",
)


def parse_ftrace_log(ftrace_text: str, max_functions: int = 8000) -> List[str]:
    """Parse raw Linux ftrace output into an ordered sequence of kernel functions F = <f_1, ..., f_k>."""
    seq: List[str] = []
    prev = ""
    for line in ftrace_text.splitlines():
        if not line or line.startswith("#"):
            continue
        fn = ""
        m = _FTRACE_FUNC_RE.search(line)
        if m:
            fn = clean_symbol_name(m.group(1))
        else:
            m2 = _FGRAPH_FUNC_RE.search(line)
            if m2:
                fn = clean_symbol_name(m2.group(1))
        if not fn or any(fn.startswith(p) for p in _NOISE_PREFIXES):
            continue
        if fn == prev:
            continue
        seq.append(fn)
        prev = fn
        if len(seq) >= max_functions:
            break
    return seq


def fallback_upstream_trace_from_assets(bug_id: str, assets_root: Optional[Path] = None) -> List[str]:
    """Construct an ordered reference function path from report.reference + fix.diff when upstream VM trace is absent."""
    aroot = assets_root or (REPO_ROOT / "dataset" / "assets")
    inputs = aroot / bug_id / "inputs"
    funcs: List[str] = []

    report_path = inputs / "report.reference"
    if report_path.is_file():
        sig = parse_crash_signature(report_path.read_text(errors="replace"))
        # Call trace in KASAN report is inner-to-outer (crash -> syscall entry); reverse for execution order!
        ordered_call_chain = list(reversed(sig.get("top_functions") or []))
        for fn in ordered_call_chain:
            if fn not in funcs:
                funcs.append(fn)

    diff_path = inputs / "fix.diff"
    if diff_path.is_file():
        for m in _DIFF_FUNC_HEADER_RE.finditer(diff_path.read_text(errors="replace")):
            fn = clean_symbol_name(m.group(1))
            if fn and fn not in funcs:
                funcs.append(fn)
    return funcs


def replay_poc(
    *,
    distro: str,
    bug_id: str,
    poc_path: Path,
    run_id: str,
    out_dir: Optional[Path] = None,
    enable_ftrace: bool = True,
    run_seconds: int = 180,
    kernel_override: Optional[Path] = None,
    m2_result_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run one C PoC via `module3/run_c_once.sh` and return console/ftrace outputs."""
    target_out = out_dir or (MODULE3_ROOT / "runs" / distro / bug_id / run_id)
    env = os.environ.copy()
    env.update(
        {
            "BUG": bug_id,
            "DISTRO": distro,
            "POC_C": str(poc_path.resolve()),
            "RUN_ID": run_id,
            "OUT_DIR": str(target_out.resolve()),
            "RUN_SECONDS": str(run_seconds),
            "ENABLE_FTRACE": "1" if enable_ftrace else "0",
        }
    )
    if kernel_override is not None:
        env["KERNEL_OVERRIDE"] = str(kernel_override.resolve())
    if m2_result_path is not None:
        env["M2_RESULT"] = str(m2_result_path.resolve())

    proc = subprocess.run(
        ["bash", str(RUN_C_ONCE)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    console_path = target_out / "console.log"
    ftrace_path = target_out / "ftrace.log"
    remote_path = target_out / "remote-run.log"
    console_text = console_path.read_text(errors="replace") if console_path.is_file() else ""
    ftrace_text = ftrace_path.read_text(errors="replace") if ftrace_path.is_file() else ""
    trace_funcs = parse_ftrace_log(ftrace_text) if ftrace_text else []

    return {
        "returncode": proc.returncode,
        "run_id": run_id,
        "out_dir": str(target_out),
        "console_path": str(console_path),
        "ftrace_path": str(ftrace_path) if ftrace_path.is_file() else None,
        "remote_path": str(remote_path) if remote_path.is_file() else None,
        "console_text": console_text,
        "trace_functions": trace_funcs,
        "stderr": (proc.stderr or "").strip(),
    }


def align_traces(
    f_up: List[str],
    f_down: List[str],
    focus_functions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Align upstream trace F^up and downstream trace F^down_i to pinpoint divergence sites."""
    down_set: Set[str] = set(f_down)
    up_set: Set[str] = set(f_up)

    shared_in_order = [fn for fn in f_up if fn in down_set]
    missing_from_downstream: List[str] = []
    for fn in f_up:
        if fn not in down_set and fn not in missing_from_downstream:
            missing_from_downstream.append(fn)

    # Identify first divergence transition (caller -> skipped_callee in F^up vs actual callee in F^down)
    divergence_transitions: List[Dict[str, Any]] = []
    down_first_idx: Dict[str, int] = {}
    for idx, fn in enumerate(f_down):
        down_first_idx.setdefault(fn, idx)

    for i in range(len(f_up) - 1):
        curr_fn = f_up[i]
        next_fn = f_up[i + 1]
        if curr_fn in down_set and next_fn not in down_set:
            d_idx = down_first_idx[curr_fn]
            down_after = f_down[d_idx + 1 : d_idx + 6]
            entry = {
                "anchor_function": curr_fn,
                "upstream_next": next_fn,
                "downstream_next": down_after,
            }
            if entry not in divergence_transitions:
                divergence_transitions.append(entry)
            if len(divergence_transitions) >= 12:
                break

    focus_status = {}
    for fn in focus_functions or []:
        focus_status[fn] = {
            "in_upstream": fn in up_set,
            "in_downstream": fn in down_set,
        }

    return {
        "upstream_len": len(f_up),
        "downstream_len": len(f_down),
        "shared_count": len(shared_in_order),
        "last_shared_functions": shared_in_order[-15:],
        "first_missing_upstream_functions": missing_from_downstream[:25],
        "divergence_transitions": divergence_transitions,
        "focus_functions": focus_status,
    }
