**PoC repair** in this repo: given a distro (`ubuntu` / `debian` / `fedora` / `suse`) and a bug-id, make that distro's downstream kernel print a KASAN report for the same bug as the reference, or clearly the same kind of bug, with a broadly similar stack.

There is no diagnosis. This module does not choose the time budget. The orchestrator checks out the tree, then the agent compiles and boots before testing the PoC. The default budget is 90 minutes and includes that compile and boot. Keep editing the C PoC and testing until that time runs out. Do not stop after one or two versions.

Before a bug ends, refresh `module2/runs/<distro>/summary.csv`, `summary.md`, and `module2/runs/<distro>/<bug-id>/summary.md`.

## Evidence

Only these inputs:

| Evidence | File |
| --- | --- |
| Upstream KASAN | `dataset/assets/<bug-id>/inputs/report.reference` |
| `.config` | Upstream `inputs/kernel.config`. Downstream is the `.config` Module 1 built into the current kernel. |
| PoC | `inputs/repro.c`, and `poc_modified.vN.c` written by this module |
| Execution kernel log | Upstream `inputs/console.log.reference`. Each downstream run writes `module2/runs/<distro>/<bug-id>/<run-id>/console.log`. |
| Upstream fix patch | `inputs/fix.diff`, written by `dataset/prepare_assets.py` |

Do not add printk, ftrace, kprobe, or any other kernel instrumentation. Only Module 1 edits kernel source or `.config`. Module 2 edits C and reads the new execution log from `run_c_once.sh`.

## Input

The distro must be explicit. If it is missing, ask. Do not default to ubuntu.

Read `module2/SKILL.md` before starting. If an adaptation still does not crash, read `module2/references/env-build-check.md`.

## Paths

| Use | Path |
| --- | --- |
| KASAN / PoC / upstream `.config` / upstream console / fix patch | `dataset/assets/<bug-id>/inputs/` |
| Arch | `arch` in `dataset/assets/<bug-id>/metadata.json` |
| Built downstream kernel | `module1/runs/<distro>/<bug-id>/result.json`, which must have `ssh_ready=true` |
| One test | `module2/runs/<distro>/<bug-id>/<run-id>/` |
| This bug's writeup | `module2/runs/<distro>/<bug-id>/summary.md` |
| Ledger | `module2/runs/<distro>/summary.csv` |

Take QEMU parameters from the Module 1 boot that reached SSH. Do not write a new command line.

Do not create files outside the two run trees. Module 2 writes only `module2/runs/<distro>/<bug-id>/`. Module 1 writes only `module1/runs/<distro>/<bug-id>/`, and only through `compile.py` and `qemu_run.py`. The repo root is not a scratch directory: no init scripts, no initrd or cpio, no busybox tree, no `repair-*.json` left beside `qemu/`. A boot repair is a catalog YAML passed to `qemu_run.py --config`. Do not build a second initramfs. `qemu_run.py` already writes `boot-dev.cpio` (only `/dev/console`) into the attempt directory.

## Pipeline

1. Confirm `ssh_ready=true` in Module 1 `result.json`.
2. Run the original `repro.c` with `run_c_once.sh` on that already-built downstream kernel. Read that `console.log`.
3. Ask Module 1 to enable dependencies and rebuild only when that log shows the vulnerable path's module or config is missing. Then test again. Do not rebuild before the first run.
4. Edit C against the reference KASAN and that log. One layer per version:

```bash
BUG=<bug-id> DISTRO=<distro> POC_C=poc_modified.vN.c RUN_ID=vN ./module2/run_c_once.sh
```

5. Stop on a KASAN title for the same bug, or clearly the same kind of bug, with a broadly similar stack. A console with no KASAN title is not success. Record `TRUE` and write `success.json` with `run_id` and `poc`. Do not copy `repro/` yourself.
6. If it does not crash, continue. This module has no fixed version cap. Do not stop yourself until the time budget runs out.
   - `STRUCTURAL_IMPOSSIBLE` requires at least 10 vN, and only when the logs and `.config` prove userspace cannot build the required state.
   - When the time budget is spent, record `FALSE`. `summary.md` must say it did not succeed within that time.
7. Write `module2/runs/<distro>/<bug-id>/summary.md` in English, short:
   - Success: which PoC path printed the crash, and the run-id.
   - Failure: why this migration failed. If the time budget ran out, also write `Did not succeed within 90 minutes.`
8. Update the ledger only with:

```bash
python3 module2/repair_ledger.py upsert \
  --distro <distro> --bug <bug-id> \
  --success TRUE|FALSE
```

The edit is C. The test is C: statically compile it, then SSH-exec `repro.bin`.

## When to stop

Success: the downstream `console.log` prints a KASAN title for the same bug as `report.reference`, or clearly the same kind of bug. The stack should be broadly similar. It does not have to be identical. No KASAN title means this is not success.

`FALSE` is allowed in only two cases:

- The log and `.config` prove userspace cannot build the state the KASAN needs, and a Module 1 rebuild cannot bypass that. This requires at least 10 vN. `PREEMPT_VOLUNTARY` alone is not a reason. If the original call fails in the log while the related config is still `=y` or `=m`, change the entry (another syscall, rmmod, or sysfs unbind). Do not stop.
- The time budget is spent. `summary.md` explains why it failed and says `Did not succeed within 90 minutes.`

Not acceptable: timeout only, OOM only, a Module 1 rebuild before any C run, or stopping after one or two versions.

## Report at the end

1. Whether the downstream kernel crashed. On success, give the PoC path and `run-id`.
2. If it did not trigger: why, in `summary.md`.
3. If Module 1 rebuilt: which `console.log` showed the rebuild was needed, and which Kconfig was enabled.
4. The ledger was updated with `repair_ledger.py`.
