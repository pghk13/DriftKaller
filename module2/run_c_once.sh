#!/usr/bin/env bash
# Compile one C PoC and run it on a new QEMU guest.
# The machine comes from Module 1's SSH-ready runner_config.json.
# Only the SSH port and the qcow2 overlay are new.
#
# Required: BUG DISTRO POC_C
# Optional: RUN_ID OUT_DIR RUN_SECONDS
#
# Writes module2/runs/<distro>/<bug-id>/<run-id>/
set -euo pipefail

BUG=${BUG:?set BUG}
DISTRO=${DISTRO:?set DISTRO}
POC_C=${POC_C:?set POC_C}
RUN_SECONDS=${RUN_SECONDS:-240}
RUN_ID=${RUN_ID:-$(date +%Y%m%d-%H%M%S)}

MODULE2=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$MODULE2/.." && pwd)
M1_CASE=$ROOT/module1/runs/$DISTRO/$BUG
M1_RESULT=$M1_CASE/result.json
OUT_DIR=${OUT_DIR:-$MODULE2/runs/$DISTRO/$BUG/$RUN_ID}
SSH_OPTS="-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o IdentitiesOnly=yes -o LogLevel=ERROR -o ConnectTimeout=15"

if [[ ! -f $M1_RESULT ]]; then
  echo "no module1 result: $M1_RESULT" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
console=$OUT_DIR/console.log
remote=$OUT_DIR/remote-run.log
pid_file=$OUT_DIR/qemu.pid
bin=$OUT_DIR/repro.bin
argv_file=$OUT_DIR/qemu-argv.txt

python3 - "$M1_RESULT" "$OUT_DIR" "$argv_file" <<'PY'
import json
import sys
from pathlib import Path

m1_result, out_dir, argv_file = sys.argv[1:]
# result.json lives at <root>/module1/runs/<distro>/<bug-id>/result.json
root = Path(m1_result).resolve().parents[4]
sys.path.insert(0, str(root / "module1" / "tools"))
import qemu_boot as qb  # noqa: E402

result = json.loads(Path(m1_result).read_text())
if not result.get("ssh_ready"):
    raise SystemExit(f"module1 ssh_ready is not true: {m1_result}")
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
    initrd = None
port = qb.find_free_port()
cmd = qb.build_qemu_command(
    machine,
    arch=result["arch"],
    kernel=Path(result["kernel"]),
    overlay=overlay,
    initrd=initrd,
    ssh_port=port,
)
Path(argv_file).write_text("\n".join(cmd) + "\n")
(out / "boot.json").write_text(json.dumps({
    "arch": result["arch"],
    "ssh_port": port,
    "sshkey": result["sshkey"],
    "kernel": result["kernel"],
    "rootfs": result["rootfs"],
    "runner_config": str(cfg_path),
    "overlay": str(overlay),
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
set +e
ssh -i "$sshkey" -p "$port" $SSH_OPTS root@127.0.0.1 \
  "cd /root/repro && chmod +x ./repro.bin && if command -v timeout >/dev/null 2>&1; then timeout ${RUN_SECONDS}s ./repro.bin; else ./repro.bin; fi; echo PMDIV_REPRO_EXIT:\$?" \
  >>"$remote" 2>&1
set -e
echo "REMOTE_DONE" | tee -a "$remote"
echo "OUT_DIR=$OUT_DIR"
