# Altare us-1 远程 Worker 部署与运维手册

本文档说明如何在 **Altare us-1**（Ubuntu 24.04 常驻容器）部署 X_Download 远程下载与上传节点，并与 **HK Flexus** 主控节点完成联调、观测、回滚和日常故障排查。

---

## 一、架构概览

X_Download 采用 **「单主控单写者 + 远程批处理 Worker」** 架构：

1. **HK Flexus（主控节点 + SQLite 单写者）**
   - 唯一持有并写入 `xdl_queue.sqlite3`，负责账号巡检、任务队列调度、租约（lease）管理、失败退避重试与 Web UI 服务。
   - 承担轻量下载任务及 **受保护账号（`PROTECTED_ACCOUNTS`）** 的本地粘性执行（或代理出口访问）。
2. **Altare us-1（常驻容器远程 Worker）**
   - 运行在 Ubuntu 24.04 容器中，以 **`tini` 作为 PID 1**，**没有 `systemd` / `systemctl`**。
   - 容器常驻在线，但 **不常驻运行 Python 守护进程**：Flexus 调度器在需要派发重任务/大批量批次时，通过 SSH 调用 `deploy/altare/run_batch.sh`，向 `stdin` 传入 JSON 批次清单，由 `python -m xdl.worker --batch-stdin` 执行后流式输出 NDJSON 事件到 `stdout` 并退出。
   - 每次批处理由 `run_batch.sh` 自动创建隔离临时目录 `BATCH_TEMP_DIR`（位于 `${XDL_TEMP_DIR:-/tmp}/xdl-altare-batch.XXXXXX`），并在进程 `EXIT` / `INT` / `TERM` 时自动 `rm -rf` 清理。
3. **直连 US 出口与 Google Drive**
   - `deploy/altare/run_batch.sh` 强制导出 `XDL_NODE_ROLE="altare"` 与 `HK_PROXY_ENABLED="false"`，所有媒体抓取直接走 Altare US 出口、媒体上传直接对接 Google Drive（不绕行 HK Flexus 代理），最大化释放 US 带宽并降低主控负载。

```text
[HK Flexus 主控] ──(SSH stdin JSON 批次)──> [Altare us-1 容器: deploy/altare/run_batch.sh]
   ├─ SQLite 单写者                             ├─ XDL_NODE_ROLE=altare
   ├─ 调度 / 租约 / 心跳观测                    ├─ HK_PROXY_ENABLED=false (直连 US 出口)
   ├─ 受保护账号粘性本地执行                    ├─ rclone 直传 Google Drive
   └─ Web UI 节点状态与派单开关 <──(stdout NDJSON 事件回写)──┘
```

---

## 二、Altare 侧部署步骤

以下操作在 **Altare us-1 容器** 内执行（建议以专用非特权用户或部署用户操作，假设仓库目录为 `/opt/X_Download`）。

### 1. 环境准备

确认容器内已安装基础工具（若缺失请用 `apt-get` 安装）：

```bash
apt-get update
apt-get install -y git python3 python3-venv python3-pip ffmpeg rclone openssh-server curl
```

> **提示**：Altare 容器磁盘通常约为 **15 GiB**，安装系统包后建议执行 `apt-get clean && rm -rf /var/lib/apt/lists/*` 释放空间，并确保容器内的 `sshd` 服务已随容器启动脚本正常监听。

### 2. 克隆仓库并执行安装脚本

```bash
git clone <YOUR_REPO_URL> /opt/X_Download
cd /opt/X_Download
bash deploy/altare/install.sh
```

`deploy/altare/install.sh` 会自动完成以下工作（不使用 `systemd`）：
- 检查 `ffmpeg`、`rclone`、`python3` 是否可用；
- 创建并初始化 `/opt/X_Download/.venv`，安装 `requirements.txt`；
- 初始化 `data/`、`data/tmp/`、`data/logs/`、`data/run/` 目录（其中 `data/` 与 `data/run/` 权限为 `700`）；
- 若 `/opt/X_Download/.env` 不存在，则从 `.env.example` 复制生成 `.env` 并设置 `chmod 600`。

### 3. 放置 Google Drive 配置（`rclone.conf`）

将 rclone 配置文件放置到 `/opt/X_Download/data/rclone.conf`（与 `.env` 中 `RCLONE_CONFIG_PATH` 一致），并限制权限为 `600`：

```bash
cat > /opt/X_Download/data/rclone.conf <<'EOF'
[gdrive]
type = drive
client_id = <GDRIVE_CLIENT_ID>
client_secret = <GDRIVE_CLIENT_SECRET>
scope = drive
token = <RCLONE_TOKEN_JSON>
EOF
chmod 600 /opt/X_Download/data/rclone.conf
```

验证 rclone 连通性（应能正常列出根目录，不报错）：

```bash
rclone lsd gdrive: --config /opt/X_Download/data/rclone.conf
```

### 4. 配置独立第二套 X Cookie（推荐）

为避免同一套 X Cookie 同时在 HK（Flexus）与 US（Altare）两地登录触发风控或相互挤下线，建议为 Altare 配置 **独立第二套 Cookie**（Set B）：

- **方式 A（推荐，环境变量 Base64）**：在 Altare `/opt/X_Download/.env` 中写入：
  ```dotenv
  X_COOKIES_TXT_B=<BASE64_COOKIES_TXT_B>
  ```
  > 注：若当前版本仅读取通用字段，也可同步核对 `.env` 中的 `X_COOKIES_TXT_B64` 或优先使用方式 B 的文件挂载。
- **方式 B（本地 Netscape `cookies.txt` 文件）**：将第二套 Cookie 文件写入 `/opt/X_Download/data/cookies_altare.txt` 并设 `chmod 600`，然后在 Altare `/opt/X_Download/.env` 中指定：
  ```dotenv
  X_COOKIES_FILE=/opt/X_Download/data/cookies_altare.txt
  ```

同时在 Altare `/opt/X_Download/.env` 中建议确认以下参数（**切勿写入真实密钥到 Git 仓库**）：

```dotenv
XDL_NODE_ROLE=altare
XDL_HOME=/opt/X_Download/data
XDL_TEMP_DIR=/opt/X_Download/data/tmp
XDL_LOG_DIR=/opt/X_Download/data/logs
XDL_RUN_DIR=/opt/X_Download/data/run
RCLONE_REMOTE=gdrive
RCLONE_CONFIG_PATH=/opt/X_Download/data/rclone.conf
GDRIVE_UPLOAD_PROFILE=fast
HK_PROXY_ENABLED=false
XDL_DISK_MIN_FREE_MB=2048
```

### 5. 配置 SSH 公钥认证

在 **Altare 容器** 中为 SSH 登录用户写入来自 HK Flexus 的公钥：

```bash
mkdir -p ~/.ssh
chmod 700 ~/.ssh
echo "<YOUR_FLEXUS_SSH_PUBLIC_KEY>" >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

在 **HK Flexus 主控** 上保存对应的私钥到 `<YOUR_SSH_KEY_PATH>`，并确保权限正确：

```bash
chmod 600 <YOUR_SSH_KEY_PATH>
```

### 6. 日常代码更新

当仓库更新时，在 Altare 容器执行：

```bash
cd /opt/X_Download
bash deploy/altare/update.sh
```

`update.sh` 会执行 `git pull --ff-only` 并升级 `.venv` 内的 Python 依赖，不依赖任何服务管理器重启。

---

## 三、Flexus 主控开启步骤

以下操作在 **HK Flexus 主控节点** 执行。

### 1. 配置 Flexus `.env` 中的 `XDL_ALTARE_*` 参数

编辑 HK Flexus 的 `/opt/X_Download/.env`，参考 `.env.example` 填写 Altare 相关变量（以下均为占位符示例）：

```dotenv
# 开启 Altare 远程 worker 派单
XDL_ALTARE_ENABLED=true

# Altare SSH 连接信息
XDL_ALTARE_SSH_HOST=<ALTARE_SSH_HOST>
XDL_ALTARE_SSH_PORT=<ALTARE_SSH_PORT>
XDL_ALTARE_SSH_USER=<ALTARE_SSH_USER>
XDL_ALTARE_SSH_KEY_PATH=<YOUR_SSH_KEY_PATH>
XDL_ALTARE_REMOTE_REPO_DIR=/opt/X_Download

# 调度、并发与磁盘保护参数（按需调整）
XDL_ALTARE_WORKER_CONCURRENCY=2
XDL_ALTARE_BATCH_MAX_BYTES=2147483648
XDL_DISK_MIN_FREE_MB=2048
```

> **提示**：具体支持的全部 `XDL_ALTARE_*` 超时/租约字段以主控仓库 `.env.example` 为准。

### 2. SSH 非交互连通性测试

在重启主控前，务必先从 HK Flexus 测试免密非交互 SSH 登录及远端脚本可执行状态（首次连接可提前将主机指纹写入 `known_hosts`，避免主控调度阻塞）：

```bash
ssh-keyscan -p <ALTARE_SSH_PORT> <ALTARE_SSH_HOST> >> ~/.ssh/known_hosts

ssh -o BatchMode=yes -o ConnectTimeout=10 \
  -i <YOUR_SSH_KEY_PATH> -p <ALTARE_SSH_PORT> \
  <ALTARE_SSH_USER>@<ALTARE_SSH_HOST> \
  "cd /opt/X_Download && test -x deploy/altare/run_batch.sh && .venv/bin/python -V && ffmpeg -version | head -n 1 && rclone version | head -n 1"
```

确认命令返回退出码 `0` 且无任何交互提示。

### 3. 重启主控并执行单任务冒烟验证

1. 在 HK Flexus 重启调度/Web 服务，使 `XDL_ALTARE_ENABLED=true` 生效。
2. 先在 Altare 侧或通过 Flexus 进行一次 **空批次 / 单推文冒烟测试**（确保 `run_batch.sh` 可读入 `--batch-stdin` 并退出码为 `0`）：
   ```bash
   ssh -o BatchMode=yes -i <YOUR_SSH_KEY_PATH> -p <ALTARE_SSH_PORT> \
     <ALTARE_SSH_USER>@<ALTARE_SSH_HOST> \
     "bash /opt/X_Download/deploy/altare/run_batch.sh" <<'EOF'
   {"batch_id":"smoke_test_001","tasks":[]}
   EOF
   ```
3. 通过 Web UI 或 CLI 下发 **1 个非受保护测试推文/轻量账号任务**，检查：
   - Flexus 调度日志显示批次已派发到 Altare；
   - Altare 下载完成并直传 Google Drive；
   - Flexus SQLite 队列正常收到 `tweet_completed` 事件、记录 Google Drive 链接，且 Altare `BATCH_TEMP_DIR` 在批次结束后已自动删除。

### 4. Web UI 节点状态观测与「暂停 Altare 派单」

开启后，打开 HK Flexus **Web UI 节点状态区**：
- **心跳与在线状态**：确认 Altare 节点最近心跳时间持续刷新、连通状态正常；
- **任务计数观测**：查看 Altare 节点的当前运行中（in-flight）、已完成（completed）、失败/回收（failed/reclaimed）计数；
- **「暂停 Altare 派单」开关**：维护 Altare 容器或更新代码前，可在 Web UI 打开 **「暂停 Altare 派单」**。主控会停止向 Altare 分配新批次，等待当前在途批次自然完成后即可安全维护，而无需中断 Flexus 主控本身。

---

## 四、回滚方法（无损切回 Flexus 单机模式）

当 Altare 节点出现故障、网络异常或需要下线维护时，可随时 **零数据损失** 回退至 HK Flexus 单机（或原有模式）：

1. （可选，推荐）先在 Flexus Web UI 节点状态区开启 **「暂停 Altare 派单」**，等待当前正在执行的小批次收尾。
2. 编辑 HK Flexus `/opt/X_Download/.env`，关闭 Altare 开关：
   ```dotenv
   XDL_ALTARE_ENABLED=false
   ```
3. 重启 HK Flexus 主控服务。
4. **回滚效果**：
   - 主控不再通过 SSH 派发任务至 Altare；
   - 已发出但尚未完成确认的任务，在租约（lease）到期后会被 Flexus 主控自动回收并由本地调度器接管重跑；
   - 因只有 HK Flexus 单点写入 `xdl_queue.sqlite3`，不会出现数据库锁冲突或状态撕裂。

---

## 五、常见故障排查

### 1. SSH 不通 / 连接超时

- **常见现象**：Flexus 日志出现 SSH `Connection timed out`、`Permission denied (publickey)`、`Host key verification failed`。
- **排查要点**：
  1. 在 Flexus 手动执行第三节中的 `ssh -o BatchMode=yes ...` 命令，确认底层网络、容器端口映射（`<ALTARE_SSH_PORT>`）及安全组规则畅通；
  2. 检查 Altare 容器内 `sshd` 是否存活（`pgrep -a sshd`）；
  3. 检查 Flexus 私钥权限（必须 `chmod 600 <YOUR_SSH_KEY_PATH>`）及 Altare `~/.ssh`（`700`）与 `authorized_keys`（`600`）权限；
  4. 确认 Flexus 已提前通过 `ssh-keyscan` 写入主机指纹，未因首次确认主机指纹而卡死；
  5. 若跨境网络抖动导致连接偏慢，可适当调大 `XDL_ALTARE_*` 中的 SSH 超时阈值。

### 2. 租约过期回收（Lease Expired / Reclaimed）

- **常见现象**：Altare 批次尚未返回结束，Flexus 认定该批次租约超时并将任务重新放回待调度队列，随后可能出现重复抓取。
- **排查要点**：
  1. 检查 Altare `data/logs/` 对应时间段的日志，确认是否因单批视频过多/过大、Google Drive 上传限速或网络中断导致单批耗时超出租约窗口；
  2. 检查容器是否发生过 OOM 或被宿主重建（`dmesg` / 运行时间）；
  3. 降低单批预算（调小 `XDL_ALTARE_BATCH_MAX_BYTES`）并适当控制并发数（`XDL_ALTARE_WORKER_CONCURRENCY`），让每个批次在较短时间内完成上报。

### 3. 15 GiB 磁盘空间不足与容量调优

- **常见现象**：下载或 ffmpeg 混流阶段报错 `No space left on device`，或任务因磁盘水位保护被跳过/失败。
- **原因与调优**：
  - Altare us-1 容器总空间仅约 **15 GiB**，需扣除系统、`ffmpeg`、`.venv` 依赖占用的空间。
  - 在 Flexus `.env` 中调小 **`XDL_ALTARE_BATCH_MAX_BYTES`**（例如从 `2 GiB` 下调至 `1073741824` 即 `1 GiB`），控制单次 SSH 批次下发的媒体体积预算；
  - 在 Altare 与 Flexus `.env` 中配置 **`XDL_DISK_MIN_FREE_MB`**（默认 `2048`，即保留至少 `2 GiB` 可用余量，可按需调整为 `2048`～`3072`）防止磁盘被打满；
  - 正常情况下 `run_batch.sh` 的 `trap cleanup EXIT INT TERM` 会删除临时目录；若进程曾被 `SIGKILL` 强杀，可手动检查并清理残留目录：
    ```bash
    df -h /opt/X_Download /tmp
    ls -ld /opt/X_Download/data/tmp/xdl-altare-batch.* /tmp/xdl-altare-batch.* 2>/dev/null || true
    rm -rf /opt/X_Download/data/tmp/xdl-altare-batch.* /tmp/xdl-altare-batch.*
    ```

### 4. 受保护账号（`PROTECTED_ACCOUNTS`）路由异常

- **设计约束**：Altare 的 `deploy/altare/run_batch.sh` 显式强制 `HK_PROXY_ENABLED="false"`，且不连接 HK 代理出口，因此 **所有受保护账号必须且只能粘性路由到 HK Flexus 本机执行**，严禁派发到 Altare。
- **排查要点**：
  1. 检查 HK Flexus `.env` 中 `PROTECTED_ACCOUNTS` 是否正确包含目标账号（英文逗号分隔、**小写且不带 `@`**）；
  2. 修改 `PROTECTED_ACCOUNTS` 后需重启 Flexus 主控使新路由表生效；
  3. 若需测试 Altare 派单，请使用未列入 `PROTECTED_ACCOUNTS` 的普通公开测试账号。
