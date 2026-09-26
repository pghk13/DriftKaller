# When it does not crash, check the log and the config first

Write the note to `module2/runs/<distro>/<bug-id>/notes/env-build-check.md`. Fix what can be fixed, then keep adapting the C PoC. This is not a stop condition.

Judge only from the upstream KASAN, `.config`, the PoC, and this run's `console.log`. Do not instrument the kernel.

1. **The kernel is not the Module 1 kernel.**  
   The `-kernel` used by `run_c_once.sh` comes from `module1/runs/<distro>/<bug-id>/result.json`. Read `arch` from `dataset/assets/<bug-id>/metadata.json`.

2. **The C binary has the wrong architecture.**  
   `file repro.bin` must match the guest instruction set and must be statically linked. `Exec format error` is a compile problem.

3. **Read this run's log before deciding to rebuild.**  
   Mount, module, netlink, or loop failures in `console.log` are environment notes. Ask Module 1 to enable the dependency chain and rebuild only when that log shows the vulnerable path's module or config is missing. Do not rebuild before the first run. Do not edit the kernel here. Do not treat a missing module as proof that the bug is absent.

4. **Permissions.**  
   The SSH user is `root`. If the log lacks `/dev/loop`, memfd, netlink, or `cap_net_admin`, record that in notes. Do not write it as `FALSE` in the ledger.

5. **The log never reaches the function in the reference KASAN.**  
   Compare the call chain in `report.reference` with this `console.log`. If the call returns an error or the path is not reached, keep editing the PoC. Do not add instrumentation for that.

Do not write `FALSE` in `summary.csv` until a `console.log` line or a `.config` line is the evidence.
