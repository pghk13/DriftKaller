#!/usr/bin/env python3
"""Self-contained kernel build mechanics.

Copied and trimmed from a downstream batch compiler so this directory has no
dependency on any other project. It only touches the kernel tree it is given.

Policy (which CONFIGs to force) is passed in by the caller; this module owns the
mechanics only: read arch from a tree, reuse its .config, force the caller's
symbols, run make, and report a failure reason.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Sequence


# arch -> make ARCH, cross compiler prefix, make targets, boot image path.
# Only 64-bit amd64 and arm64 are supported.
ARCH_BUILD: dict[str, dict] = {
    "amd64": {"make_arch": None, "cross_compile": None, "targets": ["bzImage", "vmlinux"], "image": Path("arch/x86/boot/bzImage")},
    "arm64": {"make_arch": "arm64", "cross_compile": "aarch64-linux-gnu-", "targets": ["Image", "vmlinux"], "image": Path("arch/arm64/boot/Image")},
}

SUPPORTED_IMAGES = (
    Path("arch/x86/boot/bzImage"),
    Path("arch/arm64/boot/Image"),
)


def is_kernel_tree(path: Path) -> bool:
    return (path / "Makefile").exists() and (path / "arch").is_dir()


def built_image(tree: Path, arch: str | None = None) -> Path | None:
    if arch in ARCH_BUILD:
        candidate = tree / ARCH_BUILD[arch]["image"]
        return candidate if candidate.exists() and candidate.stat().st_size > 0 else None
    for rel in SUPPORTED_IMAGES:
        candidate = tree / rel
        if candidate.exists() and candidate.stat().st_size > 0:
            return candidate
    return None


def is_built(tree: Path, arch: str | None = None) -> bool:
    vmlinux = tree / "vmlinux"
    return vmlinux.exists() and vmlinux.stat().st_size > 0 and built_image(tree, arch) is not None


def arch_from_tree_config(tree: Path) -> str | None:
    """Read the arch (amd64/arm64) from the tree's own .config."""
    config = tree / ".config"
    if not config.exists():
        return None
    text = config.read_text(errors="replace")
    if "CONFIG_ARM64=y" in text:
        return "arm64"
    if "CONFIG_X86_64=y" in text:
        return "amd64"
    return None


def build_settings_for_arch(arch: str) -> dict:
    if arch not in ARCH_BUILD:
        known = ", ".join(sorted(ARCH_BUILD))
        raise ValueError(f"unsupported arch {arch!r}; known: {known}")
    settings = dict(ARCH_BUILD[arch])
    cross = settings.get("cross_compile")
    if cross and shutil.which(str(cross) + "gcc") is None:
        raise FileNotFoundError(f"missing cross compiler: {cross}gcc")
    return settings


def make_env(arch: str) -> dict[str, str]:
    settings = build_settings_for_arch(arch)
    env = os.environ.copy()
    # gen_init_cpio rejects negative timestamps; keep a fixed positive one.
    env.setdefault("KBUILD_BUILD_TIMESTAMP", "1970-01-02")
    if settings.get("make_arch"):
        env["ARCH"] = str(settings["make_arch"])
    if settings.get("cross_compile"):
        env["CROSS_COMPILE"] = str(settings["cross_compile"])
    return env


def run_logged(tree: Path, cmd: list[str], log, *, env: dict[str, str]) -> int:
    log.write("\n$ " + " ".join(cmd) + "\n")
    log.flush()
    proc = subprocess.Popen(cmd, cwd=tree, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    assert proc.stdout is not None
    for line in proc.stdout:
        log.write(line)
        log.flush()
    return proc.wait()


def _compile_log_text(log_path: Path) -> str:
    return log_path.read_text(errors="replace") if log_path.exists() else ""


def _werror_warning_classes(text: str) -> list[str]:
    classes: list[str] = []
    seen: set[str] = set()
    for match in re.findall(r"\[-Werror=([^\]]+)\]", text):
        cls = match.rstrip("=")
        if cls and cls not in seen:
            seen.add(cls)
            classes.append(cls)
    return classes


def _werror_retry_flags(log_path: Path, suppressed: list[str]) -> list[str]:
    text = _compile_log_text(log_path)
    if "all warnings being treated as errors" not in text and "-Werror=" not in text:
        return []
    return [cls for cls in _werror_warning_classes(text) if cls not in suppressed]


def compile_failure_reason(log_path: Path, default: str = "compile failed") -> str:
    text = _compile_log_text(log_path)
    if not text:
        return default
    werror = _werror_warning_classes(text)
    if werror:
        return "build failed with GCC warnings promoted to errors: " + ", ".join(werror[:6])
    for line in reversed(text.splitlines()):
        if any(p in line for p in ("fatal error:", " error:", "undefined reference", "No such file or directory", "failed:", " Error 2", " Error 1")):
            return " ".join(line.split())[:300]
    return default


def _apply_symbol(tree: Path, action: str, opt: str, log, env: dict[str, str]) -> None:
    if not (tree / "scripts" / "config").exists():
        return
    rc = run_logged(tree, ["./scripts/config", action, opt], log, env=env)
    if rc != 0:
        log.write(f"scripts/config {action} {opt} failed: {rc}\n")


def compile_tree(
    tree: Path,
    jobs: int,
    targets: list[str],
    *,
    arch: str,
    enable: Sequence[str] = (),
    disable: Sequence[str] = (),
    log_path: Path | None = None,
) -> int:
    """Build one kernel tree. Writes the caller's log_path (default <tree>/compile.log).
    Returns make rc.

    Reuses the tree's own .config (the distro default) and only forces the
    caller's symbols on/off. It never sources a config from anywhere else; if the
    base config needs changing, edit .config or pass it via enable/disable.
    """
    log_path = log_path or (tree / "compile.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = make_env(arch)
    with log_path.open("w", buffering=1) as log:
        log.write(f"tree: {tree}\narch: {arch}\njobs: {jobs}\ntargets: {' '.join(targets)}\n")
        log.write(f"force enable: {' '.join(enable) or '-'}\nforce disable: {' '.join(disable) or '-'}\n")

        if not (tree / ".config").exists():
            log.write("no .config in tree; nothing to compile against\n")
            return 1

        for opt in enable:
            _apply_symbol(tree, "--enable", opt, log, env)
        for opt in disable:
            _apply_symbol(tree, "--disable", opt, log, env)

        rc = run_logged(tree, ["make", "olddefconfig"], log, env=env)
        if rc != 0:
            log.write(f"make olddefconfig failed: {rc}\n")
            return rc

        rc = run_logged(tree, ["make", f"-j{jobs}", *targets], log, env=env)
        suppressed: list[str] = []
        while rc != 0:
            retry = _werror_retry_flags(log_path, suppressed)
            if not retry:
                break
            suppressed.extend(retry)
            flags = " ".join(f"-Wno-error={cls}" for cls in suppressed)
            log.write(f"retrying with HOSTCFLAGS/EXTRA_CFLAGS={flags}\n")
            rc = run_logged(tree, ["make", f"-j{jobs}", f"HOSTCFLAGS={flags}", f"EXTRA_CFLAGS={flags}", *targets], log, env=env)
        if rc != 0:
            log.write(f"make {' '.join(targets)} failed: {rc}\n")
            return rc

        log.write(f"built vmlinux: {(tree / 'vmlinux').exists()}\nbuilt image: {built_image(tree, arch)}\n")
        return 0
