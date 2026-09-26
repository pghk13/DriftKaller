---
name: qemu-env-setup
description: QEMU environment bring-up. Given a 20-hex bug-id and a distro, take a downstream distro kernel from compile all the way to an SSH-reachable guest, using tools/ (compile.py + qemu_run.py) together with the two experience packs under references/ (kernel-compile-exp, qemu-boot-exp). Use when the user says Module 1, environment setup, bring up, boot-to-ssh, get the downstream to SSH, or build the downstream kernel and start QEMU. It is responsible only for reaching SSH; it does not run the PoC.
---

# Downstream Environment Bring-up (compile → QEMU → SSH)

This directory is a self-contained skill package with a single goal: **bring a
downstream distro kernel up in QEMU until the guest mounts root and accepts SSH.**
Two scripts do the work; two experience packs supply the YAML contracts they
follow:

```text
module1/
  SKILL.md                 ← this file: the one operational entry point (workflow + tool usage)
  tools/
    compile.py             compile entry point (writes compile.json)
    kernel_build.py        compile mechanics (runs make)
    qemu_run.py            boot entry point (reads compile.json, boots once, writes result.json)
    qemu_boot.py           boot mechanics (overlay / initrd / argv / SSH wait)
    config.yaml            the only path interface: dataset/<distro>/<bug_id>_<arch>
  runs/<distro>/<bug-id>/         artifacts
  references/
    kernel-compile-exp/    compile pack: the CONFIG contract (README.md documents its YAML)
    qemu-boot-exp/         boot pack: the QEMU machine + boot-repair contract (README.md documents its YAML)
```

The two experience packs only describe *how each YAML is used* and deliberately
carry no CLI. **The concrete tool-invocation steps all live in this file.**

## Scope and boundaries

- The only success criterion is a **reachable SSH session** (`ssh_ready=true` in
  `result.json`). This skill does not run the PoC and does not adapt any
  vulnerability path.
- Compilation **reuses the tree's own `.config`** (the distro default Module 0
  checked it out with) and forces on only the symbols the experience pack lists
  (KASAN/KCOV, plus the e1000 NIC stack the amd64 default machine attaches:
  `NET`, `PCI`, `NETDEVICES`, `ETHERNET`, `NET_VENDOR_INTEL`, `E1000`). It **never** copies an upstream / syzbot `.config` onto the
  downstream tree. It does not look up `target_tag` in `dataset/dataset.json`
  or checkout source: that is Module 0 (`module0/checkout.sh`). This skill only glob's the path in
  `tools/config.yaml` (`dataset/<distro>/<bug_id>_<arch>`).
- It does not rebuild the downstream kernel into an all-builtin syzbot-style
  configuration just to make it boot.
- The machine is always expressed as a `runner_config.json` (the default machine
  or an edited copy of it); a full QEMU argv is never hand-written.
- All artifacts are written under `runs/<distro>/<bug-id>/` only. Do not put files in the repo root, in a sibling of `qemu/`, or in `/tmp` and then copy them back. A boot repair is a YAML from `references/qemu-boot-exp/` passed to `qemu_run.py --config`; the tool files it inside `qemu/attempt-NN/`. Do not write an init script, a cpio, or a busybox tree by hand. The only initrd is `boot-dev.cpio`, which `qemu_run.py` writes into that attempt directory and which contains only `/dev/console`.

## Inputs

- **bug-id** — 20 hex characters.
- **distro** — one of `ubuntu` / `debian` / `fedora` / `suse` (must be explicit;
  the set comes from `tools/config.yaml` → `distros`).
- **arch** — `amd64` / `arm64`. Normally you do not pass this: it is read from
  `compile.json`. Override with `--arch` only in the exceptional case.

Every command below assumes you have already `cd`'d into this package's `tools/`
directory.

## Workflow

### 1. Compile the kernel (contract: references/kernel-compile-exp)

```text
python3 compile.py --distro <distro> --bug-id <bug-id>
```

This glob's `config.yaml` → `distros.<name>.root` / `match` (Module 0's
`dataset/<distro>/<bug_id>_<arch>`), reuses that tree's `.config`, and forces
on only the symbols the pack lists. If the tree is already built it reports
`SKIP_BUILT` and does not rebuild. Read the `<case>/compile.json` it writes:
`status` should be `SKIP_BUILT` or `OK`, `built=true`, and `image` should point
at the `bzImage`/`Image`. `NO_TREE` means Module 0 has not prepared this
bug-id yet — stop and run `module0/checkout.sh <distro> <bug-id>`. `FAIL` means
look at `reason` and at `compile.log`.

### 2. Boot and wait for SSH (contract: references/qemu-boot-exp)

```text
python3 qemu_run.py --distro <distro> --bug-id <bug-id>
```

This reads `compile.json`, loads the **minimal default machine** for the arch,
and performs a single boot attempt (qcow2 overlay + minimal initrd + QEMU + SSH
wait), writing artifacts to `<case>/qemu/attempt-NN/`. Do **not** pre-apply any
repair before the first boot. Slowness is expected: the filesystem is slow, a
KASAN kernel boots slowly, and `--timeout` defaults to 1200s; a host without
`/dev/kvm` falls back to TCG and is slower still, so raise the timeout if needed.

### 3. Adjudicate

Read `<case>/result.json`:

- `ssh_ready=true` → **success.** This module is done; stop and report.
- `ssh_ready=false` → consult `failure_type_hint`: `QEMU_BOOT` (root never
  mounted) or `QEMU_SSH` (root mounted but no SSH). Proceed to step 4.

### 4. On failure, repair per qemu-boot-exp and start another attempt

The error context is always the same three things: `failure_type_hint`, the
`<attempt-NN>/console.log`, and the downstream `.config` (`compile.json`'s
`config`, i.e. `tree/.config`).

1. Open [`references/qemu-boot-exp/catalog.yaml`](references/qemu-boot-exp/catalog.yaml).
   Keep the entries whose `failure_type` matches the hint and whose `log_hints`
   actually appear in the console, and consider them in ascending `priority`.
2. Load each candidate repair YAML and **check `when` first** (its predicates are
   over Kconfig and the current machine state, never over a distro name), then
   check `do_not`. Apply a repair only when it matches.
3. Apply **every** matching repair's `then` to one **copy** of the **most recent**
   `attempt-NN/runner_config.json` (change the NIC, change `root=`, add
   `systemd.mask=`, raise memory, …). Walk them in ascending `priority`.
   `cmdline.ensure` tokens accumulate. If two skills set the same scalar field
   to different values, keep the lower `priority` number. Save that one copy as
   `repair-<id>+<id>.json` outside `qemu/`, then start **one** attempt with it.
   `qemu_run.py` moves that file into the new `qemu/attempt-NN/` and deletes the
   path you passed. Do not leave `repair-*.json` next to `qemu/` or next to the
   attempt directories, and do not spend one boot per skill:

   ```text
   python3 qemu_run.py --distro <distro> --bug-id <bug-id> --config /absolute/path/repair-<id>+<id>.json
   ```

4. If any applied `then` contains `rebuild.set_builtin`, enable every listed
   symbol on the existing `.config`, rebuild **once**, then boot that same
   combined machine:

   ```text
   python3 compile.py --distro <distro> --bug-id <bug-id> --set-builtin <SYM>
   python3 qemu_run.py --distro <distro> --bug-id <bug-id> --config /absolute/path/repair-<id>+<id>.json
   ```

5. One failed boot, one next attempt: every skill that matched is already on
   that attempt. Do not hold matches back for later boots. A repair counts as
   successful only when SSH is ready. If nothing matches, explore the same way
   the repairs do: change the QEMU hardware or cmdline first, and rebuild to
   force `=y` only for the device the current QEMU already attaches. Once a fix
   validates, fold the new strategy back into `references/qemu-boot-exp`, filed
   under its `failure_type`.

### 5. Stopping conditions

- **Success** — any attempt reaches `ssh_ready=true`.
- **BLOCKED** — the known repairs and exploration are exhausted and the guest
  still will not come up (and it must not be forced up by compiling the
  downstream all-`=y`). Record the last attempt, the key console lines, and the
  repair ids that were tried. Do not record BLOCKED as "the PoC did not trigger."

### Reporting

For each attempt, report its `status` and `failure_type_hint`; then the final
`ssh_ready`, which qemu-boot-exp repair ids were used (if any), whether a
`--set-builtin` rebuild was performed, and the paths to `<case>/result.json` and
the relevant `console.log`.

## Tool reference

### `compile.py`

```text
python3 compile.py --distro <distro> --bug-id <id>
python3 compile.py --distro <distro> --bug-id <id> --dry-run
python3 compile.py --distro <distro> --bug-id <id> --set-builtin E1000
python3 compile.py --distro <distro> --tree <kernel-dir> --arch amd64
```

| Flag | Effect |
| --- | --- |
| `--bug-id ID` | Locate the kernel tree under the distro root via the distro's `match` glob. |
| `--dry-run` | Resolve the tree and print JSON; do not `make`. |
| `--force` | Rebuild even if an image already exists. Do not combine with `--set-builtin`. |
| `--set-builtin SYM` | Keep the `.config`, force `SYM=y`, and rebuild. Repeatable. |
| `--arch {amd64,arm64}` | Disambiguate when one bug-id has both an `_amd64` and an `_arm64` tree; otherwise arch is read from the dir's `_<arch>` / `-<arch>` suffix or the `.config`. |
| `--out PATH` | Override the JSON output path (default `runs/<distro>/<bug-id>/compile.json`). |
| `--config PATH` | Use a different `config.yaml`. |

Key `compile.json` fields: `status` (`SKIP_BUILT` / `OK` / `WOULD_BUILD` /
`WOULD_SET_BUILTIN` / `FAIL` / `NO_TREE` / `NO_ARCH` / `NO_CONFIG`), `built`,
`arch`, `image`, `vmlinux`, `tree`, `config`. `stock=false` indicates a
`--set-builtin` rebuild has been applied.

### `qemu_run.py`

```text
python3 qemu_run.py --distro <distro> --bug-id <id>
python3 qemu_run.py --distro <distro> --bug-id <id> --dry-run
python3 qemu_run.py --distro <distro> --bug-id <id> --config <runner_config.json>
```

| Flag | Effect |
| --- | --- |
| `--bug-id ID` | Read `<case>/compile.json` for the built image, arch, and `vmlinux`. |
| `--compile-json PATH` | Use a different hand-off file. |
| `--arch {amd64,arm64}` | Override the arch from `compile.json`. |
| `--config PATH` | Boot this machine (a copied+edited `runner_config.json`) instead of the default — this is how a repair attempt is run. |
| `--timeout N` | SSH-ready budget in seconds (default 1200; arm64 gets more). |
| `--dry-run` | Materialise `runner_config.json` and print the QEMU argv; do not boot. |

Each invocation is one attempt. It writes
`<case>/qemu/attempt-NN/{runner_config.json,console.log,run.log,result.json}` and
refreshes `<case>/result.json`. Key `result.json` fields: `ssh_ready`, `ok`
(equal to `ssh_ready`), `boot_ok`, `status` (`SSH_READY` / `NO_SSH` /
`WOULD_BOOT` / `NO_IMAGE` / `NO_ROOTFS` / `NO_ARCH` / `FAIL`),
`failure_type_hint` (`QEMU_BOOT` / `QEMU_SSH` / `null`), `attempt`,
`console_log`, `run_log`, `runner_config`, `qemu_command`.

### Artifact tree

```text
runs/<distro>/<bug-id>/
  compile.json                       the compile hand-off
  compile.log                        the make log for this case (not written into the tree)
  result.json                        summary of the latest boot (refreshed each run)
  qemu/attempt-NN/
    runner_config.json               the machine used, plus resolved paths
    repair-<id>.json                 the repair file this attempt was started from
    console.log                      guest serial console
    run.log                          tool log
    result.json                      the result of this attempt
    rootfs-overlay.qcow2  boot-dev.cpio   throwaway overlay disk + minimal initrd
```

### `tools/config.yaml`

Where each distro's trees live — the single place these paths are configured (not
in the `.py` files, and with no reliance on any environment variable).

| Key | Meaning |
| --- | --- |
| `output.json` | JSON path template, relative to `tools/`; `{distro}` and `{bug_id}` are substituted. |
| `policy.default` | Experience-pack YAML for the first build (`enable` / `disable` / `skip_if` / `id`). |
| `policy.set_builtin` | Experience-pack YAML used by `--set-builtin`. |
| `distros.<name>.root` | The distro's source-tree root. A relative path resolves against the module1 package dir (parent of `tools/`), so `../dataset/<distro>` is the default Module 0 layout. |
| `distros.<name>.match` | Glob under that root; `{bug_id}` is substituted (`{bug_id}_*`). |

Moving machines or retargeting a distro's trees is an edit to this file, never to
the Python.

## What this skill does not do

- Upload or run the PoC, classify a crash, or install L1–L5 probes (that is Module 2).
- Copy an upstream / syzbot `.config` onto the downstream tree.
- Look up a git commit or checkout a kernel tree (that is Module 0).
- Rebuild the downstream all-builtin just to boot.
- Hand-write a full QEMU argv.

## How to extend

- A new **boot-repair strategy** goes into `references/qemu-boot-exp` (its
  `catalog.yaml` plus a repair YAML); a new **compile repair** goes into
  `references/kernel-compile-exp`. Field specifications are in each pack's README.
- If a tool's behaviour or flags change, update the *Tool reference* section here
  to match.
- This file keeps only the orchestration — who to call first, who next, and how
  the failure loop works — and never the per-YAML field details.
