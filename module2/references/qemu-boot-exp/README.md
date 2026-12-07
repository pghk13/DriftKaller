# qemu-boot-exp

Module 2 experience-derived Skill Bank (`module2/references/qemu-boot-exp/`, Paper Sec. 4.3, Fig. 6–8).
The YAML here defines the initial guest machine skeletons and the reusable boot-repair skills queried by `module2/tools/skill_bank.py` and updated by the **Skill Evolution Agent** in `module2/tools/qemu_adapter.py`. How to invoke the tools is in [`../../SKILL.md`](../../SKILL.md); this file documents the YAML schema.

Match on `.config`, the current QEMU machine, and logs. Do not match on a distro name or a bug id. This is not a PoC runner or a crash classifier.

A **QEMU machine** is the virtual hardware and boot settings: emulator, CPU/RAM, disk image and SSH key, block device, NIC, kernel cmdline, optional initrd, and `-kernel` pointing at the downstream `bzImage`/`Image`.

`image.file` / `image.sshkey` are paths relative to the **consumer’s** module root. This skill does not ship the disks.

If a repair’s `then` contains `rebuild.set_builtin`, that is not a QEMU patch: keep the tree `.config`, enable only those symbols, rebuild, then boot again. The `kernel-compile-exp` pack’s `set-builtin` is the usual implementation; this pack does not require it to be present.

## Layout

```text
qemu-boot-exp/
  README.md
  catalog.yaml
  defaults/linux-amd64.yaml
  defaults/linux-arm64.yaml
  boot/*.yaml
  ssh/*.yaml
  device/*.yaml
```

`catalog.yaml` → `defaults` is the first machine (by `target`). `catalog.yaml` → `skills` are repairs. Each repair YAML lives under `boot/`, `ssh/`, or `device/` matching `failure_type`. `file` paths are relative to this directory.

## Default machines

First boot is a **minimal** hardware skeleton (same idea as syzkaller `vm/qemu`: inject `-kernel`, IDE+e1000 on amd64, virtio on arm64). Do not put userspace workarounds here (`systemd.mask=`, `ip=dhcp`, extra `rootdelay`, distro UUID root). If that boot fails, repair skills patch the machine.

`vm.cmdline` is only kernel `-append` tokens. It is not a QEMU argv.

### `linux/amd64`

Load `defaults/linux-amd64.yaml`. Effective machine:

| Field      | Value                                                                                       |
| ---------- | ------------------------------------------------------------------------------------------- |
| emulator   | `qemu-system-x86_64`                                                                        |
| KVM        | If the host has KVM for this guest: `-enable-kvm -cpu host,migratable=off`. Otherwise omit. |
| RAM / vCPU | 2048 MiB / 2                                                                                |
| disk       | `../dataset/images/linux-amd64.img` (Debian bullseye) + `linux-amd64.img.key`               |
| block      | IDE (`-drive file=<overlay>,format=qcow2,cache=writeback`)                                  |
| NIC        | `e1000,netdev=net0`                                                                         |
| cmdline    | `console=ttyS0 root=/dev/sda`                                                               |
| extra      | `-device virtio-rng-pci`, `-display none`, `-serial stdio`, `-no-reboot`                    |

### `linux/arm64`

Load `defaults/linux-arm64.yaml`. Effective machine:

| Field         | Value                                                                    |
| ------------- | ------------------------------------------------------------------------ |
| emulator      | `qemu-system-aarch64`                                                    |
| machine / CPU | `-machine virt,virtualization=on,gic-version=max` / `-cpu cortex-a57`    |
| KVM           | Do not enable (typical host is x86; this guest runs under TCG).          |
| RAM / vCPU    | 2048 MiB / 2                                                             |
| disk          | `../dataset/images/linux-arm64.img` (buildroot ext) + `linux-arm64.id_rsa` |
| block         | `virtio-blk-pci` (`root=/dev/vda`)                                       |
| NIC           | `virtio-net-pci,netdev=net0`                                             |
| cmdline       | `console=ttyAMA0 root=/dev/vda`                                          |
| extra         | `-device virtio-rng-pci`, `-display none`, `-serial stdio`, `-no-reboot` |

If the guest `target` is neither of these, stop; do not invent a third default until a YAML is added here.

First boot always uses the **arch** disk (bullseye on amd64, buildroot on arm64). Keep that disk for later attempts.

| `image.file` / `image.sshkey` in the default YAML       | What it is                      | `target`      |
| ------------------------------------------------------- | ------------------------------- | ------------- |
| `../dataset/images/linux-amd64.img` + `linux-amd64.img.key` | Debian bullseye complete rootfs | `linux/amd64` |
| `../dataset/images/linux-arm64.img` + `linux-arm64.id_rsa`  | buildroot complete rootfs       | `linux/arm64` |

## Failure types

Every repair skill has exactly one `failure_type`. After a failed boot, pick the type from **how far that boot got**, then search only that class. Do not use this table to choose the first machine.

| Type          | Directory  | The guest died here                                                                                                                                                                  | Typical logs                                                                                                                            |
| ------------- | ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------- |
| `QEMU_BOOT`   | `boot/`    | The kernel never mounted the root filesystem (wrong block device or `root=`, too little RAM for KASAN, missing `/dev/console`, LSM panic, …). SSH is irrelevant until this is fixed. | `Unable to mount root fs`, `Waiting for root device`, `kasan_populate_shadow`, `Too many LSMs registered`, `Failed to create /dev/root` |
| `QEMU_SSH`    | `ssh/`     | Root **did** mount (`VFS: Mounted root`), but the host never got a working SSH session (no NIC, systemd emergency, cloud-init hang, hostfwd port failure).                           | `wait_ssh`, `Failed to mount .../binfmt_misc`, `Reached target Emergency Mode`, `Could not set up host forwarding`                      |
| `QEMU_DEVICE` | `device/`  | Bring-up needs a **different QEMU device model** than the one currently attached (for example virtio-mmio vs virtio-pci). The kernel is fine; the virtual hardware is not.           | device-specific wait-for-root or missing-bus messages                                                                                   |

If root is not mounted, do not apply a `QEMU_SSH` skill. If SSH already works, do not apply any skill here.

## How to use

### First boot

1. Read `catalog.yaml` → `defaults`. Load the YAML whose `target` matches the guest (`linux/amd64` or `linux/arm64`).
2. Set `-kernel` to the downstream `bzImage`/`Image`. Attach `image.file` and `image.sshkey` from that YAML.
3. Boot once with that machine. Do not apply repair skills before the first boot.

### After a failed boot

You need:

1. Guest console and QEMU logs from that boot.
2. The downstream kernel `.config`.
3. The QEMU machine you just used.

Then:

1. Decide `failure_type` from the table above.
2. Open `catalog.yaml` → `skills`. Keep entries whose `failure_type` matches and whose `log_hints` appear in the logs.
3. Sort remaining entries by `priority` (lower first). Load each YAML. After the root filesystem is mounted, `binfmt-systemd-mask` (30) and `stable-eth-ifnames` (31) come before swapping the NIC or rebuilding `CONFIG_E1000`. Those two only add `-append` tokens (`systemd.mask=` for `binfmt_misc`, `net.ifnames=0 biosdevname=0`). They do not change `defaults/`. An empty serial console still tries `earlyprintk-serial` (9) first.
4. Apply a skill only if every `when` predicate is true. Skip it if any `do_not` would be violated.
5. Apply every matching skill's `then` to one **copy** of the machine (never overwrite the last attempt in place). Walk them in ascending `priority`. `cmdline.ensure` tokens accumulate. If two skills set the same scalar field (`vm.block_device`, `vm.net_device`, `root=`, …) to different values, keep the lower `priority` number and do not apply the other value. An `also_consider` id is included in this same boot when its own `when` matches; do not save it for a later attempt.
6. If any applied `then` contains `rebuild.set_builtin`, enable every listed symbol on the existing `.config` and rebuild **once**, then boot that one combined machine.
7. The boot counts as successful only when SSH is ready. A single skill's `validate` is not a reason to boot again with the other matches held back.
8. If none match, explore the same way the skills do: change QEMU hardware or cmdline first. Rebuild to force `=y` only for the device the current QEMU already attaches, and only when no built-in alternative exists. When a repair works, add a skill (next section).

Stop when SSH to the guest succeeds. That is the whole success criterion.

## How to update

**Add a repair skill** after a repair that `validate` would accept and that no existing `when` already covers:

1. Choose `failure_type` from the table. Put `id.yaml` in `boot/`, `ssh/`, or `device/` (`id` = filename without `.yaml`).
2. Write `when` from `.config` + machine + logs only.
3. Write `then` as the machine patch you actually used; list `do_not` and `validate`.
4. Append the same `id`, `failure_type`, `priority`, `file`, and `log_hints` to `catalog.yaml` under `skills`. `log_hints` must be substrings from the real failure log.
5. Do not invent field names. If you need a new key, update the field reference in this file first.

**Revise a repair skill:** keep `id` if you only tighten `when` / `then` / `do_not` / `validate`. If two skills set the same scalar field, give the more specific one the lower `priority` so its value wins when both match.

**Delete a repair skill:** remove the YAML file and its `catalog.yaml` row together.

**Change a default machine** only when the arch hardware skeleton changes (emulator, disk kind, NIC, `root=`). Do not add userspace tokens (`systemd.mask=`, `ip=dhcp`, …) to `defaults/`; those belong in a repair skill. Keep `id` and `target`. Update `catalog.yaml` `defaults` if you add a new arch.

## Field reference

Do not add keys that are not listed here without editing this section first.

### `catalog.yaml`

`defaults` items:

| Field    | Type   | Meaning                                            |
| -------- | ------ | -------------------------------------------------- |
| `id`     | string | Same as the default file `id`.                     |
| `target` | string | Guest architecture (`linux/amd64`, `linux/arm64`). |
| `file`   | string | Path to the YAML, relative to this directory.      |

`skills` items:

| Field          | Type     | Meaning                                             |
| -------------- | -------- | --------------------------------------------------- |
| `id`           | string   | Same as the skill file `id`. Unique in this skill.  |
| `file`         | string   | Path to the YAML, relative to this directory.       |
| `failure_type` | enum     | `QEMU_BOOT`, `QEMU_SSH`, or `QEMU_DEVICE`.          |
| `priority`     | int      | Merge order when several skills match. Lower is applied first. It does not defer the others to a later boot. |
| `log_hints`    | string[] | Substrings for first-pass log filtering.            |

`id`, `failure_type`, and `priority` must be identical in `skills` and in the repair YAML.

### Default YAML

The first-boot machine. Not a repair skill: no `when`, `then`, `failure_type`, or `log_hints`.

| Field             | Type     | Meaning                                                    |
| ----------------- | -------- | ---------------------------------------------------------- |
| `id`              | string   | Same as catalog `defaults`.                                |
| `target`          | string   | Same as catalog `defaults`.                                |
| `vm.qemu`         | string   | QEMU binary.                                               |
| `vm.machine`      | string   | `-machine` value; omit on amd64.                           |
| `vm.cpu_model`    | string   | `-cpu` model when KVM is not used (arm64: `cortex-a57`).   |
| `vm.cpu`          | int      | vCPU count (`-smp`).                                       |
| `vm.mem`          | int      | RAM in MiB (`-m`).                                         |
| `vm.kvm`          | enum     | `host_if_available` (amd64) or `never` (arm64).            |
| `vm.block_device` | string   | `ide` or `virtio-blk-pci`.                                 |
| `vm.net_device`   | string   | NIC plus `netdev=net0`.                                    |
| `initrd`          | string   | `tiny-boot-dev.cpio` = minimal initrd with `/dev/console`. |
| `cmdline`         | string[] | Kernel `-append` tokens, in order.                         |
| `image.file`      | string   | Complete rootfs path, relative to the consumer module root.|
| `image.sshkey`    | string   | SSH private key path, relative to the consumer module root.|
| `image.kind`      | string   | Disk shape (`unpartitioned-ext`).                          |
| `extra_devices`   | string[] | Extra `-device` names.                                     |
| `qemu_flags`      | string[] | Extra QEMU flags (display/serial/reboot).                  |

### Skill YAML — metadata

| Field          | Type   | Meaning                        |
| -------------- | ------ | ------------------------------ |
| `id`           | string | Same as catalog.               |
| `failure_type` | enum   | Same as catalog and directory. |
| `priority`     | int    | Same as catalog.               |

### `when`

All present sub-keys are ANDed. A missing sub-key is treated as true.

| Key           | Meaning                                                  |
| ------------- | -------------------------------------------------------- |
| `logs_any`    | At least one substring appears in the logs.              |
| `logs_also`   | Every listed substring must also appear.                 |
| `logs_prefer` | Soft: a hit raises priority; a miss does not reject.     |
| `config`      | Kconfig predicates; all must hold.                       |
| `qemu`        | Current machine-configuration predicates; all must hold. |

`config` items (one key per object):

| Key                           | Meaning                                                                                       |
| ----------------------------- | --------------------------------------------------------------------------------------------- |
| `builtin: X`                  | `CONFIG_X=y`                                                                                  |
| `not_builtin: X`              | `CONFIG_X` is not `=y` (`=m`, unset, or absent)                                               |
| `any_builtin: [A, B, …]`      | At least one listed symbol is `=y`                                                            |
| `nr_cpus_gt: N`               | `CONFIG_NR_CPUS` > N                                                                          |
| `count_builtin_ge: {keys, n}` | At least `n` of `keys` are `=y`                                                               |
| `or: [pred, …]`               | Any nested predicate holds. Nested shape is the same as this table, or `target: linux/arm64`. |

`qemu` items:

| Key                         | Meaning                                                                               |
| --------------------------- | ------------------------------------------------------------------------------------- |
| `target` / `or_target`      | Guest architecture (`linux/amd64`, `linux/arm64`, …)                                  |
| `root_is`                   | Current kernel cmdline `root=` is in this list                                        |
| `or_block_device`           | Current QEMU block device is in this list; `null` or `""` means unset (typically IDE) |
| `nic_is`                    | Current QEMU NIC is in this list                                                      |
| `vm.block_device`           | Exact match on the block device                                                       |
| `vm.cpu`                    | Exact match on vCPU count                                                             |
| `vm.mem_mb_lt`              | Guest RAM in MiB is less than this value                                              |
| `cmdline_lacks`             | Kernel cmdline does not contain this substring                                        |
| `already_tried_root_device` | A previous attempt already changed the root device and root still did not mount       |
| `still_no`                  | Logs still do not contain this substring                                              |
| `image_looks_like`          | Disk image shape (for example unpartitioned raw ext)                                  |
| `image_contains`            | Userspace feature on the disk (for example `cloud-init`)                              |

### `then`

Patch applied to the current QEMU machine configuration, in written order.

| Key                                                                            | Meaning                                                                                                        |
| ------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------- |
| `vm.block_device` / `vm.net_device` / `vm.mem` / `vm.qemu` / `vm.machine` / `vm.cpu_flags` | Set that machine field. `vm.cpu_flags` is appended to amd64 KVM `-cpu host,migratable=off` (for example `-la57`). |
| `vm.net_device_if_absent`                                                      | Set the NIC only if it is currently unset                                                                      |
| `initrd`                                                                       | Set the initrd. `tiny-boot-dev.cpio` means a minimal initrd that provides `/dev/console`                       |
| `cmdline.set`                                                                  | Set or replace a cmdline key (`root`, `rootdelay`, …)                                                          |
| `cmdline.ensure`                                                               | Append the token if it is not already present                                                                  |
| `if_still_fail`                                                                | Extra patch, same shape as `then`, used only if this skill was applied and the next boot still failed          |
| `if_still_fail_large_vmlinux`                                                  | Same, when a large KASAN kernel still panics in shadow setup                                                   |
| `if_config` / `if_config_not`                                                  | Branch on downstream `.config`. `then_also` appends cmdline tokens; `then_do_not` forbids writing those tokens |
| `rebuild.set_builtin`                                                          | Enable each listed `CONFIG_X=y` and rebuild. Last resort when QEMU cannot use a driver that is already `=y`.   |
| `also_consider`                                                                | Another skill `id` to include in the same boot when its own `when` matches                                    |
| `harness.retry_hostfwd` / `harness.use_high_port` / `harness.clean_stale_qemu` | Host-side SSH port forwarding; not guest kernel settings                                                       |
| `if_permission_denied`                                                         | Action when the host cannot bind a forwarding port                                                             |

### `do_not` / `validate`

| Field      | Type     | Meaning                                             |
| ---------- | -------- | --------------------------------------------------- |
| `do_not`   | string[] | Forbidden even when `when` matches                  |
| `validate` | string[] | After the next boot: log substrings, or `SSH ready` |
