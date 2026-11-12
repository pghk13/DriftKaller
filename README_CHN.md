# skill4divergency

Debian 或 Ubuntu 主机，Python 3.11 或更新。

## 怎么用

装依赖、准备好数据和镜像之后，对一个发行版跑修复。脚本只 checkout。Agent 自己编译、开机，再改 PoC。默认 2 小时，包含编译和开机，没有 `max_turns`。2 小时没修出来就停。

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

mkdir -p .local
curl -fsSL -o .local/go.tar.gz https://go.dev/dl/go1.26.1.linux-amd64.tar.gz
tar -C .local -xzf .local/go.tar.gz
export PATH="$PWD/.local/go/bin:$PATH"
git clone --depth 1 https://github.com/google/syzkaller.git syzkaller
make -C syzkaller prog2c

bash dataset/prepare_dataset.sh
python3 dataset/prepare_assets.py
bash dataset/prepare_images.sh

python3 run_repair_codex.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success
```

Claude 是同一组参数，换脚本名：

```bash
python3 run_repair_claude.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success
```

Go 1.26.1 解压在仓库里的 `.local/go`，不改 `/usr/local/go`。上面的 `export` 只影响当前 shell，后面的 `make prog2c` 用的就是这份 `go`。新开终端要再执行一次 `export PATH="$PWD/.local/go/bin:$PATH"`。

先看会跑哪些 bug，加上 `--dry-run`。Codex 用本机已有的 Codex 登录，Claude Code 用本机已有的 Claude Code 登录。有 `/dev/kvm` 且当前用户在 `kvm` 组里时 QEMU 走硬件加速，否则退回 TCG。

参数以 `--help` 为准。两个修复脚本的参数相同：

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
  --jobs JOBS           how many agents at once
  --skip {success,running,any,never}
                        success: skip ledger TRUE; any: skip any existing
                        ledger row; running: do not skip from the ledger;
                        never: run every bug that has a target_tag
  --limit LIMIT         only the first N bugs after skip
  --timeout TIMEOUT     agent seconds, including compile and boot (default 5400, 90 minutes). 0 means no limit
  --model MODEL
  --log-dir LOG_DIR
  --dry-run
```

`run_repair_claude.py --help` 的参数与上面一致。

## 这是怎么工作的

编排器按 `dataset/dataset.json` 里该发行版有 `target_tag` 的 bug 逐个处理。每个 bug 先 checkout 下游源码，然后启动 Agent。Agent 自己用 Module 1 编译并开机，再改 C PoC。默认 2 小时，从 Agent 开始算，编译和开机都算在里面。2 小时内没修出来就停，并记 FALSE。`module2/run_c_once.sh` 要求 Module 1 已经开到 SSH。成功或失败写在 `module2/runs/<distro>/summary.csv`。`--skip success` 跳过的是这张表里已经为 TRUE 的 bug。

准备阶段的脚本可以重复执行。已有的裸库、非空资产和普通文件形态的磁盘会跳过。

### 资产和镜像

`bash dataset/prepare_dataset.sh` 在 `dataset/<distro>/` 下克隆五个裸库，不建工作树。这些目录留在本机，不提交。

| 目录 | origin |
| --- | --- |
| `dataset/ubuntu/ubuntu.git` | `https://git.launchpad.net/~ubuntu-kernel/ubuntu/+source/linux/+git/jammy` |
| `dataset/debian/debian.git` | `https://salsa.debian.org/kernel-team/linux.git` |
| `dataset/fedora/fedora.git` | `https://gitlab.com/cki-project/kernel-ark.git` |
| `dataset/suse/suse.git` | `https://github.com/SUSE/kernel.git` |
| `dataset/linux/linux.git` | `https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git` |

`python3 dataset/prepare_assets.py` 把 syzbot 上的材料写到 `dataset/assets/<bug-id>/inputs/`：`repro.c`、`repro.syz`、`report.reference`、`console.log.reference`、上游 `kernel.config`，再用 `linux/linux.git` 的 `git show` 写 `fix.diff`。页面没有 C repro 时，用 `syzkaller/bin/syz-prog2c` 把 `repro.syz` 转成 `repro.c`。`SYZ_PROG2C` 可以改这个二进制的路径。

```text
usage: prepare_assets.py [-h] [--bug-id BUG_ID] [--dataset DATASET]
                         [--root ROOT] [--delay DELAY]

  --bug-id BUG_ID    One 20-hex bug id. Overrides --dataset.
  --dataset DATASET
  --root ROOT        Asset root. Default: dataset/assets
  --delay DELAY      Seconds between bugs.
```

`bash dataset/prepare_images.sh` 做 QEMU 根文件系统。arm64 需要 `qemu-user-static`。`SIZE_MB` 默认 2048。只做 amd64：`bash dataset/prepare_images.sh amd64`。

| 产物 | 系统 |
| --- | --- |
| `dataset/images/linux-amd64.img` 和 `linux-amd64.img.key` | Debian bullseye |
| `dataset/images/linux-arm64.img` 和 `linux-arm64.id_rsa` | Debian bookworm |

### Module 0：下游源码

`bash module0/checkout.sh [distro] <bug_id> [--force]`

发行版是 `ubuntu`、`debian`、`fedora`、`suse`。不写发行版时，依次处理这个 bug 所有有 `target_tag` 的发行版。结果在 `dataset/<distro>/<bug_id>_<arch>/`，源码不含 `.git`，配置是发行版自己的 `.config`。这一步不编译，也不打开 KASAN/KCOV。

`dataset.json` 里每个 bug 的键就是 `ubuntu`、`debian`、`fedora`、`suse`、`linux`，和目录名相同。`linux.fix_commit` 只给资产阶段写 `fix.diff`，Module 0 不 checkout 上游。

### Module 1：编译并开机到 SSH

编排脚本自己不调用这两条命令，只做 Module 0 的 checkout。Agent 启动后，如果这个 bug 还没有 `ssh_ready` 为 `true` 的结果，要先跑它们，再跑 PoC。`module2/run_c_once.sh` 不另写一套 QEMU 参数，它读 `module1/runs/<distro>/<bug-id>/result.json` 里已经能 SSH 的那台机器，只新开一个端口和一块 overlay。没有这份结果，或者 `ssh_ready` 不是 `true`，它就拒绝跑 PoC。

```text
python3 module1/tools/compile.py --distro DISTRO --bug-id BUG_ID
python3 module1/tools/qemu_run.py --distro DISTRO --bug-id BUG_ID
```

`compile.py` 复用 Module 0 的 `.config`，只额外打开 KASAN/KCOV 和默认网卡需要的符号。树已经编过就跳过。`qemu_run.py` 对母盘做 qcow2 overlay，开到 SSH。内核树路径在 `module1/tools/config.yaml`，根文件系统路径在 `module1/references/qemu-boot-exp/defaults/linux-amd64.yaml`（arm64 是同目录的 `linux-arm64.yaml`），都相对 `module1/` 解析。

### Module 2：改编 PoC

两个编排脚本先 checkout，然后启动 Agent。Agent 负责 `compile.py` 和 `qemu_run.py`。默认 `--timeout 5400`（90 分钟），没有 `max_turns`。台账变成 TRUE 会提前停。时间用完还没崩，要写明没有在这段时间里成功，并记 FALSE。

还没有 `ssh_ready=true` 时，Agent 先编译再开机，然后跑原始 `repro.c`。只有这次 `console.log` 显示漏洞路径的模块或 config 缺失时，才让 Module 1 用 `--set-builtin` 重编。内核源码和 `.config` 只通过 Module 1 改。
