#!/usr/bin/env python3
"""Ensure a downstream kernel tree has vmlinux + the arch boot image.

Self-contained: build mechanics are in the sibling kernel_build.py, tree lookup
is in config.yaml, and CONFIG policy is in the kernel-compile-exp pack. This
file only resolves the tree Module 0 already prepared and decides skip vs
build vs set-builtin. It does not look up commits or checkout source.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
import kernel_build as kb  # noqa: E402


def load_yaml(path: Path) -> dict:
    try:
        import yaml
    except ImportError as exc:
        raise SystemExit("PyYAML is required to read YAML config") from exc
    if not path.is_file():
        raise SystemExit(f"missing config: {path}")
    data = yaml.safe_load(path.read_text())
    if not isinstance(data, dict):
        raise SystemExit(f"invalid YAML mapping: {path}")
    return data


def abs_path(base: Path, spec: str) -> Path:
    path = Path(os.path.expandvars(str(spec))).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


def load_settings(config_path: Path) -> dict:
    raw = load_yaml(config_path)
    config_dir = config_path.parent
    # distros.root is relative to the module1 package (parent of tools/),
    # so ../dataset/<distro> reaches ~/skill4divergency/dataset/<distro>.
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
    path.write_text(text)


def default_out(settings: dict, distro: str, bug_id: str | None) -> Path | None:
    if not bug_id:
        return None
    return Path(str(settings["out_template"]).format(distro=distro, bug_id=bug_id))


def resolve_out(settings: dict, spec: Path) -> Path:
    return spec if spec.is_absolute() else (settings["config_dir"] / spec).resolve()


def arch_from_name(name: str) -> str | None:
    """Read a trailing _<arch> or -<arch> token from a tree directory name."""
    for sep in ("_", "-"):
        token = name.rsplit(sep, 1)[-1]
        if token in kb.ARCH_BUILD:
            return token
    return None


def resolve_tree(settings: dict, bug_id: str, distro: str, arch: str | None) -> tuple[Path | None, str | None, str]:
    """Return (tree, arch, note).

    Each bug-id maps to exactly one tree under the distro root (Module 0
    prepares dataset/<distro>/<bug_id>_<arch>). We just glob `match` under
    `root`; --arch only disambiguates a bug-id built for more than one arch.
    """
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
        return None, arch, f"no tree for distro={distro} bug_id={bug_id} under {root} (run module0/checkout.sh {distro} {bug_id} first)"
    if len(matches) > 1:
        names = ", ".join(p.name for p in matches[:4])
        return None, arch, f"multiple trees for bug_id={bug_id}; pass --arch to pick one ({names})"
    tree = matches[0]
    tree_arch = arch or arch_from_name(tree.name) or kb.arch_from_tree_config(tree)
    return tree, tree_arch, "per-bug"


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
    ap.add_argument("--bug-id", help="Identifier used to locate the tree (matches the config `match` glob).")
    ap.add_argument("--tree", type=Path, help="Compile this tree (needs --arch).")
    ap.add_argument("--arch", choices=sorted(kb.ARCH_BUILD), help="Force arch; needed to disambiguate a bug-id built for more than one arch.")
    ap.add_argument("--jobs", type=int, default=max(1, os.cpu_count() or 1))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="Rebuild even if an image exists. Do not combine with --set-builtin.")
    ap.add_argument("--set-builtin", action="append", default=[], metavar="CONFIG", help="Force this symbol =y and rebuild. Repeatable.")
    ap.add_argument("--out", type=Path, help="Write JSON here (overrides config.yaml output.json).")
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

    default_body = policy_body(settings["policy_default"])
    set_body = policy_body(settings["policy_set_builtin"])
    then = policy_then(default_body)
    enable = list(then.get("enable") or [])
    disable = list(then.get("disable") or [])
    skip_if_built = then.get("skip_if") == "built"
    skill_name = str((set_body if args.set_builtin else default_body).get("id") or ("set-builtin" if args.set_builtin else "default-compile"))

    if args.out:
        out_path = args.out.expanduser().resolve()
    else:
        spec = default_out(settings, args.distro, args.bug_id)
        out_path = resolve_out(settings, spec) if spec else None

    data = {
        "ok": False,
        "status": "",
        "stock": not args.set_builtin,
        "set_builtin": [],
        "bug_id": args.bug_id,
        "distro": args.distro,
        "skill": skill_name,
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

    if args.set_builtin:
        symbols = [kconfig_name(s) for s in args.set_builtin]
        data["set_builtin"] = symbols
        if not (tree / ".config").exists():
            data.update(status="NO_CONFIG", reason="set-builtin needs an existing tree .config; run the default compile first")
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
        data.update(ok=False, status="FAIL", reason=kb.compile_failure_reason(log_path, f"set-builtin rebuild failed (exit {rc})"))
        write_result(out_path, data)
        return 1

    if skip_if_built and data["built"] and not args.force:
        data.update(ok=True, status="SKIP_BUILT")
        write_result(out_path, data)
        return 0

    if not (tree / ".config").exists():
        data.update(status="NO_CONFIG", reason="tree has no .config to compile against")
        write_result(out_path, data)
        return 2

    if args.dry_run:
        data.update(ok=True, status="WOULD_BUILD")
        write_result(out_path, data)
        return 0

    try:
        targets = list(kb.build_settings_for_arch(arch)["targets"])
        rc = kb.compile_tree(tree, args.jobs, targets, arch=arch, enable=enable, disable=disable, log_path=log_path)
    except Exception as exc:  # noqa: BLE001
        data.update(status="FAIL", reason=str(exc), **artifacts(tree, arch, log_path))
        write_result(out_path, data)
        return 1
    data.update(**artifacts(tree, arch, log_path))
    if rc == 0 and data["built"]:
        data.update(ok=True, status="OK")
        write_result(out_path, data)
        return 0
    data.update(ok=False, status="FAIL", reason=kb.compile_failure_reason(log_path, f"build failed (exit {rc})"))
    write_result(out_path, data)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
