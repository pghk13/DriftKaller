# kernel-compile-exp

A module1 experience pack (`references/kernel-compile-exp/`). The YAML here is the
**compile contract** — the distro-default first build, its sanitizers, and the
`set-builtin` rebuild. How to invoke the tools is in [`../../SKILL.md`](../../SKILL.md);
this file only documents the YAML.

Do not match these YAML files on boot logs, a distro name, or a bug id. This is not a PoC runner.

## Layout

```text
kernel-compile-exp/
  README.md
  catalog.yaml
  default.yaml
  set-builtin.yaml
```

`catalog.yaml` → `defaults` is the first build. `catalog.yaml` → `skills` are later compile repairs. `file` paths are relative to this directory.

## How to use

1. Read `catalog.yaml` → `defaults`. Load that YAML (`default.yaml`).
2. Apply `then` (`config_base`, `enable` / `disable`, `skip_if`). Treat `validate` as the success check. `skip_if: built` means do not rebuild when `vmlinux` and the arch boot image already exist.
3. The resulting tree `.config` is what later boot matching should read.

When a caller asks to force listed `CONFIG_*=y` without regenerating the distro-default `.config` (QEMU repair field `rebuild.set_builtin`):

1. Load `set-builtin.yaml`.
2. Apply `then`: keep the tree `.config`, enable only the symbols the caller listed, rebuild.
3. The tree is then no longer stock distro-default.

## How to update

**Change the first-build contract:** edit `default.yaml`. Keep `id` in sync with `catalog.yaml` → `defaults`.

**Add a compile repair:** put `id.yaml` in this directory, append `catalog.yaml` → `skills` with `id` and `file`. Do not invent field names; update the field reference below first.

**Delete:** remove the YAML file and its catalog row together.

## Field reference

Do not add keys that are not listed here without editing this section first.

### `catalog.yaml`

`defaults` items:

| Field  | Type   | Meaning                                       |
| ------ | ------ | --------------------------------------------- |
| `id`   | string | Same as the default file `id`.                |
| `file` | string | Path to the YAML, relative to this directory. |

`skills` items: `id` and `file` only.

### `default.yaml`

First-build contract. No `failure_type` or `log_hints`.

| Field              | Type     | Meaning                                                        |
| ------------------ | -------- | -------------------------------------------------------------- |
| `id`               | string   | Same as catalog `defaults`.                                    |
| `kind`             | string   | `compile`.                                                     |
| `then.config_base` | string   | `distro-default` (never a syzbot `.config`).                   |
| `then.flavour`     | string   | Kernel flavour (`generic`).                                    |
| `then.enable`      | string[] | `CONFIG_*` names to force `=y` on the first build.             |
| `then.disable`     | string[] | `CONFIG_*` names to force off.                                 |
| `then.skip_if`     | string   | `built` = skip when `vmlinux` and the boot image exist.        |
| `do_not`           | string[] | Forbidden even on the first build.                             |
| `validate`         | string[] | Artifacts that must exist.                                     |

### `set-builtin.yaml`

| Field                     | Type     | Meaning                                              |
| ------------------------- | -------- | ---------------------------------------------------- |
| `id`                      | string   | Same as catalog `skills`.                            |
| `kind`                    | string   | `compile`.                                           |
| `when.qemu_skill_then`    | string   | Caller asked for this `then` key (`rebuild.set_builtin`). |
| `then.keep_config`        | bool     | Keep the existing tree `.config`.                    |
| `then.rebuild.set_builtin`| string   | `from_qemu_skill` = enable only the caller’s list.   |
| `do_not`                  | string[] | Forbidden even when `when` matches.                  |
| `validate`                | string[] | After rebuild.                                       |
