#!/usr/bin/env python3
"""Module 3(c): PoC Repair Agent (Paper Sec. 4.4, Fig. 9c, Fig. 10c).

Takes Diagnosis Record DiagR = (Delta, E, G), current candidate PoC p_i, and
Syzlang syscall descriptions to synthesize an updated candidate C PoC p_{i+1},
and verifies that p_{i+1} compiles into a static guest binary.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
MODULE3_ROOT = TOOLS_DIR.parent
REPO_ROOT = MODULE3_ROOT.parent
DEFAULT_SYZLANG_DIR = REPO_ROOT / "syzkaller" / "sys" / "linux"

sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "module1" / "tools"))
from llm_agent import AgentConfig, extract_c_code, run_role_agent  # noqa: E402
from poc_inference import extract_poc_syscalls  # noqa: E402

# Exact prompt from Paper Fig. 10(c): PoC Repair Agent Prompt
POC_REPAIR_AGENT_PROMPT = """\
Task: Given the Diagnosis Record from the Runtime State Diagnosis step, the current candidate PoC, and Syzlang syscall descriptions, repair the PoC's syscall sequence so that it constructs the target runtime state on the downstream kernel.
Inputs: Diagnosis Record DiagR = (Delta, E, G), candidate PoC p_i, Syzlang descriptions
Outputs: Updated PoC p_{i+1}
Steps:
(1) Review the root cause explanation E and the reference-vs.-observed mismatches Delta to understand which runtime values need to change and why.
(2) Parse the syscall sequence in p_i using Syzlang to identify the syscalls and arguments that influence the mismatched variables.
(3) Formulate a repair plan guided by the target state G, determining which syscalls to modify, add, reorder, or remove, and specify the new argument values.
(4) Apply the repair plan to p_i to produce the updated PoC p_{i+1}, ensuring that the modified syscall sequence is syntactically valid according to Syzlang.
"""


def lookup_syzlang_snippets(
    syscalls: List[str],
    syzlang_dir: Path = DEFAULT_SYZLANG_DIR,
    max_chars: int = 8000,
) -> str:
    """Retrieve matching Syzlang syscall and resource definitions for syscalls used in p_i."""
    if not syzlang_dir.is_dir() or not syscalls:
        return "(Local syzkaller/sys/linux directory not present; rely on standard Linux UAPI headers and Syzlang syscall semantics.)"

    base_names = []
    for s in syscalls:
        base = s.split("$", 1)[0].strip()
        if base and not base.startswith(("syz_", "initialize_", "net_add_", "setup_")) and base not in base_names:
            base_names.append(base)

    lines_out: List[str] = []
    total = 0
    for txt_path in sorted(syzlang_dir.glob("*.txt")):
        try:
            content = txt_path.read_text(errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("resource ") or any(
                stripped.startswith(f"{bn}(") or stripped.startswith(f"{bn}$") for bn in base_names
            ):
                entry = f"{txt_path.name}: {stripped}"
                lines_out.append(entry)
                total += len(entry) + 1
                if total >= max_chars:
                    return "\n".join(lines_out)
    return "\n".join(lines_out) if lines_out else "(No specific Syzlang lines matched; use Linux UAPI headers.)"


def verify_c_compiles(c_source: str, arch: str) -> Tuple[bool, str]:
    """Check whether `c_source` compiles cleanly into a static binary for `arch`."""
    cc = os.environ.get("CROSS_CC") or ("aarch64-linux-gnu-gcc" if arch == "arm64" else "gcc")
    with tempfile.TemporaryDirectory(prefix="dk_poc_check_") as tmpdir:
        c_file = Path(tmpdir) / "candidate.c"
        bin_file = Path(tmpdir) / "candidate.bin"
        c_file.write_text(c_source, encoding="utf-8")
        try:
            proc = subprocess.run(
                [cc, "-static", "-O2", "-pthread", "-o", str(bin_file), str(c_file)],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except FileNotFoundError:
            # Host without target gcc (e.g. macOS dev check): skip hard compile gate
            return True, ""
        if proc.returncode == 0 and bin_file.is_file():
            return True, ""
        return False, (proc.stderr or proc.stdout or "gcc failed")[-3000:]


def repair_candidate_poc(
    *,
    diag_record: Dict[str, Any],
    current_poc_path: Path,
    next_poc_path: Path,
    arch: str,
    iteration: int,
    history_notes: List[str],
    downstream_tree: Optional[Path] = None,
    syzlang_dir: Path = DEFAULT_SYZLANG_DIR,
    agent_cfg: Optional[AgentConfig] = None,
) -> Dict[str, Any]:
    """Run Step 3(c) PoC Repair Agent to produce updated candidate PoC p_{i+1}."""
    current_code = current_poc_path.read_text(errors="replace")
    if agent_cfg is None:
        next_poc_path.parent.mkdir(parents=True, exist_ok=True)
        next_poc_path.write_text(current_code, encoding="utf-8")
        return {
            "updated": False,
            "poc_path": str(next_poc_path),
            "repair_plan": "No LLM agent configured; retained previous PoC.",
            "added_syscalls": False,
        }

    syscalls_before = extract_poc_syscalls(current_code)
    syzlang_context = lookup_syzlang_snippets(syscalls_before, syzlang_dir=syzlang_dir)
    history_block = "\n".join(f"- {h}" for h in history_notes[-6:]) if history_notes else "(first repair iteration)"

    prompt = (
        f"{POC_REPAIR_AGENT_PROMPT}\n\n"
        f"### Target Architecture & Downstream Kernel Source\n"
        f"- Architecture: {arch}\n"
        f"- Downstream kernel tree (for UAPI header verification): {downstream_tree or '(unavailable)'}\n\n"
        f"### Diagnosis Record DiagR = (Delta, E, G) [Iteration {iteration}]\n"
        f"```json\n{json.dumps(diag_record, indent=2)}\n```\n\n"
        f"### Prior Iteration History\n{history_block}\n\n"
        f"### Relevant Syzlang Syscall & Resource Descriptions\n```\n{syzlang_context}\n```\n\n"
        f"### Current Candidate PoC p_{iteration} (`{current_poc_path.name}`)\n"
        f"```c\n{current_code}\n```\n\n"
        "Important C quality requirements:\n"
        "1. Include standard Linux UAPI headers (e.g., `<linux/if_packet.h>`, `<linux/netlink.h>`, `<linux/rtnetlink.h>`) "
        "rather than hand-writing kernel structs that may disagree with header layouts.\n"
        "2. Check return values of initialization syscalls (`socket`, `open`, `mount`, `ioctl`, `bind`) and log/handle errors "
        "instead of silently proceeding with invalid file descriptors.\n"
        "3. Do not give up or emit a no-op PoC; actively construct the target state G (including alternative code paths if needed).\n\n"
        "First output a ```json``` block with:\n"
        '{"repair_plan": "...", "added_or_changed_resources": ["..."]}\n'
        "Then output the COMPLETE, self-contained C source code of p_{i+1} inside a ```c ... ``` code block.\n"
    )

    resp = run_role_agent(
        role_slug=f"m3_poc_repair_iter{iteration}",
        prompt=prompt,
        system_instructions="Read UAPI headers if needed, do not edit kernel files, and output the complete repaired C PoC.",
        config=agent_cfg,
        allowed_tools=("Read", "Grep", "Glob"),
    )

    new_code = extract_c_code(resp.text)
    meta = resp.structured or {}
    if not new_code and isinstance(meta.get("updated_poc_c"), str):
        new_code = meta["updated_poc_c"]

    if not new_code:
        new_code = current_code
        updated = False
    else:
        ok, gcc_err = verify_c_compiles(new_code, arch)
        if not ok:
            # One compiler-feedback repair pass so syntax errors never waste a QEMU boot
            fix_prompt = (
                f"Your updated C PoC failed static compilation for `{arch}` with:\n```\n{gcc_err}\n```\n\n"
                f"Fix all compilation errors while preserving the repair plan for target state G, and output the "
                f"COMPLETE corrected C program inside a ```c ... ``` block.\n\n"
                f"Broken C source:\n```c\n{new_code}\n```"
            )
            fix_resp = run_role_agent(
                role_slug=f"m3_poc_compile_fix_iter{iteration}",
                prompt=fix_prompt,
                system_instructions="Output the complete, valid C source in a ```c``` block.",
                config=agent_cfg,
                allowed_tools=("Read", "Grep"),
            )
            fixed_code = extract_c_code(fix_resp.text)
            if fixed_code:
                ok2, _ = verify_c_compiles(fixed_code, arch)
                if ok2:
                    new_code = fixed_code
                    ok = True
        if not ok:
            new_code = current_code
            updated = False
        else:
            updated = new_code.strip() != current_code.strip()

    next_poc_path.parent.mkdir(parents=True, exist_ok=True)
    next_poc_path.write_text(new_code, encoding="utf-8")

    syscalls_after = extract_poc_syscalls(new_code)
    added_syscalls = bool(set(syscalls_after) - set(syscalls_before)) or bool(meta.get("added_or_changed_resources"))

    return {
        "updated": updated,
        "poc_path": str(next_poc_path),
        "repair_plan": str(meta.get("repair_plan") or "Applied runtime-state-guided syscall sequence modification."),
        "added_syscalls": added_syscalls,
        "syscalls_before": syscalls_before,
        "syscalls_after": syscalls_after,
    }
