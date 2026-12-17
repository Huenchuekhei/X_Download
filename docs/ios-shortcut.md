# iOS 快捷指令（TVDL 一键安装版）

通过 XDL 的 iOS 快捷指令接入，在 iPhone 的 X App 中点击 **分享 → XDL 下载**，即可直接弹出 **视频下载时长限制框** 并派发到远程服务器异步后台下载（默认同时下载 **图片 + 视频**，并遵循服务器已配置的 X Cookie 与 Google Drive 自动同步规则）。

---

## 一、一键安装链接（推荐，像 TVDL 一样点开即装）

已在项目内置由 Apple 证书签名的 `.shortcut` 安装包，无需 Mac、无需手动拼装动作，个人 Token 与服务器域名在添加后本机填写、不会发送给第三方签名服务：

1. **在 iPhone Safari 打开一键安装页面**：
   `https://你的域名/shortcut`
   （或直接在网页端右侧 **iOS 快捷指令** 卡片点击 **一键获取 XDL 快捷指令** / **复制一键安装链接**）
2. 点击页面上的 **一键获取 XDL 快捷指令**，在 Safari 下载提示中选择 **下载** → 点下载栏打开 **XDL下载.shortcut** → 直接点 **添加快捷指令**。
3. **粘贴服务器地址与 Token**：
   - 在「快捷指令」App 中点击 **XDL下载** 右上角 **`…`** 进入编辑；
   - 第 1 个「文本」框（默认留空）：直接粘贴你的 **XDL 服务器地址**（可直接填纯 IP 或域名如 `1.2.3.4`、`1.2.3.4:8765`，快捷指令会自动补 `http://`；若服务器已配 HTTPS 证书则填 `https://你的域名`；多粘贴的空格、换行、全角标点、末尾 `/` 或误拼接的 `https://http://` 都会自动清洗）；
   - 第 2 个「文本」框：粘贴 **Shortcut API Token**（登录 XDL 网页端，在「iOS 快捷指令」卡片复制；若服务器为无密码本地模式留空即可，多余空白与换行也会自动清理），然后点 **完成**。
   > 注：`WFWorkflowImportQuestions` 已刻意留空，因为 iOS 18.5+ / iOS 26 的「快捷指令」在导入提问页回答完毕后点击“添加快捷指令”存在系统级卡死 Bug；改为添加后直接在顶部两个文本框配置即可稳定添加。
4. **开始使用**：
   - 在 iPhone 的 X App 打开任意推文或博主主页 → 点 **分享 → XDL 下载**；
   - 也可以复制链接后直接点桌面快捷指令图标，会自动读取剪贴板链接。

---

## 二、交互逻辑说明

| 分享内容类型 | 手机端弹窗流程 | 服务器行为 |
| :--- | :--- | :--- |
| **博主主页 / 普通推文 / 纯转发** | 跳过范围菜单 → 直接弹出**视频时长限制框** | 默认下载图片 + 该博主全部媒体（更新全局时长设置并立即入队启动，不覆盖已在排队任务原有规则） |
| **引用转发（Quote Tweet）** | 先弹出二选一菜单：<br>1. `只下载这个链接的`<br>2. `下载 @原作者 全部媒体`（优先原视频作者）<br>→ 再弹出**视频时长限制框** | 选择单条时以独立「单条推文」任务入队（失败重试也仅重跑该推文）；选择博主则下载其全部媒体。均立即异步启动并返回通知 |

### 视频时长限制选项（同步更新网页全局设置 + 绑定本次任务）

- `不限时长`
- `≤ 1 分钟`
- `≤ 3 分钟`
- `≤ 5 分钟`
- `≤ 10 分钟`
- `自定义时长`（弹窗手填，支持 `90` 秒、`01:30` 或 `2m` / `1m30s`）

---

## 三、单条推文下载（POST /api/shortcut/single，不加入博主监控）

如果你只想在 iPhone 看到某条推文时**临时下载这一条推文**（不订阅该博主、不写入 `accounts` 监控名单、不触发博主全量补采），可直接调用专用的单条推文接口：

- 请求方法：`POST`
- 接口地址：
  - 示例地址：`http://183.87.153.212:18080/api/shortcut/single`
  - 通用模板：`http://<服务器地址>/api/shortcut/single`（已配置 HTTPS 时使用 `https://<域名>/api/shortcut/single`）
- 请求头（Headers）：
  - `Content-Type`: `application/json`
  - `X-XDL-Token`: `<Token>`（或使用 `Authorization: Bearer <Token>`；Token 可在网页端「设置 → iOS 快捷指令」复制）
- 请求体（JSON Body）：
  ```json
  {
    "url": "https://x.com/NASA/status/1899999999999999999",
    "media_type": "all",
    "max_duration": 0
  }
  ```
  - `url`（必填）：推文链接（支持 `x.com`、`www.x.com`、`mobile.x.com`、`twitter.com`、`www.twitter.com`、`mobile.twitter.com`，自动忽略 `?s=20`、`/video/1`、`/photo/1` 等后缀，也支持省略 `https://` 前缀；也可传 `tweet_url` 字段）。仅传博主主页链接会返回 `400`。
  - `media_type`（可选）：`all`（默认，图片+视频）/ `videos` / `images`。
  - `max_duration`（可选）：最长视频时长秒数（`0` 为不限，也兼容 `maxDuration` 或 `durationChoice` + `customDuration`）。

### 响应状态码与返回 JSON

| HTTP 状态码 | `status` 字段 | 含义说明 |
| :--- | :--- | :--- |
| `202` | `queued` | 新任务已异步入队中央调度队列（不阻塞请求、不加入 `accounts` 监控） |
| `200` | `stored` | 该推文已归档至 Google Drive，`already_exists: true` 且直接返回 `drive_url` 与 `files` |
| `200` | `queued` / `running` 等 | 该推文已在中央队列中排队或下载中，`already_exists: true` 并返回原 `task_id` |
| `400` | `error` | 推文链接无效（非 X 链接、缺少推文 ID、或传入了博主主页链接） |
| `401` | `error` | 未提供或无效的 `X-XDL-Token` / `Authorization: Bearer` 令牌 |

典型返回示例：

```json
// 202 Accepted（新任务异步入队）
{
  "ok": true,
  "tweet_id": "1899999999999999999",
  "username": "nasa",
  "tweet_url": "https://x.com/nasa/status/1899999999999999999",
  "status": "queued",
  "task_status": "PENDING_LIGHT",
  "already_exists": false,
  "drive_url": null,
  "files": [],
  "task_id": 42,
  "assigned_node": "",
  "error_type": "",
  "error_message": "",
  "source": "single",
  "monitored": false,
  "title": "单条推文已入队",
  "message": "已将 @nasa 的推文 1899999999999999999 加入下载队列（不会监控该博主）"
}
```

```json
// 200 OK（已归档直接返回 Google Drive 链接）
{
  "ok": true,
  "tweet_id": "1899999999999999999",
  "username": "nasa",
  "tweet_url": "https://x.com/nasa/status/1899999999999999999",
  "status": "stored",
  "task_status": "stored",
  "already_exists": true,
  "drive_url": "https://drive.google.com/file/d/xxxx/view",
  "files": [
    {
      "filename": "nasa_2025-03-01_1899999999999999999_01.mp4",
      "file_id": "xxxx",
      "web_view_link": "https://drive.google.com/file/d/xxxx/view",
      "size_bytes": 1048576
    }
  ],
  "task_id": 42,
  "assigned_node": "altare",
  "error_type": "",
  "error_message": "",
  "source": "single",
  "monitored": false,
  "title": "推文已归档",
  "message": "推文 1899999999999999999（@nasa）已存储在 Google Drive：https://drive.google.com/file/d/xxxx/view"
}
```

### 查询单条任务进度与 Drive 链接（GET /api/shortcut/single）

可在提交后通过 `GET /api/shortcut/single` 轮询或查看结果（同样支持 `X-XDL-Token`、`Authorization: Bearer` 或查询参数 `token`）：

- 按推文 ID 查询：`GET http://<服务器地址>/api/shortcut/single?tweet_id=1899999999999999999`
- 按推文链接查询：`GET http://<服务器地址>/api/shortcut/single?url=https://x.com/NASA/status/1899999999999999999`

### iOS「快捷指令」App 手动配置步骤（单条推文直传）

1. 打开 iPhone「快捷指令」App → 点击右上角 **`+`** 新建快捷指令，命名为 **XDL 单条下载**。
2. 点击底部 **`i`**（信息）图标 → 开启 **在共享表单中显示** → 类型仅保留 **URL** 和 **文本**，并在输入动作中设置“无输入时：**从剪贴板获取**”。
3. 添加 **文本** 动作，填入你的 Shortcut Token；再添加 **文本** 动作（或直接使用 URL）填入 `http://183.87.153.212:18080/api/shortcut/single`（或你的服务器地址 `/api/shortcut/single`）。
4. 添加 **获取 URL 的内容** 动作：
   - **URL**：上一步的 `/api/shortcut/single` 地址
   - **方法**：`POST`
   - **标头**：添加 `Content-Type` = `application/json`，以及 `X-XDL-Token` = 上一步的 Token 文本
   - **请求体**：选择 **JSON**，添加文本字段 `url` = **快捷指令输入**（可选再添加 `media_type` = `all`）。
5. 添加 **如果** 判断 `词典值(drive_url)` **有任何值**：
   - 若有值：添加 **显示通知**（内容填 `词典值(message)` + `词典值(drive_url)`）或 **打开 URL** 打开 `drive_url`；
   - 否则：添加 **显示通知**，内容填 `词典值(message)`（提示已异步入队）。

### `curl` 快速验证命令

```bash
# 1. 提交单条推文下载（不加入博主监控）
curl -i -X POST http://183.87.153.212:18080/api/shortcut/single \
  -H 'Content-Type: application/json' \
  -H 'X-XDL-Token: <Token>' \
  -d '{"url":"https://x.com/NASA/status/1899999999999999999?s=20"}'

# 2. 查询单条推文状态与 Google Drive 链接
curl -sS "http://183.87.153.212:18080/api/shortcut/single?tweet_id=1899999999999999999" \
  -H 'Authorization: Bearer <Token>'
```

---

## 四、备用：手动搭建与服务端调试

如果需要自定义修改快捷指令动作，可展开网页端 **`iOS 快捷指令`** 卡片中的 **`手动搭建步骤（备用）`** 逐项组装，或按需要重新构建安装包：

```bash
# 重新生成并签名 .shortcut（一般仅在修改脚本动作后执行）
python3 scripts/build_ios_shortcut.py

# 验证服务端 Python 语法
python3 -m py_compile scripts/build_ios_shortcut.py xdl_auth.py x_downloader.py xdl_gui.py

# 重启 XDL 服务后测试公共安装页与 API
curl -I https://DOMAIN/shortcut
curl -I https://DOMAIN/shortcut/XDL.shortcut
curl -sS -X POST https://DOMAIN/api/shortcut/inspect \
  -H 'Content-Type: application/json' \
  -H 'X-XDL-Token: TOKEN' \
  -d '{"url":"https://x.com/NASA/status/1234567890"}'
```

接口一览：
- `GET /shortcut`：免登录的一键安装落地页（不含任何密码或 Token）
- `GET /shortcut/XDL.shortcut`：直接下载 Apple 已签名的 `.shortcut` 安装包（亦可在登录后访问 `/api/shortcut/download`）
- `POST /api/shortcut/single` / `GET /api/shortcut/single`：单条推文异步下载入队与状态/Drive 链接查询（不加入博主监控；需有效登录 Cookie 或 `X-XDL-Token` / `Authorization: Bearer` 令牌）
- `POST /api/shortcut/inspect` / `POST /api/shortcut/submit`：需有效登录 Cookie 或 `X-XDL-Token` / `Authorization: Bearer` 令牌
- `GET /api/shortcut/config` / `POST /api/shortcut/token/rotate`：需 Web 管理员登录态

---

## 五、常见报错排查

| 报错提示 | 常见原因 | 解决方法 |
| :--- | :--- | :--- |
| **协议错误 / 未能完成该操作。协议错误** | 服务器仅开放 HTTP（如裸 IP 80/8765 端口未配置 SSL 证书），却在地址中写了 `https://`。 | 将第 1 个文本框改为 `http://你的IP` 或直接填纯 IP（新版快捷指令会自动补 `http://`），切勿改成 `https://`。 |
| **未能找到使用指定主机名的服务器** | 1. 旧版快捷指令第 1 个文本框首尾或中间误粘贴了换行、空格、全角标点或重复前缀（如 `https://http://...`、`http:/...`、IP 末尾多点 `.`）；<br>2. iPhone 开启了 VPN / 代理分流或安全工具拦截了对纯 IP 的直连请求。 | 1. 重新下载安装最新版 `.shortcut`，第 1 个文本框仅保留 `1.2.3.4` 或 `http://1.2.3.4`；<br>2. 先在 iPhone Safari 打开 `http://你的服务器IP/api/health` 确认返回 `{"ok":true}`；若走代理工具失败，将服务器 IP 加入代理直连/绕过规则。 |
| **XDL 认证失败** | 第 2 个文本框的 `Shortcut API Token` 缺失、已重置或与网页端不一致。 | 登录 XDL 网页端 →「设置 → iOS 快捷指令」复制最新 Token 粘贴到第 2 个文本框（若已在截图或聊天中泄露旧 Token，请先点「重置 Token」）。 |
| **XDL 服务器响应异常** | 服务端反向代理（Nginx）返回 502/404 HTML 页，或端口不可达。 | 检查服务器 XDL 进程与反向代理运行状态，并在本地或控制台先运行「在线测试链接识别」。 |
