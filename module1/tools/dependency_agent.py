#!/usr/bin/env python3
"""Module 1(a): Offline Resource Dependency Analysis Agent & Tools (Paper Sec. 4.2, Fig. 4, Fig. 5).

Builds or refreshes the Global Resource-Config Mapping M : R -> C by analyzing
Syzkaller's Initialization Routines Template (`executor/common_linux.h`) against
a downstream Linux kernel source tree (`Makefile` and `Kconfig` files).

Implements the exact three-step SOP prompt (Fig. 4) and two tools (Fig. 5):
  - Tool 1: `query_config_dependencies`
  - Tool 2: `submit_resource_mapping`
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
MODULE1_DIR = TOOLS_DIR.parent
ROOT_DIR = MODULE1_DIR.parent
DEFAULT_MAPPING_PATH = MODULE1_DIR / "references" / "global_resource_config_map.json"

sys.path.insert(0, str(ROOT_DIR))
from llm_agent import AgentConfig, run_role_agent  # noqa: E402

# Exact prompt from Paper Fig. 4 ("Prompt for the resource dependency analysis agent").
DEPENDENCY_ANALYSIS_AGENT_PROMPT = """\
Task: Given the Initialization Routines Template from Syzkaller and a downstream kernel project, extract all resources that may be referenced by syscalls and identify their required configuration options, producing a Global Resource-Config Mapping M : R -> C.
Inputs: Initialization Routines Template (enumerating all resources that may be referenced by syscalls), downstream kernel project (source code and Kconfig files)
Tools: query_config_dependencies, submit_resource_mapping.
SOP:
(Step 1) Identify namespaces in the template, such as network namespaces created and entered via unshare(CLONE_NEWNET), PID namespaces, and mount namespaces, as well as other resources created or acquired within them via calls such as open(), socket(), and ioctl(), and extract a unified set of resource identifiers R = {r_1, r_2, ...} for all kernel resources. And identify the downstream kernel source paths responsible for initializing these resources P_R = {p_{r_1}, p_{r_2}, ...}, where p_{r_i} denotes the kernel source path responsible for initializing resource r_i.
(Step 2) For each r_i in R, invoke the tool query_config_dependencies to identify its required configuration option and their prerequisites configuration options from Makefile and Kconfig using p_{r_i}, producing an individual resource mapping m_i : r_i -> c_i.
(Step 3) Invoke the tool submit_resource_mapping to persist each m_i in structured format, constructing the Global Resource-Config Mapping M : R -> C for reuse across subsequent migration tasks.
Outputs: Global Resource-Config Mapping M : R -> C, where C is the set of configuration options.
"""

_CONFIG_VAR_RE = re.compile(r"\$\(CONFIG_([A-Z0-9_]+)\)")
_KCONFIG_SYM_HEADER_RE = re.compile(r"^(?:menu)?config\s+([A-Z0-9_]+)\s*$")
_KCONFIG_TYPE_RE = re.compile(r"^\s*(bool|tristate|string|int|hex|def_bool|def_tristate)\b")
_KCONFIG_DEPENDS_RE = re.compile(r"^\s*depends\s+on\s+(.+)$")
_KCONFIG_SELECT_RE = re.compile(r"^\s*select\s+([A-Z0-9_]+)\b")
_IDENT_RE = re.compile(r"\b([A-Z][A-Z0-9_]{1,})\b")
_IGNORE_EXPR_TOKENS = {"Y", "M", "N", "IF"}


def normalize_config_symbol(symbol: str) -> str:
    symbol = symbol.strip()
    return symbol[7:] if symbol.startswith("CONFIG_") else symbol


class KconfigIndex:
    """Lightweight Kconfig parser indexing symbol types and prerequisite dependencies."""

    def __init__(self, kernel_tree: Path) -> None:
        self.kernel_tree = kernel_tree.resolve()
        self.types: Dict[str, str] = {}
        self.prereqs: Dict[str, Set[str]] = {}
        self._loaded_dirs: Set[Path] = set()
        self._full_loaded = False

    def _parse_kconfig_file(self, path: Path) -> None:
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError:
            return
        current_sym: Optional[str] = None
        if_stack: List[Set[str]] = []
        for raw in lines:
            stripped = raw.strip()
            if stripped.startswith("if "):
                tokens = {
                    m.group(1)
                    for m in _IDENT_RE.finditer(stripped[3:])
                    if m.group(1) not in _IGNORE_EXPR_TOKENS
                }
                if_stack.append(tokens)
                continue
            if stripped == "endif":
                if if_stack:
                    if_stack.pop()
                current_sym = None
                continue
            m_hdr = _KCONFIG_SYM_HEADER_RE.match(stripped)
            if m_hdr:
                current_sym = m_hdr.group(1)
                self.prereqs.setdefault(current_sym, set())
                for guard_set in if_stack:
                    self.prereqs[current_sym].update(guard_set)
                continue
            if stripped and not raw.startswith((" ", "\t")):
                current_sym = None
                continue
            if current_sym is None:
                continue
            m_type = _KCONFIG_TYPE_RE.match(raw)
            if m_type and current_sym not in self.types:
                kind = m_type.group(1)
                if kind == "def_bool":
                    kind = "bool"
                elif kind == "def_tristate":
                    kind = "tristate"
                self.types[current_sym] = kind
                continue
            m_dep = _KCONFIG_DEPENDS_RE.match(raw)
            if m_dep:
                expr = m_dep.group(1)
                # Strip negated terms `!FOO` and inequality checks `FOO != ...` so we never
                # enable a conflicting option as a prerequisite.
                expr_clean = re.sub(r"!\s*[A-Z0-9_]+", " ", expr)
                expr_clean = re.sub(r"[A-Z0-9_]+\s*!=\s*[A-Z0-9_\"']+", " ", expr_clean)
                for tok in _IDENT_RE.findall(expr_clean):
                    if tok not in _IGNORE_EXPR_TOKENS and tok != current_sym:
                        self.prereqs[current_sym].add(tok)
                continue
            m_sel = _KCONFIG_SELECT_RE.match(raw)
            if m_sel:
                sel = m_sel.group(1)
                if sel != current_sym:
                    self.prereqs[current_sym].add(sel)

    def load_directory_chain(self, source_dir: Path) -> None:
        cur = source_dir.resolve()
        while True:
            if cur not in self._loaded_dirs and cur.is_dir():
                self._loaded_dirs.add(cur)
                for name in ("Kconfig", "Kconfig.debug"):
                    kf = cur / name
                    if kf.is_file():
                        self._parse_kconfig_file(kf)
                for kf in sorted(cur.glob("Kconfig.*")):
                    if kf.is_file():
                        self._parse_kconfig_file(kf)
            if cur == self.kernel_tree or cur.parent == cur:
                break
            cur = cur.parent

    def load_all(self) -> None:
        if self._full_loaded or not self.kernel_tree.is_dir():
            return
        self._full_loaded = True
        for root, _dirs, files in os.walk(self.kernel_tree):
            for fname in files:
                if fname == "Kconfig" or fname.startswith("Kconfig."):
                    self._parse_kconfig_file(Path(root) / fname)

    def resolve_prerequisites(self, symbols: Iterable[str], max_depth: int = 4) -> Tuple[List[str], Dict[str, str]]:
        """Transitively expand boolean/tristate prerequisites for `symbols`."""
        ordered: List[str] = []
        visited: Set[str] = set()
        frontier = [normalize_config_symbol(s) for s in symbols if s]
        depth = 0
        while frontier and depth <= max_depth:
            next_frontier: List[str] = []
            for sym in frontier:
                if not sym or sym in visited:
                    continue
                visited.add(sym)
                if sym not in self.types and not self._full_loaded:
                    self.load_all()
                sym_type = self.types.get(sym, "bool")
                if sym_type in ("string", "int", "hex"):
                    continue
                deps = sorted(self.prereqs.get(sym, ()))
                for dep in deps:
                    if dep not in visited:
                        next_frontier.append(dep)
                ordered.append(sym)
            frontier = next_frontier
            depth += 1
        # Reverse so prerequisites appear before dependents.
        ordered.reverse()
        deduped: List[str] = []
        seen: Set[str] = set()
        for sym in ordered:
            if sym not in seen:
                seen.add(sym)
                deduped.append(sym)
        type_map = {sym: self.types.get(sym, "bool") for sym in deduped}
        return deduped, type_map


def _makefile_symbols_for_target(makefile: Path, target_stem: Optional[str]) -> List[str]:
    """Extract CONFIG_* symbols controlling `target_stem.o` (or directory) from a Makefile."""
    if not makefile.is_file():
        return []
    try:
        raw_text = makefile.read_text(errors="replace")
    except OSError:
        return []
    # Join backslash-continued lines.
    joined = re.sub(r"\\\n\s*", " ", raw_text)
    lines = joined.splitlines()

    direct_syms: List[str] = []
    module_prefixes: Set[str] = set()
    if target_stem:
        obj_token = f"{target_stem}.o"
        dir_token = f"{target_stem}/"
        for line in lines:
            clean = line.split("#", 1)[0].strip()
            if not clean or ("+=" not in clean and ":=" not in clean and "=" not in clean):
                continue
            lhs, _, rhs = clean.partition("+=" if "+=" in clean else (":=" if ":=" in clean else "="))
            rhs_tokens = rhs.split()
            if obj_token in rhs_tokens or dir_token in rhs_tokens:
                for sym in _CONFIG_VAR_RE.findall(lhs):
                    if sym not in direct_syms:
                        direct_syms.append(sym)
                m_composite = re.match(r"^([A-Za-z0-9_-]+)-(?:objs|y|\$\(CONFIG_[A-Z0-9_]+\))\s*$", lhs.strip())
                if m_composite:
                    module_prefixes.add(m_composite.group(1))
        if module_prefixes:
            for line in lines:
                clean = line.split("#", 1)[0].strip()
                if not clean:
                    continue
                for mod in module_prefixes:
                    if f"{mod}.o" in clean:
                        for sym in _CONFIG_VAR_RE.findall(clean):
                            if sym not in direct_syms:
                                direct_syms.append(sym)
    if not direct_syms:
        # Fallback: directory-level dominant obj-$(CONFIG_*) symbols if target_stem is a directory.
        for line in lines:
            clean = line.split("#", 1)[0].strip()
            if clean.startswith("obj-$"):
                for sym in _CONFIG_VAR_RE.findall(clean):
                    if sym not in direct_syms:
                        direct_syms.append(sym)
    return direct_syms


def query_config_dependencies(
    resource_id: str,
    kernel_source_path: str,
    kernel_tree: Path,
    kconfig_index: Optional[KconfigIndex] = None,
) -> Dict[str, Any]:
    """Tool 1 (Paper Fig. 5): Query Makefile and Kconfig files for `resource_id` at `kernel_source_path`."""
    tree = kernel_tree.resolve()
    rel = Path(kernel_source_path)
    abs_target = rel if rel.is_absolute() else (tree / rel).resolve()
    if abs_target.is_dir():
        cur_dir = abs_target
        stem: Optional[str] = None
    else:
        cur_dir = abs_target.parent
        stem = abs_target.stem

    kidx = kconfig_index or KconfigIndex(tree)
    kidx.load_directory_chain(cur_dir)

    found_symbols: List[str] = []
    child_name = stem
    walk_dir = cur_dir
    while True:
        mf = walk_dir / "Makefile"
        syms = _makefile_symbols_for_target(mf, child_name)
        for s in syms:
            if s not in found_symbols:
                found_symbols.append(s)
        if walk_dir == tree or walk_dir.parent == walk_dir:
            break
        child_name = walk_dir.name
        walk_dir = walk_dir.parent

    expanded, option_types = kidx.resolve_prerequisites(found_symbols)
    return {
        "resource_id": resource_id,
        "source_path": str(abs_target.relative_to(tree)) if abs_target.is_relative_to(tree) else kernel_source_path,
        "direct_configs": found_symbols,
        "config_options": expanded,
        "option_types": option_types,
    }


def submit_resource_mapping(
    resource_id: str,
    config_options: List[str],
    *,
    source_paths: Optional[List[str]] = None,
    patterns: Optional[List[str]] = None,
    syzlang_resources: Optional[List[str]] = None,
    mapping_path: Path = DEFAULT_MAPPING_PATH,
) -> Dict[str, Any]:
    """Tool 2 (Paper Fig. 5): Persist individual resource mapping m_i : r_i -> c_i into M."""
    mapping_path = mapping_path.resolve()
    mapping_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = mapping_path.with_suffix(".lock")
    normalized = []
    seen: Set[str] = set()
    for opt in config_options:
        sym = normalize_config_symbol(opt)
        if sym and sym not in seen:
            seen.add(sym)
            normalized.append(sym)

    with lock_path.open("w") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            if mapping_path.is_file():
                body = json.loads(mapping_path.read_text(encoding="utf-8"))
            else:
                body = {
                    "version": "1.0",
                    "description": "Global Resource-Config Mapping M : R -> C",
                    "resources": {},
                }
            resources = body.setdefault("resources", {})
            existing = resources.get(resource_id, {})
            merged_configs: List[str] = []
            for sym in list(existing.get("configs") or []) + normalized:
                s = normalize_config_symbol(sym)
                if s and s not in merged_configs:
                    merged_configs.append(s)
            entry = {
                "source_paths": source_paths if source_paths is not None else list(existing.get("source_paths") or []),
                "configs": merged_configs,
                "syzlang_resources": (
                    syzlang_resources
                    if syzlang_resources is not None
                    else list(existing.get("syzlang_resources") or [])
                ),
                "patterns": patterns if patterns is not None else list(existing.get("patterns") or []),
            }
            resources[resource_id] = entry
            tmp = mapping_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(body, indent=2, sort_keys=False) + "\n", encoding="utf-8")
            os.replace(tmp, mapping_path)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    return {"resource_id": resource_id, "entry": entry, "mapping_path": str(mapping_path)}


def refresh_mapping_against_tree(kernel_tree: Path, mapping_path: Path = DEFAULT_MAPPING_PATH) -> Dict[str, Any]:
    """Verify and enrich every resource in M against a concrete downstream kernel tree's Makefile & Kconfig."""
    body = json.loads(mapping_path.read_text(encoding="utf-8"))
    resources = body.get("resources") or {}
    kidx = KconfigIndex(kernel_tree)
    updated = 0
    for rid, entry in list(resources.items()):
        discovered: List[str] = []
        for sp in entry.get("source_paths") or []:
            candidate = kernel_tree / sp
            if candidate.exists():
                res = query_config_dependencies(rid, sp, kernel_tree, kconfig_index=kidx)
                for sym in res["config_options"]:
                    if sym not in discovered:
                        discovered.append(sym)
        if discovered:
            submit_resource_mapping(rid, discovered, mapping_path=mapping_path)
            updated += 1
    return {"total_resources": len(resources), "enriched_from_tree": updated, "mapping_path": str(mapping_path)}


def run_offline_dependency_agent(
    *,
    template_path: Path,
    kernel_tree: Path,
    mapping_path: Path = DEFAULT_MAPPING_PATH,
    backend: str = "claude",
    model: str = "",
) -> Dict[str, Any]:
    """Run the Offline Dependency Analysis Agent (Fig. 4 & Fig. 5) on `template_path` + `kernel_tree`."""
    if not template_path.is_file():
        raise FileNotFoundError(f"Initialization routines template not found: {template_path}")
    if not kernel_tree.is_dir():
        raise FileNotFoundError(f"Downstream kernel tree not found: {kernel_tree}")

    prompt = (
        f"{DEPENDENCY_ANALYSIS_AGENT_PROMPT}\n\n"
        f"Concrete paths for this offline pass:\n"
        f"- Initialization Routines Template: {template_path}\n"
        f"- Downstream Kernel Project: {kernel_tree}\n"
        f"- Global Resource-Config Mapping file: {mapping_path}\n\n"
        f"You can invoke the two tools via `python3 {Path(__file__).resolve()} query ...` and "
        f"`python3 {Path(__file__).resolve()} submit ...`, or output a JSON object "
        '{"mappings": [{"resource_id": "...", "source_paths": ["..."], "patterns": ["..."], '
        '"syzlang_resources": ["..."]}]} so each resource is resolved with query_config_dependencies '
        "and persisted with submit_resource_mapping.\n"
    )
    cfg = AgentConfig(backend=backend, model=model, cwd=ROOT_DIR)
    resp = run_role_agent(
        role_slug="m1_dependency_analysis",
        prompt=prompt,
        system_instructions="Follow the 3-step SOP strictly. Do not modify kernel source files.",
        config=cfg,
        allowed_tools=("Read", "Grep", "Glob", "Bash"),
    )
    kidx = KconfigIndex(kernel_tree)
    submitted = 0
    if resp.structured and isinstance(resp.structured.get("mappings"), list):
        for item in resp.structured["mappings"]:
            if not isinstance(item, dict) or not item.get("resource_id"):
                continue
            rid = str(item["resource_id"]).strip()
            spaths = [str(p) for p in (item.get("source_paths") or [])]
            configs: List[str] = [normalize_config_symbol(c) for c in (item.get("configs") or [])]
            for sp in spaths:
                if (kernel_tree / sp).exists():
                    q = query_config_dependencies(rid, sp, kernel_tree, kconfig_index=kidx)
                    for sym in q["config_options"]:
                        if sym not in configs:
                            configs.append(sym)
            if configs:
                submit_resource_mapping(
                    rid,
                    configs,
                    source_paths=spaths or None,
                    patterns=item.get("patterns"),
                    syzlang_resources=item.get("syzlang_resources"),
                    mapping_path=mapping_path,
                )
                submitted += 1
    refresh_stats = refresh_mapping_against_tree(kernel_tree, mapping_path=mapping_path)
    return {
        "agent_submitted": submitted,
        **refresh_stats,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("query", help="Tool 1: query_config_dependencies for one resource and kernel path")
    q.add_argument("--resource", required=True, help="Resource identifier r_i")
    q.add_argument("--source-path", required=True, help="Kernel source path p_{r_i} relative to --tree")
    q.add_argument("--tree", type=Path, required=True, help="Downstream kernel source tree")

    s = sub.add_parser("submit", help="Tool 2: submit_resource_mapping into Global Resource-Config Mapping M")
    s.add_argument("--resource", required=True, help="Resource identifier r_i")
    s.add_argument("--config", action="append", required=True, dest="configs", help="CONFIG_* symbol (repeatable)")
    s.add_argument("--source-path", action="append", default=None, dest="source_paths")
    s.add_argument("--pattern", action="append", default=None, dest="patterns")
    s.add_argument("--syzlang-resource", action="append", default=None, dest="syzlang_resources")
    s.add_argument("--mapping", type=Path, default=DEFAULT_MAPPING_PATH)

    rf = sub.add_parser("refresh-tree", help="Verify and enrich all resources in M against a downstream kernel tree")
    rf.add_argument("--tree", type=Path, required=True)
    rf.add_argument("--mapping", type=Path, default=DEFAULT_MAPPING_PATH)

    ag = sub.add_parser("run-agent", help="Run the Offline Dependency Analysis Agent (Fig. 4 SOP)")
    ag.add_argument("--template", type=Path, default=ROOT_DIR / "syzkaller" / "executor" / "common_linux.h")
    ag.add_argument("--tree", type=Path, required=True)
    ag.add_argument("--mapping", type=Path, default=DEFAULT_MAPPING_PATH)
    ag.add_argument("--backend", choices=("claude", "codex"), default="claude")
    ag.add_argument("--model", default="")

    args = ap.parse_args(argv)
    if args.cmd == "query":
        out = query_config_dependencies(args.resource, args.source_path, args.tree)
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "submit":
        out = submit_resource_mapping(
            args.resource,
            args.configs,
            source_paths=args.source_paths,
            patterns=args.patterns,
            syzlang_resources=args.syzlang_resources,
            mapping_path=args.mapping,
        )
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "refresh-tree":
        out = refresh_mapping_against_tree(args.tree, mapping_path=args.mapping)
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "run-agent":
        out = run_offline_dependency_agent(
            template_path=args.template,
            kernel_tree=args.tree,
            mapping_path=args.mapping,
            backend=args.backend,
            model=args.model,
        )
        print(json.dumps(out, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
