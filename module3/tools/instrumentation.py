#!/usr/bin/env python3
"""Module 3(b) helper: Reversible printk kernel instrumentation & state capture (Paper Sec. 4.4).

Paper Sec. 4.4 ("Runtime State Diagnosis"):
  "Given DivR^up and DivR^down_i, DriftKaller instruments both kernels by inserting
   a printk statement at l^up_r in the upstream kernel and at l^down_r in the
   downstream kernel for each place, printing the variable name and its runtime
   value. After instrumentation, both kernels are recompiled. DriftKaller then
   executes the upstream PoC p_0 on the instrumented upstream kernel and the
   candidate PoC p_i on the instrumented downstream kernel, collecting the printed
   values from the kernel log. It produces two runtime state snapshots, the
   reference state S^up = {(v_r, l^up_r, val^up_r)}_{r=1}^R from the upstream
   execution, and the observed state S^down_i = {(v_r, l^down_r, val^down_r)}_{r=1}^R
   from the downstream execution."

Safety invariant:
  Every modified source file is backed up prior to instrumentation and unconditionally
  restored after runtime state capture so no stale probes remain in the kernel tree.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
MODULE3_ROOT = TOOLS_DIR.parent
REPO_ROOT = MODULE3_ROOT.parent

sys.path.insert(0, str(REPO_ROOT / "module1" / "tools"))
sys.path.insert(0, str(TOOLS_DIR))
import kernel_build as kb  # noqa: E402
from ftrace_runner import replay_poc  # noqa: E402

# C11 _Generic helper converting scalar integers, booleans, and pointers to `long long`
# so `printk` never fails with `-Werror=format` regardless of whether `v_r` is `int`,
# `size_t`, `u32`, `bool`, or `struct foo *`.
_PROBE_HEADER_GUARD = "/* DRIFTKALLER_PROBE_MACRO_GUARD */"
_PROBE_MACRO_BLOCK = (
    "/* DRIFTKALLER_PROBE_MACRO_GUARD */\n"
    "#include <linux/printk.h>\n"
    "#define __DK_TO_LL(x) _Generic((x), \\\n"
    "    _Bool: (long long)(x), \\\n"
    "    char: (long long)(x), \\\n"
    "    signed char: (long long)(x), \\\n"
    "    unsigned char: (long long)(x), \\\n"
    "    short: (long long)(x), \\\n"
    "    unsigned short: (long long)(x), \\\n"
    "    int: (long long)(x), \\\n"
    "    unsigned int: (long long)(x), \\\n"
    "    long: (long long)(x), \\\n"
    "    unsigned long: (long long)(x), \\\n"
    "    long long: (long long)(x), \\\n"
    "    unsigned long long: (long long)(x), \\\n"
    "    default: (long long)(unsigned long)(x))\n"
)

_PROBE_LOG_RE = re.compile(
    r"DRIFTKALLER_PROBE\s+idx=(\d+)\s+var=([^\s]+)\s+loc=([^\s:]+):(\d+)\s+val=(-?[0-9]+)"
)


def _sanitize_c_string(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def format_printk_line(idx: int, variable: str, rel_file: str, line_no: int) -> str:
    v_str = _sanitize_c_string(variable)
    f_str = _sanitize_c_string(rel_file)
    return (
        f'printk(KERN_EMERG "DRIFTKALLER_PROBE idx={idx} var={v_str} loc={f_str}:{line_no} val=%lld\\n", '
        f"__DK_TO_LL({variable})); /* DRIFTKALLER_PROBE_LINE */"
    )


def apply_probes_to_tree(
    kernel_tree: Path,
    probes: List[Dict[str, Any]],
    backup_dir: Path,
) -> Dict[str, Path]:
    """Back up touched files into `backup_dir` and insert `printk` probes at `(file, line)`."""
    backups: Dict[str, Path] = {}
    by_file: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    for idx, probe in enumerate(probes, start=1):
        rel_file = str(probe.get("file") or "").strip()
        line_no = int(probe.get("line") or 0)
        var = str(probe.get("variable") or "").strip()
        if not rel_file or line_no <= 0 or not var:
            continue
        src = kernel_tree / rel_file
        if not src.is_file():
            continue
        by_file.setdefault(rel_file, []).append((idx, probe))

    for rel_file, entries in by_file.items():
        src = kernel_tree / rel_file
        bkp = backup_dir / rel_file
        bkp.parent.mkdir(parents=True, exist_ok=True)
        if rel_file not in backups:
            shutil.copy2(src, bkp)
            backups[rel_file] = bkp

        lines = src.read_text(errors="replace").splitlines(keepends=True)
        # Insert probes from bottom line to top line so line numbers stay exact!
        for idx, probe in sorted(entries, key=lambda pair: int(pair[1]["line"]), reverse=True):
            target_idx = max(0, min(len(lines), int(probe["line"]) - 1))
            stmt = format_printk_line(idx, str(probe["variable"]), rel_file, int(probe["line"])) + "\n"
            lines.insert(target_idx, stmt)

        # Insert macro definition after initial #include block (or top of file)
        insert_macro_at = 0
        for i, line in enumerate(lines[:80]):
            if line.lstrip().startswith("#include"):
                insert_macro_at = i + 1
        if _PROBE_HEADER_GUARD not in "".join(lines[:100]):
            lines.insert(insert_macro_at, _PROBE_MACRO_BLOCK)

        src.write_text("".join(lines), encoding="utf-8")
    return backups


def restore_backups(kernel_tree: Path, backups: Dict[str, Path]) -> None:
    """Restore original un-instrumented source files and touch mtime so incremental make sees clean sources."""
    for rel_file, bkp in backups.items():
        dest = kernel_tree / rel_file
        if bkp.is_file():
            shutil.copy2(bkp, dest)
            os.utime(dest, None)


def parse_probe_values_from_console(
    console_text: str,
    probes: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Parse `DRIFTKALLER_PROBE` lines from `console.log` into state snapshot S = {(v_r, l_r, val_r)}."""
    observed_by_idx: Dict[int, List[int]] = {}
    for m in _PROBE_LOG_RE.finditer(console_text):
        p_idx = int(m.group(1))
        val = int(m.group(5))
        bucket = observed_by_idx.setdefault(p_idx, [])
        if len(bucket) < 16:
            bucket.append(val)

    snapshot: List[Dict[str, Any]] = []
    for idx, probe in enumerate(probes, start=1):
        vals = observed_by_idx.get(idx) or []
        snapshot.append(
            {
                "probe_index": idx,
                "variable": probe.get("variable"),
                "file": probe.get("file"),
                "line": probe.get("line"),
                "function": probe.get("function"),
                "reached": bool(vals),
                "value": vals[-1] if vals else None,
                "all_values": vals,
            }
        )
    return snapshot


def collect_instrumented_state(
    *,
    distro: str,
    bug_id: str,
    kernel_tree: Path,
    arch: str,
    probes: List[Dict[str, Any]],
    poc_path: Path,
    work_dir: Path,
    m2_result_path: Path,
    jobs: int = 0,
    run_seconds: int = 120,
) -> Dict[str, Any]:
    """Instrument `kernel_tree`, recompile incrementally, replay `poc_path`, extract S, and restore clean tree."""
    if not probes or not kernel_tree.is_dir() or not m2_result_path.is_file():
        return {"instrumented": False, "state": [], "reason": "no probes or missing kernel tree / QEMU environment"}

    eff_jobs = jobs if jobs > 0 else max(1, os.cpu_count() or 1)
    backup_dir = work_dir / f"backups_{distro}"
    log_path = work_dir / f"instrument_compile_{distro}.log"
    active_probes = list(probes)
    backups: Dict[str, Path] = {}
    state_snapshot: List[Dict[str, Any]] = []
    compile_ok = False

    try:
        # Up to 2 compile attempts: if one probe expression fails C compilation, drop the offending file/line probe.
        for attempt in range(2):
            if backups:
                restore_backups(kernel_tree, backups)
                backups.clear()
            if not active_probes:
                break
            backups = apply_probes_to_tree(kernel_tree, active_probes, backup_dir)
            if not backups:
                break
            targets = list(kb.build_settings_for_arch(arch)["targets"])
            rc = kb.compile_tree(kernel_tree, eff_jobs, targets, arch=arch, log_path=log_path)
            if rc == 0 and kb.is_built(kernel_tree, arch):
                compile_ok = True
                break
            # Filter out probes in file reported with compiler error and retry once
            err_txt = log_path.read_text(errors="replace") if log_path.is_file() else ""
            bad_files = {
                rel for rel in backups if f"{rel}:" in err_txt and "error:" in err_txt
            }
            if not bad_files or attempt == 1:
                break
            active_probes = [p for p in active_probes if p.get("file") not in bad_files]

        if not compile_ok:
            return {
                "instrumented": False,
                "state": [],
                "reason": kb.compile_failure_reason(log_path, "instrumented kernel build failed"),
            }

        built_img = kb.built_image(kernel_tree, arch)
        replay = replay_poc(
            distro=distro,
            bug_id=bug_id,
            poc_path=poc_path,
            run_id=f"probe_{distro}",
            out_dir=work_dir / f"probe_replay_{distro}",
            enable_ftrace=False,
            run_seconds=run_seconds,
            kernel_override=built_img,
            m2_result_path=m2_result_path,
        )
        state_snapshot = parse_probe_values_from_console(replay["console_text"], active_probes)
        return {
            "instrumented": True,
            "probes_used": active_probes,
            "state": state_snapshot,
            "console_path": replay["console_path"],
        }
    finally:
        if backups:
            restore_backups(kernel_tree, backups)
            # Re-link clean un-instrumented kernel image so subsequent non-probe runs execute pristine code.
            if compile_ok:
                targets = list(kb.build_settings_for_arch(arch)["targets"])
                kb.compile_tree(
                    kernel_tree,
                    eff_jobs,
                    targets,
                    arch=arch,
                    log_path=work_dir / f"restore_clean_compile_{distro}.log",
                )
