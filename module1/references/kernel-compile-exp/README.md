# kernel-compile-exp

Module 1 compile policy pack (`module1/references/kernel-compile-exp/`).
Defines the base kernel instrumentation symbols (`KASAN`, `KCOV`, `FTRACE`,
`FUNCTION_TRACER`, `FUNCTION_GRAPH_TRACER`, `DYNAMIC_FTRACE`, and default NIC
symbols) that are combined with the PoC-specific configuration requirements
$\mathcal{C}_{poc}$ inferred from `global_resource_config_map.json` during
**Module 1: Configuration Options Adaptation** (Paper Sec. 4.2).

## Layout

```text
kernel-compile-exp/
  README.md
  catalog.yaml
  default.yaml
  set-builtin.yaml
```

- `default.yaml`: Base sanitizers, `ftrace` tracers, and default NIC options merged with $\mathcal{C}_{poc}$ during `compile.py`. `skip_if: built_and_configs_satisfied` skips recompilation only when both the kernel image (`bzImage`/`Image` + `vmlinux`) exists and all required options in $\mathcal{C}_{poc}$ are already `=y` in `tree/.config`.
- `set-builtin.yaml`: Explicit symbol enablement contract used when Module 2 (`rebuild.set_builtin`) requests forcing specific boot device driver symbols to `=y`.
