#!/usr/bin/env python3
"""Module 2 QEMU boot mechanics for one guest (Paper Sec. 4.3).

Given a machine config (from upstream QEMU settings, defaults/linux-<arch>.yaml,
or a Refine Agent refined runner_config.json) plus a compiled kernel image from
Module 1, boots one QEMU guest and reports whether it mounted root and reached SSH.
"""
from __future__ import annotations

import json
import os
import shlex
import signal
import socket
import stat
import subprocess
import time
from pathlib import Path

ARCH_QEMU = {
    "amd64": "qemu-system-x86_64",
    "arm64": "qemu-system-aarch64",
}


def append_log(path: Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(message.rstrip() + "\n")


def read_text_safe(path: Path) -> str:
    return path.read_text(errors="replace") if path.exists() else ""


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def kvm_available() -> bool:
    return Path("/dev/kvm").exists() and os.access("/dev/kvm", os.R_OK | os.W_OK)


def detect_image_format(image: Path) -> str:
    try:
        proc = subprocess.run(
            ["qemu-img", "info", "--output=json", str(image)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            fmt = json.loads(proc.stdout).get("format")
            if isinstance(fmt, str) and fmt:
                return fmt
    except Exception:
        pass
    return "qcow2" if image.suffix == ".qcow2" else "raw"


def run_logged(cmd: list[str], log: Path, *, timeout: int | None = None) -> int:
    append_log(log, "$ " + " ".join(shlex.quote(x) for x in cmd))
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout)
    if proc.stdout:
        append_log(log, proc.stdout)
    append_log(log, f"[returncode] {proc.returncode}")
    return proc.returncode


def make_overlay(base_image: Path, overlay: Path, log: Path) -> None:
    """Create a fresh qcow2 overlay backed by the read-only base rootfs."""
    overlay.parent.mkdir(parents=True, exist_ok=True)
    if overlay.exists():
        overlay.unlink()
    base_format = detect_image_format(base_image)
    rc = run_logged(
        ["qemu-img", "create", "-f", "qcow2", "-F", base_format, "-b", str(base_image), str(overlay)],
        log,
        timeout=900,
    )
    if rc != 0:
        raise RuntimeError(f"qemu-img create overlay failed (exit {rc})")


def _cpio_name(name: str) -> bytes:
    return name.encode() + b"\0"


def _pad4(data: bytes) -> bytes:
    return data + (b"\0" * ((4 - len(data) % 4) % 4))


def _cpio_entry(name: str, data: bytes, mode: int, mtime: int, *, rdevmajor: int = 0, rdevminor: int = 0) -> bytes:
    namesize = len(_cpio_name(name))
    fields = [
        "070701",
        f"{0:08x}",
        f"{mode:08x}",
        f"{0:08x}",
        f"{0:08x}",
        f"{1:08x}",
        f"{mtime:08x}",
        f"{len(data):08x}",
        f"{0:08x}",
        f"{0:08x}",
        f"{rdevmajor:08x}",
        f"{rdevminor:08x}",
        f"{namesize:08x}",
        f"{0:08x}",
    ]
    header = "".join(fields).encode()
    return _pad4(header + _cpio_name(name)) + _pad4(data)


def write_boot_dev_initramfs(dest: Path) -> None:
    """Write a minimal initramfs providing /dev/console."""
    mtime = int(time.time())
    entries = [
        _cpio_entry(".", b"", stat.S_IFDIR | 0o755, mtime),
        _cpio_entry("dev", b"", stat.S_IFDIR | 0o755, mtime),
        _cpio_entry("dev/console", b"", stat.S_IFCHR | 0o600, mtime, rdevmajor=5, rdevminor=1),
        _cpio_entry("root", b"", stat.S_IFDIR | 0o700, mtime),
        _cpio_entry("TRAILER!!!", b"", 0, mtime),
    ]
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"".join(entries))


def ssh_base(sshkey: Path, port: int, user: str = "root") -> list[str]:
    return [
        "ssh",
        "-i",
        str(sshkey),
        "-p",
        str(port),
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=60",
        f"{user}@127.0.0.1",
    ]


def qemu_hostfwd_conflict(text: str) -> bool:
    return "Could not set up host forwarding" in text or "Address already in use" in text


def root_device_failure(text: str) -> bool:
    return (
        "VFS: Cannot open root device" in text
        or "Unable to mount root fs" in text
        or "Waiting for root device" in text
    )


def root_mounted(text: str) -> bool:
    return any(m in text for m in ("VFS: Mounted root", "Run /sbin/init", "systemd[1]:"))


def ensure_diagnostic_cmdline(tokens: list[str], arch: str) -> list[str]:
    """Ensure Paper Sec. 4.3 diagnostic boot tokens are present in -append."""
    out = list(tokens)
    joined = " ".join(out)
    if arch == "amd64" and "earlyprintk=" not in joined:
        out.insert(0, "earlyprintk=serial")
    if "console=" not in joined:
        out.append("console=ttyAMA0" if arch == "arm64" else "console=ttyS0")
    if "systemd.show_status=" not in joined:
        out.append("systemd.show_status=1")
    if "systemd.log_target=" not in joined:
        out.append("systemd.log_target=console")
    return out


def build_qemu_command(
    machine: dict,
    *,
    arch: str,
    kernel: Path,
    overlay: Path,
    initrd: Path | None,
    ssh_port: int,
) -> list[str]:
    """Render QEMU argv from the machine config."""
    vm = machine.get("vm") or {}
    qemu = vm.get("qemu") or ARCH_QEMU.get(arch, "qemu-system-x86_64")
    mem = str(vm.get("mem") or 2048)
    cpu = str(vm.get("cpu") or 2)

    cmd: list[str] = [qemu]
    if arch == "arm64":
        cmd += ["-machine", vm.get("machine") or "virt,virtualization=on,gic-version=max"]
        cmd += ["-cpu", vm.get("cpu_model") or "cortex-a57"]
    else:
        if vm.get("machine"):
            cmd += ["-machine", str(vm["machine"])]
        use_kvm = vm.get("kvm", "host_if_available") not in ("never", False, "off", "false") and kvm_available()
        if use_kvm:
            cpu_spec = vm.get("cpu_model") or "host,migratable=off"
            extra = vm.get("cpu_flags")
            if extra:
                cpu_spec = f"{cpu_spec},{str(extra).lstrip(',')}"
            cmd += ["-enable-kvm", "-cpu", cpu_spec]
        elif vm.get("cpu_model"):
            cmd += ["-cpu", str(vm["cpu_model"])]

    cmd += ["-m", mem, "-smp", cpu]

    for flag in machine.get("qemu_flags") or []:
        cmd += shlex.split(flag)
    for dev in machine.get("extra_devices") or []:
        cmd += ["-device", dev]

    cmd += ["-kernel", str(kernel)]
    if initrd is not None:
        cmd += ["-initrd", str(initrd)]
    cmdline_tokens = ensure_diagnostic_cmdline(list(machine.get("cmdline") or []), arch)
    cmd += ["-append", " ".join(cmdline_tokens)]

    block = vm.get("block_device") or ("virtio-blk-pci" if arch == "arm64" else "ide")
    if block == "virtio-blk-pci":
        cmd += [
            "-drive",
            f"file={overlay},format=qcow2,if=none,id=hd0,cache=unsafe",
            "-device",
            "virtio-blk-pci,drive=hd0",
        ]
    elif block == "ahci":
        cmd += [
            "-drive",
            f"file={overlay},format=qcow2,if=none,id=hd0,cache=writeback",
            "-device",
            "ahci,id=ahci0",
            "-device",
            "ide-hd,drive=hd0,bus=ahci0.0",
        ]
    else:
        cmd += ["-drive", f"file={overlay},format=qcow2,if=ide,cache=writeback"]

    net = vm.get("net_device") or ("virtio-net-pci,netdev=net0" if arch == "arm64" else "e1000,netdev=net0")
    cmd += [
        "-netdev",
        f"user,id=net0,hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
        "-device",
        net,
    ]
    return cmd


def wait_for_ssh(proc: subprocess.Popen, ssh: list[str], log: Path, console: Path, timeout: int) -> bool:
    deadline = time.time() + timeout
    last_note = 0.0
    while time.time() < deadline:
        if proc.poll() is not None:
            append_log(log, f"qemu exited while waiting for SSH: {proc.returncode}")
            return False
        text = read_text_safe(console)
        if root_device_failure(text) and not root_mounted(text):
            append_log(log, "console shows a root-device failure; stopping SSH wait")
            return False
        try:
            test = subprocess.run(
                ssh + ["true"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=45,
            )
        except subprocess.TimeoutExpired:
            test = subprocess.CompletedProcess(ssh, 255, "ssh probe timed out after 45s")
        if test.returncode == 0:
            append_log(log, "SSH is ready")
            return True
        now = time.time()
        if now - last_note > 15:
            append_log(log, "waiting for SSH: " + (test.stdout or "").strip())
            last_note = now
        time.sleep(2)
    append_log(log, f"SSH not ready after {timeout}s; console={console}")
    return False


def ssh_wait_budget(arch: str, timeout: int) -> int:
    base = min(2400, max(60, timeout))
    return max(base, min(2400, timeout + 240)) if arch == "arm64" else base


def terminate_qemu(proc: subprocess.Popen, log: Path) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception as exc:
            append_log(log, f"failed to kill qemu process group: {exc!r}")
