#!/usr/bin/env python3
"""Module 3(b): Runtime State Diagnosis Agent (Paper Sec. 4.4, Fig. 9b, Fig. 10b).

Compares Reference State S^up and Observed State S^down_i element-wise to build
the reference-vs.-observed state mismatch set:
  Delta = {(v_r, l^up_r, l^down_r, val^up_r, val^down_r) | val^up_r != val^down_r}
and invokes the Runtime State Diagnosis Agent (Fig. 10b) over upstream and
downstream kernel source trees + function traces (F^up, F^down_i) to produce the
Diagnosis Record:
  DiagR = (Delta, E, G)
where E is the root cause explanation and G is the target state to construct.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

TOOLS_DIR = Path(__file__).resolve().parent
MODULE3_ROOT = TOOLS_DIR.parent
REPO_ROOT = MODULE3_ROOT.parent

sys.path.insert(0, str(REPO_ROOT))
from llm_agent import AgentConfig, run_role_agent  # noqa: E402

# Exact prompt from Paper Fig. 10(b): Runtime State Diagnosis Agent Prompt
RUNTIME_STATE_DIAGNOSIS_AGENT_PROMPT = """\
Task: Given the upstream and downstream runtime state snapshots captured at the instrumented probe locations, along with the upstream and downstream function traces, diagnose the root cause of the execution divergence and specify the target state that the repaired PoC should construct on the downstream kernel.
Inputs: Reference state S^up, observed state S^down_i, upstream trace F^up, downstream trace F^down_i, upstream kernel source, downstream kernel source, Divergence Records DivR^up and DivR^down_i
Outputs: Diagnosis Record DiagR = (Delta, E, G), where Delta is the set of reference-vs.-observed variable mismatches, E is the root cause explanation, and G is the target state to construct.
Steps:
(1) For each probe entry (v_r, l^up_r, l^down_r), compare the upstream value val^up_r and the downstream value val^down_r to identify mismatched variables and compute Delta.
(2) For each mismatch, trace the variable's data flow and control flow in both kernel versions to determine what code change or missing initialization caused the value to differ, and synthesize these findings into the root cause explanation E.
(3) Based on E and Delta, specify the target state G, which determines the values or conditions that the PoC's syscall sequence must establish at the divergence points so that the downstream execution follows the vulnerability-triggering path (which need not coincide with the upstream path if code context drift blocks the original branch).
(4) Assemble Delta, E, and G into the Diagnosis Record.
"""


def compute_state_mismatches(
    s_up: List[Dict[str, Any]],
    s_down: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Element-wise comparison of S^up and S^down_i -> Delta."""
    up_by_var: Dict[str, Dict[str, Any]] = {}
    for entry in s_up:
        v = str(entry.get("variable") or "")
        if v and v not in up_by_var:
            up_by_var[v] = entry

    delta: List[Dict[str, Any]] = []
    matched_vars = set()
    for d_entry in s_down:
        var = str(d_entry.get("variable") or "")
        u_entry = up_by_var.get(var)
        matched_vars.add(var)
        val_up = u_entry.get("value") if u_entry else None
        val_down = d_entry.get("value")
        loc_up = f"{u_entry.get('file')}:{u_entry.get('line')}" if u_entry else None
        loc_down = f"{d_entry.get('file')}:{d_entry.get('line')}"

        # Record mismatch whenever upstream vs downstream values disagree or downstream never reached the probe!
        if (u_entry is not None and val_up != val_down) or (not d_entry.get("reached")):
            delta.append(
                {
                    "variable": var,
                    "loc_up": loc_up,
                    "loc_down": loc_down,
                    "function": d_entry.get("function") or (u_entry.get("function") if u_entry else ""),
                    "val_up": val_up,
                    "val_down": val_down,
                    "reached_up": bool(u_entry.get("reached")) if u_entry else None,
                    "reached_down": bool(d_entry.get("reached")),
                }
            )

    for var, u_entry in up_by_var.items():
        if var not in matched_vars:
            delta.append(
                {
                    "variable": var,
                    "loc_up": f"{u_entry.get('file')}:{u_entry.get('line')}",
                    "loc_down": None,
                    "function": u_entry.get("function") or "",
                    "val_up": u_entry.get("value"),
                    "val_down": None,
                    "reached_up": bool(u_entry.get("reached")),
                    "reached_down": False,
                }
            )
    return delta


def run_runtime_state_diagnosis(
    *,
    s_up: List[Dict[str, Any]],
    s_down: List[Dict[str, Any]],
    f_up: List[str],
    f_down: List[str],
    div_up: List[Dict[str, Any]],
    div_down: List[Dict[str, Any]],
    upstream_tree: Optional[Path],
    downstream_tree: Path,
    downstream_console_tail: str = "",
    report_ref_text: str = "",
    fix_diff_text: str = "",
    agent_cfg: Optional[AgentConfig] = None,
) -> Dict[str, Any]:
    """Produce Diagnosis Record DiagR = (Delta, E, G)."""
    delta = compute_state_mismatches(s_up, s_down)
    default_explanation = (
        "Downstream execution diverged from upstream trace before reaching the KASAN crash site. "
        f"Observed {len(delta)} variable/probe mismatch(es) across {len(s_down)} downstream probes."
    )
    default_target = (
        "Modify the PoC initialization or syscall arguments so the downstream kernel satisfies the "
        "branch conditions leading to the vulnerable function in report.reference (or an alternative "
        "unprotected code path reaching the same flaw)."
    )

    if agent_cfg is None:
        return {
            "Delta": delta,
            "E": default_explanation,
            "G": default_target,
        }

    prompt = (
        f"{RUNTIME_STATE_DIAGNOSIS_AGENT_PROMPT}\n\n"
        f"### Kernel Source Trees\n"
        f"- Upstream kernel source: {upstream_tree if (upstream_tree and upstream_tree.is_dir()) else '(use fix.diff & report.reference)'}\n"
        f"- Downstream kernel source: {downstream_tree}\n\n"
        f"### Reference State S^up\n```json\n{json.dumps(s_up, indent=2)}\n```\n\n"
        f"### Observed State S^down_i\n```json\n{json.dumps(s_down, indent=2)}\n```\n\n"
        f"### Precomputed Variable Mismatches Delta\n```json\n{json.dumps(delta, indent=2)}\n```\n\n"
        f"### Divergence Records\n"
        f"- DivR^up: `{json.dumps(div_up)}`\n"
        f"- DivR^down_i: `{json.dumps(div_down)}`\n\n"
        f"### Trace Windows\n"
        f"- Upstream F^up (tail): `{json.dumps(f_up[-120:])}`\n"
        f"- Downstream F^down_i (tail): `{json.dumps(f_down[-120:])}`\n\n"
        f"### Latest Downstream Console Log Tail\n```\n{downstream_console_tail[-3500:]}\n```\n\n"
        f"### Upstream Crash Report Reference\n```\n{report_ref_text[:3500]}\n```\n\n"
        f"### Upstream Fix Patch (context)\n```diff\n{fix_diff_text[:4000]}\n```\n\n"
        "Trace the data flow and control flow of the mismatched variables in the kernel source code using Read/Grep. "
        "Note: If downstream added a check on one path (e.g., non-root B-tree node) while another path (e.g., root node) "
        "still reaches the vulnerable operation, specify that alternative path in target state G.\n"
        "Return a single JSON object in a ```json``` block:\n"
        '{\n'
        '  "Delta": [ ... ],\n'
        '  "E": "Detailed root cause explanation of why downstream diverges...",\n'
        '  "G": "Concrete target runtime state (variable values / conditions / code path) the PoC must construct..."\n'
        '}\n'
    )
    resp = run_role_agent(
        role_slug="m3_runtime_state_diagnosis",
        prompt=prompt,
        system_instructions="Do not modify any files. Trace kernel source code and output DiagR = (Delta, E, G) as JSON.",
        config=agent_cfg,
        allowed_tools=("Read", "Grep", "Glob"),
    )
    parsed = resp.structured
    if not isinstance(parsed, dict):
        return {
            "Delta": delta,
            "E": resp.text.strip()[:4000] or default_explanation,
            "G": default_target,
        }
    return {
        "Delta": parsed.get("Delta") if isinstance(parsed.get("Delta"), list) and parsed.get("Delta") else delta,
        "E": str(parsed.get("E") or default_explanation),
        "G": parsed.get("G") or default_target,
    }
