---
name: qemu-settings-adaptation
description: "Module 2: QEMU Settings Adaptation (DriftKaller Sec. 4.3). Boots the Module 1 compiled kernel image in QEMU using upstream/validated QEMU settings, iteratively diagnoses boot failures and refines QEMU settings with the Refine Agent guided by the Skill Bank, and distills new skills via the Skill Evolution Agent upon successful boot."
---

# Module 2: QEMU Settings Adaptation

Implements **QEMU Settings Adaptation** (Section 4.3, Fig. 6–8 of *DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels*).

```text
module2/
  SKILL.md                                   <- Module 2 workflow & CLI reference
  tools/
    qemu_adapter.py                          <- Full Module 2 loop: Initial Execution + Refine Agent + Trajectory Pool + Skill Evolution Agent
    qemu_run.py                              <- Single QEMU boot attempt runner (reads module1/runs/<distro>/<bug-id>/compile.json)
    qemu_boot.py                             <- QEMU argv construction, qcow2 overlay, initrd, SSH readiness check
    skill_bank.py                            <- Skill Bank retrieval, Kconfig/QEMU/log predicate matching, & atomic skill writeback
  references/
    qemu-boot-exp/                           <- Experience-derived Skill Bank (catalog.yaml, defaults/, boot/, ssh/, device/)
  runs/<distro>/<bug-id>/
    result.json                              <- Ready QEMU Environment hand-off (`ssh_ready: true`) consumed by Module 3
    trajectory_pool.json                     <- Trajectory Pool T = {tau_1, ..., tau_n}
    skill_evolution.json                     <- Contrastive skill distillation output (when adaptation resolved >= 1 boot failure)
    qemu/attempt-NN/                         <- Per-attempt runner_config.json, console.log, run.log, result.json
```

## Two-Step Workflow

### (a) Initial QEMU Execution (`qemu_run.py` / `qemu_adapter.py`)

Attempts to boot the compiled downstream kernel from `module1/runs/<distro>/<bug-id>/compile.json` with upstream QEMU settings (or previously validated `runner_config.json` when re-entering after a Module 3 -> Module 1 rebuild). Includes `earlyprintk=serial` (x86_64), `console=ttyS0` / `console=ttyAMA0`, `systemd.show_status=1`, and `systemd.log_target=console` in `-append` so both early kernel errors and user-space service failures are recorded in `console.log`.

If `ssh_ready=true` on the initial boot, no adaptation is needed and `result.json` is immediately ready for Module 3.

### (b) Skill-Guided QEMU Settings Refinement (`qemu_adapter.py`)

When the initial boot fails:
1. Retrieves matching skills from `references/qemu-boot-exp/` based on `failure_type_hint` (`QEMU_BOOT`, `QEMU_SSH`, `QEMU_DEVICE`), `console.log`, downstream `.config`, and current QEMU settings.
2. Prompts the **Refine Agent** (Fig. 7a) to produce `(1) Diagnosis`, `(2) Repair Plan`, and `(3) Refined QEMU Settings`, then re-attempts boot and appends trajectory $\tau_i$ to `trajectory_pool.json`.
3. Once boot succeeds (`ssh_ready=true`) after $\ge 1$ failed attempts, invokes the **Skill Evolution Agent** (Fig. 7b) over the Trajectory Pool $\mathcal{T} = \{\tau_1, \dots, \tau_n\}$ to contrast failed trajectories with the successful one and persist novel skills into `references/qemu-boot-exp/`. If boot never succeeds within budget, no skill update is performed.

## CLI Usage

```bash
# Run full skill-guided QEMU Settings Adaptation (Refine Agent + Skill Evolution Agent)
python3 module2/tools/qemu_adapter.py --distro <distro> --bug-id <bug-id> --backend claude

# Ablation w/o M2 (disable experience-derived Skill Bank guidance & Skill Evolution writeback)
python3 module2/tools/qemu_adapter.py --distro <distro> --bug-id <bug-id> --no-skill-bank

# Single boot attempt
python3 module2/tools/qemu_run.py --distro <distro> --bug-id <bug-id>
```
