# Module 3 Reference: Iterative Runtime State Driven PoC Migration

This document specifies the runtime-state-driven PoC migration procedure implemented in `module3/` (Section 4.4, Fig. 9–10 of *DriftKaller*).

## Inputs & Outputs

| Artifact | Path |
| --- | --- |
| Upstream PoC ($p_0$), KASAN report, upstream `.config`, fix patch | `dataset/assets/<bug-id>/inputs/{repro.c,report.reference,kernel.config,fix.diff}` |
| Downstream kernel tree & `.config` | `dataset/<distro>/<bug-id>_<arch>/` |
| Upstream kernel tree (optional live replay & source comparison) | `dataset/linux/<bug-id>_<arch>/` |
| Ready QEMU Environment from Module 2 | `module2/runs/<distro>/<bug-id>/result.json` (`ssh_ready=true`) |
| Iteration artifacts ($DivR$, $\mathcal{S}$, $DiagR$) | `module3/runs/<distro>/<bug-id>/iter-NN/` |
| Per-distro migration ledger | `module3/runs/<distro>/summary.csv` |
| Final Downstream Vulnerability Report bundle | `module3/runs/<distro>/<bug-id>/repro/` |

## Verification Criterion (Paper Sec. 3.1.4)

A migration pair $(v, k)$ is counted as reproduced (`TRUE`) when `crash_matcher.py` verifies that the downstream `console.log` prints a KASAN crash report matching the crash type (e.g., `use-after-free`, `out-of-bounds`, `null-ptr-deref`) and crashing function / vulnerable call path in `dataset/assets/<bug-id>/inputs/report.reference`.

## Instrumentation & Clean-Tree Guarantee

During Step 3(b) (`instrumentation.py`):
1. Every kernel `.c` file touched by `DivR` probes is backed up to `iter-NN/backups_<distro>/` before inserting `printk` statements.
2. After capturing `DRIFTKALLER_PROBE` runtime values into $\mathcal{S}^\uparrow$ and $\mathcal{S}_i^\downarrow$, original `.c` files are restored unconditionally in a `finally:` block and the un-instrumented kernel image is relinked so final crash reproduction always runs on clean downstream kernel code.

## Cross-Module Loop Back to Module 1 & Module 2

Whenever `poc_repair_agent.py` introduces new syscalls or kernel resources in $p_{i+1}$:
1. `module1/tools/poc_inference.py` computes $\mathcal{C}_{poc}(p_{i+1})$ against `module1/references/global_resource_config_map.json`.
2. If `missing_configs` is non-empty, `module1/tools/compile.py --poc p_{i+1}` enables the missing boolean/tristate options and recompiles the downstream kernel.
3. `module2/tools/qemu_adapter.py` boots the updated kernel image reusing the previously validated `runner_config.json` before resuming Module 3 replay.
