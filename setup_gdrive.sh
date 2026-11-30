#!/usr/bin/env bash
set -euo pipefail

XDL_HOME="${XDL_HOME:-/opt/X_Download/data}"
CONF="${XDL_HOME}/rclone.conf"
UPGRADE_CLIENT_ID=0
REMOTE_NAME="gdrive"

for arg in "$@"; do
  case "$arg" in
    --upgrade-client-id)
      UPGRADE_CLIENT_ID=1
      ;;
    -h|--help)
      echo "用法: bash $0 [--upgrade-client-id] [remote_name]"
      echo "  --upgrade-client-id  为已有远端补充个人 Google Cloud OAuth client_id/secret 以解除共享限流提速"
      exit 0
      ;;
    *)
      REMOTE_NAME="$arg"
      ;;
  esac
done

mkdir -p "${XDL_HOME}"

if ! command -v rclone >/dev/null 2>&1; then
  echo "错误: 未检测到 rclone，请先安装: apt-get install -y rclone"
  exit 1
fi

print_client_id_guide() {
  echo "💡 如何免费获取个人专属 Google Drive OAuth Client ID（约 3 分钟，大幅提升上传速度）："
  echo "   1. 打开 https://console.cloud.google.com/ 创建一个项目"
  echo "   2. 左侧「API 和服务 -> 库」搜索并启用 Google Drive API"
  echo "   3. 「OAuth 同意屏幕」选 External（外部），把你自己的 Gmail 加入「测试用户」"
  echo "   4. 「凭据 -> 创建凭据 -> OAuth 客户端 ID」应用类型选「桌面应用」，即可获得 Client ID 和 Client Secret"
}

if [ "${UPGRADE_CLIENT_ID}" -eq 1 ]; then
  echo "============================================================"
  echo "  XDL Google Drive 专属 OAuth 加速升级 (${CONF} [${REMOTE_NAME}])"
  echo "============================================================"
  if [ ! -f "${CONF}" ] || ! rclone listremotes --config "${CONF}" | grep -q "^${REMOTE_NAME}:$"; then
    echo "错误: 未在 ${CONF} 中找到远端 '${REMOTE_NAME}'，请先运行: bash $0 ${REMOTE_NAME}"
    exit 1
  fi
  print_client_id_guide
  echo "------------------------------------------------------------"
  read -r -p "请输入 Google OAuth client_id: " INPUT_CID
  read -r -p "请输入 Google OAuth client_secret: " INPUT_CSEC
  INPUT_CID="$(printf '%s' "${INPUT_CID}" | tr -d '[:space:]')"
  INPUT_CSEC="$(printf '%s' "${INPUT_CSEC}" | tr -d '[:space:]')"
  if [ -z "${INPUT_CID}" ] || [ -z "${INPUT_CSEC}" ]; then
    echo "已取消：client_id 和 client_secret 不能为空。"
    exit 1
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 - "${CONF}" "${REMOTE_NAME}" "${INPUT_CID}" "${INPUT_CSEC}" <<'PY'
import configparser, sys
conf_path, remote_name, cid, csec = sys.argv[1:5]
cfg = configparser.ConfigParser(interpolation=None)
cfg.read(conf_path, encoding="utf-8")
if not cfg.has_section(remote_name):
    raise SystemExit(f"missing section {remote_name}")
cfg.set(remote_name, "client_id", cid)
cfg.set(remote_name, "client_secret", csec)
with open(conf_path, "w", encoding="utf-8") as fh:
    cfg.write(fh)
PY
    chmod 600 "${CONF}"
  else
    echo "错误: 需要 python3 来更新 ${CONF}"
    exit 1
  fi
  echo ""
  echo "已写入专属 client_id，现在需要重新授权刷新 token："
  echo "若为无头服务器，请在本机电脑(已安装 rclone)运行："
  echo "  rclone authorize \"drive\" \"${INPUT_CID}\" \"${INPUT_CSEC}\""
  echo "并把本机终端输出的 JSON token 粘贴到下面提示中。"
  echo "------------------------------------------------------------"
  rclone config reconnect "${REMOTE_NAME}:" --config "${CONF}"
  chmod 600 "${CONF}"
else
  echo "============================================================"
  echo "  XDL Google Drive 自动同步向导 (配置至 ${CONF})"
  echo "============================================================"
  echo "提示："
  echo "1. 建议将远端名称保持为: ${REMOTE_NAME}"
  echo "2. 云存储类型输入 drive (Google Drive)"
  echo "3. client_id / client_secret："
  echo "   - 强烈建议填写个人免费 Google Cloud OAuth 凭据（留空会走 rclone 全球共享配额，易限流偏慢）"
  print_client_id_guide
  echo "4. scope 选择 1 (Full access)"
  echo "5. root_folder_id / service_account_file / edit advanced config 均留空或选 n"
  echo "   （提示：若填写 root_folder_id 仅填 My Drive 根目录 ID，切勿填 X_Download 子目录 ID，否则会导致双重目录）"
  echo "6. 'Use web browser to automatically authenticate rclone with remote?' 请选 n (无头服务器)"
  echo "7. 在您本机电脑(已安装 rclone)终端运行: rclone authorize \"drive\""
  echo "   （若配置了个人 client_id/secret，本机运行: rclone authorize \"drive\" \"<client_id>\" \"<client_secret>\"）"
  echo "   在本地浏览器登录您的 Google 账号并允许权限后，把终端输出的那段 JSON token 粘贴回来即可！"
  echo "------------------------------------------------------------"

  rclone config --config "${CONF}"

  if [ -f "${CONF}" ]; then
    chmod 600 "${CONF}"
  fi
fi

echo ""
echo "正在检测已配置的远端..."
if rclone listremotes --config "${CONF}" | grep -q "^${REMOTE_NAME}:$"; then
  echo "检测连通性 (${REMOTE_NAME}:)..."
  if rclone about "${REMOTE_NAME}:" --config "${CONF}"; then
    HAS_CUSTOM_CID="0"
    if command -v python3 >/dev/null 2>&1; then
      HAS_CUSTOM_CID="$(python3 - "${CONF}" "${REMOTE_NAME}" <<'PY' || echo "0"
import configparser, json, sys, urllib.request

conf_path, remote_name = sys.argv[1], sys.argv[2]
cfg = configparser.ConfigParser(interpolation=None)
cfg.read(conf_path, encoding="utf-8")
has_cid = "0"
if cfg.has_section(remote_name) and cfg.get(remote_name, "type", fallback="").strip().lower() == "drive":
    if cfg.get(remote_name, "client_id", fallback="").strip():
        has_cid = "1"
    if not cfg.get(remote_name, "root_folder_id", fallback="").strip():
        raw_tok = cfg.get(remote_name, "token", fallback="").strip()
        access_token = json.loads(raw_tok).get("access_token", "") if raw_tok else ""
        if access_token:
            req = urllib.request.Request(
                "https://www.googleapis.com/drive/v3/files/root?fields=id",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                root_id = str(json.loads(resp.read().decode("utf-8")).get("id") or "").strip()
            if root_id:
                cfg.set(remote_name, "root_folder_id", root_id)
                with open(conf_path, "w", encoding="utf-8") as fh:
                    cfg.write(fh)
print(has_cid)
PY
)"
      chmod 600 "${CONF}"
    fi
    echo "✅ Google Drive (${REMOTE_NAME}:) 授权成功！现在可在网页右侧设置中打开“自动同步到云盘”开关。"
    if [ "${HAS_CUSTOM_CID}" = "1" ]; then
      echo "🚀 已检测到个人专属 OAuth Client ID，上传限流大幅缓解。"
    else
      echo "💡 提示：当前使用 rclone 共享 Client ID。若上传速度偏慢，可随时运行："
      echo "   bash /opt/X_Download/setup_gdrive.sh --upgrade-client-id ${REMOTE_NAME}"
    fi
  else
    echo "⚠️  远端已写入配置，但 about 检测失败，请检查授权是否完整。"
  fi
else
  echo "⚠️  未检测到名为 '${REMOTE_NAME}' 的远端，现有远端列表："
  rclone listremotes --config "${CONF}" || true
  echo "如果在网页设置的“目标云盘目录”中使用了其他名称，请填入 <远端名>:X_Download"
fi
