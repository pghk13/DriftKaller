---
name: iterative-runtime-state-poc-migration
description: "Module 3: Iterative Runtime State Driven PoC Migration (DriftKaller Sec. 4.4). Compares upstream and downstream ftrace execution paths to localize divergences, instruments both kernels with reversible printk probes to diagnose runtime state mismatches, repairs the PoC with Syzlang guidance, and coordinates with Module 1 & Module 2 when new kernel resources are introduced."
---

# Module 3: Iterative Runtime State Driven PoC Migration

Implements **Iterative Runtime State Driven PoC Migration** (Section 4.4, Fig. 9–10 of *DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels*).

```text
module3/
  SKILL.md                                   <- Module 3 workflow & CLI contract
  run_c_once.sh                              <- Compile & replay one C PoC on Module 2's Ready QEMU guest (supports ENABLE_FTRACE=1)
  repair_ledger.py                           <- Atomic flock-protected ledger (`module3/runs/<distro>/summary.csv`)
  tools/
    migrate_loop.py                          <- Full Module 3 iterative loop + Module 1 / Module 2 feedback loop
    ftrace_runner.py                         <- PoC execution under ftrace & F^up vs F^down_i trace alignment
    divergence_agent.py                      <- (a) Divergence Record Extraction Agent (Fig. 10a) -> DivR^up, DivR^down_i
    instrumentation.py                       <- Reversible printk probe insertion, incremental build, & S^up / S^down_i parser
    diagnosis_agent.py                       <- (b) Runtime State Diagnosis Agent (Fig. 10b) -> DiagR = (Delta, E, G)
    poc_repair_agent.py                      <- (c) PoC Repair Agent (Fig. 10c) -> p_{i+1} guided by DiagR & Syzlang
    crash_matcher.py                         <- Match downstream KASAN crash type & crashing function against report.reference
  references/
    repair.md                                <- Detailed step-by-step specification of Module 3
  runs/<distro>/
    summary.csv                              <- Per-distro migration ledger (TRUE / FALSE)
    summary.md                               <- Rendered markdown index
    <bug-id>/
      poc_modified.vN.c                      <- Candidate PoCs p_0, p_1, ...
      iter-NN/                               <- divergence_record.json, runtime_states.json, diagnosis_record.json, repair_result.json
      vN/                                    <- console.log, ftrace.log, boot.json, qemu-argv.txt
      success.json                           <- Winning run_id & PoC path (on TRUE)
      summary.md                             <- Per-bug migration summary
      repro/                                 <- Final Downstream Vulnerability Report bundle (config, QEMU settings, migrated PoC, crash stack)
```

## Three-Step Iterative Loop

1. **(a) Replay Path Comparison and Divergence Identification (`ftrace_runner.py` + `divergence_agent.py`)**
   - Obtains the upstream trace $\mathcal{F}^\uparrow$ once by replaying $p_0$ under `ftrace` (cached in `upstream_reference.json`), and replays candidate PoC $p_i$ on the downstream QEMU guest with `ENABLE_FTRACE=1` to obtain $\mathcal{F}_i^\downarrow$.
   - The **Divergence Record Extraction Agent** (Fig. 10a) aligns $\mathcal{F}^\uparrow$ and $\mathcal{F}_i^\downarrow$, inspects the divergent functions in the upstream and downstream kernel source trees, and extracts critical branch variables and probe locations $DivR^\uparrow = \{(v_r, l_r^\uparrow, f_r^\uparrow)\}_{r=1}^R$ and $DivR_i^\downarrow = \{(v_r, l_r^\downarrow, f_r^\downarrow)\}_{r=1}^R$.

2. **(b) Runtime State Diagnosis (`instrumentation.py` + `diagnosis_agent.py`)**
   - Instruments the kernels at $l_r^\uparrow$ and $l_r^\downarrow$ with reversible `printk` probes (backing up original files first and restoring pristine source immediately after collection), recompiles incrementally, replays $p_0$ and $p_i$, and collects Reference State $\mathcal{S}^\uparrow$ and Observed State $\mathcal{S}_i^\downarrow$.
   - The **Runtime State Diagnosis Agent** (Fig. 10b) computes the mismatch set $\Delta$, traces variable data flow and control flow across both kernel trees to synthesize Root Cause Explanation $\mathcal{E}$, and specifies Target State $\mathcal{G}$ to assemble $DiagR = (\Delta, \mathcal{E}, \mathcal{G})$.

3. **(c) PoC Repair, Cross-Module Config Feedback, and Replay (`poc_repair_agent.py` + `migrate_loop.py`)**
   - The **PoC Repair Agent** (Fig. 10c) takes $DiagR$, $p_i$, and Syzlang descriptions to synthesize and compile-verify $p_{i+1}$.
   - If $p_{i+1}$ introduces new syscall/resource dependencies requiring additional `CONFIG_*` options (`poc_inference.py`), `migrate_loop.py` returns to **Module 1 (`compile.py`)** to enable those options and rebuild the kernel, then re-verifies QEMU readiness via **Module 2 (`qemu_adapter.py`)** reusing the validated QEMU settings, before replaying $p_{i+1}$.
   - Stops as soon as `crash_matcher.py` confirms the downstream KASAN crash type and crashing function match `report.reference`, or when the 90-minute budget ends.
