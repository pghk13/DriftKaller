---
name: poc-migration-repair
description: Adapt a syzbot C PoC so a downstream distro kernel crashes. Use when the user gives a 20-hex bug-id and a distro and says repair, adapt, or make the downstream kernel crash. First read module2/references/repair.md. Writes module2/runs/<distro>/<bug-id>/. Does not run diagnosis or syzkaller, and does not modify the kernel.
---

# PoC migration repair

**First action (before any QEMU):** Read `module2/references/repair.md`, then keep this file as the path and ledger contract.

Goal: the downstream kernel prints a KASAN report for the same bug as `report.reference`, or clearly the same kind of bug. The call stack should be broadly similar. It does not have to match frame for frame. A run with no KASAN title is not success. Evidence is only the upstream KASAN, `.config`, the C PoC, and execution-phase kernel logs. There is no diagnosis to load.

Do not instrument the kernel. Do not edit kernel source or `.config`. A rebuild belongs to Module 1, and only after a run's `console.log` shows the vulnerable path's module or config is missing.

This module does not choose the time budget. An orchestrator outside Module 2 checks out the tree, then starts the agent. The agent compiles and boots with Module 1 before the first PoC run. The default budget is 90 minutes and includes that compile and boot. A later `--set-builtin` rebuild is inside it too. There is no `max_turns` cap and no cap on PoC versions. Keep going until the crash is there or the time runs out. Do not stop after one or two vN.

Refresh this module's ledger: `module2/runs/<distro>/summary.csv` and `module2/runs/<distro>/<bug-id>/summary.md`.

## Inputs

- One bug-id, plus an explicit distro (`ubuntu` / `debian` / `fedora` / `suse`). If it is missing, ask — do not silently default to ubuntu.
- Allowed evidence:
  - `dataset/assets/<bug-id>/inputs/report.reference` — upstream KASAN
  - `inputs/kernel.config` and the downstream `.config` Module 1 compiled
  - `inputs/repro.c` and `poc_modified.vN.c`
  - `inputs/console.log.reference` and each run's `console.log`
  - `inputs/fix.diff` — the upstream fix commit, written by `dataset/prepare_assets.py`
- Artifacts stay under `module2/runs/<distro>/`.
- Test with `module2/run_c_once.sh`. Commands are in **Tools** below.

## Where files may be written

Only these two trees:

| Write | Path | How |
| --- | --- | --- |
| PoC, notes, summary, one run's `console.log` | `module2/runs/<distro>/<bug-id>/` | This module |
| Compile log, QEMU attempt, `result.json` | `module1/runs/<distro>/<bug-id>/` | `compile.py` and `qemu_run.py` only |

Nothing else. Do not create files in the repo root, under `/tmp` and then copy them back into the repo, or beside `module1/runs/<distro>/<bug-id>/qemu/`. That includes init scripts, initrd or cpio trees, busybox archives, and `repair-*.json` left next to attempt directories.

A boot repair is a YAML from `module1/references/qemu-boot-exp/`, passed to `qemu_run.py --config`. The tool stores it inside `qemu/attempt-NN/`. Do not build another initramfs. The only initrd is `boot-dev.cpio`, which `qemu_run.py` writes into that attempt directory and which contains only `/dev/console`. Guest networking stays the guest's `ifupdown` on `eth0`. Do not pack an initramfs to assign an address.

## Directories

| What | Path |
| --- | --- |
| KASAN, PoC, upstream `.config`, upstream console | `dataset/assets/<bug-id>/inputs/`: `report.reference`, `repro.c`, `kernel.config`, `console.log.reference` |
| Downstream tree and `.config` | `dataset/<distro>/<bug-id>_<arch>` (Module 0). The kernel image is the one in Module 1 `result.json` |
| Arch | `dataset/assets/<bug-id>/metadata.json` |
| SSH-ready machine and kernel | `module1/runs/<distro>/<bug-id>/result.json` |
| This module writes | `module2/runs/<distro>/<bug-id>/` |
| Ledger | `module2/runs/<distro>/summary.csv` |
| Procedure | `module2/references/repair.md` |

`<arch>` is `amd64` or `arm64` from `metadata.json`. Module 1 must already have `ssh_ready=true`. `run_c_once.sh` boots that machine.

```text
module2/runs/<distro>/
  summary.csv
  summary.md
  <bug-id>/
    summary.md
    poc_modified.vN.c
    notes/
    <run-id>/          # console.log is the execution log
```

## Tools

Paths are relative to the repo root. `run_c_once.sh` reads Module 1's `result.json` (`ssh_ready=true`) and only creates a new SSH port and a qcow2 overlay. Do not write a QEMU command line.

```bash
BUG=<bug-id> DISTRO=<distro> POC_C=path/to/poc.c ./module2/run_c_once.sh
```

Optional: `RUN_ID` (default timestamp), `OUT_DIR`, `RUN_SECONDS` (default 240). Output is `module2/runs/<distro>/<bug-id>/<run-id>/`, including `console.log`.

| File | Use |
| --- | --- |
| `module2/references/repair.md` | Procedure and when to stop. Read this before QEMU. |
| `module2/SKILL.md` | Paths, ledger, and the keep-going rule. |
| `module2/run_c_once.sh` | Compile one C PoC and boot the Module 1 machine. |
| `module2/repair_ledger.py` | Atomic update of `module2/runs/<distro>/summary.csv`. |
| `module2/references/env-build-check.md` | After a miss, check the log and `.config` before the next C edit. |

Ledger (success or failure text goes in `summary.md`, not the CSV):

```bash
python3 module2/repair_ledger.py upsert \
  --distro <distro> --bug <bug-id> \
  --success TRUE|FALSE
```

## Repair ledger (`summary.csv`)

Columns:

`bug_id,adaptation_success,writeup`

- `adaptation_success`: `TRUE` / `FALSE`. TRUE only when `console.log` prints a KASAN title for the same bug, or clearly the same kind of bug, with a broadly similar stack. No KASAN title is FALSE.
- `writeup`: `<bug-id>/summary.md`

Do not put success or failure detail in the CSV. `summary.md` is in English. On success, name the PoC and the run-id, and write `success.json` (`run_id`, `poc`) so the orchestrator can copy that run into `repro/`. On failure, explain why the migration failed. If the orchestrator stops because the time budget is spent, also write that it did not succeed within 90 minutes.

The upsert command is in **Tools**. It takes an exclusive `flock` on `module2/runs/<distro>/.ledger.lock`, upserts only this `bug_id`, then re-renders `module2/runs/<distro>/summary.md` from the CSV.

## Per-bug `summary.md` (required, English, short)

Success:

```markdown
# <bug-id>
Success. PoC: `poc_modified.vN.c` (run-id).
KASAN title: ...
```

Also write `success.json` next to this file:

```json
{"run_id": "vN", "poc": "poc_modified.vN.c"}
```

Failure:

```markdown
# <bug-id>
Failed. Why this migration did not reproduce the upstream KASAN.
```

When the time budget is spent, also write: Did not succeed within 90 minutes.

## Workflow

```
- [ ] Module 1 result.json has ssh_ready=true
- [ ] C-test the original repro on that already-built kernel
- [ ] Read console.log
- [ ] Only if that log shows the vulnerable path's module or config is missing, ask Module 1 to rebuild, then retest
- [ ] Adapt one layer of C per vN; C-test each version
- [ ] Stop on a KASAN title for the same or same-kind bug, with a broadly similar stack (TRUE)
- [ ] Otherwise keep going until the time budget runs out
- [ ] STRUCTURAL_IMPOSSIBLE only after ≥10 vN, and only when logs plus .config prove userspace cannot build the KASAN state
- [ ] If the orchestrator stops because the time budget is spent, FALSE, and summary.md says it did not succeed within that time
- [ ] Refresh the ledger via repair_ledger.py
```

1. **Run first.** Original C on the Module 1 kernel. Read `console.log` before any rebuild.
2. **Rebuild only from the log.** A missing module or `=n` path is a Module 1 rebuild after that log, then another run. Do not recompile before the first test.
3. **Edit C**, one change per version. Keep `notes/`.
4. **Success:** `console.log` has a KASAN title for the same bug, or clearly the same kind of bug. The stack is broadly similar, not necessarily identical. No KASAN title is not success. `summary.md` names the PoC and run-id. `success.json` points at that run. Do not copy files into `repro/`; the orchestrator does that after it checks the log.
5. **No crash:** next C version. This module has no version cap. One or two misses are not a stop.
6. **Entry still missing in the log:** if the original ioctl/GSO/race fails but the relevant config is still on, change the C entry (another syscall, rmmod, sysfs unbind).
7. **FALSE** only when either:
   - after at least 10 vN, the logs and `.config` prove the state cannot be built (`STRUCTURAL_IMPOSSIBLE`; `PREEMPT_VOLUNTARY` alone is not enough), or
   - the orchestrator stops the agent because the time budget is spent. `summary.md` explains why it failed and includes: Did not succeed within 90 minutes.

## Do not

- load or write a diagnosis
- invent a QEMU command line
- instrument the kernel, or edit kernel source or `.config` in this module
- recompile before the first `console.log`
- stop after one or two PoC versions
- decide the time budget inside this module
- put a success/failure taxonomy in the CSV; keep that to a short `summary.md`
- mark FALSE because the run timed out
