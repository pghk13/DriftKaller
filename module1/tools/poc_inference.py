#!/usr/bin/env python3
"""Module 1(b): Online PoC Requirement Inference (Paper Sec. 4.2, Fig. 3b).

Given a candidate PoC p_i (C source and optional .syz program) with syscall
sequence S = <s_1, ..., s_n>, matches syscall arguments and initialization calls
against Syzlang resource descriptions via regex matching to extract:
  - PoC's Syscall-Resource Mapping (s_k -> r)
  - PoC-specific resource identifiers R_poc = {r in R | r referenced by some s_k in S}
  - PoC's configuration options requirements C_poc = U_{r in R_poc} M(r)

Boolean and tristate options in C_poc are marked for `=y` enablement; string,
integer, and hex options in the downstream kernel are left unchanged.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
MODULE1_DIR = TOOLS_DIR.parent
ROOT_DIR = MODULE1_DIR.parent
DEFAULT_MAPPING_PATH = MODULE1_DIR / "references" / "global_resource_config_map.json"
DEFAULT_SYZLANG_DIR = ROOT_DIR / "syzkaller" / "sys" / "linux"

sys.path.insert(0, str(TOOLS_DIR))
from dependency_agent import KconfigIndex, normalize_config_symbol  # noqa: E402

_SYSCALL_NR_RE = re.compile(r"\b(?:__NR_|SYS_)([a-zA-Z0-9_]+)\b")
_LIBC_SYSCALL_RE = re.compile(
    r"\b(socket|socketpair|open|openat|openat2|ioctl|mount|umount2|unshare|clone|clone3|"
    r"setsockopt|getsockopt|sendto|sendmsg|sendmmsg|recvmsg|bind|connect|bpf|"
    r"io_uring_setup|io_uring_enter|io_uring_register|userfaultfd|memfd_create|"
    r"perf_event_open|add_key|request_key|keyctl|shmget|msgget|semget|mq_open|"
    r"pivot_root)\s*\("
)
_SYZ_HELPER_RE = re.compile(r"\b(syz_[a-zA-Z0-9_]+|initialize_[a-zA-Z0-9_]+|net_add_[a-zA-Z0-9_]+|setup_[a-zA-Z0-9_]+)\s*\(")
_SYZ_PROG_CALL_RE = re.compile(r"^\s*(?:r[0-9]+\s*=\s*)?([a-zA-Z0-9_]+(?:\$[a-zA-Z0-9_]+)?)\s*\(", re.M)

# Syzlang file patterns:
#   resource fd_tun[fd]
#   type devnames ... "batadv0", "veth0"
#   openat$tun(fd const[AT_FDCWD], file ptr[in, string["/dev/net/tun"]], ...) fd_tun
_SYZLANG_RESOURCE_DEF_RE = re.compile(r"^\s*resource\s+([a-zA-Z0-9_]+)\s*\[([a-zA-Z0-9_]+)\]", re.M)
_SYZLANG_CALL_DEF_RE = re.compile(
    r"^([a-zA-Z0-9_]+(?:\$[a-zA-Z0-9_]+)?)\s*\(([^)]*)\)(?:\s+([a-zA-Z0-9_]+))?",
    re.M,
)


class SyzlangCatalog:
    """Regex-based Syzlang resource & syscall argument matcher."""

    def __init__(self, syzlang_dir: Optional[Path] = None) -> None:
        self.syzlang_dir = syzlang_dir if (syzlang_dir and syzlang_dir.is_dir()) else None
        self.resources: Set[str] = set()
        self.call_to_resources: Dict[str, Set[str]] = {}
        self.string_to_resources: Dict[str, Set[str]] = {}
        if self.syzlang_dir is not None:
            self._load_dir(self.syzlang_dir)

    def _load_dir(self, directory: Path) -> None:
        txt_files = sorted(directory.glob("*.txt"))
        for path in txt_files:
            try:
                text = path.read_text(errors="replace")
            except OSError:
                continue
            for m in _SYZLANG_RESOURCE_DEF_RE.finditer(text):
                self.resources.add(m.group(1))
        if not self.resources:
            return
        for path in txt_files:
            try:
                text = path.read_text(errors="replace")
            except OSError:
                continue
            for m in _SYZLANG_CALL_DEF_RE.finditer(text):
                call_full = m.group(1)
                args_str = m.group(2)
                ret_type = m.group(3) or ""
                referenced: Set[str] = set()
                if ret_type in self.resources:
                    referenced.add(ret_type)
                for tok in re.findall(r"\b([a-zA-Z0-9_]+)\b", args_str):
                    if tok in self.resources:
                        referenced.add(tok)
                if referenced:
                    self.call_to_resources.setdefault(call_full, set()).update(referenced)
                    for lit in re.findall(r'"([^"]+)"', args_str):
                        if len(lit) >= 3:
                            self.string_to_resources.setdefault(lit, set()).update(referenced)


def extract_poc_syscalls(poc_text: str, syz_text: str = "") -> List[str]:
    """Extract ordered syscall and Syzkaller helper invocations S = <s_1, ..., s_n>."""
    seq: List[str] = []
    seen: Set[str] = set()

    def _push(name: str) -> None:
        if name and name not in seen:
            seen.add(name)
            seq.append(name)

    for m in _SYZ_PROG_CALL_RE.finditer(syz_text):
        _push(m.group(1))
    for m in _SYSCALL_NR_RE.finditer(poc_text):
        _push(m.group(1))
    for m in _LIBC_SYSCALL_RE.finditer(poc_text):
        _push(m.group(1))
    for m in _SYZ_HELPER_RE.finditer(poc_text):
        _push(m.group(1))
    return seq


def parse_dot_config(config_path: Path) -> Tuple[Set[str], Set[str]]:
    """Return (builtin_y_symbols, non_boolean_symbols) from an existing `.config`."""
    builtin_y: Set[str] = set()
    non_boolean: Set[str] = set()
    if not config_path.is_file():
        return builtin_y, non_boolean
    for raw in config_path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line.startswith("CONFIG_") or "=" not in line:
            continue
        lhs, _, rhs = line.partition("=")
        sym = normalize_config_symbol(lhs)
        rhs = rhs.strip()
        if rhs == "y":
            builtin_y.add(sym)
        elif rhs == "m":
            continue
        elif rhs.startswith('"') or re.fullmatch(r"-?(?:0x[0-9a-fA-F]+|[0-9]+)", rhs):
            non_boolean.add(sym)
    return builtin_y, non_boolean


def infer_poc_requirements(
    *,
    poc_path: Path,
    syz_path: Optional[Path] = None,
    mapping_path: Path = DEFAULT_MAPPING_PATH,
    syzlang_dir: Optional[Path] = DEFAULT_SYZLANG_DIR,
    kernel_tree: Optional[Path] = None,
) -> Dict[str, Any]:
    """Derive R_poc and C_poc for a candidate PoC using Syzlang regex matching and M."""
    if not poc_path.is_file():
        raise FileNotFoundError(f"Candidate PoC not found: {poc_path}")
    if not mapping_path.is_file():
        raise FileNotFoundError(f"Global Resource-Config Mapping not found: {mapping_path}")

    poc_text = poc_path.read_text(errors="replace")
    # Strip single-line and block comments where unused template helpers may appear,
    # while keeping active code and string literals intact.
    active_c = re.sub(r"/\*.*?\*/", " ", poc_text, flags=re.S)
    active_c = re.sub(r"//[^\n]*", " ", active_c)

    syz_text = syz_path.read_text(errors="replace") if (syz_path and syz_path.is_file()) else ""
    combined_text = active_c + ("\n" + syz_text if syz_text else "")

    mapping_data = json.loads(mapping_path.read_text(encoding="utf-8"))
    resources_table: Dict[str, Dict[str, Any]] = mapping_data.get("resources") or {}

    syzlang = SyzlangCatalog(syzlang_dir)
    syscalls = extract_poc_syscalls(active_c, syz_text)

    # Reverse index from Syzlang resource identifier -> global mapping resource id(s)
    syz_res_to_rid: Dict[str, Set[str]] = {}
    for rid, entry in resources_table.items():
        for sres in entry.get("syzlang_resources") or []:
            syz_res_to_rid.setdefault(sres, set()).add(rid)

    matched_resources: List[str] = []
    syscall_resource_map: Dict[str, List[str]] = {}

    def _record_match(trigger: str, rid: str) -> None:
        if rid not in matched_resources:
            matched_resources.append(rid)
        bucket = syscall_resource_map.setdefault(trigger, [])
        if rid not in bucket:
            bucket.append(rid)

    # 1. Match explicit Syzlang syscall variants and Syzlang string literals if available
    for call in syscalls:
        for sres in syzlang.call_to_resources.get(call, ()):
            for rid in syz_res_to_rid.get(sres, ()):
                _record_match(call, rid)
    for lit, sres_set in syzlang.string_to_resources.items():
        if lit in combined_text:
            for sres in sres_set:
                for rid in syz_res_to_rid.get(sres, ()):
                    _record_match(f"syzlang:{lit}", rid)

    # 2. Match syscall arguments & initialization routines via regex against Global Resource-Config Mapping
    for rid, entry in resources_table.items():
        for pat in entry.get("patterns") or []:
            try:
                m = re.search(pat, combined_text)
            except re.error:
                continue
            if m:
                snippet = m.group(0)[:48]
                _record_match(snippet, rid)
                break

    # 3. Lookup C_poc = U_{r in R_poc} M(r)
    raw_configs: List[str] = []
    seen_cfg: Set[str] = set()
    for rid in matched_resources:
        entry = resources_table.get(rid) or {}
        for cfg in entry.get("configs") or []:
            sym = normalize_config_symbol(cfg)
            if sym and sym not in seen_cfg:
                seen_cfg.add(sym)
                raw_configs.append(sym)

    # 4. Filter out string/integer/hex options; keep only boolean & tristate options for `=y`
    builtin_y: Set[str] = set()
    non_boolean: Set[str] = set()
    if kernel_tree and kernel_tree.is_dir():
        dot_cfg = kernel_tree / ".config"
        builtin_y, non_boolean = parse_dot_config(dot_cfg)
        # Check Kconfig types for any inferred symbols whose type isn't obvious from .config
        kidx = KconfigIndex(kernel_tree)
        for rid in matched_resources:
            for sp in (resources_table.get(rid) or {}).get("source_paths") or []:
                target = kernel_tree / sp
                if target.exists():
                    kidx.load_directory_chain(target if target.is_dir() else target.parent)
        for sym in raw_configs:
            kind = kidx.types.get(sym)
            if kind in ("string", "int", "hex"):
                non_boolean.add(sym)

    enable_configs = [sym for sym in raw_configs if sym not in non_boolean]
    skipped_non_bool = [sym for sym in raw_configs if sym in non_boolean]
    missing_configs = [sym for sym in enable_configs if sym not in builtin_y]

    return {
        "poc": str(poc_path.resolve()),
        "syz": str(syz_path.resolve()) if (syz_path and syz_path.is_file()) else None,
        "syscalls": syscalls,
        "syscall_resource_mapping": syscall_resource_map,
        "resources": matched_resources,
        "c_poc_all": raw_configs,
        "enable_configs": enable_configs,
        "skipped_non_boolean": skipped_non_bool,
        "missing_configs": missing_configs,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--poc", type=Path, required=True, help="Candidate C PoC file (e.g., repro.c or poc_modified.vN.c)")
    ap.add_argument("--syz", type=Path, default=None, help="Optional Syzkaller program (repro.syz)")
    ap.add_argument("--mapping", type=Path, default=DEFAULT_MAPPING_PATH, help="Global Resource-Config Mapping JSON")
    ap.add_argument("--syzlang-dir", type=Path, default=DEFAULT_SYZLANG_DIR, help="Path to syzkaller/sys/linux")
    ap.add_argument("--tree", type=Path, default=None, help="Optional downstream kernel tree to check .config/Kconfig")
    ap.add_argument("--out", type=Path, default=None, help="Optional path to write inference JSON")
    args = ap.parse_args(argv)

    result = infer_poc_requirements(
        poc_path=args.poc,
        syz_path=args.syz,
        mapping_path=args.mapping,
        syzlang_dir=args.syzlang_dir,
        kernel_tree=args.tree,
    )
    text = json.dumps(result, indent=2, sort_keys=False) + "\n"
    sys.stdout.write(text)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
