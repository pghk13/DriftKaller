---
name: configuration-options-adaptation
description: "Module 1: Configuration Options Adaptation (DriftKaller Sec. 4.2). Builds/reuses the Global Resource-Config Mapping M : R -> C offline, infers a candidate PoC's required kernel configuration options C_poc online via Syzlang regex matching, enables boolean/tristate options in the downstream kernel's .config, and compiles the kernel image."
---

# Module 1: Configuration Options Adaptation

Implements **Configuration Options Adaptation** (Section 4.2, Fig. 3–5 of *DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels*).

```text
module1/
  SKILL.md                                   <- Module 1 workflow & CLI contract
  tools/
    dependency_agent.py                      <- (a) Offline Resource Dependency Analysis Agent & tools (Fig. 4 & Fig. 5)
    poc_inference.py                         <- (b) Online PoC Requirement Inference via Syzlang regex + M lookup (Fig. 3b)
    compile.py                               <- (c) Online Downstream Kernel Compilation (Fig. 3c)
    kernel_build.py                          <- Self-contained kernel build mechanics
    config.yaml                              <- Kernel tree paths, Global Resource-Config Mapping path, & compile policy
  references/
    global_resource_config_map.json          <- Global Resource-Config Mapping M : R -> C
    kernel-compile-exp/                      <- Base KASAN/KCOV/FTRACE & set-builtin compile policies
  runs/<distro>/<bug-id>/
    poc_requirements.json                    <- Inferred R_poc, syscall-resource mapping, and C_poc
    compile.json                             <- Build hand-off consumed by Module 2 (QEMU Settings Adaptation)
    compile.log                              <- Kernel make log
```

## Three-Step Workflow

### (a) Offline Resource Dependency Analysis (`dependency_agent.py`)

Precomputes the **Global Resource-Config Mapping** $\mathcal{M}: \mathcal{R} \to \mathcal{C}$ once from Syzkaller's Initialization Routines Template (`syzkaller/executor/common_linux.h`) and a downstream kernel tree (`Makefile` + `Kconfig`), using the three-step SOP prompt (Fig. 4) and two tools (Fig. 5):
- `query_config_dependencies`: Queries `Makefile` and `Kconfig` files along the kernel initialization path $p_{r_i}$ to extract required `CONFIG_*` symbols and their transitive `Kconfig` prerequisites.
- `submit_resource_mapping`: Persists each individual mapping $m_i: r_i \to c_i$ into `references/global_resource_config_map.json`.

```bash
# Query one resource against a kernel tree (Tool 1)
python3 module1/tools/dependency_agent.py query \
  --resource batadv --source-path net/batman-adv/main.c --tree dataset/ubuntu/<bug>_amd64

# Persist a resource mapping into M (Tool 2)
python3 module1/tools/dependency_agent.py submit \
  --resource batadv --config BATMAN_ADV --config NET --source-path net/batman-adv/main.c

# Run the full Offline Dependency Analysis Agent (Fig. 4)
python3 module1/tools/dependency_agent.py run-agent \
  --template syzkaller/executor/common_linux.h --tree dataset/ubuntu/<bug>_amd64
```

### (b) Online PoC Requirement Inference (`poc_inference.py`)

Given a candidate PoC $p_i$ (initially `dataset/assets/<bug-id>/inputs/repro.c`, later updated by Module 3 as `poc_modified.vN.c`), matches syscall arguments and initialization helpers against Syzlang resource descriptions via regex matching to compute $\mathcal{R}_{poc}$ and $\mathcal{C}_{poc} = \bigcup_{r \in \mathcal{R}_{poc}} \mathcal{M}(r)$. Boolean and tristate options are selected for `=y`, while string and integer options remain untouched.

```bash
python3 module1/tools/poc_inference.py \
  --poc dataset/assets/<bug-id>/inputs/repro.c \
  --tree dataset/<distro>/<bug-id>_<arch>
```

### (c) Online Downstream Kernel Compilation (`compile.py`)

Enables $\mathcal{C}_{poc}$ together with `KASAN`, `KCOV`, and `FTRACE` (`CONFIG_FTRACE`, `CONFIG_FUNCTION_TRACER`, `CONFIG_FUNCTION_GRAPH_TRACER`, `CONFIG_DYNAMIC_FTRACE`) on the downstream `.config`, runs `make olddefconfig`, and compiles `bzImage`/`Image` + `vmlinux`.

```bash
# Initial compilation for a bug (automatically infers C_poc from inputs/repro.c)
python3 module1/tools/compile.py --distro <distro> --bug-id <bug-id>

# Incremental check & rebuild when Module 3 generates an updated candidate PoC p_{i+1}
python3 module1/tools/compile.py --distro <distro> --bug-id <bug-id> --poc module3/runs/<distro>/<bug-id>/poc_modified.v1.c
```

If `p_{i+1}` requires no additional configuration options beyond those already `=y` in `tree/.config` and the kernel image is built, `compile.py` returns `SKIP_BUILT` without redundant recompilation.
