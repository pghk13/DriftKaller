<div align="center">

# 🐧 DriftKaller

**Drift-Aware PoC Migration to Downstream Linux Kernels**

[![Python](https://img.shields.io/badge/Python-3.11%2B-green.svg)](https://www.python.org/)
[![Linux](https://img.shields.io/badge/Platform-Linux-yellow.svg)](https://kernel.org/)
[![Distributions](https://img.shields.io/badge/Distros-Ubuntu%20%C2%B7%20Debian%20%C2%B7%20Fedora%20%C2%B7%20SUSE-blue.svg)](#requirements)

[Overview](#overview) · [Method](#method) · [Layout](#repository-layout) · [Setup](#requirements) · [Run](#run) · [Modules](#how-a-run-proceeds)

</div>

---

<a id="overview"></a>

## 📖 Overview

![Approach overview](fig/approach_overview.png)

<p align="justify">Downstream kernels shipped by Linux distributions share upstream code and therefore inherit upstream vulnerabilities. Checking whether a vulnerability still triggers on a given distribution kernel is a proof-of-concept (PoC) migration problem: the upstream PoC has to be adapted, and so do the configuration options it depends on. Distribution customizations create two kinds of drift. <strong>Configuration option drift</strong> turns off options required to boot the guest or to reach the PoC's triggering path, so the guest never becomes ready or the vulnerable code stays unreachable. <strong>Code context drift</strong> changes the code around the vulnerability, so the upstream PoC no longer establishes the triggering conditions. Kernel-oriented tools each cover only part of one drift. General-purpose agents can attempt both, but they retry from scratch on every bug, without a record of earlier boot repairs or a comparison of upstream and downstream runtime state. DriftKaller is a multi-agent framework that handles both drifts in three stages: it enables the options a PoC needs before compilation, boots the downstream kernel in QEMU and keeps the repairs that worked, then localizes execution divergences and rewrites the PoC until the vulnerability triggers. On 335 migration pairs from Ubuntu, Fedora, SUSE, and Debian, DriftKaller migrates <strong>283</strong> pairs at a success rate of <strong>0.84</strong>, about <strong>1.3×</strong> the strongest baseline (0.64). Outside that set it confirms <strong>13</strong> previously unreported downstream impacts of known upstream vulnerabilities.</p>

### 📊 Results at a glance

| Success rate | Migrated pairs | vs. strongest baseline | Tokens per task | New impacts |
| :---: | :---: | :---: | :---: | :---: |
| **0.84** | **283 / 335** | **1.3×** | **7.74M** | **13** |

A pair counts as reproduced when the downstream crash type and crashing function match the upstream report. Each migration has a 90-minute budget. The published runs use the Claude Code SDK with DeepSeek-V4-Flash. Average token use is 7.74M per task, 38% below Codex (12.48M) and 47% below Claude Code (14.63M).

| Distro | Pairs | DriftKaller | Claude Code | Codex | SyzBridge | SyzDirect |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ubuntu | 94 | **0.86 (81)** | 0.69 (65) | 0.64 (60) | 0.33 (31) | 0.074 (7) |
| Fedora | 103 | **0.83 (86)** | 0.67 (69) | 0.68 (70) | 0.049 (5) | 0.078 (8) |
| SUSE | 62 | **0.74 (46)** | 0.50 (31) | 0.47 (29) | 0.097 (6) | 0.048 (3) |
| Debian | 76 | **0.92 (70)** | 0.66 (50) | 0.70 (53) | 0.092 (7) | 0.013 (1) |
| Overall | 335 | **0.84 (283)** | 0.64 (215) | 0.63 (212) | 0.15 (49) | 0.06 (19) |

DriftKaller succeeds on all 192 pairs that require configuration changes, all 152 pairs with code-context drift, and all 61 pairs that have both. Removing configuration-option adaptation, QEMU skill guidance, or runtime-state repair lowers the overall success rate to 0.27 (91), 0.68 (229), and 0.39 (131). With Grok 4.6 as the backbone, the success rate is 0.76 (254).

<a id="method"></a>

## 🧠 Method

- ⚙️ **Configuration options adaptation.** syzkaller initialization-routine templates enumerate the resources a Linux PoC may create, including namespaces, sockets, file descriptors, and device handles. One offline pass reads those templates against the downstream Kconfig and stores a global map from each resource to the options it depends on, including prerequisite options. The map is built once and reused. For a candidate PoC, syscall arguments are matched to Syzlang resource descriptions, the map supplies the required options, and boolean and tristate options are set to `=y` before the downstream kernel is compiled. String and integer options are left unchanged.

- 🖥️ **QEMU settings adaptation.** The compiled image is first booted with the upstream QEMU arguments. If the guest does not become ready, a refine agent reads the boot log and edits those arguments: it drops virtual devices that the bug does not need, changes the machine or accelerator, loads a missing module from an initrd, or masks a user-space service on the kernel command line. A skill bank of earlier repairs narrows that search. After a boot succeeds, a second agent contrasts the failed trajectories with the successful one and writes a skill back. A run that never boots does not update the bank.

- 🔁 **Runtime-state PoC migration.** The upstream PoC and the current candidate are replayed under ftrace. The traces are aligned to the functions where they first differ, and the branch variables at those sites are recorded. Both kernels are instrumented with a `printk` at each site, rebuilt, and replayed, which yields an upstream reference value and a downstream observed value. The diagnosis names the mismatched variables, the code change that explains them, and the runtime state the downstream PoC should construct. That state may follow a path other than the original upstream crash. A repair agent then edits, inserts, reorders, or drops syscalls, using Syzlang for argument syntax. If the new PoC depends on options that are still off, compilation and boot run again and the QEMU settings already validated are kept. The loop stops when the downstream report matches the upstream crash, or when the time budget ends.

<a id="repository-layout"></a>

## 🗂️ Repository Layout

The three stages above are the approach evaluated in the paper. This tree runs a migration as a checkout plus an agent. `module0` checks out the downstream source. The agent then uses `module1` to compile and boot, and `module2` to repair the C PoC. The orchestrator does not compile or boot by itself.

```text
DriftKaller/
├── dataset/
│   ├── dataset.json                 # bug ids, target tags, per-distro metadata
│   ├── prepare_dataset.sh           # bare clones of the five kernel git repos
│   ├── prepare_assets.py            # syzbot repro, report, config, and fix.diff
│   ├── prepare_images.sh            # QEMU root filesystems
│   └── create-image.sh              # debootstrap image builder
├── module0/
│   ├── checkout.sh                  # extract the downstream tree at target_tag
│   ├── config.py
│   └── target_tag.py
├── module1/
│   ├── tools/                       # compile.py, qemu_run.py, boot and build mechanics
│   ├── references/kernel-compile-exp/  # CONFIG symbols forced on at compile time
│   └── references/qemu-boot-exp/    # machine defaults and boot-repair YAML
├── module2/
│   ├── run_c_once.sh                # one PoC run on an SSH-ready guest
│   ├── repair_ledger.py             # summary.csv of TRUE / FALSE
│   └── references/repair.md         # repair procedure the agent reads first
├── repair_agents_common.py          # shared checkout, budget, and ledger logic
├── run_repair_claude.py             # one Claude Code agent per bug
└── run_repair_codex.py              # one Codex agent per bug
```

<a id="requirements"></a>

## 🛠️ Requirements

| Component | Requirement |
| :--- | :--- |
| **Host** | Debian or Ubuntu, with `sudo` for image builds. |
| **Python** | Python 3.11 or newer. |
| **Go** | Go 1.26.1, unpacked inside the checkout at `.local/go`. It does not replace `/usr/local/go`. |
| **Build toolchain** | `build-essential`, `flex`, `bison`, `bc`, `libssl-dev`, `libelf-dev`, `dwarves`, and `gcc-aarch64-linux-gnu`. |
| **Guest** | QEMU, a debootstrap root filesystem, and an SSH key. `/dev/kvm` is used when the current user is in the `kvm` group; otherwise QEMU falls back to TCG. |

> [!TIP]
> `prepare_dataset.sh`, `prepare_assets.py`, and `prepare_images.sh` can be run again. An existing bare repo, a non-empty asset directory, and a regular-file disk image are left in place.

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

pip install pyyaml openai-codex claude-agent-sdk
```

### 2. Install a local Go and build `prog2c`

`syz-prog2c` turns a syzbot `repro.syz` into `repro.c` when the bug page has no C reproducer. `SYZ_PROG2C` overrides the binary path.

```bash
mkdir -p .local
curl -fsSL -o .local/go.tar.gz https://go.dev/dl/go1.26.1.linux-amd64.tar.gz
tar -C .local -xzf .local/go.tar.gz
export PATH="$PWD/.local/go/bin:$PATH"
git clone --depth 1 https://github.com/google/syzkaller.git syzkaller
make -C syzkaller prog2c
```

> [!NOTE]
> The `export` applies only to the current shell, which is the shell that runs `make prog2c`. A new terminal needs `export PATH="$PWD/.local/go/bin:$PATH"` again.

### 3. Prepare kernel checkouts, syzbot assets, and guest images

```bash
bash dataset/prepare_dataset.sh
python3 dataset/prepare_assets.py
bash dataset/prepare_images.sh
```

`prepare_dataset.sh` clones five bare repositories under `dataset/<distro>/`. They stay on the machine and are not committed. No worktree is created at this step.

| Directory | origin |
| --- | --- |
| `dataset/ubuntu/ubuntu.git` | `https://git.launchpad.net/~ubuntu-kernel/ubuntu/+source/linux/+git/jammy` |
| `dataset/debian/debian.git` | `https://salsa.debian.org/kernel-team/linux.git` |
| `dataset/fedora/fedora.git` | `https://gitlab.com/cki-project/kernel-ark.git` |
| `dataset/suse/suse.git` | `https://github.com/SUSE/kernel.git` |
| `dataset/linux/linux.git` | `https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git` |

`prepare_assets.py` writes syzbot material to `dataset/assets/<bug-id>/inputs/`: `repro.c`, `repro.syz`, `report.reference`, `console.log.reference`, the upstream `kernel.config`, and `fix.diff` from `git show` on `linux/linux.git`. Pass `--bug-id` to fetch one 20-hex id. `--delay` is the pause between bugs. `--root` defaults to `dataset/assets`.

`prepare_images.sh` builds the QEMU root filesystems. arm64 needs `qemu-user-static`. `SIZE_MB` defaults to 2048. `bash dataset/prepare_images.sh amd64` builds only amd64.

| Output | Guest |
| --- | --- |
| `dataset/images/linux-amd64.img` and `linux-amd64.img.key` | Debian bullseye |
| `dataset/images/linux-arm64.img` and `linux-arm64.id_rsa` | Debian bookworm |

<a id="run"></a>

## 🚀 Run

Codex uses the Codex login already on the machine. Claude Code uses the Claude Code login already on the machine. Add `--dry-run` to list the bugs that would run.

```bash
python3 run_repair_codex.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success
```

The Claude Code entry point takes the same arguments:

```bash
python3 run_repair_claude.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success
```

`--help` is the source for the flags. Both scripts accept the same set:

```text
usage: run_repair_codex.py [-h] --distro {ubuntu,debian,fedora,suse}
                           [--bug-id BUG_ID] [--jobs JOBS]
                           [--skip {success,running,any,never}]
                           [--limit LIMIT] [--timeout TIMEOUT] [--model MODEL]
                           [--log-dir LOG_DIR] [--dry-run]
                           dataset

  dataset               dataset/dataset.json
  --distro {ubuntu,debian,fedora,suse}
  --bug-id BUG_ID       only this 20-hex id; dataset.json stays unchanged
  --jobs JOBS           how many agents at once (default 2)
  --skip {success,running,any,never}
                        success: skip ledger TRUE; any: skip any existing
                        ledger row; running: do not skip from the ledger;
                        never: run every bug that has a target_tag
  --limit LIMIT         only the first N bugs after skip (0 means no limit)
  --timeout TIMEOUT     agent seconds, including compile and boot
                        (default 5400, 90 minutes). 0 means no limit
  --model MODEL
  --log-dir LOG_DIR
  --dry-run
```

<a id="how-a-run-proceeds"></a>

## 🔧 How a run proceeds

The orchestrator walks bugs in `dataset/dataset.json` that have a `target_tag` for the selected distribution. For each bug it checks out the downstream source, then starts the agent. The clock starts when the agent starts. Compilation and boot are inside the 90 minutes. There is no `max_turns` cap. The run stops early when the ledger becomes `TRUE`. If the budget ends without a crash, the outcome is `FALSE`.

Success in this tree means the downstream `console.log` prints a KASAN title for the same bug as `report.reference`, or clearly the same kind of bug, with a broadly similar stack. Results are written to `module2/runs/<distro>/summary.csv`. `--skip success` skips rows already marked `TRUE` in that file.

### Assets and images

See [Setup](#requirements). `linux.fix_commit` in `dataset.json` is used only to write `fix.diff`. Module 0 does not check out upstream.

### Module 0: downstream source

```bash
bash module0/checkout.sh [distro] <bug_id> [--force]
```

`distro` is `ubuntu`, `debian`, `fedora`, or `suse`. Omit it to check out every distribution that has a `target_tag` for that bug. The tree lands at `dataset/<distro>/<bug_id>_<arch>/`, without `.git`, and with that distribution's own `.config`. This step does not compile, and it does not turn on KASAN or KCOV.

Keys in `dataset.json` use the same names as the directories: `ubuntu`, `debian`, `fedora`, `suse`, and `linux`.

### Module 1: compile and boot to SSH

The orchestrator does not call these two commands. After checkout, the agent runs them before the first PoC, unless this bug already has `ssh_ready: true`.

```text
python3 module1/tools/compile.py --distro DISTRO --bug-id BUG_ID
python3 module1/tools/qemu_run.py --distro DISTRO --bug-id BUG_ID
```

`compile.py` keeps the Module 0 `.config` and turns on only KASAN, KCOV, and the symbols the default NIC needs. A tree that is already built is skipped. `qemu_run.py` puts a qcow2 overlay on the base image and waits until SSH answers. Kernel-tree paths are resolved from `module1/tools/config.yaml`. Root-filesystem paths are resolved from `module1/references/qemu-boot-exp/defaults/linux-amd64.yaml` (arm64 uses `linux-arm64.yaml` in the same directory). Both are relative to `module1/`.

> [!IMPORTANT]
> `module2/run_c_once.sh` does not invent a QEMU command line. It reads the SSH-ready machine in `module1/runs/<distro>/<bug-id>/result.json`, then opens a new port and a new overlay. It refuses to run a PoC when that file is missing or `ssh_ready` is not `true`.

### Module 2: repair the PoC

The agent compiles and boots, then runs the original `repro.c`. Kernel source and `.config` are changed only through Module 1. A rebuild with `--set-builtin` happens only after a `console.log` shows that the vulnerable path's module or config option is missing. That rebuild is still inside the same time budget.

The ledger turning `TRUE` stops the agent early. If time runs out without a crash, the agent records that the budget ended without a success and writes `FALSE`.

## 📄 Paper

Kun Hu, Nan Yang, Yiheng Cao, Xin Hu, Fuhui Yang, Bihuan Chen, Susheng Wu, You Lu, Yiheng Huang, Zhuotong Zhou, Xin Peng, and Wenyun Zhao. *DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels.* Manuscript submitted to ACM Transactions on Software Engineering and Methodology, 2027.

## 🙏 Acknowledgments

- The [syzkaller](https://github.com/google/syzkaller) and syzbot projects, for PoCs, reports, and `syz-prog2c`.
- The Ubuntu, Debian, Fedora, and SUSE kernel maintainers, for the downstream trees this artifact builds.

The earlier Chinese notes for this tree are in [README_CHN.md](README_CHN.md).
