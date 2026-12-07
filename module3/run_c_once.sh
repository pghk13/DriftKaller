#!/usr/bin/env bash
# Compile one C PoC and replay it on a fresh QEMU guest overlay from Module 2's
# Ready QEMU Environment (`module2/runs/<distro>/<bug-id>/result.json`).
#
# Supports optional function-level execution tracing via ftrace (`ENABLE_FTRACE=1`)
# for Module 3 Step (a) Replay Path Comparison and Divergence Identification.
#
# Required: BUG DISTRO POC_C
# Optional: RUN_ID OUT_DIR RUN_SECONDS ENABLE_FTRACE M2_RESULT KERNEL_OVERRIDE
#
# Writes module3/runs/<distro>/<bug-id>/<run-id>/
set -euo pipefail

BUG=${BUG:?set BUG}
DISTRO=${DISTRO:?set DISTRO}
POC_C=${POC_C:?set POC_C}
RUN_SECONDS=${RUN_SECONDS:-240}
ENABLE_FTRACE=${ENABLE_FTRACE:-0}
RUN_ID=${RUN_ID:-$(date +%Y%m%d-%H%M%S)}

MODULE3=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$MODULE3/.." && pwd)
M2_CASE=$ROOT/module2/runs/$DISTRO/$BUG
M2_RESULT=${M2_RESULT:-$M2_CASE/result.json}
KERNEL_OVERRIDE=${KERNEL_OVERRIDE:-}
OUT_DIR=${OUT_DIR:-$MODULE3/runs/$DISTRO/$BUG/$RUN_ID}
SSH_OPTS="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o IdentitiesOnly=yes -o LogLevel=ERROR -o ConnectTimeout=15"

if [[ ! -f $M2_RESULT ]]; then
  echo "no module2 ready QEMU result: $M2_RESULT" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
console=$OUT_DIR/console.log
remote=$OUT_DIR/remote-run.log
ftrace_out=$OUT_DIR/ftrace.log
pid_file=$OUT_DIR/qemu.pid
bin=$OUT_DIR/repro.bin
argv_file=$OUT_DIR/qemu-argv.txt

python3 - "$M2_RESULT" "$OUT_DIR" "$argv_file" "$KERNEL_OVERRIDE" "$ENABLE_FTRACE" <<'PY'
import json
import sys
from pathlib import Path

m2_result, out_dir, argv_file, kernel_override, enable_ftrace = sys.argv[1:]
root = Path(__file__).resolve().parent if "__file__" in globals() else Path(m2_result).resolve().parents[4]
# Resolve repo root robustly relative to module2/tools
m2_res_path = Path(m2_result).resolve()
for parent in m2_res_path.parents:
    if (parent / "module2" / "tools" / "qemu_boot.py").is_file():
        root = parent
        break
sys.path.insert(0, str(root / "module2" / "tools"))
import qemu_boot as qb  # noqa: E402

result = json.loads(m2_res_path.read_text())
if not result.get("ssh_ready"):
    raise SystemExit(f"module2 ssh_ready is not true: {m2_result}")
cfg_path = Path(result["runner_config"])
cfg = json.loads(cfg_path.read_text())
machine = cfg.get("machine")
if not machine:
    raise SystemExit(f"runner_config has no machine: {cfg_path}")
out = Path(out_dir)
overlay = out / "rootfs-overlay.qcow2"
log = out / "qemu-img.log"
qb.make_overlay(Path(result["rootfs"]), overlay, log)
initrd = Path(cfg["initrd"]) if cfg.get("initrd") else None
if initrd is not None and not initrd.is_file():
    initrd = out / "boot-dev.cpio"
    qb.write_boot_dev_initramfs(initrd)
kernel_path = Path(kernel_override) if kernel_override else Path(result["kernel"])
port = qb.find_free_port()
cmd = qb.build_qemu_command(
    machine,
    arch=result["arch"],
    kernel=kernel_path,
    overlay=overlay,
    initrd=initrd,
    ssh_port=port,
)
Path(argv_file).write_text("\n".join(cmd) + "\n")
(out / "boot.json").write_text(json.dumps({
    "arch": result["arch"],
    "ssh_port": port,
    "sshkey": result["sshkey"],
    "kernel": str(kernel_path),
    "rootfs": result["rootfs"],
    "runner_config": str(cfg_path),
    "overlay": str(overlay),
    "enable_ftrace": enable_ftrace == "1",
}, indent=2) + "\n")
PY

arch=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["arch"])' "$OUT_DIR/boot.json")
port=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["ssh_port"])' "$OUT_DIR/boot.json")
sshkey=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["sshkey"])' "$OUT_DIR/boot.json")
if [[ $arch == arm64 ]]; then
  cc=${CROSS_CC:-aarch64-linux-gnu-gcc}
else
  cc=${CROSS_CC:-gcc}
fi

"$cc" -static -O2 -pthread -o "$bin" "$POC_C"
mapfile -t qemu_args < "$argv_file"
{
  echo "BUG=$BUG DISTRO=$DISTRO ARCH=$arch"
  echo "POC_C=$POC_C"
  echo "PORT=$port"
  echo "ENABLE_FTRACE=$ENABLE_FTRACE"
  echo "RUNNER=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["runner_config"])' "$OUT_DIR/boot.json")"
} > "$OUT_DIR/meta.txt"

set +e
"${qemu_args[@]}" >"$console" 2>&1 &
echo $! > "$pid_file"
set -e

stop_qemu() {
  if [[ -f $pid_file ]] && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
    kill "$(cat "$pid_file")" 2>/dev/null || true
    sleep 2
  fi
  if [[ -f $pid_file ]] && kill -0 "$(cat "$pid_file")" 2>/dev/null; then
    kill -9 "$(cat "$pid_file")" 2>/dev/null || true
  fi
}
trap stop_qemu EXIT

ready=0
for _ in $(seq 1 120); do
  if ssh -i "$sshkey" -p "$port" $SSH_OPTS root@127.0.0.1 true 2>/dev/null; then
    ready=1
    break
  fi
  sleep 2
done
if [[ $ready != 1 ]]; then
  echo "SSH_NOT_READY" | tee "$remote"
  exit 2
fi
echo "SSH_READY" | tee "$remote"

ssh -i "$sshkey" -p "$port" $SSH_OPTS root@127.0.0.1 'mkdir -p /root/repro' >>"$remote" 2>&1
scp -i "$sshkey" -P "$port" $SSH_OPTS "$bin" root@127.0.0.1:/root/repro/repro.bin >>"$remote" 2>&1

if [[ $ENABLE_FTRACE == 1 ]]; then
  guest_runner=$OUT_DIR/guest_ftrace_run.sh
  cat > "$guest_runner" <<EOF
#!/bin/sh
cd /root/repro || exit 1
chmod +x ./repro.bin
TR=/sys/kernel/tracing
if [ ! -e "\$TR/tracing_on" ]; then
  mount -t tracefs tracefs /sys/kernel/tracing 2>/dev/null || true
fi
if [ ! -e "\$TR/tracing_on" ]; then
  mkdir -p /sys/kernel/debug
  mount -t debugfs debugfs /sys/kernel/debug 2>/dev/null || true
  TR=/sys/kernel/debug/tracing
fi
if [ -e "\$TR/tracing_on" ]; then
  echo 0 > "\$TR/tracing_on" 2>/dev/null || true
  echo > "\$TR/trace" 2>/dev/null || true
  echo 16384 > "\$TR/buffer_size_kb" 2>/dev/null || true
  if grep -qw function "\$TR/available_tracers" 2>/dev/null; then
    echo function > "\$TR/current_tracer" 2>/dev/null || true
  fi
  if [ -e "\$TR/options/function-fork" ]; then
    echo 1 > "\$TR/options/function-fork" 2>/dev/null || true
  fi
  (
    echo \$\$ > "\$TR/set_ftrace_pid" 2>/dev/null || true
    echo 1 > "\$TR/tracing_on" 2>/dev/null || true
    if command -v timeout >/dev/null 2>&1; then
      exec timeout ${RUN_SECONDS}s ./repro.bin
    else
      exec ./repro.bin
    fi
  )
  rc=\$?
  echo 0 > "\$TR/tracing_on" 2>/dev/null || true
  head -n 200000 "\$TR/trace" > /root/repro/ftrace.log 2>/dev/null || true
  echo > "\$TR/set_ftrace_pid" 2>/dev/null || true
  echo "PMDIV_REPRO_EXIT:\$rc"
else
  if command -v timeout >/dev/null 2>&1; then
    timeout ${RUN_SECONDS}s ./repro.bin
  else
    ./repro.bin
  fi
  echo "PMDIV_REPRO_EXIT:\$?"
fi
EOF
  scp -i "$sshkey" -P "$port" $SSH_OPTS "$guest_runner" root@127.0.0.1:/root/repro/guest_ftrace_run.sh >>"$remote" 2>&1
  set +e
  ssh -i "$sshkey" -p "$port" $SSH_OPTS root@127.0.0.1 "sh /root/repro/guest_ftrace_run.sh" >>"$remote" 2>&1
  scp -i "$sshkey" -P "$port" $SSH_OPTS root@127.0.0.1:/root/repro/ftrace.log "$ftrace_out" >>"$remote" 2>&1 || true
  set -e
else
  set +e
  ssh -i "$sshkey" -p "$port" $SSH_OPTS root@127.0.0.1 \
    "cd /root/repro && chmod +x ./repro.bin && if command -v timeout >/dev/null 2>&1; then timeout ${RUN_SECONDS}s ./repro.bin; else ./repro.bin; fi; echo PMDIV_REPRO_EXIT:\$?" \
    >>"$remote" 2>&1
  set -e
fi

echo "REMOTE_DONE" | tee -a "$remote"
echo "OUT_DIR=$OUT_DIR"
