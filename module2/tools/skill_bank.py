#!/usr/bin/env python3
"""Module 2 Skill Bank manager for QEMU Settings Adaptation (Paper Sec. 4.3, Fig. 6–8).

Handles:
  1. Loading and filtering experience-derived skills from `module2/references/qemu-boot-exp/`.
  2. Evaluating `when` predicates over boot logs, downstream `.config`, and QEMU machine state.
  3. Applying matched `then` adjustments to a copy of the QEMU machine configuration.
  4. Persisting newly distilled skills produced by the Skill Evolution Agent back into
     `catalog.yaml` and `boot/` | `ssh/` | `device/` under an exclusive file lock.
"""
from __future__ import annotations

import copy
import fcntl
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import sys

TOOLS_DIR = Path(__file__).resolve().parent
MODULE2_ROOT = TOOLS_DIR.parent
REPO_ROOT = MODULE2_ROOT.parent
DEFAULT_BANK_DIR = MODULE2_ROOT / "references" / "qemu-boot-exp"

sys.path.insert(0, str(REPO_ROOT))
import yaml_compat  # noqa: E402

_FAILURE_DIRS = {
    "QEMU_BOOT": "boot",
    "QEMU_SSH": "ssh",
    "QEMU_DEVICE": "device",
}


def _load_yaml(path: Path) -> Dict[str, Any]:
    data = yaml_compat.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _dump_yaml(data: Dict[str, Any]) -> str:
    return yaml_compat.safe_dump(data)


def parse_kernel_config_values(config_path: Optional[Path]) -> Dict[str, str]:
    """Map stripped CONFIG symbol -> value (e.g. 'y', 'm', '128', '\"foo\"')."""
    values: Dict[str, str] = {}
    if config_path is None or not config_path.is_file():
        return values
    for raw in config_path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line.startswith("CONFIG_") or "=" not in line:
            continue
        lhs, _, rhs = line.partition("=")
        sym = lhs[7:].strip()
        values[sym] = rhs.strip()
    return values


def _strip_cfg(name: str) -> str:
    name = str(name).strip()
    return name[7:] if name.startswith("CONFIG_") else name


def _cmdline_root(cmdline: List[str]) -> str:
    for tok in cmdline:
        if tok.startswith("root="):
            return tok.split("=", 1)[1]
    return ""


def _eval_config_pred(pred: Dict[str, Any], kcfg: Dict[str, str], target: str) -> bool:
    for key, val in pred.items():
        if key == "builtin":
            if kcfg.get(_strip_cfg(val)) != "y":
                return False
        elif key == "not_builtin":
            if kcfg.get(_strip_cfg(val)) == "y":
                return False
        elif key == "any_builtin":
            if not any(kcfg.get(_strip_cfg(s)) == "y" for s in (val or [])):
                return False
        elif key == "nr_cpus_gt":
            raw = kcfg.get("NR_CPUS", "0")
            try:
                if int(raw) <= int(val):
                    return False
            except ValueError:
                return False
        elif key == "count_builtin_ge":
            keys = (val or {}).get("keys") or []
            n = int((val or {}).get("n") or 0)
            if sum(1 for s in keys if kcfg.get(_strip_cfg(s)) == "y") < n:
                return False
        elif key == "target":
            if target != str(val):
                return False
        elif key == "or":
            if not any(_eval_config_pred(sub, kcfg, target) for sub in (val or []) if isinstance(sub, dict)):
                return False
    return True


def _eval_qemu_pred(pred: Dict[str, Any], machine: Dict[str, Any], logs: str) -> bool:
    vm = machine.get("vm") or {}
    cmdline = [str(x) for x in (machine.get("cmdline") or [])]
    cmdline_str = " ".join(cmdline)
    target = str(machine.get("target") or "")
    root_val = _cmdline_root(cmdline)
    block = vm.get("block_device")
    nic = vm.get("net_device")
    mach_type = str(vm.get("machine") or "")

    for key, val in pred.items():
        if key in ("target", "or_target"):
            allowed = [str(v) for v in val] if isinstance(val, list) else [str(val)]
            if target and target not in allowed:
                return False
        elif key == "root_is":
            allowed = [str(v) for v in (val if isinstance(val, list) else [val])]
            if root_val not in allowed:
                return False
        elif key == "or_block_device":
            allowed = val if isinstance(val, list) else [val]
            norm_block = block if block is not None else ""
            norm_allowed = [("" if a is None else str(a)) for a in allowed]
            if str(norm_block) not in norm_allowed:
                return False
        elif key == "nic_is":
            allowed = [("" if a is None else str(a)) for a in (val if isinstance(val, list) else [val])]
            norm_nic = "" if nic is None else str(nic)
            if norm_nic not in allowed and norm_nic.split(",", 1)[0] not in allowed:
                return False
        elif key == "vm.block_device":
            if str(block or "") != str(val or ""):
                return False
        elif key == "vm.cpu":
            if int(vm.get("cpu") or 2) != int(val):
                return False
        elif key == "vm.mem_mb_lt":
            if int(vm.get("mem") or 2048) >= int(val):
                return False
        elif key == "machine_contains":
            if str(val) not in mach_type:
                return False
        elif key == "cmdline_lacks":
            if str(val) in cmdline_str:
                return False
        elif key == "still_no":
            if str(val) in logs:
                return False
    return True


def skill_matches(
    skill_doc: Dict[str, Any],
    *,
    logs: str,
    kcfg: Dict[str, str],
    machine: Dict[str, Any],
) -> bool:
    """Evaluate all `when` predicates of a Skill Bank YAML entry."""
    when = skill_doc.get("when")
    if not isinstance(when, dict):
        return True
    logs_any = when.get("logs_any")
    if isinstance(logs_any, list) and logs_any:
        if not any(str(sub) in logs for sub in logs_any):
            return False
    logs_also = when.get("logs_also")
    if isinstance(logs_also, list) and logs_also:
        if not all(str(sub) in logs for sub in logs_also):
            return False
    target = str(machine.get("target") or "")
    for cpred in when.get("config") or []:
        if isinstance(cpred, dict) and kcfg and not _eval_config_pred(cpred, kcfg, target):
            return False
    for qpred in when.get("qemu") or []:
        if isinstance(qpred, dict) and not _eval_qemu_pred(qpred, machine, logs):
            return False
    return True


def retrieve_skills(
    *,
    failure_type_hint: Optional[str],
    logs: str,
    kernel_config_path: Optional[Path],
    machine: Dict[str, Any],
    bank_dir: Path = DEFAULT_BANK_DIR,
) -> List[Dict[str, Any]]:
    """Retrieve matching skills from `catalog.yaml` sorted by ascending priority."""
    catalog_path = bank_dir / "catalog.yaml"
    if not catalog_path.is_file():
        return []
    catalog = _load_yaml(catalog_path)
    kcfg = parse_kernel_config_values(kernel_config_path)
    candidates: List[Tuple[int, Dict[str, Any]]] = []

    allowed_types: Set[str] = {"QEMU_BOOT", "QEMU_SSH", "QEMU_DEVICE"}
    if failure_type_hint == "QEMU_BOOT":
        allowed_types = {"QEMU_BOOT", "QEMU_DEVICE"}
    elif failure_type_hint == "QEMU_SSH":
        allowed_types = {"QEMU_SSH", "QEMU_DEVICE"}

    for row in catalog.get("skills") or []:
        if not isinstance(row, dict):
            continue
        ftype = str(row.get("failure_type") or "")
        if ftype and ftype not in allowed_types:
            continue
        rel_file = row.get("file")
        if not rel_file:
            continue
        skill_path = bank_dir / str(rel_file)
        if not skill_path.is_file():
            continue
        hints = [str(h) for h in (row.get("log_hints") or [])]
        # Empty serial console allows earlyprintk-serial even before log_hints match.
        empty_console_ok = (not logs.strip()) and row.get("id") == "earlyprintk-serial"
        if hints and not empty_console_ok and not any(h in logs for h in hints):
            # Also check skill_doc.when.logs_any in case log_hints is narrower
            doc = _load_yaml(skill_path)
            when_any = ((doc.get("when") or {}).get("logs_any")) or []
            if not any(str(h) in logs for h in when_any):
                continue
        else:
            doc = _load_yaml(skill_path)
        if skill_matches(doc, logs=logs, kcfg=kcfg, machine=machine):
            prio = int(doc.get("priority") or row.get("priority") or 50)
            doc_copy = copy.deepcopy(doc)
            doc_copy.setdefault("id", row.get("id"))
            doc_copy.setdefault("failure_type", ftype)
            doc_copy.setdefault("priority", prio)
            candidates.append((prio, doc_copy))

    candidates.sort(key=lambda item: item[0])
    return [doc for _, doc in candidates]


def apply_skill_patches(
    machine: Dict[str, Any],
    skills: List[Dict[str, Any]],
    kernel_config_path: Optional[Path] = None,
) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """Apply matched skills' `then` clauses in priority order to a deep copy of `machine`.

    Returns `(patched_machine, applied_skill_ids, rebuild_set_builtin_symbols)`.
    """
    patched = copy.deepcopy(machine)
    vm = patched.setdefault("vm", {})
    cmdline: List[str] = [str(t) for t in (patched.get("cmdline") or [])]
    extra_devices: List[str] = [str(d) for d in (patched.get("extra_devices") or [])]
    kcfg = parse_kernel_config_values(kernel_config_path)

    locked_scalars: Set[str] = set()
    applied_ids: List[str] = []
    rebuild_syms: List[str] = []

    def _set_cmdline_kv(key: str, val: Any) -> None:
        scalar_id = f"cmdline.{key}"
        if scalar_id in locked_scalars:
            return
        locked_scalars.add(scalar_id)
        token = f"{key}={val}"
        for idx, existing in enumerate(cmdline):
            if existing == key or existing.startswith(f"{key}="):
                cmdline[idx] = token
                return
        cmdline.append(token)

    def _ensure_tokens(tokens: Any) -> None:
        items = tokens if isinstance(tokens, list) else [tokens]
        for tok in items:
            s = str(tok).strip()
            if s and s not in cmdline:
                cmdline.append(s)

    for skill in skills:
        then = skill.get("then")
        if not isinstance(then, dict):
            continue
        sid = str(skill.get("id") or "skill")
        applied_ids.append(sid)

        for vm_field in ("block_device", "net_device", "mem", "qemu", "machine", "cpu_flags", "kvm", "cpu"):
            full_key = f"vm.{vm_field}"
            if full_key in then and full_key not in locked_scalars:
                vm[vm_field] = then[full_key]
                locked_scalars.add(full_key)
        if "vm.net_device_if_absent" in then and not vm.get("net_device"):
            vm["net_device"] = then["vm.net_device_if_absent"]
        if "initrd" in then and "initrd" not in locked_scalars:
            patched["initrd"] = then["initrd"]
            locked_scalars.add("initrd")

        cset = then.get("cmdline.set")
        if isinstance(cset, dict):
            for k, v in cset.items():
                _set_cmdline_kv(str(k), v)
        if "cmdline.ensure" in then:
            _ensure_tokens(then["cmdline.ensure"])

        rem_devs = then.get("extra_devices.remove")
        if isinstance(rem_devs, list):
            substrs = [str(r) for r in rem_devs if r]
            extra_devices = [d for d in extra_devices if not any(sub in d for sub in substrs)]

        if isinstance(then.get("if_config"), dict):
            ic = then["if_config"]
            sym = _strip_cfg(ic.get("builtin") or "")
            if sym and kcfg.get(sym) == "y" and ic.get("then_also"):
                _ensure_tokens(ic["then_also"])
        if isinstance(then.get("if_config_not"), dict):
            icn = then["if_config_not"]
            sym = _strip_cfg(icn.get("builtin") or "")
            if sym and kcfg.get(sym) != "y" and icn.get("then_also"):
                _ensure_tokens(icn["then_also"])

        rset = then.get("rebuild.set_builtin")
        if isinstance(rset, list):
            for s in rset:
                norm = _strip_cfg(s)
                if norm and norm not in rebuild_syms:
                    rebuild_syms.append(norm)

    patched["cmdline"] = cmdline
    patched["extra_devices"] = extra_devices
    return patched, applied_ids, rebuild_syms


def persist_distilled_skill(
    skill_entry: Dict[str, Any],
    *,
    bank_dir: Path = DEFAULT_BANK_DIR,
) -> Optional[Path]:
    """Write a newly distilled skill from the Skill Evolution Agent into the Skill Bank."""
    raw_id = str(skill_entry.get("id") or "").strip().lower()
    raw_id = re.sub(r"[^a-z0-9_-]+", "-", raw_id).strip("-")
    if not raw_id:
        return None
    ftype = str(skill_entry.get("failure_type") or "QEMU_BOOT").strip().upper()
    if ftype not in _FAILURE_DIRS:
        ftype = "QEMU_BOOT"
    subdir = _FAILURE_DIRS[ftype]
    rel_file = f"{subdir}/{raw_id}.yaml"
    skill_path = bank_dir / rel_file
    catalog_path = bank_dir / "catalog.yaml"
    lock_path = bank_dir / ".skill_bank.lock"
    prio = int(skill_entry.get("priority") or 35)
    log_hints = [str(x) for x in (skill_entry.get("log_hints") or []) if str(x).strip()]
    when = skill_entry.get("when") if isinstance(skill_entry.get("when"), dict) else {}
    then = skill_entry.get("then") if isinstance(skill_entry.get("then"), dict) else {}
    if not then:
        return None
    if not log_hints and isinstance(when.get("logs_any"), list):
        log_hints = [str(x) for x in when["logs_any"] if str(x).strip()]

    skill_doc: Dict[str, Any] = {
        "id": raw_id,
        "failure_type": ftype,
        "priority": prio,
        "when": when,
        "then": then,
        "do_not": [str(x) for x in (skill_entry.get("do_not") or [])],
        "validate": [str(x) for x in (skill_entry.get("validate") or ["SSH ready"])],
    }
    if skill_entry.get("rationale"):
        skill_doc["rationale"] = str(skill_entry["rationale"])

    bank_dir.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            # Do not overwrite built-in validated skills unless explicitly new.
            if skill_path.is_file():
                return skill_path
            catalog = _load_yaml(catalog_path) if catalog_path.is_file() else {"defaults": [], "skills": []}
            skills_list = catalog.setdefault("skills", [])
            if any(isinstance(r, dict) and r.get("id") == raw_id for r in skills_list):
                return skill_path

            skill_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_skill = skill_path.with_suffix(".yaml.tmp")
            tmp_skill.write_text(_dump_yaml(skill_doc), encoding="utf-8")
            os.replace(tmp_skill, skill_path)

            skills_list.append(
                {
                    "id": raw_id,
                    "file": rel_file,
                    "failure_type": ftype,
                    "priority": prio,
                    "log_hints": log_hints or ["Kernel panic", "wait_ssh"],
                }
            )
            tmp_cat = catalog_path.with_suffix(".yaml.tmp")
            tmp_cat.write_text(_dump_yaml(catalog), encoding="utf-8")
            os.replace(tmp_cat, catalog_path)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    return skill_path
