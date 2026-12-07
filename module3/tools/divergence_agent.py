#!/usr/bin/env python3
"""Module 3(a): Divergence Record Extraction Agent (Paper Sec. 4.4, Fig. 9a, Fig. 10a).

Compares upstream ftrace trace F^up and downstream ftrace trace F^down_i along
with the upstream and downstream kernel source projects to produce:
  - DivR^up   = {(v_r, l^up_r,   f^up_r)}_{r=1}^R
  - DivR^down = {(v_r, l^down_r, f^down_r)}_{r=1}^R
where each entry records a critical branch variable v_r, its (file, line) probe
location on that kernel, and the enclosing function f_r.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
MODULE3_ROOT = TOOLS_DIR.parent
REPO_ROOT = MODULE3_ROOT.parent

sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(TOOLS_DIR))
from llm_agent import AgentConfig, run_role_agent  # noqa: E402
from ftrace_runner import align_traces  # noqa: E402

# Exact prompt from Paper Fig. 10(a): Divergence Record Extraction Agent Prompt
DIVERGENCE_EXTRACTION_AGENT_PROMPT = """\
Task: Given the upstream ftrace trace from the original upstream PoC and the downstream ftrace trace from the candidate PoC, together with the upstream and downstream kernel source projects, identify the divergent execution points and extract the critical variables that govern each divergence.
Inputs: Upstream trace F^up, downstream trace F^down, upstream kernel source, downstream kernel source
Outputs: Upstream Divergence Record DivR^up = {(v_r, l^up_r, f^up_r)}_{r=1}^R and downstream Divergence Record DivR^down = {(v_r, l^down_r, f^down_r)}_{r=1}^R, where R is the number of places at which these critical variables appear, v_r is the variable recorded there, and l^up_r, l^down_r are its source locations on the two kernels.
Steps:
(1) Align F^up and F^down to identify divergent functions, i.e., functions present in one trace but absent or differently ordered in the other.
(2) For each divergent function, locate the corresponding source code in both kernel projects and identify the branch conditions or return-value checks that determine whether it is called or skipped.
(3) Extract the variables appearing in these branch conditions, and record each variable together with its source location and function in the corresponding kernel.
(4) Assemble the upstream entries into DivR^up and the downstream entries into DivR^down.
"""

_IF_COND_VAR_RE = re.compile(r"\bif\s*\(([^)]{1,160})\)")
_C_VAR_EXPR_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*(?:(?:->|\.)[a-zA-Z_][a-zA-Z0-9_]*)*)\b")
_C_KEYWORDS = {
    "if",
    "else",
    "while",
    "for",
    "switch",
    "return",
    "sizeof",
    "typeof",
    "unlikely",
    "likely",
    "IS_ERR",
    "IS_ERR_OR_NULL",
    "PTR_ERR",
    "WARN_ON",
    "WARN_ON_ONCE",
    "BUG_ON",
    "NULL",
    "true",
    "false",
}


def find_function_in_tree(kernel_tree: Optional[Path], func_name: str, hint_files: Optional[List[str]] = None) -> Optional[Tuple[str, int]]:
    """Locate `(rel_file, start_line)` of C function `func_name` in `kernel_tree`."""
    if kernel_tree is None or not kernel_tree.is_dir() or not func_name:
        return None
    pat = re.compile(rf"^(?:[a-zA-Z_][a-zA-Z0-9_\s\*]*\s|\*)?{re.escape(func_name)}\s*\(", re.M)

    for rel in hint_files or []:
        f = kernel_tree / rel
        if f.is_file():
            text = f.read_text(errors="replace")
            m = pat.search(text)
            if m:
                line_no = text.count("\n", 0, m.start()) + 1
                return rel, line_no

    try:
        proc = subprocess.run(
            ["grep", "-rn", "--include=*.c", f"{func_name}(", str(kernel_tree)],
            capture_output=True,
            text=True,
            timeout=25,
        )
        for line in (proc.stdout or "").splitlines():
            parts = line.split(":", 2)
            if len(parts) < 3:
                continue
            fpath, lno_s, snippet = parts
            if snippet.lstrip().startswith(("//", "*", "/*")) or snippet.rstrip().endswith(";"):
                continue
            if re.search(rf"\b{re.escape(func_name)}\s*\(", snippet):
                rel_file = str(Path(fpath).resolve().relative_to(kernel_tree.resolve()))
                return rel_file, int(lno_s)
    except Exception:
        return None
    return None


def extract_branch_probes_static(
    kernel_tree: Optional[Path],
    func_name: str,
    hint_files: Optional[List[str]] = None,
    max_probes: int = 4,
) -> List[Dict[str, Any]]:
    """Fallback static extraction of `(variable, file, line, function)` at `if (...)` guards inside `func_name`."""
    loc = find_function_in_tree(kernel_tree, func_name, hint_files=hint_files)
    if loc is None or kernel_tree is None:
        return []
    rel_file, start_line = loc
    lines = (kernel_tree / rel_file).read_text(errors="replace").splitlines()
    probes: List[Dict[str, Any]] = []
    seen_vars = set()

    # Find opening `{` of function body
    body_start = None
    for idx in range(start_line - 1, min(len(lines), start_line + 12)):
        if "{" in lines[idx]:
            body_start = idx + 1
            break
    if body_start is None:
        return []

    for idx in range(body_start, min(len(lines), body_start + 120)):
        raw = lines[idx]
        if raw.startswith("}"):
            break
        m = _IF_COND_VAR_RE.search(raw)
        if not m:
            continue
        cond = m.group(1)
        for tok in _C_VAR_EXPR_RE.findall(cond):
            if tok in _C_KEYWORDS or tok.isupper() or re.fullmatch(r"[0-9]+", tok):
                continue
            # Ensure next token isn't `(` (which would mean `tok` is a function call, not a variable!)
            if re.search(rf"\b{re.escape(tok)}\s*\(", cond):
                continue
            if tok not in seen_vars:
                seen_vars.add(tok)
                probes.append(
                    {
                        "variable": tok,
                        "file": rel_file,
                        "line": idx + 1,  # 1-based line of the `if (...)` statement
                        "function": func_name,
                    }
                )
                break
        if len(probes) >= max_probes:
            break
    return probes


def _normalize_div_records(records: Any, kernel_tree: Optional[Path]) -> List[Dict[str, Any]]:
    if not isinstance(records, list):
        return []
    cleaned: List[Dict[str, Any]] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        var = str(item.get("variable") or "").strip()
        rel_file = str(item.get("file") or "").strip()
        func = str(item.get("function") or "").strip()
        try:
            line_no = int(item.get("line") or 0)
        except (TypeError, ValueError):
            line_no = 0
        if not var or not rel_file or line_no <= 0:
            continue
        if kernel_tree is not None and kernel_tree.is_dir():
            full = kernel_tree / rel_file
            if not full.is_file():
                continue
            nlines = len(full.read_text(errors="replace").splitlines())
            if line_no > nlines:
                continue
        cleaned.append(
            {
                "variable": var,
                "file": rel_file,
                "line": line_no,
                "function": func,
            }
        )
    return cleaned


def extract_divergence_records(
    *,
    f_up: List[str],
    f_down: List[str],
    upstream_tree: Optional[Path],
    downstream_tree: Path,
    fix_diff_text: str = "",
    report_ref_text: str = "",
    agent_cfg: Optional[AgentConfig] = None,
) -> Dict[str, Any]:
    """Run Step 3(a) Divergence Record Extraction Agent to produce DivR^up and DivR^down."""
    hint_files = re.findall(r"^\+\+\+\s+b/([^\s]+)$", fix_diff_text, flags=re.M)
    alignment = align_traces(f_up, f_down)

    div_up: List[Dict[str, Any]] = []
    div_down: List[Dict[str, Any]] = []

    if agent_cfg is not None:
        prompt = (
            f"{DIVERGENCE_EXTRACTION_AGENT_PROMPT}\n\n"
            f"### Kernel Source Trees\n"
            f"- Upstream kernel source: {upstream_tree if (upstream_tree and upstream_tree.is_dir()) else '(not checked out; use fix.diff & report.reference)'}\n"
            f"- Downstream kernel source: {downstream_tree}\n"
            f"- Hint files from upstream fix patch: {hint_files}\n\n"
            f"### Trace Alignment Summary (F^up vs F^down)\n"
            f"```json\n{json.dumps(alignment, indent=2)}\n```\n\n"
            f"### Upstream Trace F^up (tail/window, {len(f_up)} functions total)\n"
            f"```json\n{json.dumps(f_up[-250:])}\n```\n\n"
            f"### Downstream Trace F^down (tail/window, {len(f_down)} functions total)\n"
            f"```json\n{json.dumps(f_down[-250:])}\n```\n\n"
            f"### Upstream Crash Report Reference\n```\n{report_ref_text[:4000]}\n```\n\n"
            f"### Upstream Fix Diff\n```diff\n{fix_diff_text[:5000]}\n```\n\n"
            "Inspect the divergent functions in the source trees using Read/Grep. "
            "Make sure every `line` points to an executable statement inside a C function body "
            "(such as right before an `if (...)` branch check) where `variable` is in scope as a scalar or pointer.\n"
            "Return a single JSON object in a ```json``` block:\n"
            '{\n'
            '  "divergent_functions": ["..."],\n'
            '  "DivR_up": [{"variable": "v_1", "file": "fs/ntfs3/index.c", "line": 123, "function": "indx_find"}],\n'
            '  "DivR_down": [{"variable": "v_1", "file": "fs/ntfs3/index.c", "line": 130, "function": "indx_find"}]\n'
            '}\n'
        )
        resp = run_role_agent(
            role_slug="m3_divergence_extraction",
            prompt=prompt,
            system_instructions="Do not modify any files. Only read kernel source code and output DivR_up and DivR_down JSON.",
            config=agent_cfg,
            allowed_tools=("Read", "Grep", "Glob"),
        )
        if isinstance(resp.structured, dict):
            div_up = _normalize_div_records(resp.structured.get("DivR_up"), upstream_tree)
            div_down = _normalize_div_records(resp.structured.get("DivR_down"), downstream_tree)

    # Fallback / supplement with static branch-probe extraction if agent returned empty probes
    if not div_down:
        candidate_funcs: List[str] = []
        for tr in alignment.get("divergence_transitions") or []:
            fn = tr.get("anchor_function")
            if fn and fn not in candidate_funcs:
                candidate_funcs.append(fn)
        for fn in alignment.get("first_missing_upstream_functions") or []:
            if fn not in candidate_funcs:
                candidate_funcs.append(fn)
        for fn in candidate_funcs[:4]:
            div_down.extend(extract_branch_probes_static(downstream_tree, fn, hint_files=hint_files, max_probes=3))
            if upstream_tree and upstream_tree.is_dir():
                div_up.extend(extract_branch_probes_static(upstream_tree, fn, hint_files=hint_files, max_probes=3))
            if len(div_down) >= 6:
                break

    return {
        "alignment": alignment,
        "DivR_up": div_up,
        "DivR_down": div_down,
    }
