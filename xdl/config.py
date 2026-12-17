"""Configuration loading, dotenv parsing, and cookie materialization for xdl."""

from __future__ import annotations

import base64
import binascii
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from xdl.redact import register_secrets

_DEFAULT_ALLOWED_DOMAINS = ("x.com", "twitter.com", "twimg.com", "t.co")
_UNQUOTED_COMMENT_RE = re.compile(r"\s+#")
_TRUTHY = frozenset({"1", "true", "yes", "on", "y"})
_FALSY = frozenset({"0", "false", "no", "off", "n"})


def _default_xdl_home() -> Path:
    return Path.home() / ".xdl"


def _parse_dotenv_value(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""

    quote = val[0]
    if quote in ('"', "'"):
        out: list[str] = []
        escaped = False
        idx = 1
        while idx < len(val):
            ch = val[idx]
            if quote == '"' and escaped:
                escape_map = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
                out.append(escape_map.get(ch, ch))
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                return "".join(out)
            else:
                out.append(ch)
            idx += 1
        # Unclosed quote fallback: return stripped content after opening quote
        return "".join(out)

    # Unquoted value: strip inline comment preceded by whitespace
    if val.startswith("#"):
        return ""
    parts = _UNQUOTED_COMMENT_RE.split(val, maxsplit=1)
    return parts[0].strip()


def _resolve_dotenv_path(env_path: Path | str | None) -> Path | None:
    if env_path is not None:
        return Path(env_path).expanduser()
    cwd_env = Path.cwd() / ".env"
    if cwd_env.is_file():
        return cwd_env
    repo_env = Path(__file__).resolve().parent.parent / ".env"
    if repo_env.is_file():
        return repo_env
    return None


def _parse_dotenv_file(env_path: Path | str | None = None) -> dict[str, str]:
    resolved = _resolve_dotenv_path(env_path)
    if resolved is None or not resolved.is_file():
        return {}

    parsed: dict[str, str] = {}
    text = resolved.read_text(encoding="utf-8-sig")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        parsed[key] = _parse_dotenv_value(raw_val)
    return parsed


def load_dotenv_file(env_path: Path | str | None = None, override: bool = False) -> dict[str, str]:
    """Parse a .env file using pure stdlib, populate os.environ, and return parsed entries."""
    parsed = _parse_dotenv_file(env_path)
    for key, value in parsed.items():
        if override or key not in os.environ:
            os.environ[key] = value
    return parsed


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    norm = value.strip().lower()
    if norm in _TRUTHY:
        return True
    if norm in _FALSY:
        return False
    return default


def _parse_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _parse_float(value: str | None, default: float) -> float:
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def _parse_csv_list(value: str | None) -> list[str]:
    if value is None or not value.strip():
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _normalize_accounts(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in items:
        clean = raw.strip().lstrip("@")
        key = clean.lower()
        if clean and key not in seen:
            seen.add(key)
            result.append(clean)
    return result


def _normalize_protected_accounts(items: list[str]) -> set[str]:
    return {item.strip().lstrip("@").lower() for item in items if item.strip().lstrip("@")}


def _normalize_account_node_map(raw: Mapping[str, str] | str | None) -> dict[str, str]:
    normalized: dict[str, str] = {}
    if raw is None:
        return normalized
    if isinstance(raw, str):
        pairs: list[tuple[str, str]] = []
        for entry in raw.split(","):
            item = entry.strip()
            if ":" not in item:
                continue
            user, node = item.split(":", 1)
            pairs.append((user, node))
    else:
        pairs = [(str(k), str(v)) for k, v in raw.items()]

    for raw_user, raw_node in pairs:
        user = raw_user.strip().lstrip("@").lower()
        node = raw_node.strip().lower()
        if user and node in {"flexus", "altare"}:
            normalized[user] = node
    return normalized


def _extract_netscape_cookie_secrets(text: str) -> list[str]:
    secrets: list[str] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) >= 7 and parts[5].strip() in {"auth_token", "ct0"}:
            val = parts[6].strip()
            if val:
                secrets.append(val)
    return secrets


def _decode_cookies_txt(raw: str) -> str:
    cleaned = raw.strip()
    if "\t" in cleaned and ("# Netscape" in cleaned or ".x.com" in cleaned or ".twitter.com" in cleaned):
        return cleaned if cleaned.endswith("\n") else cleaned + "\n"
    return base64.b64decode(cleaned).decode("utf-8")


def _normalize_allowed_domains(items: list[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for raw in (*_DEFAULT_ALLOWED_DOMAINS, *items):
        d = raw.strip().lower().lstrip(".")
        if not d or "*" in d:
            continue
        if d not in seen:
            seen.add(d)
            merged.append(d)
    return merged


@dataclass
class AppConfig:
    """Typed runtime configuration shared across Flexus primary, Box worker, and HK egress proxy."""

    # 1. Node role & paths
    node_role: str = "flexus"
    xdl_home: Path = field(default_factory=_default_xdl_home)
    temp_dir: Path | None = None
    log_dir: Path | None = None
    log_level: str = "INFO"
    disk_min_free_mb: int = 2048
    queue_db_path: Path | None = None
    rclone_config_path: Path | None = None

    # 2. X Cookies
    x_cookie_auth_token: str = ""
    x_cookie_ct0: str = ""
    x_cookies_txt_b64: str = ""
    x_cookies_txt_b: str = ""
    x_cookies_file: str = ""

    # 3. Google Drive
    rclone_remote: str = "gdrive"
    gdrive_root_dir: str = "X视频归档"
    gdrive_date_source: str = "tweet"
    gdrive_upload_profile: str | None = None
    gdrive_verify_link_strict: bool = True
    gdrive_client_id: str = ""
    gdrive_client_secret: str = ""

    # 4. Primary scheduler & thresholds (Flexus 2C2G default concurrency=1)
    sync_interval_hours: float = 6.0
    primary_concurrency: int | None = None
    sg1_concurrency: int | None = None
    watch_accounts: list[str] = field(default_factory=list)
    default_media_type: str = "all"
    default_max_duration: int = 0
    stop_after_skips: int = 20
    heavy_count_threshold: int = 20
    heavy_size_mb_threshold: int = 500
    heavy_4k_min_width: int = 3840
    heavy_4k_min_height: int = 2160
    heavy_batch_max_wait_sec: int = 1800
    heavy_batch_short_wait_sec: int = 300
    probe_timeout_sec: int = 60
    account_disable_threshold: int = 3

    # 5. Retry & backoff
    max_retries: int = 5
    backoff_net_base_sec: int = 30
    backoff_429_base_sec: int = 120
    backoff_drive_base_sec: int = 45
    backoff_max_sec: int = 3600
    rate_limit_cooldown_sec: int = 180

    # 6. Box by Simular
    box_enabled: bool = True
    box_driver: str = "cli"
    box_name: str = "main"
    box_token: str = ""
    box_cli_bin: str = "simular-box"
    box_api_base_url: str = ""
    box_wake_url: str = ""
    box_sleep_url: str = ""
    box_status_url: str = ""
    box_ssh_host: str = "ssh.box.simular.ai"
    box_ssh_user: str = "main"
    box_ssh_key_path: str = ""
    box_remote_repo_dir: str = "/opt/X_Download"
    box_wake_timeout_sec: int = 120
    box_max_awake_sec: int = 3600
    box_sleep_retry_max: int = 3
    box_keepalive_interval_days: float = 12.0
    box_keepalive_hold_sec: int = 30
    box_worker_concurrency: int = 4

    # 6b. Altare remote worker
    altare_enabled: bool = False
    altare_ssh_host: str = ""
    altare_ssh_port: int = 22
    altare_ssh_user: str = "root"
    altare_ssh_key_path: str = ""
    altare_remote_repo_dir: str = "/opt/X_Download"
    altare_concurrency: int = 2
    altare_batch_max_bytes: int = 6 * 1024 * 1024 * 1024
    altare_lease_sec: int = 900
    altare_light_overflow_threshold: int = 20
    altare_batch_max_tasks: int = 30
    altare_batch_timeout_sec: int = 3600
    account_node_map: dict[str, str] = field(default_factory=dict)

    # 7. HK Flexus proxy
    hk_proxy_enabled: bool = True
    hk_proxy_local_direct: bool | None = None
    hk_proxy_scheme: str = "http"
    hk_proxy_host: str = "183.87.153.212"
    hk_proxy_port: int = 10808
    hk_proxy_user: str = ""
    hk_proxy_pass: str = ""
    hk_proxy_url: str = ""
    protected_accounts: set[str] = field(default_factory=set)
    hk_proxy_auto_fallback_on_protected: bool = False
    hk_proxy_bind_host: str = "0.0.0.0"
    hk_proxy_allowed_domains: list[str] = field(default_factory=lambda: list(_DEFAULT_ALLOWED_DOMAINS))
    hk_proxy_allowed_source_ips: list[str] = field(default_factory=list)

    # 8. Optional Web UI & alerts
    enable_web_ui: bool = False
    web_host: str = "0.0.0.0"
    web_port: int = 8765
    cloud_mode: bool = True
    alert_webhook_url: str = ""
    alert_webhook_token: str = ""

    def __post_init__(self) -> None:
        self.node_role = (self.node_role or "flexus").strip().lower() or "flexus"
        default_conc = 1 if self.node_role in {"flexus", "hk-flexus"} else 2
        if self.primary_concurrency is None and self.sg1_concurrency is None:
            resolved_conc = default_conc
        elif self.primary_concurrency is not None:
            resolved_conc = max(1, int(self.primary_concurrency))
        else:
            resolved_conc = max(1, int(self.sg1_concurrency or default_conc))
        self.primary_concurrency = resolved_conc
        self.sg1_concurrency = resolved_conc

        if self.hk_proxy_local_direct is None:
            self.hk_proxy_local_direct = self.node_role in {"flexus", "hk-flexus", "altare"}
        else:
            self.hk_proxy_local_direct = bool(self.hk_proxy_local_direct)

        if self.gdrive_upload_profile is None or not str(self.gdrive_upload_profile).strip():
            if self.node_role in {"flexus", "hk-flexus"}:
                self.gdrive_upload_profile = "conservative"
            elif self.node_role == "box":
                self.gdrive_upload_profile = "fast"
            else:
                self.gdrive_upload_profile = "balanced"
        else:
            self.gdrive_upload_profile = str(self.gdrive_upload_profile).strip().lower()

        self.xdl_home = Path(self.xdl_home).expanduser()
        self.temp_dir = Path(self.temp_dir).expanduser() if self.temp_dir else (self.xdl_home / "tmp")
        self.log_dir = Path(self.log_dir).expanduser() if self.log_dir else (self.xdl_home / "logs")
        self.queue_db_path = (
            Path(self.queue_db_path).expanduser() if self.queue_db_path else (self.xdl_home / "queue.sqlite3")
        )
        self.rclone_config_path = (
            Path(self.rclone_config_path).expanduser()
            if self.rclone_config_path
            else (self.xdl_home / "rclone.conf")
        )
        self.protected_accounts = {
            acct.strip().lstrip("@").lower() for acct in self.protected_accounts if acct.strip().lstrip("@")
        }
        self.watch_accounts = _normalize_accounts(list(self.watch_accounts))
        self.hk_proxy_allowed_domains = _normalize_allowed_domains(list(self.hk_proxy_allowed_domains))
        self.account_node_map = _normalize_account_node_map(self.account_node_map)
        self.altare_ssh_port = max(1, min(65535, int(self.altare_ssh_port)))
        self.altare_concurrency = max(1, int(self.altare_concurrency))
        self.altare_batch_max_bytes = max(1, int(self.altare_batch_max_bytes))
        self.altare_lease_sec = max(30, int(self.altare_lease_sec))
        self.altare_light_overflow_threshold = max(1, int(self.altare_light_overflow_threshold))
        self.altare_batch_max_tasks = max(1, int(self.altare_batch_max_tasks))
        self.altare_batch_timeout_sec = max(60, int(self.altare_batch_timeout_sec))
        self.probe_timeout_sec = max(1, int(self.probe_timeout_sec))
        self.account_disable_threshold = max(0, int(self.account_disable_threshold))


def _register_sensitive_config(cfg: AppConfig) -> None:
    secrets: list[str | None] = [
        cfg.x_cookie_auth_token,
        cfg.x_cookie_ct0,
        cfg.x_cookies_txt_b64,
        cfg.x_cookies_txt_b,
        cfg.gdrive_client_secret,
        cfg.box_token,
        cfg.hk_proxy_pass,
        cfg.alert_webhook_token,
    ]
    if cfg.hk_proxy_url:
        try:
            parsed = urlsplit(cfg.hk_proxy_url)
            if parsed.password:
                secrets.append(parsed.password)
        except ValueError:
            pass
    if cfg.x_cookies_txt_b64:
        try:
            decoded = base64.b64decode(cfg.x_cookies_txt_b64.strip()).decode("utf-8", errors="ignore")
            secrets.extend(_extract_netscape_cookie_secrets(decoded))
        except (ValueError, binascii.Error):
            pass
    if cfg.x_cookies_txt_b:
        try:
            decoded_b = _decode_cookies_txt(cfg.x_cookies_txt_b)
        except (ValueError, binascii.Error, UnicodeDecodeError):
            decoded_b = cfg.x_cookies_txt_b
        secrets.extend(_extract_netscape_cookie_secrets(decoded_b))
    register_secrets(*secrets)


def load_config(
    env_path: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load AppConfig from dotenv + environment variables and register secrets with GLOBAL_REDACTOR."""
    dotenv_values = _parse_dotenv_file(env_path)
    env: dict[str, str] = dict(dotenv_values)
    source_env = os.environ if environ is None else environ
    for k, v in source_env.items():
        env[str(k)] = str(v)

    def get(name: str, default: str = "") -> str:
        val = env.get(name)
        return val if val is not None else default

    xdl_home_raw = get("XDL_HOME").strip()
    xdl_home = Path(xdl_home_raw).expanduser() if xdl_home_raw else _default_xdl_home()

    temp_raw = get("XDL_TEMP_DIR").strip()
    log_raw = get("XDL_LOG_DIR").strip()
    db_raw = get("XDL_QUEUE_DB_PATH").strip()
    rclone_cfg_raw = get("RCLONE_CONFIG_PATH").strip()

    node_role = (get("XDL_NODE_ROLE", "flexus").strip() or "flexus").lower()
    is_flexus_primary = node_role in {"flexus", "hk-flexus"}
    default_conc = 1 if is_flexus_primary else 2
    raw_primary_conc = get("XDL_PRIMARY_CONCURRENCY").strip()
    raw_sg1_conc = get("XDL_SG1_CONCURRENCY").strip()
    if raw_primary_conc:
        resolved_conc = max(1, _parse_int(raw_primary_conc, default_conc))
    elif raw_sg1_conc:
        resolved_conc = max(1, _parse_int(raw_sg1_conc, default_conc))
    else:
        resolved_conc = default_conc

    default_upload_profile = "conservative" if is_flexus_primary else ("fast" if node_role == "box" else "balanced")
    upload_profile = (get("GDRIVE_UPLOAD_PROFILE").strip() or default_upload_profile).lower()

    cfg = AppConfig(
        node_role=node_role,
        xdl_home=xdl_home,
        temp_dir=Path(temp_raw).expanduser() if temp_raw else (xdl_home / "tmp"),
        log_dir=Path(log_raw).expanduser() if log_raw else (xdl_home / "logs"),
        log_level=(get("XDL_LOG_LEVEL", "INFO").strip() or "INFO").upper(),
        disk_min_free_mb=_parse_int(env.get("XDL_DISK_MIN_FREE_MB"), 2048),
        queue_db_path=Path(db_raw).expanduser() if db_raw else (xdl_home / "queue.sqlite3"),
        rclone_config_path=Path(rclone_cfg_raw).expanduser() if rclone_cfg_raw else (xdl_home / "rclone.conf"),
        x_cookie_auth_token=get("X_COOKIE_AUTH_TOKEN").strip(),
        x_cookie_ct0=get("X_COOKIE_CT0").strip(),
        x_cookies_txt_b64=get("X_COOKIES_TXT_B64").strip(),
        x_cookies_txt_b=get("X_COOKIES_TXT_B").strip(),
        x_cookies_file=get("X_COOKIES_FILE").strip(),
        rclone_remote=get("RCLONE_REMOTE", "gdrive").strip() or "gdrive",
        gdrive_root_dir=get("GDRIVE_ROOT_DIR", "X视频归档").strip() or "X视频归档",
        gdrive_date_source=get("GDRIVE_DATE_SOURCE", "tweet").strip() or "tweet",
        gdrive_upload_profile=upload_profile,
        gdrive_verify_link_strict=_parse_bool(env.get("GDRIVE_VERIFY_LINK_STRICT"), True),
        gdrive_client_id=get("GDRIVE_CLIENT_ID").strip(),
        gdrive_client_secret=get("GDRIVE_CLIENT_SECRET").strip(),
        sync_interval_hours=_parse_float(env.get("XDL_SYNC_INTERVAL_HOURS"), 6.0),
        primary_concurrency=resolved_conc,
        sg1_concurrency=resolved_conc,
        watch_accounts=_normalize_accounts(_parse_csv_list(env.get("XDL_WATCH_ACCOUNTS"))),
        default_media_type=get("XDL_DEFAULT_MEDIA_TYPE", "all").strip() or "all",
        default_max_duration=max(0, _parse_int(env.get("XDL_DEFAULT_MAX_DURATION"), 0)),
        stop_after_skips=max(0, _parse_int(env.get("XDL_STOP_AFTER_SKIPS"), 20)),
        heavy_count_threshold=max(1, _parse_int(env.get("XDL_HEAVY_COUNT_THRESHOLD"), 20)),
        heavy_size_mb_threshold=max(1, _parse_int(env.get("XDL_HEAVY_SIZE_MB_THRESHOLD"), 500)),
        heavy_4k_min_width=max(1, _parse_int(env.get("XDL_HEAVY_4K_MIN_WIDTH"), 3840)),
        heavy_4k_min_height=max(1, _parse_int(env.get("XDL_HEAVY_4K_MIN_HEIGHT"), 2160)),
        heavy_batch_max_wait_sec=max(1, _parse_int(env.get("XDL_HEAVY_BATCH_MAX_WAIT_SEC"), 1800)),
        heavy_batch_short_wait_sec=max(1, _parse_int(env.get("XDL_HEAVY_BATCH_SHORT_WAIT_SEC"), 300)),
        probe_timeout_sec=max(1, _parse_int(env.get("XDL_PROBE_TIMEOUT_SEC"), 60)),
        account_disable_threshold=max(0, _parse_int(env.get("XDL_ACCOUNT_DISABLE_THRESHOLD"), 3)),
        max_retries=max(0, _parse_int(env.get("XDL_MAX_RETRIES"), 5)),
        backoff_net_base_sec=max(1, _parse_int(env.get("XDL_BACKOFF_NET_BASE_SEC"), 30)),
        backoff_429_base_sec=max(1, _parse_int(env.get("XDL_BACKOFF_429_BASE_SEC"), 120)),
        backoff_drive_base_sec=max(1, _parse_int(env.get("XDL_BACKOFF_DRIVE_BASE_SEC"), 45)),
        backoff_max_sec=max(1, _parse_int(env.get("XDL_BACKOFF_MAX_SEC"), 3600)),
        rate_limit_cooldown_sec=max(1, _parse_int(env.get("XDL_RATE_LIMIT_COOLDOWN_SEC"), 180)),
        box_enabled=_parse_bool(env.get("BOX_ENABLED"), True),
        box_driver=get("BOX_DRIVER", "cli").strip() or "cli",
        box_name=get("BOX_NAME", "main").strip() or "main",
        box_token=get("BOX_TOKEN").strip(),
        box_cli_bin=get("BOX_CLI_BIN", "simular-box").strip() or "simular-box",
        box_api_base_url=get("BOX_API_BASE_URL").strip(),
        box_wake_url=get("BOX_WAKE_URL").strip(),
        box_sleep_url=get("BOX_SLEEP_URL").strip(),
        box_status_url=get("BOX_STATUS_URL").strip(),
        box_ssh_host=get("BOX_SSH_HOST", "ssh.box.simular.ai").strip() or "ssh.box.simular.ai",
        box_ssh_user=get("BOX_SSH_USER", "main").strip() or "main",
        box_ssh_key_path=get("BOX_SSH_KEY_PATH").strip(),
        box_remote_repo_dir=get("BOX_REMOTE_REPO_DIR", "/opt/X_Download").strip() or "/opt/X_Download",
        box_wake_timeout_sec=max(1, _parse_int(env.get("BOX_WAKE_TIMEOUT_SEC"), 120)),
        box_max_awake_sec=max(1, _parse_int(env.get("BOX_MAX_AWAKE_SEC"), 3600)),
        box_sleep_retry_max=max(1, _parse_int(env.get("BOX_SLEEP_RETRY_MAX"), 3)),
        box_keepalive_interval_days=_parse_float(env.get("BOX_KEEPALIVE_INTERVAL_DAYS"), 12.0),
        box_keepalive_hold_sec=max(1, _parse_int(env.get("BOX_KEEPALIVE_HOLD_SEC"), 30)),
        box_worker_concurrency=max(1, _parse_int(env.get("BOX_WORKER_CONCURRENCY"), 4)),
        altare_enabled=_parse_bool(env.get("XDL_ALTARE_ENABLED"), False),
        altare_ssh_host=get("XDL_ALTARE_SSH_HOST").strip(),
        altare_ssh_port=max(1, min(65535, _parse_int(env.get("XDL_ALTARE_SSH_PORT"), 22))),
        altare_ssh_user=get("XDL_ALTARE_SSH_USER", "root").strip() or "root",
        altare_ssh_key_path=get("XDL_ALTARE_SSH_KEY_PATH").strip(),
        altare_remote_repo_dir=get("XDL_ALTARE_REMOTE_REPO_DIR", "/opt/X_Download").strip() or "/opt/X_Download",
        altare_concurrency=max(1, _parse_int(env.get("XDL_ALTARE_CONCURRENCY"), 2)),
        altare_batch_max_bytes=max(
            1, _parse_int(env.get("XDL_ALTARE_BATCH_MAX_BYTES"), 6 * 1024 * 1024 * 1024)
        ),
        altare_lease_sec=max(30, _parse_int(env.get("XDL_ALTARE_LEASE_SEC"), 900)),
        altare_light_overflow_threshold=max(
            1, _parse_int(env.get("XDL_ALTARE_LIGHT_OVERFLOW_THRESHOLD"), 20)
        ),
        altare_batch_max_tasks=max(1, _parse_int(env.get("XDL_ALTARE_BATCH_MAX_TASKS"), 30)),
        altare_batch_timeout_sec=max(60, _parse_int(env.get("XDL_ALTARE_BATCH_TIMEOUT_SEC"), 3600)),
        account_node_map=_normalize_account_node_map(env.get("XDL_ACCOUNT_NODE_MAP")),
        hk_proxy_enabled=_parse_bool(env.get("HK_PROXY_ENABLED"), True),
        hk_proxy_local_direct=_parse_bool(
            env.get("HK_PROXY_LOCAL_DIRECT"), is_flexus_primary or node_role == "altare"
        ),
        hk_proxy_scheme=(get("HK_PROXY_SCHEME", "http").strip() or "http").lower(),
        hk_proxy_host=get("HK_PROXY_HOST", "183.87.153.212").strip(),
        hk_proxy_port=_parse_int(env.get("HK_PROXY_PORT"), 10808),
        hk_proxy_user=get("HK_PROXY_USER").strip(),
        hk_proxy_pass=get("HK_PROXY_PASS").strip(),
        hk_proxy_url=get("HK_PROXY_URL").strip(),
        protected_accounts=_normalize_protected_accounts(_parse_csv_list(env.get("PROTECTED_ACCOUNTS"))),
        hk_proxy_auto_fallback_on_protected=_parse_bool(
            env.get("HK_PROXY_AUTO_FALLBACK_ON_PROTECTED"), False
        ),
        hk_proxy_bind_host=get("HK_PROXY_BIND_HOST", "0.0.0.0").strip() or "0.0.0.0",
        hk_proxy_allowed_domains=_normalize_allowed_domains(_parse_csv_list(env.get("HK_PROXY_ALLOWED_DOMAINS"))),
        hk_proxy_allowed_source_ips=_parse_csv_list(env.get("HK_PROXY_ALLOWED_SOURCE_IPS")),
        enable_web_ui=_parse_bool(env.get("XDL_ENABLE_WEB_UI"), False),
        web_host=get("XDL_WEB_HOST", "0.0.0.0").strip() or "0.0.0.0",
        web_port=_parse_int(env.get("XDL_WEB_PORT"), 8765),
        cloud_mode=_parse_bool(env.get("XDL_CLOUD_MODE"), True),
        alert_webhook_url=get("XDL_ALERT_WEBHOOK_URL").strip(),
        alert_webhook_token=get("XDL_ALERT_WEBHOOK_TOKEN").strip(),
    )
    _register_sensitive_config(cfg)
    return cfg


def _synthesize_netscape_cookies(auth_token: str, ct0: str) -> str:
    token = auth_token.strip()
    csrf = ct0.strip()
    for label, val in (("auth_token", token), ("ct0", csrf)):
        if not val:
            raise ValueError(f"{label} must not be empty")
        if len(val) > 512 or any(ch in val for ch in ("\r", "\n", "\t", " ")):
            raise ValueError(f"{label} contains invalid characters")
        if not val.isascii() or not val.isprintable():
            raise ValueError(f"{label} must be printable ASCII")

    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated by xdl.config",
    ]
    for domain in (".x.com", ".twitter.com"):
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tauth_token\t{token}")
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tct0\t{csrf}")
    return "\n".join(lines) + "\n"


def _write_secure_file(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def materialize_cookies_file(cfg: AppConfig) -> Path | None:
    """Materialize Netscape cookies.txt (0600) under cfg.xdl_home or return existing x_cookies_file."""
    if cfg.node_role == "altare" and cfg.x_cookies_txt_b:
        register_secrets(cfg.x_cookies_txt_b)
        content = _decode_cookies_txt(cfg.x_cookies_txt_b)
        extracted = _extract_netscape_cookie_secrets(content)
        if extracted:
            register_secrets(*extracted)
        return _write_secure_file(cfg.xdl_home / "runtime_cookies_altare.txt", content)

    runtime_path = cfg.xdl_home / "runtime_cookies.txt"

    if cfg.x_cookie_auth_token and cfg.x_cookie_ct0:
        register_secrets(cfg.x_cookie_auth_token, cfg.x_cookie_ct0)
        content = _synthesize_netscape_cookies(cfg.x_cookie_auth_token, cfg.x_cookie_ct0)
        return _write_secure_file(runtime_path, content)

    if cfg.x_cookies_txt_b64:
        register_secrets(cfg.x_cookies_txt_b64)
        decoded = base64.b64decode(cfg.x_cookies_txt_b64.strip()).decode("utf-8")
        return _write_secure_file(runtime_path, decoded)

    if cfg.x_cookies_file:
        candidate = Path(cfg.x_cookies_file).expanduser()
        if candidate.is_file():
            return candidate

    return None


__all__ = [
    "AppConfig",
    "load_config",
    "load_dotenv_file",
    "materialize_cookies_file",
]
