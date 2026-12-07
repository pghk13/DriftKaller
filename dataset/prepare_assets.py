#!/usr/bin/env python3
"""Download syzbot PoC assets into dataset/assets.

Writes repro.c, repro.syz, the reference crash, the upstream kernel config,
and fix.diff. If the page has no C repro, convert repro.syz with syz-prog2c.
Does not download disk images, vmlinux, or boot images.

    python3 prepare_assets.py
    python3 prepare_assets.py --bug-id <20-hex>
    python3 prepare_assets.py --delay 5
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from html import unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

DATASET = Path(__file__).resolve().parent
DEFAULT_DATASET = DATASET / "dataset.json"
DEFAULT_ROOT = DATASET / "assets"
SYZBOT_URL = "https://syzkaller.appspot.com/bug?extid={bug_id}"

FILES = {
    "kernel.config": r'href="([^"]*tag=KernelConfig[^"]*)"',
    "repro.c": r'href="([^"]*tag=ReproC[^"]*)"',
    "repro.syz": r'href="([^"]*tag=ReproSyz[^"]*)"',
    "console.log.reference": r'href="([^"]*tag=CrashLog[^"]*)"',
    "report.reference": r'href="([^"]*tag=CrashReport[^"]*)"',
}
DEFAULT_PROG2C = DATASET.parent / "syzkaller" / "bin" / "syz-prog2c"
SYZ_FEATURES = {
    "tun": "tun",
    "netdev": "net_dev",
    "resetnet": "net_reset",
    "cgroups": "cgroups",
    "binfmt_misc": "binfmt_misc",
    "close_fds": "close_fds",
    "usb": "usb",
    "vhci": "vhci",
    "ieee802154": "ieee802154",
    "sysctl": "sysctl",
    "wifi": "wifi",
    "swap": "swap",
    "devlink_pci": "devlink_pci",
    "nic_vf": "nic_vf",
}
KERNEL_IMAGE = r'href="([^"]*(?:bzImage|Image)-[^"]*(?:\.xz|\.gz\.xz))"'


def retry_delay(attempt: int, headers) -> float:
    if headers is not None:
        raw = getattr(headers, "get", lambda _name: None)("Retry-After")
        if raw:
            try:
                return float(raw)
            except ValueError:
                pass
    return min(10.0 * (2 ** attempt), 160.0)


def urlopen_retry(url: str, *, attempts: int = 5):
    last = None
    for attempt in range(attempts):
        try:
            return urlopen(url)
        except HTTPError as exc:
            last = exc
            if exc.code != 429 and exc.code < 500:
                raise
            if attempt == attempts - 1:
                raise
            time.sleep(retry_delay(attempt, exc.headers))
        except URLError as exc:
            last = exc
            if attempt == attempts - 1:
                raise
            time.sleep(retry_delay(attempt, None))
    raise last


def fetch_text(url: str) -> str:
    with urlopen_retry(url) as resp:
        return resp.read().decode("utf-8", errors="replace")


def absolute(url: str) -> str:
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return "https://syzkaller.appspot.com" + url


def bug_id_from_url(url: str) -> str:
    query = parse_qs(urlparse(url).query)
    extid = query.get("extid", [None])[0] or query.get("id", [None])[0]
    if not extid:
        raise ValueError(f"syzbot URL missing extid=: {url}")
    return extid


def title_of(html: str) -> str | None:
    match = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    if not match:
        return None
    title = re.sub(r"\s+", " ", unescape(match.group(1))).strip()
    return title.replace("syzkaller bug: ", "")


def arch_of(html: str) -> str | None:
    match = re.search(KERNEL_IMAGE, html, re.I)
    if match:
        url = unescape(match.group(1))
        if "bzImage-" in url:
            return "amd64"
        if "Image-" in url:
            return "arm64"
    manager = re.search(
        r"ci-[a-z0-9_-]+(?:arm64|amd64|386|riscv64|s390x|arm)[a-z0-9_-]*",
        html,
        re.I,
    )
    if not manager:
        return None
    name = manager.group(0)
    for arch in ("arm64", "amd64", "386", "riscv64", "s390x", "arm"):
        if arch in name:
            return arch
    return None


def download(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 0:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.unlink(missing_ok=True)
    try:
        with urlopen_retry(url) as src, tmp.open("wb") as out:
            shutil.copyfileobj(src, out)
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def bug_ids_from_dataset(path: Path) -> list[str]:
    data = json.loads(path.read_text())
    bugs = data.get("bug_id")
    if not isinstance(bugs, dict) or not bugs:
        raise ValueError(f"{path} has no bug_id object")
    return sorted(bugs)


def fix_commit_of(dataset: Path, bug_id: str) -> str | None:
    if not dataset.is_file():
        return None
    data = json.loads(dataset.read_text())
    bugs = data.get("bug_id")
    if not isinstance(bugs, dict):
        return None
    rec = bugs.get(bug_id)
    if not isinstance(rec, dict):
        return None
    cell = rec.get("linux")
    if not isinstance(cell, dict):
        return None
    fix = cell.get("fix_commit")
    if not isinstance(fix, str) or not fix.strip():
        return None
    return fix.strip()


def syz_options(text: str) -> dict:
    for line in text.splitlines():
        raw = line.strip()
        if not raw.startswith("#"):
            continue
        body = raw[1:].strip()
        if body.startswith("{"):
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                return {}
            return parsed if isinstance(parsed, dict) else {}
    return {}


def prog2c_bin() -> Path | None:
    env = os.environ.get("SYZ_PROG2C")
    if env:
        path = Path(env)
        return path if path.is_file() else None
    if DEFAULT_PROG2C.is_file():
        return DEFAULT_PROG2C
    found = shutil.which("syz-prog2c")
    return Path(found) if found else None


def convert_syz_to_c(syz_path: Path, dest: Path, arch: str | None) -> str | None:
    """Write repro.c from repro.syz. None if syz-prog2c cannot produce it."""
    if dest.exists() and dest.stat().st_size > 0:
        return str(dest)
    tool = prog2c_bin()
    if tool is None or not syz_path.is_file():
        return None
    opts = syz_options(syz_path.read_text(errors="replace"))
    cmd = [str(tool), f"-prog={syz_path}", "-os=linux"]
    syz_arch = {"amd64": "amd64", "arm64": "arm64"}.get(arch or "")
    if syz_arch:
        cmd.append(f"-arch={syz_arch}")
    if opts.get("threaded"):
        cmd.append("-threaded")
    if opts.get("tmpdir"):
        cmd.append("-tmpdir")
    if opts.get("segv"):
        cmd.append("-segv")
    repeat = opts.get("repeat")
    if repeat is True:
        cmd.append("-repeat=0")
    elif isinstance(repeat, int) and repeat != 1:
        cmd.append(f"-repeat={repeat}")
    procs = opts.get("procs")
    if isinstance(procs, int) and procs > 0:
        cmd.append(f"-procs={procs}")
    slowdown = opts.get("slowdown")
    if isinstance(slowdown, int) and slowdown > 0:
        cmd.append(f"-slowdown={slowdown}")
    sandbox = opts.get("sandbox")
    if isinstance(sandbox, str) and sandbox:
        cmd.append(f"-sandbox={sandbox}")
    sandbox_arg = opts.get("sandbox_arg")
    if isinstance(sandbox_arg, int):
        cmd.append(f"-sandbox_arg={sandbox_arg}")
    enabled = [flag for key, flag in SYZ_FEATURES.items() if opts.get(key)]
    cmd.append("-enable=" + (",".join(enabled) if enabled else "none"))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or "int main" not in proc.stdout:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(proc.stdout)
    tmp.replace(dest)
    return str(dest)


def write_fix_diff(dataset: Path, bug_id: str, inputs: Path) -> str | None:
    """Write the upstream fix commit as inputs/fix.diff. None if it cannot be written."""
    dest = inputs / "fix.diff"
    if dest.exists() and dest.stat().st_size > 0:
        return str(dest)
    fix = fix_commit_of(dataset, bug_id)
    mirror = DATASET / "linux" / "linux.git"
    if not fix or not mirror.is_dir():
        return None
    proc = subprocess.run(
        ["git", "--git-dir", str(mirror), "show", "--pretty=medium", "--no-ext-diff", fix],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    inputs.mkdir(parents=True, exist_ok=True)
    dest.write_text(proc.stdout)
    return str(dest)


def parse_upstream_qemu_settings(html: str, console_path: Path | None, arch: str | None) -> dict:
    """Extract upstream syzbot QEMU settings when present in crash logs or bug page."""
    eff_arch = arch or "amd64"
    qemu_bin = "qemu-system-aarch64" if eff_arch == "arm64" else "qemu-system-x86_64"
    settings: dict = {
        "arch": eff_arch,
        "qemu": qemu_bin,
        "raw_command": None,
        "machine": None,
        "cpu": 2,
        "mem": 2048,
        "extra_devices": [],
        "cmdline": [],
    }
    sources = [html]
    if console_path and console_path.is_file():
        sources.insert(0, console_path.read_text(errors="replace")[:200_000])
    for text in sources:
        cmd_match = re.search(r"(qemu-system-(?:x86_64|aarch64)\s+[^\n]+)", text)
        if not cmd_match:
            continue
        raw_cmd = unescape(cmd_match.group(1)).strip()
        settings["raw_command"] = raw_cmd
        m_mach = re.search(r"-machine\s+([^\s]+)", raw_cmd)
        if m_mach:
            settings["machine"] = m_mach.group(1)
        m_mem = re.search(r"-m\s+(\d+)", raw_cmd)
        if m_mem:
            settings["mem"] = int(m_mem.group(1))
        m_smp = re.search(r"-smp\s+(\d+)", raw_cmd)
        if m_smp:
            settings["cpu"] = int(m_smp.group(1))
        devs = re.findall(r"-device\s+([^\s]+)", raw_cmd)
        if devs:
            settings["extra_devices"] = devs
        m_app = re.search(r'-append\s+"([^"]+)"|-append\s+\'([^\']+)\'', raw_cmd)
        if m_app:
            cmdline_str = m_app.group(1) or m_app.group(2) or ""
            settings["cmdline"] = [tok for tok in cmdline_str.split() if not tok.startswith("root=")]
        break
    return settings


def write_qemu_settings(html: str, inputs: Path, arch: str | None) -> str:
    dest = inputs / "qemu_settings.json"
    if dest.exists() and dest.stat().st_size > 0:
        return str(dest)
    console = inputs / "console.log.reference"
    settings = parse_upstream_qemu_settings(html, console if console.is_file() else None, arch)
    inputs.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(settings, indent=2, sort_keys=True) + "\n")
    return str(dest)


def prepare_one(url: str, root: Path, dataset: Path) -> dict:
    bug_id = bug_id_from_url(url)
    html = fetch_text(url)
    workspace = root / bug_id
    inputs = workspace / "inputs"
    saved = {}
    for name, pattern in FILES.items():
        match = re.search(pattern, html, re.I)
        if not match:
            saved[name] = None
            continue
        download(absolute(unescape(match.group(1))), inputs / name)
        saved[name] = str(inputs / name)
    c_path = inputs / "repro.c"
    if saved.get("repro.c") is None and saved.get("repro.syz"):
        converted = convert_syz_to_c(Path(saved["repro.syz"]), c_path, arch_of(html))
        saved["repro.c"] = converted
        saved["repro.c_from"] = "syz-prog2c" if converted else None
    elif saved.get("repro.c"):
        saved["repro.c_from"] = "syzbot"
    diff = write_fix_diff(dataset, bug_id, inputs)
    saved["fix.diff"] = diff
    detected_arch = arch_of(html)
    saved["qemu_settings.json"] = write_qemu_settings(html, inputs, detected_arch)
    meta = {
        "bug_url": url,
        "extid": bug_id,
        "title": title_of(html),
        "arch": detected_arch,
        "inputs": saved,
    }
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "metadata.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return {
        "bug_id": bug_id,
        "workspace": str(workspace),
        "arch": meta["arch"],
        "missing": [name for name, path in saved.items() if path is None and name != "repro.c_from"],
    }


def show_progress(index: int, total: int, bug_id: str, detail: str) -> None:
    line = f"[{index}/{total}] {bug_id}  {detail}"
    print(f"\r{line:<88}", end="", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download syzbot PoC assets. If the page has no C repro, convert repro.syz with syz-prog2c."
    )
    parser.add_argument("--bug-id", help="One 20-hex bug id. Overrides --dataset.")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="Asset root. Default: dataset/assets")
    parser.add_argument("--delay", type=float, default=2.0, help="Seconds between bugs.")
    args = parser.parse_args()

    bug_ids = [args.bug_id] if args.bug_id else bug_ids_from_dataset(args.dataset)
    total = len(bug_ids)
    ok = True
    for index, bug_id in enumerate(bug_ids, start=1):
        if index > 1 and args.delay > 0:
            time.sleep(args.delay)
        show_progress(index, total, bug_id, "fetching")
        try:
            result = prepare_one(SYZBOT_URL.format(bug_id=bug_id), args.root, args.dataset)
        except Exception as exc:
            ok = False
            print(f"\n[{index}/{total}] {bug_id}  FAILED  {exc}")
            continue
        missing = ",".join(result["missing"]) if result["missing"] else "ok"
        show_progress(index, total, bug_id, f"{result['arch'] or 'noarch'}  {missing}")
    print()
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
