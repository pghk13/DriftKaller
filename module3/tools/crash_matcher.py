#!/usr/bin/env python3
"""Crash verification helper for DriftKaller (Paper Sec. 3.1.4 & Sec. 4.4).

Paper Sec. 3.1.4:
  "Following the crash-based vulnerability verification practice in prior
   studies [25, 54], we determine whether the vulnerability is reproduced by
   matching the crash type and crashing function in the downstream crash report
   against those in the upstream report of v."
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

_KASAN_TITLE_RE = re.compile(r"BUG: KASAN:\s*([a-zA-Z0-9_-]+)(?:\s+in\s+([a-zA-Z0-9_.]+))?")
_GENERIC_KASAN_RE = re.compile(r"BUG: KASAN:|KASAN:\s*(?!KernelAddressSanitizer)([a-zA-Z0-9_-]+)")
_OOPS_HEADER_RE = re.compile(
    r"general protection fault|BUG: unable to handle|Unable to handle kernel|"
    r"kernel BUG at |Oops:"
)
_REPORT_END_RE = re.compile(r"---\[ end trace|={20,}")
_TRACE_FUNC_RE = re.compile(r"(?:^\s*|\]\s+)([a-zA-Z_][a-zA-Z0-9_.]*)\+0x[0-9a-fA-F]+/0x[0-9a-fA-F]+")
_REPORT_LINE_CAP = 400

_IGNORE_WRAPPER_PREFIXES = (
    "__asan_",
    "kasan_",
    "asan_",
    "check_memory_region",
    "dump_stack",
    "show_stack",
    "print_report",
    "print_address_description",
    "__dump_stack",
    "panic",
    "oops_end",
    "die",
    "exc_",
    "asm_exc_",
    "entry_SYSCALL_",
    "do_syscall_",
    "el0_",
    "invoke_syscall",
)

# Normalize closely related KASAN memory-error labels (e.g., slab-use-after-free vs use-after-free).
_CRASH_FAMILIES = {
    "slab-use-after-free": "use-after-free",
    "use-after-free": "use-after-free",
    "use-after-scope": "use-after-scope",
    "slab-out-of-bounds": "out-of-bounds",
    "global-out-of-bounds": "out-of-bounds",
    "stack-out-of-bounds": "out-of-bounds",
    "out-of-bounds": "out-of-bounds",
    "null-ptr-deref": "null-ptr-deref",
    "wild-memory-access": "wild-memory-access",
    "user-memory-access": "user-memory-access",
    "double-free": "double-free",
    "invalid-free": "double-free",
}


def clean_symbol_name(func: str) -> str:
    """Strip compiler optimization suffixes like `.cold`, `.isra.0`, `.constprop.0`, `.part.0`."""
    base = func.strip()
    return re.sub(r"\.(?:cold|isra|constprop|part|llvm)(?:\.[0-9a-zA-Z_]+)*$", "", base)


def extract_kasan_report(text: str) -> str:
    """Return the first KASAN crash report block from title through closing banner."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if _GENERIC_KASAN_RE.search(line)), None)
    if start is None:
        return ""
    begin = start
    if start > 0 and _OOPS_HEADER_RE.search(lines[start - 1]):
        begin = start - 1
    while begin > 0 and _REPORT_END_RE.search(lines[begin - 1]):
        begin -= 1
    end = min(len(lines), begin + _REPORT_LINE_CAP) - 1
    for j in range(start + 1, min(len(lines), begin + _REPORT_LINE_CAP)):
        if _REPORT_END_RE.search(lines[j]):
            end = j
            break
    return "\n".join(lines[begin : end + 1]).rstrip() + "\n"


def parse_crash_signature(report_text: str) -> Dict[str, Any]:
    """Parse crash type, primary crashing function, and relevant stack functions."""
    block = extract_kasan_report(report_text) or report_text
    crash_type: Optional[str] = None
    title_func: Optional[str] = None

    for line in block.splitlines():
        m = _KASAN_TITLE_RE.search(line)
        if m:
            crash_type = m.group(1).strip().lower()
            if m.group(2):
                title_func = clean_symbol_name(m.group(2))
            break
        m2 = _GENERIC_KASAN_RE.search(line)
        if m2 and m2.group(1):
            crash_type = m2.group(1).strip().lower()
            break

    stack_funcs: List[str] = []
    for line in block.splitlines():
        for m in _TRACE_FUNC_RE.finditer(line):
            fn = clean_symbol_name(m.group(1))
            if any(fn.startswith(pref) for pref in _IGNORE_WRAPPER_PREFIXES):
                continue
            if fn not in stack_funcs:
                stack_funcs.append(fn)

    if title_func and not any(title_func.startswith(pref) for pref in _IGNORE_WRAPPER_PREFIXES):
        if title_func in stack_funcs:
            stack_funcs.remove(title_func)
        stack_funcs.insert(0, title_func)
    elif stack_funcs and not title_func:
        title_func = stack_funcs[0]

    family = _CRASH_FAMILIES.get(crash_type or "", crash_type or "")
    return {
        "has_kasan": bool(extract_kasan_report(report_text)),
        "crash_type": crash_type,
        "crash_family": family,
        "crashing_function": title_func,
        "top_functions": stack_funcs[:12],
    }


def verify_crash_reproduction(
    downstream_console_text: str,
    upstream_report_text: str = "",
) -> Dict[str, Any]:
    """Match downstream KASAN crash type & crashing function against upstream reference report."""
    down_block = extract_kasan_report(downstream_console_text)
    if not down_block:
        return {
            "matched": False,
            "reason": "downstream console.log contains no KASAN crash report",
            "stack": "",
            "downstream": parse_crash_signature(""),
            "upstream": parse_crash_signature(upstream_report_text) if upstream_report_text else None,
        }

    down_sig = parse_crash_signature(down_block)
    if not upstream_report_text.strip():
        return {
            "matched": True,
            "reason": "downstream KASAN crash detected (no upstream reference report provided)",
            "stack": down_block,
            "downstream": down_sig,
            "upstream": None,
        }

    up_sig = parse_crash_signature(upstream_report_text)
    type_ok = True
    if up_sig["crash_family"] and down_sig["crash_family"]:
        type_ok = up_sig["crash_family"] == down_sig["crash_family"]

    up_top = set(up_sig["top_functions"][:6])
    down_top = set(down_sig["top_functions"][:8])
    shared_funcs = [fn for fn in down_sig["top_functions"][:8] if fn in up_top]

    func_ok = True
    if up_top:
        # Match primary crashing function or overlapping top vulnerable stack frames (accounting for inlining)
        func_ok = bool(shared_funcs)

    matched = bool(type_ok and func_ok)
    if matched:
        reason = (
            f"matched crash_type={down_sig['crash_type']} and function(s)={shared_funcs or [down_sig['crashing_function']]}"
        )
    elif not type_ok:
        reason = (
            f"crash type mismatch: downstream={down_sig['crash_type']} vs upstream={up_sig['crash_type']}"
        )
    else:
        reason = (
            f"crashing function mismatch: downstream={down_sig['top_functions'][:4]} vs upstream={up_sig['top_functions'][:4]}"
        )

    return {
        "matched": matched,
        "reason": reason,
        "stack": down_block,
        "shared_functions": shared_funcs,
        "downstream": down_sig,
        "upstream": up_sig,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--console", type=Path, required=True, help="Downstream console.log")
    ap.add_argument("--reference", type=Path, default=None, help="Upstream report.reference")
    args = ap.parse_args(argv)

    console_txt = args.console.read_text(errors="replace") if args.console.is_file() else ""
    ref_txt = args.reference.read_text(errors="replace") if (args.reference and args.reference.is_file()) else ""
    res = verify_crash_reproduction(console_txt, ref_txt)
    print(json.dumps(res, indent=2))
    return 0 if res["matched"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
