#!/usr/bin/env python3
"""Boot one downstream kernel in QEMU until it mounts root and accepts SSH.

Reads the compile hand-off (compile.json) for the bug-id, loads the arch default
machine from the qemu-boot-exp pack, materialises a runner_config.json, then boots
one QEMU guest and records whether SSH came up. It never uploads or runs a PoC
and never applies a repair skill — repairs are driven by editing a copy of the
runner_config.json and re-invoking with --config. Touches only this bug's run
directory and a throwaway qcow2 overlay of the arch rootfs.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
MODULE_ROOT = TOOLS.parent
DEFAULTS_DIR = MODULE_ROOT / "references" / "qemu-boot-exp" / "defaults"
RUNS_DIR = MODULE_ROOT / "runs"

sys.path.insert(0, str(TOOLS))
import qemu_boot as qb  # noqa: E402


def load_yaml(path: Path) -> dict:
    try:
        import yaml
    except ImportError as exc:
        raise SystemExit("PyYAML is required to read YAML config") from exc
    if not path.is_file():
        raise SystemExit(f"missing file: {path}")
    data = yaml.safe_load(path.read_text())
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


def next_attempt_dir(case: Path) -> Path:
    qemu_dir = case / "qemu"
    existing = sorted(p.name for p in qemu_dir.glob("attempt-*") if p.is_dir()) if qemu_dir.exists() else []
    nums = [int(n.rsplit("-", 1)[-1]) for n in existing if n.rsplit("-", 1)[-1].isdigit()]
    idx = (max(nums) + 1) if nums else 0
    d = qemu_dir / f"attempt-{idx:02d}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_machine(config: Path | None, arch: str) -> dict:
    if config is not None:
        raw = load_json(config) if config.suffix == ".json" else load_yaml(config)
        return raw.get("machine") if isinstance(raw.get("machine"), dict) else raw
    default = DEFAULTS_DIR / f"linux-{arch}.yaml"
    return load_yaml(default)


def failure_hint(ssh_ready: bool, console_text: str) -> str | None:
    if ssh_ready:
        return None
    if qb.root_mounted(console_text) and not qb.root_device_failure(console_text):
        return "QEMU_SSH"
    return "QEMU_BOOT"


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--distro", required=True)
    ap.add_argument("--bug-id", required=True)
    ap.add_argument("--arch", choices=sorted(qb.ARCH_QEMU), help="Override arch (default: from compile.json).")
    ap.add_argument("--compile-json", type=Path, help="Hand-off from the compile tool (default: <case>/compile.json).")
    ap.add_argument("--config", type=Path, help="Boot this machine (a copied+edited runner_config.json) instead of the arch default.")
    ap.add_argument("--timeout", type=int, default=1200, help="SSH-ready budget in seconds.")
    ap.add_argument("--dry-run", action="store_true", help="Materialise runner_config.json and print the QEMU argv; do not boot.")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    case = case_dir(args.distro, args.bug_id)

    cj_path = args.compile_json.resolve() if args.compile_json else (case / "compile.json")
    compile_json = load_json(cj_path)
    arch = args.arch or compile_json.get("arch")

    result = {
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
        result.update(status="NO_IMAGE", reason=f"no built kernel image in {cj_path}; run the compile tool first")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2
    kernel = Path(kernel)
    vmlinux = compile_json.get("vmlinux")
    kernel_obj = compile_json.get("tree")

    machine = load_machine(args.config, arch)
    img_spec = (machine.get("image") or {})
    try:
        rootfs = resolve_under(MODULE_ROOT, img_spec["file"])
        sshkey = resolve_under(MODULE_ROOT, img_spec["sshkey"])
    except KeyError:
        result.update(status="NO_IMAGE", reason="machine config has no image.file / image.sshkey")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2
    if not rootfs.exists():
        result.update(status="NO_ROOTFS", reason=f"rootfs disk missing: {rootfs}")
        print(json.dumps(result, indent=2, sort_keys=True))
        return 2
    if not sshkey.exists():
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
        "rootfs": str(rootfs),
        "sshkey": str(sshkey),
        "overlay": str(overlay),
        "initrd": str(initrd) if initrd else None,
    }
    write_json(attempt / "runner_config.json", runner_config)
    if args.config is not None and args.config.name.startswith("repair-"):
        src = args.config.resolve()
        dest = (attempt / args.config.name).resolve()
        if src != dest:
            shutil.copy2(src, dest)
        qemu_root = (case / "qemu").resolve()
        inside_attempt = False
        try:
            rel = src.relative_to(qemu_root)
            inside_attempt = bool(rel.parts) and rel.parts[0].startswith("attempt-")
        except ValueError:
            inside_attempt = False
        if not inside_attempt and src.is_file() and src != dest:
            src.unlink()

    ssh_port = qb.find_free_port()
    if args.dry_run:
        cmd = qb.build_qemu_command(machine, arch=arch, kernel=kernel, overlay=overlay, initrd=initrd, ssh_port=ssh_port)
        result.update(status="WOULD_BOOT", attempt=str(attempt), qemu_command=cmd, ssh_port=ssh_port)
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
            qemu_cmd = qb.build_qemu_command(machine, arch=arch, kernel=kernel, overlay=overlay, initrd=initrd, ssh_port=ssh_port)
            qb.append_log(log, f"[boot] ssh_port={ssh_port}")
            qb.append_log(log, "$ " + " ".join(qemu_cmd))
            with console.open("w") as console_f:
                proc = subprocess.Popen(
                    qemu_cmd, stdout=console_f, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True, text=True,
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
