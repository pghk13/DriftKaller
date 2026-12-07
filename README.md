# DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels

Artifact repository for the paper [*DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels*](https://arxiv.org/pdf/2612.07666) (`arXiv:2612.07666`). Chinese notes are in [README_CHN.md](README_CHN.md).

![Overview](fig/approach_overview.png)

Downstream kernels maintained by Linux distributions share upstream code, and therefore inherit upstream vulnerabilities. Verifying whether a given upstream vulnerability can be triggered on a specific downstream kernel requires proof-of-concept (PoC) migration, which in the kernel setting involves adapting not only the upstream PoC but also the configuration options it depends on. However, as distributions customize downstream kernels for their own needs, two types of drift arise. *Configuration option drift* disables options required for booting the kernel or initializing kernel resources (*e.g.*, network interfaces) referenced by a PoC, preventing the guest from booting or leaving the vulnerable code unreachable. *Code context drift* alters the code surrounding the vulnerability, so that the upstream PoC can no longer establish the triggering conditions. Existing kernel-oriented PoC migration approaches only partially address one type of drift, while general-purpose agents attempt both but are limited by a lack of guidance from prior experience and runtime state, with repeated attempts incurring unnecessary time and token costs.

In this paper, we first conduct a preliminary study on 361 PoC migration pairs from Linux to four distributions (*i.e.*, Ubuntu, Fedora, SUSE, and Debian), evaluating existing approaches and analyzing causes of failed migrations. Then, based on the findings, we propose DriftKaller, a multi-agent framework that addresses both types of drift. To address configuration option drift, it first builds a global mapping from kernel resources to their dependent configuration options, enables the configuration options required by the PoC before compiling the downstream kernel, and then boots the kernel in a QEMU guest, iteratively diagnosing boot failures and distilling validated repairs into persistent skills reused across migrations. To address code context drift, it compares execution traces from upstream and downstream PoC executions to localize divergences, instruments the relevant code locations to capture the runtime states of critical variables, and uses the observed state differences to guide PoC migration to the downstream kernel. Our evaluation has demonstrated that DriftKaller successfully migrates 327 PoC migration pairs with a success rate of 0.91, approximately 1.5× that of the strongest baseline (0.62). Beyond this dataset, DriftKaller has successfully uncovered 42 previously unreported downstream impacts of known upstream vulnerabilities, and its migrated PoCs improve PortGPT's patch migration success rate by 46.3% on average, confirming its practical usefulness in real-world deployment.

| Distro | Pairs | DriftKaller | Claude Code | Codex | SyzBridge | SyzDirect |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ubuntu | 94 | **0.89 (84)** | 0.69 (65) | 0.64 (60) | 0.33 (31) | 0.07 (7) |
| Fedora | 103 | **0.97 (100)** | 0.67 (69) | 0.68 (70) | 0.05 (5) | 0.08 (8) |
| SUSE | 88 | **0.83 (73)** | 0.44 (39) | 0.39 (34) | 0.07 (6) | 0.03 (3) |
| Debian | 76 | **0.92 (70)** | 0.66 (50) | 0.70 (53) | 0.09 (7) | 0.01 (1) |
| Overall | 361 | **0.91 (327)** | 0.62 (223) | 0.60 (217) | 0.14 (49) | 0.05 (19) |

A pair counts as reproduced when the downstream KASAN crash type and crashing function match the upstream report within a 90-minute (`5400s`) budget per task. The evaluated runs use the Claude Code SDK with `DeepSeek-V4-Flash` (7.74M tokens per task on average, compared with 12.48M for Codex and 14.63M for Claude Code).

## Architecture and Layout

DriftKaller consists of dataset preparation scripts under `dataset/` and three modules matching Section 4 of the paper:

- **Module 1: Configuration Options Adaptation (`module1/`).** `dependency_agent.py` builds the offline Global Resource-Config Mapping (`references/global_resource_config_map.json`) from Syzkaller's `executor/common_linux.h` and the downstream kernel's `Makefile` and `Kconfig` files via `query_config_dependencies` and `submit_resource_mapping`. Given a candidate PoC, `poc_inference.py` matches syscall arguments against Syzlang resource descriptions to derive the required boolean and tristate options (leaving string and integer options unchanged), and `compile.py` enables them alongside `KASAN`, `KCOV`, and `FTRACE` before building the kernel.
- **Module 2: QEMU Settings Adaptation (`module2/`).** `qemu_run.py` boots the compiled kernel with upstream or previously validated QEMU settings (`earlyprintk=serial`, `console=ttyS0`, `systemd.show_status=1`, `systemd.log_target=console`). On boot failure, `qemu_adapter.py` retrieves matching skills from `references/qemu-boot-exp/`, runs the Refine Agent to adjust QEMU settings, and records each attempt in `trajectory_pool.json`. When boot reaches `ssh_ready=true` after one or more failed attempts, the Skill Evolution Agent contrasts the failed and successful trajectories and writes new skills back to the bank.
- **Module 3: Iterative Runtime State Driven PoC Migration (`module3/`).** `ftrace_runner.py` and `run_c_once.sh` replay the upstream and candidate PoCs with `ftrace` enabled; `divergence_agent.py` aligns the traces and extracts critical branch variables and probe locations; `instrumentation.py` inserts reversible `printk` probes to capture upstream reference states and downstream observed states (restoring clean kernel sources after collection); `diagnosis_agent.py` produces the diagnosis record; and `poc_repair_agent.py` updates the PoC with Syzlang descriptions. If the updated PoC introduces new kernel resource dependencies, `migrate_loop.py` returns to Module 1 to enable the missing options and rebuild, then re-verifies boot through Module 2 before replaying.

```text
DriftKaller/
├── dataset/
│   ├── dataset.json                 # 130 upstream bugs, distro target_tags, and fix_commits
│   ├── prepare_dataset.sh           # clone bare git repositories for the 5 kernel trees
│   ├── prepare_assets.py            # fetch syzbot repro, report, config, fix.diff, qemu_settings.json
│   ├── prepare_images.sh            # build amd64 and arm64 QEMU rootfs images
│   ├── create-image.sh              # debootstrap image builder
│   ├── checkout.sh                  # extract target kernel tree and baseline .config
│   ├── config.py                    # distro Kconfig fragment merger and olddefconfig
│   └── target_tag.py                # resolve target_tag (or <fix_commit>~1 for upstream linux)
├── module1/
│   ├── SKILL.md
│   ├── tools/                       # dependency_agent.py, poc_inference.py, compile.py, kernel_build.py
│   └── references/                  # global_resource_config_map.json and kernel-compile-exp/
├── module2/
│   ├── SKILL.md
│   ├── tools/                       # qemu_adapter.py, skill_bank.py, qemu_run.py, qemu_boot.py
│   └── references/qemu-boot-exp/    # boot repair skill bank and arch machine defaults
├── module3/
│   ├── SKILL.md
│   ├── run_c_once.sh                # single PoC run on an SSH-ready guest (ENABLE_FTRACE=0|1)
│   ├── repair_ledger.py             # flock-protected ledger updater for summary.csv
│   ├── tools/                       # migrate_loop.py, ftrace_runner.py, divergence_agent.py,
│   │                                # instrumentation.py, diagnosis_agent.py, poc_repair_agent.py,
│   │                                # crash_matcher.py
│   └── references/repair.md
├── llm_agent.py                     # SDK driver for Claude Code SDK and Codex SDK
├── yaml_compat.py                   # YAML loader wrapper
├── repair_agents_common.py          # parallel task scheduler, timeout enforcement, and bundle archiver
├── run_driftkaller.py               # main CLI entry point
├── run_repair_claude.py             # Claude Code SDK entry point
└── run_repair_codex.py              # Codex SDK entry point
```

## Setup

Requirements: a Debian or Ubuntu `x86_64` host with `sudo` (for `debootstrap`), Python 3.11+, QEMU, and cross-compilation packages. QEMU uses `/dev/kvm` when the current user has access to `/dev/kvm` (`kvm` group) and falls back to TCG otherwise.

### 1. Host packages and Python dependencies

```bash
sudo apt update
sudo apt install -y \
  python3 python3-pip \
  git curl ca-certificates \
  build-essential flex bison bc rsync \
  libssl-dev libelf-dev \
  gcc-aarch64-linux-gnu \
  qemu-system-x86 qemu-system-arm qemu-utils \
  debootstrap qemu-user-static \
  pv quilt cpio xz-utils dwarves openssh-client

pip install pyyaml claude-agent-sdk openai-codex
```

### 2. Local Go toolchain and `syzkaller`

Go 1.26.1 is unpacked under `.local/go` without modifying `/usr/local/go`. The `syzkaller` checkout provides `bin/syz-prog2c` (overrideable via `SYZ_PROG2C`), `executor/common_linux.h`, and `sys/linux/*.txt`.

```bash
mkdir -p .local
curl -fsSL -o .local/go.tar.gz https://go.dev/dl/go1.26.1.linux-amd64.tar.gz
tar -C .local -xzf .local/go.tar.gz
export PATH="$PWD/.local/go/bin:$PATH"
git clone --depth 1 https://github.com/google/syzkaller.git syzkaller
make -C syzkaller prog2c
```

`export PATH="$PWD/.local/go/bin:$PATH"` only affects the current shell session; re-export it if rebuilding `syzkaller` in a new shell.

### 3. Agent SDK credentials

- **Claude Code SDK (`--backend claude`, default):** uses the host's existing `claude` CLI login, or `ANTHROPIC_API_KEY` (plus `ANTHROPIC_BASE_URL` for Anthropic-compatible endpoints such as `DeepSeek-V4-Flash` or `Grok-4.6`). Select the model via `--model <name>` or `AGENT_MODEL=<name>`.
- **Codex SDK (`--backend codex`):** uses the host's existing `codex` CLI login or `OPENAI_API_KEY`.

### 4. Kernel repositories, syzbot assets, and guest images

All three scripts are idempotent; existing bare repositories, non-empty asset directories, and built disk images are left in place.

```bash
bash dataset/prepare_dataset.sh
python3 dataset/prepare_assets.py
bash dataset/prepare_images.sh
```

| Directory / File | Contents |
| :--- | :--- |
| `dataset/ubuntu/ubuntu.git` | `https://git.launchpad.net/~ubuntu-kernel/ubuntu/+source/linux/+git/jammy` |
| `dataset/debian/debian.git` | `https://salsa.debian.org/kernel-team/linux.git` |
| `dataset/fedora/fedora.git` | `https://gitlab.com/cki-project/kernel-ark.git` |
| `dataset/suse/suse.git` | `https://github.com/SUSE/kernel.git` |
| `dataset/linux/linux.git` | `https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git` |
| `dataset/assets/<bug-id>/inputs/` | `repro.c`, `repro.syz`, `report.reference`, `console.log.reference`, `kernel.config`, `fix.diff`, `qemu_settings.json` |
| `dataset/images/linux-amd64.img` (+ `.key`) | Debian bullseye `amd64` rootfs (`SIZE_MB` defaults to `2048`) |
| `dataset/images/linux-arm64.img` (+ `.id_rsa`) | Debian bookworm `arm64` rootfs (requires `qemu-user-static`) |

To prepare only a single `amd64` bug instead of all 130 bugs:

```bash
bash dataset/prepare_dataset.sh
python3 dataset/prepare_assets.py --bug-id 03d7b43290037d1f87ca
bash dataset/prepare_images.sh amd64
```

## Usage

Run DriftKaller across a distribution, or target one bug with `--bug-id`. Add `--dry-run` to list the pairs that would run without checking out source trees or starting agents.

```bash
# Run 5 tasks in parallel on Ubuntu, skipping bugs already marked TRUE
python3 run_driftkaller.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success

# Run a single bug
python3 run_driftkaller.py dataset/dataset.json \
  --distro ubuntu --bug-id 03d7b43290037d1f87ca

# Backend-specific entry points (accept the same arguments)
python3 run_repair_claude.py dataset/dataset.json --distro ubuntu --jobs 5 --skip success
python3 run_repair_codex.py  dataset/dataset.json --distro ubuntu --jobs 5 --skip success

# Ablation variants (Section 5.2, Table 2): w/o M1, w/o M2, w/o M3, and model switch
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m1
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m2-skills
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m3
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --model grok-4.6
```

CLI flags (`python3 run_driftkaller.py --help`):

```text
usage: run_driftkaller.py [-h] --distro {ubuntu,debian,fedora,suse}
                          [--bug-id BUG_ID] [--jobs JOBS]
                          [--skip {success,running,any,never}] [--limit LIMIT]
                          [--timeout TIMEOUT] [--backend {claude,codex}]
                          [--model MODEL] [--log-dir LOG_DIR] [--no-m1]
                          [--no-m2-skills] [--no-m3] [--dry-run]
                          dataset

  dataset               dataset/dataset.json
  --distro {ubuntu,debian,fedora,suse}
  --bug-id BUG_ID       only this 20-hex id; dataset.json stays unchanged
  --jobs JOBS           concurrent migration tasks (default: 2)
  --skip {success,running,any,never}
                        success: skip ledger TRUE (default); any: skip any existing
                        ledger row; running: do not skip from the ledger;
                        never: run every bug that has a target_tag
  --limit LIMIT         only the first N bugs after skip (0 = no limit)
  --timeout TIMEOUT     per-task budget in seconds covering M1 + M2 + M3
                        (default: 5400, 90 minutes; 0 = no limit)
  --backend {claude,codex}
  --model MODEL         override backbone model (or set AGENT_MODEL)
  --log-dir LOG_DIR     directory for agent trajectory logs
  --no-m1               ablation w/o M1: disable Configuration Options Adaptation
  --no-m2-skills        ablation w/o M2: disable QEMU Skill Bank and Skill Evolution
  --no-m3               ablation w/o M3: disable Iterative Runtime State Driven PoC Migration
  --dry-run             print planned/skipped tasks and exit
```

### Running Individual Modules

Each stage can also be invoked directly for debugging a single bug:

```bash
# Extract downstream source tree (and optional upstream linux tree at <fix_commit>~1)
bash dataset/checkout.sh ubuntu 03d7b43290037d1f87ca
bash dataset/checkout.sh linux  03d7b43290037d1f87ca

# Module 1: inspect inferred PoC requirements or compile the kernel
python3 module1/tools/poc_inference.py \
  --poc dataset/assets/03d7b43290037d1f87ca/inputs/repro.c \
  --tree dataset/ubuntu/03d7b43290037d1f87ca_amd64
python3 module1/tools/compile.py --distro ubuntu --bug-id 03d7b43290037d1f87ca

# (Optional) Re-run Module 1 offline resource dependency analysis against a kernel tree
python3 module1/tools/dependency_agent.py run-agent \
  --template syzkaller/executor/common_linux.h \
  --tree dataset/ubuntu/03d7b43290037d1f87ca_amd64

# Module 2: adapt QEMU settings until SSH is reachable
python3 module2/tools/qemu_adapter.py --distro ubuntu --bug-id 03d7b43290037d1f87ca --backend claude

# Module 3: run iterative runtime-state-driven PoC migration (or replay a single C PoC)
python3 module3/tools/migrate_loop.py --distro ubuntu --bug-id 03d7b43290037d1f87ca --arch amd64 --backend claude
BUG=03d7b43290037d1f87ca DISTRO=ubuntu \
  POC_C=dataset/assets/03d7b43290037d1f87ca/inputs/repro.c \
  ENABLE_FTRACE=1 ./module3/run_c_once.sh
```

## Outputs

`module1/runs/`, `module2/runs/`, and `module3/runs/` are runtime output directories (listed in `.gitignore`) and are created automatically when tasks execute:

- `module3/runs/<distro>/summary.csv` (and `summary.md`): per-distro ledger recording `TRUE` or `FALSE` for each `bug_id`.
- `module3/runs/<distro>/<bug-id>/repro/`: final reproduction bundle written on `TRUE`, containing the adapted `.config`, validated QEMU configuration (`runner_config.json`, `qemu-argv.txt`, `boot.json`), migrated C PoC, `console.log`, extracted KASAN `stack.txt`, and `report.json`.
- `module3/runs/<distro>/<bug-id>/iter-NN/`: per-iteration `divergence_record.json`, `runtime_states.json`, `diagnosis_record.json`, and `repair_result.json`.
- `module2/runs/<distro>/<bug-id>/`: `result.json` (`ssh_ready`), `trajectory_pool.json`, `skill_evolution.json`, and `qemu/attempt-NN/` boot logs.
- `module1/runs/<distro>/<bug-id>/`: `poc_requirements.json`, `compile.json`, and `compile.log`.

## Reference

```bibtex
@article{hu2026driftkaller,
  title   = {DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels},
  author  = {Hu, Kun and Yang, Nan and Cao, Yiheng and Hu, Xin and Yang, Fuhui and Chen, Bihuan and Wu, Susheng and Lu, You and Chen, Qicai and Huang, Yiheng and Zhou, Zhuotong and Zhao, Wenyun},
  journal = {arXiv preprint arXiv:2612.07666},
  year    = {2026}
}
```
