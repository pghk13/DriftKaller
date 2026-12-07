#!/usr/bin/env python3
"""Module 2(a): Single QEMU boot execution for a compiled kernel (Paper Sec. 4.3).

Reads Module 1's compile hand-off (`module1/runs/<distro>/<bug-id>/compile.json`),
loads the upstream QEMU settings (when present in `dataset/assets/<bug-id>/inputs/qemu_settings.json`)
merged onto the arch skeleton or an explicit `--config` machine from the Refine Agent,
boots one QEMU guest, and records boot logs (`console.log`, `run.log`) plus `result.json`
under `module2/runs/<distro>/<bug-id>/`.
"""
from __future__ import annotations

import argparse
import copy
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
MODULE2_ROOT = TOOLS.parent
REPO_ROOT = MODULE2_ROOT.parent
MODULE1_RUNS = REPO_ROOT / "module1" / "runs"
ASSETS_ROOT = REPO_ROOT / "dataset" / "assets"
DEFAULTS_DIR = MODULE2_ROOT / "references" / "qemu-boot-exp" / "defaults"
RUNS_DIR = MODULE2_ROOT / "runs"

sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(TOOLS))
import qemu_boot as qb  # noqa: E402
import yaml_compat  # noqa: E402


def load_yaml(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"missing file: {path}")
    data = yaml_compat.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"invalid YAML mapping: {path}")
    return data


def load_json(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"missing file: {path}")
    return json.loads(path.read_text())


def resolve_under(base: Path, spec: str) -> Path:
    p = Path(spec).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def case_dir(distro: str, bug_id: str) -> Path:
    return RUNS_DIR / distro / bug_id


def default_compile_json(distro: str, bug_id: str) -> Path:
    return MODULE1_RUNS / distro / bug_id / "compile.json"


def next_attempt_dir(case: Path) -> Path:
    qemu_dir = case / "qemu"
    existing = sorted(p.name for p in qemu_dir.glob("attempt-*") if p.is_dir()) if qemu_dir.exists() else []
    nums = [int(n.rsplit("-", 1)[-1]) for n in existing if n.rsplit("-", 1)[-1].isdigit()]
    idx = (max(nums) + 1) if nums else 0
    d = qemu_dir / f"attempt-{idx:02d}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def apply_upstream_qemu_overlay(base_machine: dict, bug_id: str) -> dict:
    """Overlay upstream syzbot QEMU settings (if recorded) onto the arch default skeleton."""
    up_path = ASSETS_ROOT / bug_id / "inputs" / "qemu_settings.json"
    if not up_path.is_file():
        return base_machine
    try:
        up = json.loads(up_path.read_text())
    except (OSError, json.JSONDecodeError):
        return base_machine
    if not isinstance(up, dict) or not up.get("raw_command"):
        return base_machine

    merged = copy.deepcopy(base_machine)
    vm = merged.setdefault("vm", {})
    if up.get("machine"):
        vm["machine"] = str(up["machine"])
    if isinstance(up.get("mem"), int) and up["mem"] >= 512:
        vm["mem"] = up["mem"]
    if isinstance(up.get("cpu"), int) and up["cpu"] >= 1:
        vm["cpu"] = up["cpu"]
    extra = list(merged.get("extra_devices") or [])
    for dev in up.get("extra_devices") or []:
        # Skip NIC devices since build_qemu_command manages net0 explicitly
        if "netdev=" in dev or dev.startswith(("e1000", "virtio-net")):
            continue
        if dev not in extra:
            extra.append(dev)
    merged["extra_devices"] = extra
    cmdline = list(merged.get("cmdline") or [])
    for tok in up.get("cmdline") or []:
        key = tok.split("=", 1)[0]
        if any(existing.split("=", 1)[0] == key for existing in cmdline):
            continue
        cmdline.append(tok)
    merged["cmdline"] = cmdline
    return merged


def load_machine(config: Path | None, arch: str, bug_id: str = "", use_upstream: bool = True) -> dict:
    if config is not None:
        raw = load_json(config) if config.suffix == ".json" else load_yaml(config)
        return raw.get("machine") if isinstance(raw.get("machine"), dict) else raw
    default = DEFAULTS_DIR / f"linux-{arch}.yaml"
    machine = load_yaml(default)
    if use_upstream and bug_id:
        machine = apply_upstream_qemu_overlay(machine, bug_id)
    return machine


def failure_hint(ssh_ready: bool, console_text: str) -> str | None:
    if ssh_ready:
        return None
    if qb.root_mounted(console_text) and not qb.root_device_failure(console_text):
        return "QEMU_SSH"
    return "QEMU_BOOT"


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--distro", required=True)
    ap.add_argument("--bug-id", required=True)
    ap.add_argument("--arch", choices=sorted(qb.ARCH_QEMU), help="Override arch (default: from compile.json).")
    ap.add_argument(
        "--compile-json",
        type=Path,
        help="Hand-off from Module 1 compile.py (default: module1/runs/<distro>/<bug-id>/compile.json).",
    )
    ap.add_argument(
        "--config",
        type=Path,
        help="Boot this machine (a refined runner_config.json) instead of initial upstream/default settings.",
    )
    ap.add_argument(
        "--no-upstream-settings",
        action="store_true",
        help="Ignore inputs/qemu_settings.json and start directly from defaults/linux-<arch>.yaml.",
    )
    ap.add_argument("--timeout", type=int, default=1200, help="SSH-ready budget in seconds.")
    ap.add_argument("--dry-run", action="store_true", help="Materialise runner_config.json and print QEMU argv; do not boot.")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    case = case_dir(args.distro, args.bug_id)

    cj_path = args.compile_json.resolve() if args.compile_json else default_compile_json(args.distro, args.bug_id)
    compile_json = load_json(cj_path)
    arch = args.arch or compile_json.get("arch")

    result: dict = {
        "ok": False,
        "ssh_ready": False,
        "boot_ok": False,
        "bug_id": args.bug_id,
        "distro": args.distro,
        "arch": arch,
    }

    if arch not in qb.ARCH_QEMU:
        result.update(status="NO_ARCH", reason="compile.json has no usable arch; pass --arch")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2

    kernel = compile_json.get("image")
    if not compile_json.get("built") or not kernel or not Path(kernel).exists():
        result.update(status="NO_IMAGE", reason=f"no built kernel image in {cj_path}; run module1/tools/compile.py first")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2
    kernel = Path(kernel)
    vmlinux = compile_json.get("vmlinux")
    kernel_obj = compile_json.get("tree")
    kernel_config = compile_json.get("config")

    machine = load_machine(args.config, arch, bug_id=args.bug_id, use_upstream=not args.no_upstream_settings)
    img_spec = machine.get("image") or {}
    try:
        rootfs = resolve_under(MODULE2_ROOT, img_spec["file"])
        sshkey = resolve_under(MODULE2_ROOT, img_spec["sshkey"])
    except KeyError:
        result.update(status="NO_IMAGE", reason="machine config has no image.file / image.sshkey")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2
    if not rootfs.exists() and not args.dry_run:
        result.update(status="NO_ROOTFS", reason=f"rootfs disk missing: {rootfs}")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2
    if not sshkey.exists() and not args.dry_run:
        result.update(status="NO_ROOTFS", reason=f"ssh key missing: {sshkey}")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2

    attempt = next_attempt_dir(case)
    console = attempt / "console.log"
    log = attempt / "run.log"
    overlay = attempt / "rootfs-overlay.qcow2"

    initrd: Path | None = None
    if machine.get("initrd"):
        spec = Path(str(machine["initrd"]))
        initrd = spec if spec.is_file() else (attempt / "boot-dev.cpio")

    runner_config = {
        "machine": machine,
        "arch": arch,
        "target": f"linux/{arch}",
        "bug_id": args.bug_id,
        "distro": args.distro,
        "kernel": str(kernel),
        "vmlinux": vmlinux,
        "kernel_obj": kernel_obj,
        "kernel_config": kernel_config,
        "rootfs": str(rootfs),
        "sshkey": str(sshkey),
        "overlay": str(overlay),
        "initrd": str(initrd) if initrd else None,
    }
    write_json(attempt / "runner_config.json", runner_config)
    if args.config is not None and args.config.name.startswith("repair-"):
        src = args.config.resolve()
        dest = (attempt / args.config.name).resolve()
        if src.is_file() and src != dest:
            shutil.copy2(src, dest)

    ssh_port = qb.find_free_port()
    if args.dry_run:
        cmd = qb.build_qemu_command(machine, arch=arch, kernel=kernel, overlay=overlay, initrd=initrd, ssh_port=ssh_port)
        result.update(
            status="WOULD_BOOT",
            attempt=str(attempt),
            runner_config=str(attempt / "runner_config.json"),
            qemu_command=cmd,
            ssh_port=ssh_port,
        )
        write_json(case / "result.json", result)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0

    started = time.time()
    qb.append_log(log, f"bug_id={args.bug_id} distro={args.distro} arch={arch}")
    qb.append_log(log, f"kernel={kernel}")
    qb.append_log(log, f"rootfs={rootfs} sshkey={sshkey}")

    ssh_ready = False
    qemu_cmd: list[str] = []
    proc: subprocess.Popen | None = None
    try:
        qb.make_overlay(rootfs, overlay, log)
        if initrd is not None and not initrd.is_file():
            qb.write_boot_dev_initramfs(initrd)

        for hostfwd_retry in range(3):
            qemu_cmd = qb.build_qemu_command(
                machine,
                arch=arch,
                kernel=kernel,
                overlay=overlay,
                initrd=initrd,
                ssh_port=ssh_port,
            )
            qb.append_log(log, f"[boot] ssh_port={ssh_port}")
            qb.append_log(log, "$ " + " ".join(qemu_cmd))
            with console.open("w", encoding="utf-8") as console_f:
                proc = subprocess.Popen(
                    qemu_cmd,
                    stdout=console_f,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    text=True,
                )
                ssh = qb.ssh_base(sshkey, ssh_port)
                ssh_ready = qb.wait_for_ssh(proc, ssh, log, console, qb.ssh_wait_budget(arch, args.timeout))
            if proc is not None and proc.poll() is None:
                qb.terminate_qemu(proc, log)
            if ssh_ready:
                break
            if qb.qemu_hostfwd_conflict(qb.read_text_safe(console)) and hostfwd_retry < 2:
                ssh_port = qb.find_free_port()
                qb.append_log(log, f"hostfwd conflict; retrying on port {ssh_port}")
                continue
            break
    except Exception as exc:  # noqa: BLE001
        qb.append_log(log, f"boot error: {exc!r}")
        result.update(status="FAIL", reason=str(exc))
    finally:
        if proc is not None:
            qb.terminate_qemu(proc, log)

    console_text = qb.read_text_safe(console)
    boot_ok = ssh_ready or qb.root_mounted(console_text)
    result.update(
        ok=ssh_ready,
        ssh_ready=ssh_ready,
        boot_ok=boot_ok,
        status=result.get("status") or ("SSH_READY" if ssh_ready else "NO_SSH"),
        attempt=str(attempt),
        ssh_port=ssh_port,
        kernel=str(kernel),
        vmlinux=vmlinux,
        kernel_config=kernel_config,
        rootfs=str(rootfs),
        overlay=str(overlay),
        sshkey=str(sshkey),
        failure_type_hint=failure_hint(ssh_ready, console_text),
        console_log=str(console),
        run_log=str(log),
        runner_config=str(attempt / "runner_config.json"),
        qemu_command=qemu_cmd,
        duration_sec=round(time.time() - started, 3),
    )
    write_json(case / "result.json", result)
    write_json(attempt / "result.json", result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if ssh_ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
