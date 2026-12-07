<div align="center">

# DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels

[![Paper](https://img.shields.io/badge/arXiv-2612.07666-b31b1b.svg)](https://arxiv.org/pdf/2612.07666)
[![Python](https://img.shields.io/badge/Python-3.11%2B-green.svg)](https://www.python.org/)
[![Linux](https://img.shields.io/badge/Platform-Linux-yellow.svg)](https://kernel.org/)
[![Distributions](https://img.shields.io/badge/Distros-Ubuntu%20%C2%B7%20Debian%20%C2%B7%20Fedora%20%C2%B7%20SUSE-blue.svg)](#requirements)

[Overview](#overview) · [Method](#method) · [Layout](#repository-layout) · [Setup](#requirements) · [Run](#run) · [Step-by-Step Modules](#step-by-step-modules) · [Outputs](#outputs) · [Citation](#citation)

</div>

---

<a id="overview"></a>

## 📖 Overview

![Approach overview](fig/approach_overview.png)

<p align="justify">Downstream kernels maintained by Linux distributions share upstream code, and therefore inherit upstream vulnerabilities. Verifying whether a given upstream vulnerability can be triggered on a specific downstream kernel requires proof-of-concept (PoC) migration, which in the kernel setting involves adapting not only the upstream PoC but also the configuration options it depends on. However, as distributions customize downstream kernels for their own needs, two types of drift arise. <em>Configuration option drift</em> disables options required for booting the kernel or initializing kernel resources (<em>e.g.</em>, network interfaces) referenced by a PoC, preventing the guest from booting or leaving the vulnerable code unreachable. <em>Code context drift</em> alters the code surrounding the vulnerability, so that the upstream PoC can no longer establish the triggering conditions. Existing kernel-oriented PoC migration approaches only partially address one type of drift, while general-purpose agents attempt both but are limited by a lack of guidance from prior experience and runtime state, with repeated attempts incurring unnecessary time and token costs.</p>

<p align="justify">In this paper, we first conduct a preliminary study on 361 PoC migration pairs from Linux to four distributions (<em>i.e.</em>, Ubuntu, Fedora, SUSE, and Debian), evaluating existing approaches and analyzing causes of failed migrations. Then, based on the findings, we propose DriftKaller, a multi-agent framework that addresses both types of drift. To address configuration option drift, it first builds a global mapping from kernel resources to their dependent configuration options, enables the configuration options required by the PoC before compiling the downstream kernel, and then boots the kernel in a QEMU guest, iteratively diagnosing boot failures and distilling validated repairs into persistent skills reused across migrations. To address code context drift, it compares execution traces from upstream and downstream PoC executions to localize divergences, instruments the relevant code locations to capture the runtime states of critical variables, and uses the observed state differences to guide PoC migration to the downstream kernel. Our evaluation has demonstrated that DriftKaller successfully migrates 327 PoC migration pairs with a success rate of 0.91, approximately 1.5× that of the strongest baseline (0.62). Beyond this dataset, DriftKaller has successfully uncovered 42 previously unreported downstream impacts of known upstream vulnerabilities, and its migrated PoCs improve PortGPT's patch migration success rate by 46.3% on average, confirming its practical usefulness in real-world deployment.</p>

### 📊 Results at a glance

| Success rate | Migrated pairs | vs. strongest baseline | Tokens per task | New impacts | Patch migration gain |
| :---: | :---: | :---: | :---: | :---: | :---: |
| **0.91** | **327 / 361** | **1.5×** | **7.74M** | **42** | **+46.3%** |

A pair counts as reproduced when the downstream KASAN crash type and crashing function match the upstream report. Each migration has a 90-minute (`5400s`) budget. The published runs use the Claude Code SDK with `DeepSeek-V4-Flash`. Average token consumption is 7.74M per task, 38% fewer than Codex (12.48M) and 47% fewer than Claude Code (14.63M).

| Distro | Pairs | DriftKaller | Claude Code | Codex | SyzBridge | SyzDirect |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ubuntu | 94 | **0.89 (84)** | 0.69 (65) | 0.64 (60) | 0.33 (31) | 0.07 (7) |
| Fedora | 103 | **0.97 (100)** | 0.67 (69) | 0.68 (70) | 0.05 (5) | 0.08 (8) |
| SUSE | 88 | **0.83 (73)** | 0.44 (39) | 0.39 (34) | 0.07 (6) | 0.03 (3) |
| Debian | 76 | **0.92 (70)** | 0.66 (50) | 0.70 (53) | 0.09 (7) | 0.01 (1) |
| Overall | 361 | **0.91 (327)** | 0.62 (223) | 0.60 (217) | 0.14 (49) | 0.05 (19) |

DriftKaller succeeds on all 236 pairs exhibiting configuration option drift, all 196 pairs with code context drift, and all 105 pairs exhibiting both drifts. Removing Configuration Options Adaptation (`--no-m1`), QEMU Skill Bank guidance (`--no-m2-skills`), or Iterative Runtime State Driven PoC Migration (`--no-m3`) lowers overall success rate to 0.25 (91), 0.68 (245), and 0.36 (131), respectively. With Grok 4.6 as the backbone LLM, DriftKaller achieves 0.81 (291).

<a id="method"></a>

## 🧠 Method

- ⚙️ **Module 1: Configuration Options Adaptation (`module1/`).**
  - *(a) Offline Resource Dependency Analysis (`dependency_agent.py`):* A Dependency Analysis Agent (Fig. 4) inspects Syzkaller's Initialization Routines Template (`executor/common_linux.h`) and the downstream kernel's `Makefile` and `Kconfig` files via two tools (`query_config_dependencies` and `submit_resource_mapping`, Fig. 5) to build a reusable **Global Resource-Config Mapping** $\mathcal{M}: \mathcal{R} \to \mathcal{C}$ (`module1/references/global_resource_config_map.json`, precomputed and shipped out of the box).
  - *(b) Online PoC Requirement Inference (`poc_inference.py`):* Matches the candidate PoC's syscall arguments against Syzlang resource descriptions via regex matching to extract $\mathcal{R}_{poc}$ and derives $\mathcal{C}_{poc} = \bigcup_{r \in \mathcal{R}_{poc}} \mathcal{M}(r)$, setting boolean/tristate options to `=y` while leaving string and integer options unchanged.
  - *(c) Online Downstream Kernel Compilation (`compile.py`):* Enables $\mathcal{C}_{poc}$ together with `KASAN`, `KCOV`, and `FTRACE` on the downstream `.config` and compiles `bzImage`/`Image` + `vmlinux`.

- 🖥️ **Module 2: QEMU Settings Adaptation (`module2/`).**
  - *(a) Initial QEMU Execution (`qemu_run.py`):* Boots the compiled downstream kernel with upstream/validated QEMU settings, adding `earlyprintk=serial`, `console=ttyS0`, `systemd.show_status=1`, and `systemd.log_target=console` to `-append` to expose kernel and user-space initialization failures.
  - *(b) Skill-Guided QEMU Settings Refinement (`qemu_adapter.py`, `skill_bank.py`):* On boot failure, retrieves matching skills from `module2/references/qemu-boot-exp/` and invokes the **Refine Agent** (Fig. 7a) to diagnose the failure and produce refined QEMU settings, recording each attempt in a **Trajectory Pool** $\mathcal{T} = \{\tau_1, \dots, \tau_n\}$. Once boot reaches `ssh_ready=true` after $\ge 1$ failed attempts, the **Skill Evolution Agent** (Fig. 7b) contrasts failed trajectories with $\tau_n$ and writes distilled skills back to the Skill Bank. Runs that never boot do not update the bank.

- 🔁 **Module 3: Iterative Runtime State Driven PoC Migration (`module3/`).**
  - *(a) Replay Path Comparison & Divergence Identification (`ftrace_runner.py`, `divergence_agent.py`):* Replays the upstream PoC $p_0$ and candidate PoC $p_i$ under `ftrace` (`ENABLE_FTRACE=1`), aligns $\mathcal{F}^\uparrow$ and $\mathcal{F}_i^\downarrow$, and runs the **Divergence Record Extraction Agent** (Fig. 10a) to extract critical branch variables and probe locations $DivR^\uparrow$ and $DivR_i^\downarrow$.
  - *(b) Runtime State Diagnosis (`instrumentation.py`, `diagnosis_agent.py`):* Inserts reversible `printk` probes at $l_r^\uparrow$ and $l_r^\downarrow$, incrementally rebuilds and replays to capture Reference State $\mathcal{S}^\uparrow$ and Observed State $\mathcal{S}_i^\downarrow$ (restoring clean kernel sources immediately), and runs the **Runtime State Diagnosis Agent** (Fig. 10b) to produce Diagnosis Record $DiagR = (\Delta, \mathcal{E}, \mathcal{G})$.
  - *(c) PoC Repair and Replay (`poc_repair_agent.py`, `migrate_loop.py`):* The **PoC Repair Agent** (Fig. 10c) updates $p_i \to p_{i+1}$ using $DiagR$ and Syzlang descriptions. If $p_{i+1}$ introduces new resource dependencies requiring additional `CONFIG_*` options, control returns to Module 1 (rebuild) and Module 2 (re-verify boot with validated QEMU settings) before replaying $p_{i+1}$.

<a id="repository-layout"></a>

## 🗂️ Repository Layout

```text
DriftKaller/
├── dataset/
│   ├── dataset.json                 # 130 upstream bugs, target tags, and fix commits
│   ├── prepare_dataset.sh           # bare clones of the 5 kernel git repositories
│   ├── prepare_assets.py            # syzbot repro, report, config, fix.diff, qemu_settings.json
│   ├── prepare_images.sh            # QEMU root filesystems (amd64 & arm64)
│   ├── create-image.sh              # debootstrap image builder
│   ├── checkout.sh                  # extract downstream (or upstream linux) kernel tree & .config
│   ├── config.py                    # distro Kconfig fragment merger & olddefconfig
│   └── target_tag.py                # lookup target_tag (or <fix_commit>~1 for linux)
├── module1/                         # Module 1: Configuration Options Adaptation (Sec. 4.2)
│   ├── SKILL.md
│   ├── tools/
│   │   ├── dependency_agent.py      # (a) Offline Resource Dependency Analysis Agent & tools
│   │   ├── poc_inference.py         # (b) Online PoC Requirement Inference (Syzlang + M)
│   │   ├── compile.py               # (c) Online Downstream Kernel Compilation
│   │   ├── kernel_build.py          # kernel make & scripts/config mechanics
│   │   └── config.yaml
│   └── references/
│       ├── global_resource_config_map.json  # Global Resource-Config Mapping M : R -> C
│       └── kernel-compile-exp/
├── module2/                         # Module 2: QEMU Settings Adaptation (Sec. 4.3)
│   ├── SKILL.md
│   ├── tools/
│   │   ├── qemu_adapter.py          # Initial Execution + Refine Agent + Trajectory Pool + Skill Evolution
│   │   ├── skill_bank.py            # Skill Bank retrieval, patching, & atomic writeback
│   │   ├── qemu_run.py              # single QEMU boot attempt
│   │   └── qemu_boot.py             # overlay, initrd, QEMU argv, & SSH probe
│   └── references/
│       └── qemu-boot-exp/           # Skill Bank (catalog.yaml, defaults/, boot/, ssh/, device/)
├── module3/                         # Module 3: Iterative Runtime State Driven PoC Migration (Sec. 4.4)
│   ├── SKILL.md
│   ├── run_c_once.sh                # single PoC replay on Ready QEMU guest (supports ENABLE_FTRACE=1)
│   ├── repair_ledger.py             # atomic flock ledger (`module3/runs/<distro>/summary.csv`)
│   ├── tools/
│   │   ├── migrate_loop.py          # iterative M3 loop + M1/M2 cross-module feedback
│   │   ├── ftrace_runner.py         # ftrace execution & F^up / F^down alignment
│   │   ├── divergence_agent.py      # (a) Divergence Record Extraction Agent (Fig. 10a)
│   │   ├── instrumentation.py       # reversible printk probe instrumentation & state parser
│   │   ├── diagnosis_agent.py       # (b) Runtime State Diagnosis Agent (Fig. 10b)
│   │   ├── poc_repair_agent.py      # (c) PoC Repair Agent (Fig. 10c)
│   │   └── crash_matcher.py         # KASAN crash type & crashing function verifier
│   └── references/
│       └── repair.md
├── llm_agent.py                     # unified multi-agent SDK wrapper (Claude Code SDK & Codex SDK)
├── yaml_compat.py                   # PyYAML wrapper with zero-dependency YAML fallback
├── repair_agents_common.py          # parallel orchestrator, 90-min budget, board, & repro archiver
├── run_driftkaller.py               # primary DriftKaller CLI entry point
├── run_repair_claude.py             # Claude Code SDK DriftKaller runner
└── run_repair_codex.py              # Codex SDK DriftKaller runner
```

<a id="requirements"></a>

## 🛠️ Setup & Requirements

| Component | Requirement |
| :--- | :--- |
| **Host** | Debian or Ubuntu x86_64 host, with `sudo` for `debootstrap` image creation. |
| **Python** | Python 3.11 or newer. |
| **Go** | Go 1.26.1, unpacked locally at `.local/go` (does not overwrite `/usr/local/go`). |
| **Build toolchain** | `build-essential`, `flex`, `bison`, `bc`, `libssl-dev`, `libelf-dev`, `dwarves`, and `gcc-aarch64-linux-gnu`. |
| **Guest** | QEMU, debootstrap rootfs disk image, and SSH key. `/dev/kvm` is used automatically when the user is in the `kvm` group; otherwise QEMU falls back to TCG. |
| **LLM SDK** | `claude-agent-sdk` (Claude Code CLI/SDK, default) or `openai-codex` (Codex CLI/SDK). |

> [!TIP]
> `prepare_dataset.sh`, `prepare_assets.py`, and `prepare_images.sh` are all idempotent and safe to re-run: existing bare repositories, non-empty bug asset directories, and built disk images are automatically skipped.

### 1. Install host packages and Python dependencies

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

### 2. Install local Go and build `syzkaller` (`prog2c`)

`syzkaller` provides `bin/syz-prog2c` (to convert `repro.syz` into `repro.c` when syzbot has no C reproducer), `executor/common_linux.h` (Initialization Routines Template), and `sys/linux/*.txt` (Syzlang syscall & resource descriptions). Override `syz-prog2c` path via `SYZ_PROG2C` if already built elsewhere.

```bash
mkdir -p .local
curl -fsSL -o .local/go.tar.gz https://go.dev/dl/go1.26.1.linux-amd64.tar.gz
tar -C .local -xzf .local/go.tar.gz
export PATH="$PWD/.local/go/bin:$PATH"
git clone --depth 1 https://github.com/google/syzkaller.git syzkaller
make -C syzkaller prog2c
```

> [!NOTE]
> `export PATH="$PWD/.local/go/bin:$PATH"` applies only to the current shell session used to build `prog2c`. Re-export it if you rebuild `syzkaller` in a new terminal.

### 3. Configure LLM Agent SDK authentication

- **Claude Code SDK (`--backend claude`, default):** Uses the existing Claude Code login on the machine (`claude` CLI login), or standard environment variables (`ANTHROPIC_API_KEY`, plus `ANTHROPIC_BASE_URL` when routing to an Anthropic-compatible endpoint such as `DeepSeek-V4-Flash` or `Grok-4.6`). Pass `--model <MODEL>` or `export AGENT_MODEL=<MODEL>` to select a specific model.
- **Codex SDK (`--backend codex` / `run_repair_codex.py`):** Uses the existing Codex login on the machine or `OPENAI_API_KEY`.

### 4. Prepare kernel bare repositories, syzbot assets, and QEMU guest images

#### Full benchmark preparation (all 4 distributions + upstream Linux, all 130 bugs, amd64 + arm64)

```bash
bash dataset/prepare_dataset.sh
python3 dataset/prepare_assets.py
bash dataset/prepare_images.sh
```

- `prepare_dataset.sh` clones five bare git repositories under `dataset/<distro>/` (no worktrees are checked out yet):

  | Bare repository | Upstream remote |
  | :--- | :--- |
  | `dataset/ubuntu/ubuntu.git` | `https://git.launchpad.net/~ubuntu-kernel/ubuntu/+source/linux/+git/jammy` |
  | `dataset/debian/debian.git` | `https://salsa.debian.org/kernel-team/linux.git` |
  | `dataset/fedora/fedora.git` | `https://gitlab.com/cki-project/kernel-ark.git` |
  | `dataset/suse/suse.git` | `https://github.com/SUSE/kernel.git` |
  | `dataset/linux/linux.git` | `https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git` |

- `prepare_assets.py` downloads syzbot inputs to `dataset/assets/<bug-id>/inputs/`: `repro.c`, `repro.syz`, `report.reference`, `console.log.reference`, `kernel.config`, `fix.diff` (via `git show` on `linux.git`), and `qemu_settings.json`.
- `prepare_images.sh` creates QEMU guest root filesystems (`SIZE_MB` defaults to `2048`):
  - `dataset/images/linux-amd64.img` + `linux-amd64.img.key` (Debian bullseye)
  - `dataset/images/linux-arm64.img` + `linux-arm64.id_rsa` (Debian bookworm, requires `qemu-user-static`)

#### Quick single-bug preparation (to test one `amd64` bug without downloading all 130 bugs)

```bash
bash dataset/prepare_dataset.sh
python3 dataset/prepare_assets.py --bug-id 03d7b43290037d1f87ca
bash dataset/prepare_images.sh amd64
```

<a id="run"></a>

## 🚀 Run

### 1. Preview planned tasks (`--dry-run`)

Verify dataset parsing, target tags, and skip status without checking out trees or invoking agents:

```bash
python3 run_driftkaller.py dataset/dataset.json \
  --distro ubuntu --limit 5 --dry-run
```

### 2. Run a single bug end-to-end (`--bug-id`)

```bash
python3 run_driftkaller.py dataset/dataset.json \
  --distro ubuntu --bug-id 03d7b43290037d1f87ca
```

### 3. Run a full distribution batch in parallel

```bash
# Primary entry point (defaults to --backend claude)
python3 run_driftkaller.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success

# Or via backend-specific entry points (same CLI flags):
python3 run_repair_claude.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success

python3 run_repair_codex.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success
```

### 4. Run ablation variants (Paper Sec. 5.2, Table 2)

```bash
# w/o M1: disable Configuration Options Adaptation
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m1

# w/o M2: disable QEMU Skill Bank guidance & Skill Evolution writeback
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m2-skills

# w/o M3: disable Iterative Runtime State Driven PoC Migration
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m3

# Replace backbone LLM (e.g., Grok 4.6 or DeepSeek-V4-Flash)
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --model deepseek-v4-flash
```

### 5. Complete CLI Flag Reference (`--help`)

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
  --jobs JOBS           how many migration tasks at once (default: 2)
  --skip {success,running,any,never}
                        success: skip ledger TRUE (default, use to resume batches);
                        any: skip any existing ledger row (TRUE or FALSE);
                        running: do not skip from the ledger;
                        never: run every bug that has a target_tag
  --limit LIMIT         only the first N bugs after skip (0 = no limit)
  --timeout TIMEOUT     per-task budget in seconds covering M1 + M2 + M3
                        (default: 5400, 90 minutes). 0 means no limit
  --backend {claude,codex}
  --model MODEL         override backbone model (or set AGENT_MODEL)
  --log-dir LOG_DIR     custom directory for agent trajectory logs
  --no-m1               Ablation w/o M1: disable Configuration Options Adaptation
  --no-m2-skills        Ablation w/o M2: disable QEMU Skill Bank & Skill Evolution
  --no-m3               Ablation w/o M3: disable Iterative Runtime State Driven PoC Migration
  --dry-run             list planned/skipped pairs and exit
```

<a id="step-by-step-modules"></a>

## 🔧 Running Individual Modules Step-by-Step

In addition to `run_driftkaller.py`, every stage can be invoked standalone to inspect or debug one bug (`BUG_ID=03d7b43290037d1f87ca`, `DISTRO=ubuntu`):

### Step 0: Extract kernel source tree (`dataset/checkout.sh`)

```bash
# Extract downstream distro source tree + distro baseline .config -> dataset/ubuntu/<bug_id>_<arch>/
bash dataset/checkout.sh ubuntu 03d7b43290037d1f87ca

# (Optional) Extract upstream vulnerable Linux tree (<fix_commit>~1) -> dataset/linux/<bug_id>_<arch>/
bash dataset/checkout.sh linux 03d7b43290037d1f87ca
```

### Step 1: Module 1 — Configuration Options Adaptation (`module1/`)

`module1/references/global_resource_config_map.json` ($\mathcal{M}$) is precomputed and ready to use.

```bash
# (Optional) Re-run Offline Resource Dependency Analysis Agent against common_linux.h + a kernel tree
python3 module1/tools/dependency_agent.py run-agent \
  --template syzkaller/executor/common_linux.h \
  --tree dataset/ubuntu/03d7b43290037d1f87ca_amd64

# (Optional) Inspect Online PoC Requirement Inference (R_poc -> C_poc) without compiling
python3 module1/tools/poc_inference.py \
  --poc dataset/assets/03d7b43290037d1f87ca/inputs/repro.c \
  --tree dataset/ubuntu/03d7b43290037d1f87ca_amd64

# Online Downstream Kernel Compilation (infers C_poc, enables bool/tristate configs + KASAN/FTRACE, builds kernel)
python3 module1/tools/compile.py --distro ubuntu --bug-id 03d7b43290037d1f87ca
```

### Step 2: Module 2 — QEMU Settings Adaptation (`module2/`)

```bash
# Boot compiled kernel, iteratively refine QEMU settings with Skill Bank + Refine Agent, and distill skills
python3 module2/tools/qemu_adapter.py --distro ubuntu --bug-id 03d7b43290037d1f87ca --backend claude
```

### Step 3: Module 3 — Iterative Runtime State Driven PoC Migration (`module3/`)

```bash
# Full iterative runtime-state-driven migration loop (ftrace -> printk diagnosis -> PoC repair -> M1/M2 feedback)
python3 module3/tools/migrate_loop.py --distro ubuntu --bug-id 03d7b43290037d1f87ca --arch amd64 --backend claude

# Or replay a single C PoC manually on the SSH-ready QEMU guest (with optional ftrace capture):
BUG=03d7b43290037d1f87ca DISTRO=ubuntu \
  POC_C=dataset/assets/03d7b43290037d1f87ca/inputs/repro.c \
  ENABLE_FTRACE=1 ./module3/run_c_once.sh
```

<a id="outputs"></a>

## 📂 Output Artifacts & Where to Check Results

> [!NOTE]
> `module1/runs/`, `module2/runs/`, and `module3/runs/` are **runtime-generated output directories** (ignored by `.gitignore`). They do not exist in a fresh repository checkout and are created automatically as migration tasks execute.

| Path | Description |
| :--- | :--- |
| `module3/runs/<distro>/summary.csv` | **Master migration ledger** (`bug_id,adaptation_success,writeup` with `TRUE` / `FALSE`). |
| `module3/runs/<distro>/summary.md` | Human-readable markdown table rendered from `summary.csv`. |
| `module3/runs/<distro>/<bug-id>/repro/` | **Final Downstream Vulnerability Report** (created on `TRUE`): contains adapted `config`, `runner_config.json`, `qemu-argv.txt`, migrated C PoC, `console.log`, KASAN `stack.txt`, and `report.json`. |
| `module3/runs/<distro>/<bug-id>/iter-NN/` | Per-iteration artifacts: `divergence_record.json` ($DivR^\uparrow, DivR_i^\downarrow$), `runtime_states.json` ($\mathcal{S}^\uparrow, \mathcal{S}_i^\downarrow$), `diagnosis_record.json` ($DiagR = (\Delta, \mathcal{E}, \mathcal{G})$), and `repair_result.json`. |
| `module2/runs/<distro>/<bug-id>/result.json` | Validated Ready QEMU Environment (`ssh_ready: true`, `runner_config`, `qemu_command`). |
| `module2/runs/<distro>/<bug-id>/trajectory_pool.json` | Boot adaptation Trajectory Pool $\mathcal{T} = \{\tau_1, \dots, \tau_n\}$ and `skill_evolution.json`. |
| `module1/runs/<distro>/<bug-id>/compile.json` | Kernel compilation metadata and `poc_requirements.json` ($\mathcal{R}_{poc}, \mathcal{C}_{poc}$). |

<a id="citation"></a>

## 📝 Citation

If you find DriftKaller useful in your research, please consider citing our paper:

```bibtex
@article{hu2026driftkaller,
  title         = {DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels},
  author        = {Hu, Kun and Yang, Nan and Cao, Yiheng and Hu, Xin and Yang, Fuhui and Chen, Bihuan and Wu, Susheng and Lu, You and Chen, Qicai and Huang, Yiheng and Zhou, Zhuotong and Zhao, Wenyun},
  journal       = {arXiv preprint arXiv:2612.07666},
  year          = {2026},
  eprint        = {2612.07666},
  archivePrefix = {arXiv},
  primaryClass  = {cs.SE},
  url           = {https://arxiv.org/abs/2612.07666}
}
```
