# DriftKaller：面向下游 Linux 内核的漂移感知 PoC 迁移框架

对应论文：*DriftKaller: Drift-Aware PoC Migration to Downstream Linux Kernels*（[`arXiv:2612.07666`](https://arxiv.org/pdf/2612.07666)）。

运行环境要求：Debian 或 Ubuntu（x86_64）主机，具有 `sudo` 权限（用于构建 QEMU 根文件系统镜像），Python 3.11 或更新版本。有 `/dev/kvm` 且当前用户在 `kvm` 组时自动启用 KVM 硬件加速，否则自动退回 TCG。

---

## 一、模块结构（与论文 Section 4 一一对应）

- **`dataset/`（基准数据集与目标内核源码准备，Sec. 3.1.2）**
  - `dataset.json`：130 个上游漏洞、4 个发行版 `target_tag` 与上游 `fix_commit`。
  - `prepare_dataset.sh` / `prepare_assets.py` / `prepare_images.sh`：克隆裸仓库、下载 syzbot PoC 资产、构建 QEMU 磁盘镜像。
  - `checkout.sh` / `config.py` / `target_tag.py`：提取指定漏洞的下游内核源码（`target_tag`）或上游漏洞版本源码（`<fix_commit>~1`）并生成基线 `.config`。
- **`module1/`（Module 1：Configuration Options Adaptation，配置选项适配，Sec. 4.2）**
  - `tools/dependency_agent.py`：离线资源依赖分析智能体（Fig. 4 SOP + Fig. 5 工具 `query_config_dependencies`、`submit_resource_mapping`），输出全局资源-配置映射表 `references/global_resource_config_map.json`（$\mathcal{M}: \mathcal{R} \to \mathcal{C}$，仓库已预置可直接复用）。
  - `tools/poc_inference.py`：在线通过 Syzlang 正则匹配识别候选 PoC 引用的资源 $\mathcal{R}_{poc}$ 并查表推导 $\mathcal{C}_{poc}$（仅开启布尔与三态选项 `=y`，不改动字符串与数值选项）。
  - `tools/compile.py`：启用 $\mathcal{C}_{poc}$ 及 `KASAN`/`KCOV`/`FTRACE` 并编译目标内核。
- **`module2/`（Module 2：QEMU Settings Adaptation，QEMU 启动配置适配，Sec. 4.3）**
  - `tools/qemu_run.py` & `tools/qemu_boot.py`：带 `earlyprintk=serial`、`console=ttyS0`、`systemd.show_status=1`、`systemd.log_target=console` 启动编译后的内核并检测 SSH。
  - `tools/qemu_adapter.py` & `tools/skill_bank.py`：启动失败时检索 `references/qemu-boot-exp/` 技能库，驱动 **Refine Agent**（Fig. 7a）迭代修正 QEMU 参数并记录轨迹池 `trajectory_pool.json`；成功进入 SSH 后由 **Skill Evolution Agent**（Fig. 7b）对比失败/成功轨迹提炼新技能写回技能库。
- **`module3/`（Module 3：Iterative Runtime State Driven PoC Migration，运行时状态驱动的迭代 PoC 迁移，Sec. 4.4）**
  - `run_c_once.sh` & `tools/ftrace_runner.py` & `tools/divergence_agent.py`：在 `ENABLE_FTRACE=1` 下采集并对齐上下游函数轨迹 $\mathcal{F}^\uparrow$ 与 $\mathcal{F}_i^\downarrow$，由 **Divergence Record Extraction Agent**（Fig. 10a）提取关键分支变量探针 $DivR^\uparrow, DivR_i^\downarrow$。
  - `tools/instrumentation.py` & `tools/diagnosis_agent.py`：可逆注入 `printk` 探针采集 $\mathcal{S}^\uparrow$ 与 $\mathcal{S}_i^\downarrow$（采集后自动恢复干净内核源码），由 **Runtime State Diagnosis Agent**（Fig. 10b）生成诊断记录 $DiagR = (\Delta, \mathcal{E}, \mathcal{G})$。
  - `tools/poc_repair_agent.py` & `tools/migrate_loop.py`：由 **PoC Repair Agent**（Fig. 10c）结合 Syzlang 生成候选 PoC $p_{i+1}$；若引入新的配置依赖则自动回跳 **Module 1** 重编并经 **Module 2** 复用已验证 QEMU 配置启动，直至 `crash_matcher.py` 确认复现上游 KASAN 崩溃。

---

## 二、环境安装与数据准备

> 准备阶段的三个脚本均可重复执行：已存在的裸库、非空资产目录和已构建好的磁盘镜像会自动跳过。

### 1. 安装宿主机依赖与 Python SDK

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

### 2. 安装本地 Go 并编译 `syzkaller`（`syz-prog2c` 与 Syzlang 描述）

Go 1.26.1 解压在仓库内 `.local/go`，不会修改系统 `/usr/local/go`（新开终端重编 `syzkaller` 时需再次 `export PATH`）：

```bash
mkdir -p .local
curl -fsSL -o .local/go.tar.gz https://go.dev/dl/go1.26.1.linux-amd64.tar.gz
tar -C .local -xzf .local/go.tar.gz
export PATH="$PWD/.local/go/bin:$PATH"
git clone --depth 1 https://github.com/google/syzkaller.git syzkaller
make -C syzkaller prog2c
```

### 3. 配置大模型 Agent SDK 登录 / 模型参数

- **Claude Code SDK（`--backend claude`，默认）**：复用本机已有的 `claude` 登录态，或配置环境变量 `ANTHROPIC_API_KEY`（接入兼容端点如 `DeepSeek-V4-Flash` 或 `Grok-4.6` 时同时配置 `ANTHROPIC_BASE_URL`）。可通过 `--model <模型名>` 或 `export AGENT_MODEL=<模型名>` 指定具体模型。
- **Codex SDK（`--backend codex` / `run_repair_codex.py`）**：复用本机已有的 `codex` 登录态或 `OPENAI_API_KEY`。

### 4. 准备内核裸仓库、syzbot 资产与 QEMU 根文件系统

#### 方式 A：完整数据集准备（全部 130 个 bug + amd64/arm64 镜像）

```bash
bash dataset/prepare_dataset.sh      # 在 dataset/<distro>/ 下克隆 ubuntu/debian/fedora/suse/linux 五个裸库
python3 dataset/prepare_assets.py    # 下载 repro.c、repro.syz、report.reference、kernel.config、fix.diff 等到 dataset/assets/<bug-id>/inputs/
bash dataset/prepare_images.sh       # 构建 dataset/images/linux-amd64.img 与 linux-arm64.img
```

#### 方式 B：单 bug 快速验证准备（仅下载 1 个 bug 资产并只做 amd64 镜像）

```bash
bash dataset/prepare_dataset.sh
python3 dataset/prepare_assets.py --bug-id 03d7b43290037d1f87ca
bash dataset/prepare_images.sh amd64
```

---

## 三、如何运行（`run`）

### 1. 先预览将要运行的任务（`--dry-run`）

不检出源码、不编译、不开机、不调用大模型，仅检查待运行队列：

```bash
python3 run_driftkaller.py dataset/dataset.json \
  --distro ubuntu --limit 5 --dry-run
```

### 2. 端到端运行单个指定漏洞（`--bug-id`）

```bash
python3 run_driftkaller.py dataset/dataset.json \
  --distro ubuntu --bug-id 03d7b43290037d1f87ca
```

### 3. 并行批量运行整个发行版（支持断点续跑）

`--skip success` 会自动跳过 `module3/runs/<distro>/summary.csv` 中已经为 `TRUE` 的漏洞，方便中断后继续：

```bash
# 主入口（默认使用 Claude Code SDK）
python3 run_driftkaller.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success

# 或使用固定后端入口（参数完全一致）
python3 run_repair_claude.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success

python3 run_repair_codex.py dataset/dataset.json \
  --distro ubuntu --jobs 5 --skip success
```

### 4. 运行消融实验与切换基座模型（对应论文 Sec. 5.2 Table 2）

```bash
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m1          # w/o M1：关闭配置选项需求推断
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m2-skills   # w/o M2：关闭 QEMU 经验技能库与技能演化
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --no-m3          # w/o M3：关闭运行时状态驱动迭代修复
python3 run_driftkaller.py dataset/dataset.json --distro ubuntu --model deepseek-v4-flash
```

### 5. 完整命令行参数说明（`--help`）

```text
usage: run_driftkaller.py [-h] --distro {ubuntu,debian,fedora,suse}
                          [--bug-id BUG_ID] [--jobs JOBS]
                          [--skip {success,running,any,never}] [--limit LIMIT]
                          [--timeout TIMEOUT] [--backend {claude,codex}]
                          [--model MODEL] [--log-dir LOG_DIR] [--no-m1]
                          [--no-m2-skills] [--no-m3] [--dry-run]
                          dataset

  dataset               dataset/dataset.json
  --distro              目标发行版：{ubuntu,debian,fedora,suse}
  --bug-id BUG_ID       仅运行该 20 位十六进制 bug-id
  --jobs JOBS           并发迁移任务数（默认 2）
  --skip                success（默认）：跳过台账已为 TRUE 的 bug；
                        any：跳过台账中已有记录（TRUE 或 FALSE）的 bug；
                        running / never：不按台账跳过
  --limit LIMIT         过滤后仅运行前 N 个 bug（0 表示不限制）
  --timeout TIMEOUT     单任务总时间预算（秒，涵盖 M1 编译 + M2 启动 + M3 修复，默认 5400 即 90 分钟）
  --backend             Agent SDK 后端：{claude,codex}（默认 claude）
  --model MODEL         指定模型名（也可通过环境变量 AGENT_MODEL 设置）
  --log-dir LOG_DIR     自定义 Agent 轨迹日志目录
  --no-m1 / --no-m2-skills / --no-m3   论文消融实验开关
  --dry-run             仅打印运行计划并退出
```

---

## 四、分模块独立运行（用于单步调试）

除了通过 `run_driftkaller.py` 一键自动串联外，也可以对任意 bug 按模块逐步手动执行：

```bash
# 0. 提取下游目标内核源码与基线 .config（可选再提取上游 linux 漏洞版本源码）
bash dataset/checkout.sh ubuntu 03d7b43290037d1f87ca
bash dataset/checkout.sh linux  03d7b43290037d1f87ca

# 1. Module 1：配置需求推断与下游内核编译（可选先单独查看推断出的 R_poc 与 C_poc）
python3 module1/tools/poc_inference.py \
  --poc dataset/assets/03d7b43290037d1f87ca/inputs/repro.c \
  --tree dataset/ubuntu/03d7b43290037d1f87ca_amd64
python3 module1/tools/compile.py --distro ubuntu --bug-id 03d7b43290037d1f87ca

# 2. Module 2：QEMU 启动参数适配（直到 result.json 中 ssh_ready=true）
python3 module2/tools/qemu_adapter.py --distro ubuntu --bug-id 03d7b43290037d1f87ca --backend claude

# 3. Module 3：运行时状态驱动迭代 PoC 迁移
python3 module3/tools/migrate_loop.py --distro ubuntu --bug-id 03d7b43290037d1f87ca --arch amd64 --backend claude
```

---

## 五、输出结果与产物位置

> **说明**：`module1/runs/`、`module2/runs/` 和 `module3/runs/` 均为**运行时自动生成的输出目录**（已在 `.gitignore` 中忽略），刚克隆的干净仓库里不会预先存在；首次运行迁移任务结束时，会自动创建目录并写入 `summary.csv`。

- **`module3/runs/<distro>/summary.csv` & `summary.md`**：该发行版的总台账（记录每个 `bug_id` 为 `TRUE` 或 `FALSE`）。
- **`module3/runs/<distro>/<bug-id>/repro/`**：迁移成功（`TRUE`）时自动校验并归档的**最终下游漏洞报告包**，包含适配后的内核 `config`、QEMU 配置 `runner_config.json` 与 `qemu-argv.txt`、触发崩溃的下游 PoC、`console.log`、KASAN 栈 `stack.txt` 及 `report.json`。
- **`module3/runs/<distro>/<bug-id>/iter-NN/`**：每轮迭代生成的 `divergence_record.json`（$DivR$）、`runtime_states.json`（$\mathcal{S}^\uparrow, \mathcal{S}_i^\downarrow$）、`diagnosis_record.json`（$DiagR$）和 `repair_result.json`。
- **`module2/runs/<distro>/<bug-id>/`**：`result.json`（已就绪 QEMU 环境）、`trajectory_pool.json`（启动修复轨迹池）与 `skill_evolution.json`。
- **`module1/runs/<distro>/<bug-id>/`**：`poc_requirements.json`（推断出的资源与配置项）与 `compile.json`、`compile.log`。
