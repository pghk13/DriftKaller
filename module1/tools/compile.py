#!/usr/bin/env python3
"""Module 1(b)+(c): Online PoC Requirement Inference & Kernel Compilation (Paper Sec. 4.2).

Given a bug-id (and candidate PoC, defaulting to `dataset/assets/<bug-id>/inputs/repro.c`
when available), infers the PoC's required kernel resources R_poc via Syzlang regex
matching, looks up the Global Resource-Config Mapping M to obtain C_poc, enables all
required boolean/tristate configuration options (plus KASAN/KCOV/FTRACE) on the
downstream kernel's `.config`, and compiles `vmlinux` + the arch boot image.

When invoked again by Module 3 with an updated candidate PoC (`--poc poc_modified.vN.c`),
it checks whether C_poc(p_{i+1}) introduces any configuration options not yet `=y` in
`tree/.config`: if none are missing and the kernel is already built, it reports
`SKIP_BUILT`; otherwise it enables the new options and recompiles.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

TOOLS = Path(__file__).resolve().parent
REPO_ROOT = TOOLS.parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(TOOLS))
import kernel_build as kb  # noqa: E402
from poc_inference import infer_poc_requirements, parse_dot_config  # noqa: E402
import yaml_compat  # noqa: E402


def load_yaml(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"missing config: {path}")
    data = yaml_compat.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"invalid YAML mapping: {path}")
    return data


def abs_path(base: Path, spec: str) -> Path:
    path = Path(os.path.expandvars(str(spec))).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


def load_settings(config_path: Path) -> dict:
    raw = load_yaml(config_path)
    config_dir = config_path.parent
    package_dir = config_dir.parent
    distros = {}
    for name, spec in (raw.get("distros") or {}).items():
        distros[name] = {
            "root": abs_path(package_dir, spec.get("root") or f"../dataset/{name}"),
            "match": spec.get("match") or "*{bug_id}*",
        }
    policy = raw.get("policy") or {}
    output = raw.get("output") or {}
    return {
        "out_template": output.get("json") or "../runs/{distro}/{bug_id}/compile.json",
        "mapping_path": abs_path(config_dir, raw.get("mapping") or "../references/global_resource_config_map.json"),
        "syzlang_dir": abs_path(config_dir, raw.get("syzlang_dir") or "../../syzkaller/sys/linux"),
        "assets_root": abs_path(config_dir, raw.get("assets_root") or "../../dataset/assets"),
        "policy_default": abs_path(config_dir, policy["default"]) if policy.get("default") else None,
        "policy_set_builtin": abs_path(config_dir, policy["set_builtin"]) if policy.get("set_builtin") else None,
        "distros": distros,
        "config_dir": config_dir,
    }


def kconfig_name(symbol: str) -> str:
    return symbol[7:] if symbol.startswith("CONFIG_") else symbol


def policy_body(path: Path | None) -> dict:
    return load_yaml(path) if path else {}


def policy_then(body: dict) -> dict:
    then = body.get("then")
    return then if isinstance(then, dict) else {}


def write_result(path: Path | None, data: dict) -> None:
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    sys.stdout.write(text)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def default_out(settings: dict, distro: str, bug_id: str | None) -> Path | None:
    if not bug_id:
        return None
    return Path(str(settings["out_template"]).format(distro=distro, bug_id=bug_id))


def resolve_out(settings: dict, spec: Path) -> Path:
    return spec if spec.is_absolute() else (settings["config_dir"] / spec).resolve()


def arch_from_name(name: str) -> str | None:
    for sep in ("_", "-"):
        token = name.rsplit(sep, 1)[-1]
        if token in kb.ARCH_BUILD:
            return token
    return None


def resolve_tree(settings: dict, bug_id: str, distro: str, arch: str | None) -> tuple[Path | None, str | None, str]:
    spec = settings["distros"].get(distro)
    if spec is None:
        return None, arch, f"unknown distro {distro!r}; add it in config.yaml"
    root: Path = spec["root"]
    if not root.exists():
        return None, arch, f"missing distro root: {root}"
    pattern = spec["match"].format(bug_id=bug_id)
    matches = sorted(p for p in root.glob(pattern) if p.is_dir() and kb.is_kernel_tree(p))
    if arch:
        by_arch = [p for p in matches if arch_from_name(p.name) == arch]
        if by_arch:
            matches = by_arch
    if not matches:
        return None, arch, f"no tree for distro={distro} bug_id={bug_id} under {root} (run dataset/checkout.sh {distro} {bug_id} first)"
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches[:4])
        return None, arch, f"multiple trees for bug_id={bug_id}; pass --arch to pick one ({names})"
    tree = matches[0]
    tree_arch = arch or arch_from_name(tree.name) or kb.arch_from_tree_config(tree)
    return tree, tree_arch, "per-bug"


def resolve_candidate_poc(
    explicit_poc: Optional[Path],
    assets_root: Path,
    bug_id: Optional[str],
) -> tuple[Optional[Path], Optional[Path]]:
    """Return (poc_c_path, syz_path) when available."""
    syz_path: Optional[Path] = None
    if bug_id:
        candidate_syz = assets_root / bug_id / "inputs" / "repro.syz"
        if candidate_syz.is_file():
            syz_path = candidate_syz
    if explicit_poc is not None:
        p = explicit_poc.expanduser().resolve()
        return (p if p.is_file() else None), syz_path
    if bug_id:
        default_c = assets_root / bug_id / "inputs" / "repro.c"
        if default_c.is_file():
            return default_c, syz_path
    return None, syz_path


def artifacts(tree: Path, arch: str, log_path: Path) -> dict:
    image = kb.built_image(tree, arch)
    vmlinux = tree / "vmlinux"
    config = tree / ".config"
    return {
        "tree": str(tree),
        "image": str(image) if image else None,
        "vmlinux": str(vmlinux) if vmlinux.exists() and vmlinux.stat().st_size > 0 else None,
        "config": str(config) if config.exists() else None,
        "compile_log": str(log_path) if log_path.exists() else None,
        "built": kb.is_built(tree, arch),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", type=Path, default=TOOLS / "config.yaml")
    pre_args, _ = pre.parse_known_args(argv)
    settings = load_settings(pre_args.config.resolve())

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=TOOLS / "config.yaml")
    ap.add_argument("--distro", required=True, choices=sorted(settings["distros"]))
    ap.add_argument("--bug-id", help="20-hex bug identifier used to locate the tree and default PoC.")
    ap.add_argument("--tree", type=Path, help="Compile this tree explicitly (needs --arch).")
    ap.add_argument("--arch", choices=sorted(kb.ARCH_BUILD), help="Force arch (amd64 or arm64).")
    ap.add_argument("--poc", type=Path, default=None, help="Candidate C PoC for Online PoC Requirement Inference.")
    ap.add_argument("--syz", type=Path, default=None, help="Optional Syzkaller .syz program for requirement inference.")
    ap.add_argument("--mapping", type=Path, default=None, help="Override Global Resource-Config Mapping JSON path.")
    ap.add_argument(
        "--no-poc-inference",
        action="store_true",
        help="Ablation (w/o M1): skip Online PoC Requirement Inference and compile only base options.",
    )
    ap.add_argument("--jobs", type=int, default=max(1, os.cpu_count() or 1))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="Rebuild even if built and all required configs are satisfied.")
    ap.add_argument("--set-builtin", action="append", default=[], metavar="CONFIG", help="Force symbol =y and rebuild. Repeatable.")
    ap.add_argument("--out", type=Path, help="Write compile.json here (overrides config.yaml output.json).")
    args = ap.parse_args(argv)
    args.settings = settings
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = args.settings
    if args.force and args.set_builtin:
        print("--set-builtin already rebuilds; do not combine with --force", file=sys.stderr)
        return 2
    if args.tree and not args.arch:
        print("--tree requires --arch", file=sys.stderr)
        return 2
    if not args.tree and not args.bug_id:
        print("pass --bug-id or --tree --arch", file=sys.stderr)
        return 2
    if args.poc is not None and not args.poc.expanduser().is_file():
        print(f"--poc file not found: {args.poc}", file=sys.stderr)
        return 2

    default_body = policy_body(settings["policy_default"])
    set_body = policy_body(settings["policy_set_builtin"])
    then = policy_then(default_body)
    base_enable = [kconfig_name(s) for s in (then.get("enable") or [])]
    disable = [kconfig_name(s) for s in (then.get("disable") or [])]
    skip_mode = str(then.get("skip_if") or "built_and_configs_satisfied")
    skill_name = str(
        (set_body if args.set_builtin else default_body).get("id")
        or ("set-builtin" if args.set_builtin else "default-compile")
    )

    if args.out:
        out_path = args.out.expanduser().resolve()
    else:
        spec = default_out(settings, args.distro, args.bug_id)
        out_path = resolve_out(settings, spec) if spec else None

    data: dict = {
        "ok": False,
        "status": "",
        "stock": not args.set_builtin,
        "set_builtin": [],
        "bug_id": args.bug_id,
        "distro": args.distro,
        "skill": skill_name,
        "poc_inference_enabled": not args.no_poc_inference and args.distro != "linux",
        "inferred_resources": [],
        "poc_configs": [],
        "missing_poc_configs": [],
    }

    if args.tree:
        tree = args.tree.resolve()
        arch = args.arch
        resolution = "cli-tree"
    else:
        tree, arch, resolution = resolve_tree(settings, args.bug_id, args.distro, args.arch)
        if tree is None:
            data.update(status="NO_TREE", arch=arch, reason=resolution)
            write_result(out_path, data)
            return 2
        if arch is None:
            data.update(status="NO_ARCH", reason="cannot read arch from tree name or .config; pass --arch")
            write_result(out_path, data)
            return 2

    log_path = (out_path.parent / "compile.log") if out_path else (tree / "compile.log")
    data.update(arch=arch, resolution=resolution, **artifacts(tree, arch, log_path))

    # Explicit --set-builtin path (e.g., invoked by Module 2 QEMU skill last-resort driver rebuild)
    if args.set_builtin:
        symbols = [kconfig_name(s) for s in args.set_builtin]
        data["set_builtin"] = symbols
        if not (tree / ".config").exists():
            data.update(status="NO_CONFIG", reason="set-builtin needs an existing tree .config; run default compile first")
            write_result(out_path, data)
            return 2
        if args.dry_run:
            data.update(ok=True, status="WOULD_SET_BUILTIN")
            write_result(out_path, data)
            return 0
        try:
            targets = list(kb.build_settings_for_arch(arch)["targets"])
            rc = kb.compile_tree(tree, args.jobs, targets, arch=arch, enable=symbols, log_path=log_path)
        except Exception as exc:  # noqa: BLE001
            data.update(status="FAIL", reason=str(exc), **artifacts(tree, arch, log_path))
            write_result(out_path, data)
            return 1
        data.update(**artifacts(tree, arch, log_path))
        if rc == 0 and data["built"]:
            data.update(ok=True, status="OK")
            write_result(out_path, data)
            return 0
        data.update(
            ok=False,
            status="FAIL",
            reason=kb.compile_failure_reason(log_path, f"set-builtin rebuild failed (exit {rc})"),
        )
        write_result(out_path, data)
        return 1

    if not (tree / ".config").exists():
        data.update(status="NO_CONFIG", reason="tree has no .config to compile against")
        write_result(out_path, data)
        return 2

    # Step 1(b): Online PoC Requirement Inference (unless --no-poc-inference or upstream linux)
    poc_enable: List[str] = []
    missing_poc: List[str] = []
    if not args.no_poc_inference and args.distro != "linux":
        poc_c, syz_f = resolve_candidate_poc(args.poc, settings["assets_root"], args.bug_id)
        if args.syz is not None and args.syz.expanduser().is_file():
            syz_f = args.syz.expanduser().resolve()
        mapping_file = (args.mapping.expanduser().resolve() if args.mapping else settings["mapping_path"])
        if poc_c is not None and mapping_file.is_file():
            inf = infer_poc_requirements(
                poc_path=poc_c,
                syz_path=syz_f,
                mapping_path=mapping_file,
                syzlang_dir=settings["syzlang_dir"],
                kernel_tree=tree,
            )
            poc_enable = list(inf["enable_configs"])
            missing_poc = list(inf["missing_configs"])
            data["poc_used"] = inf["poc"]
            data["inferred_resources"] = inf["resources"]
            data["poc_configs"] = poc_enable
            data["missing_poc_configs"] = missing_poc
            data["stock"] = data["stock"] and not bool(poc_enable)
            if out_path is not None:
                req_out = out_path.parent / "poc_requirements.json"
                req_out.parent.mkdir(parents=True, exist_ok=True)
                req_out.write_text(json.dumps(inf, indent=2) + "\n", encoding="utf-8")

    combined_enable: List[str] = list(base_enable)
    for sym in poc_enable:
        if sym not in combined_enable:
            combined_enable.append(sym)

    builtin_y, _ = parse_dot_config(tree / ".config")
    missing_base = [sym for sym in base_enable if sym not in builtin_y]
    configs_satisfied = (not missing_poc) and (not missing_base)

    if skip_mode in ("built", "built_and_configs_satisfied") and data["built"] and not args.force:
        if skip_mode == "built" or configs_satisfied:
            data.update(ok=True, status="SKIP_BUILT", rebuilt=False)
            write_result(out_path, data)
            return 0

    if args.dry_run:
        data.update(ok=True, status="WOULD_BUILD", enable_configs=combined_enable, rebuilt=True)
        write_result(out_path, data)
        return 0

    # Step 1(c): Online Downstream Kernel Compilation
    try:
        targets = list(kb.build_settings_for_arch(arch)["targets"])
        rc = kb.compile_tree(
            tree,
            args.jobs,
            targets,
            arch=arch,
            enable=combined_enable,
            disable=disable,
            log_path=log_path,
        )
    except Exception as exc:  # noqa: BLE001
        data.update(status="FAIL", reason=str(exc), **artifacts(tree, arch, log_path))
        write_result(out_path, data)
        return 1

    post_builtin_y, _ = parse_dot_config(tree / ".config")
    newly_enabled = [sym for sym in combined_enable if sym not in builtin_y and sym in post_builtin_y]
    data.update(**artifacts(tree, arch, log_path), newly_enabled_configs=newly_enabled, rebuilt=True)
    if rc == 0 and data["built"]:
        data.update(ok=True, status="OK")
        write_result(out_path, data)
        return 0
    data.update(
        ok=False,
        status="FAIL",
        reason=kb.compile_failure_reason(log_path, f"build failed (exit {rc})"),
    )
    write_result(out_path, data)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
