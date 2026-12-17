"""Single-tweet URL validation, status mapping, dedup lookup, and non-monitored enqueueing."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from xdl.classifier import classify_batch
from xdl.config import AppConfig
from xdl.db import QueueStore, TaskStatus
from xdl.probe import ProbedTweet

SINGLE_TWEET_HOSTS = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
    }
)

RESERVED_USERNAMES = frozenset(
    {
        "home",
        "explore",
        "notifications",
        "messages",
        "i",
        "search",
        "settings",
        "compose",
        "login",
        "signup",
        "tos",
        "privacy",
        "hashtag",
        "intent",
        "share",
        "account",
        "download",
        "about",
        "status",
        "statuses",
        "web",
    }
)

_TWITTER_SNOWFLAKE_EPOCH_MS = 1288834974657
_TRAILING_PUNCT = ".,!?;:)]}>\"'。，！？、）"
_SCHEME_RE = re.compile(r"([a-z][a-z0-9+.-]*)://\S+", re.I)
_HTTP_URL_RE = re.compile(r"https?://\S+", re.I)
_SCHEMELESS_URL_RE = re.compile(
    r"(?<![A-Za-z0-9._-])((?:www\.|mobile\.)?(?:x|twitter)\.com/\S+)",
    re.I,
)
_TWEET_ID_RE = re.compile(r"\d{5,25}")
_ANON_STATUS_PATH_RE = re.compile(r"/i(?:/web)?/status(?:es)?(?:/.*)?", re.I)
_STATUS_PATH_RE = re.compile(
    r"/([A-Za-z0-9_]{1,64})/status(?:es)?(?:/([^/]*))?(?:/(.*))?",
    re.I,
)
_STATUS_TAIL_RE = re.compile(
    r"(?:(?:photo|video|media)(?:/\d+)?|analytics|retweets|likes|quotes|people|hidden)",
    re.I,
)
_PROFILE_PATH_RE = re.compile(
    r"/([A-Za-z0-9_]{1,64})(?:/(?:media|likes|with_replies|highlights|header_photo|photo)?)?",
    re.I,
)

_API_STATUS_MAP: dict[str, str] = {
    TaskStatus.COMPLETED.value: "stored",
    TaskStatus.PENDING_LIGHT.value: "queued",
    TaskStatus.PENDING_HEAVY.value: "queued",
    TaskStatus.FAILED_RETRYABLE.value: "queued",
    TaskStatus.RUNNING_SG1.value: "downloading",
    TaskStatus.DISPATCHED_BOX.value: "downloading",
    TaskStatus.DISPATCHED_ALTARE.value: "downloading",
    TaskStatus.UPLOADING_SG1.value: "uploading",
    TaskStatus.DEAD_LETTER.value: "failed",
}

_UI_STATUS_MAP: dict[str, tuple[str, int]] = {
    TaskStatus.PENDING_LIGHT.value: ("waiting", 0),
    TaskStatus.PENDING_HEAVY.value: ("waiting", 0),
    TaskStatus.FAILED_RETRYABLE.value: ("waiting", 0),
    TaskStatus.RUNNING_SG1.value: ("active", 35),
    TaskStatus.DISPATCHED_BOX.value: ("active", 35),
    TaskStatus.DISPATCHED_ALTARE.value: ("active", 35),
    TaskStatus.UPLOADING_SG1.value: ("active", 80),
    TaskStatus.COMPLETED.value: ("done", 100),
    TaskStatus.DEAD_LETTER.value: ("failed", 0),
}


@dataclass(frozen=True)
class ParsedTweetUrl:
    """Normalized X/Twitter single-tweet reference extracted without network calls."""

    username: str
    display_username: str
    tweet_id: str
    tweet_url: str
    tweet_created_at: str = ""


def _decode_snowflake_date(tweet_id: str) -> str:
    raw = str(tweet_id or "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) >= 15:
        val = int(raw)
        if val > 4194304:
            ts_sec = ((val >> 22) + _TWITTER_SNOWFLAKE_EPOCH_MS) / 1000.0
            try:
                return datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y-%m-%d")
            except (OverflowError, OSError, ValueError):
                return ""
    return ""


def _normalize_media_type(value: str | None) -> str:
    token = str(value or "all").strip().lower()
    if token in {"video", "videos"}:
        return "videos"
    if token in {"image", "images", "photo", "photos"}:
        return "images"
    return "all"


def _extract_candidate_url(raw: Any) -> str:
    if raw is None:
        raise ValueError("未收到推文链接，请传入 X / Twitter 单条推文 URL")
    text = str(raw).strip()
    if not text:
        raise ValueError("未收到推文链接，请传入 X / Twitter 单条推文 URL")

    scheme_match = _SCHEME_RE.search(text)
    if scheme_match:
        if scheme_match.group(1).lower() not in {"http", "https"}:
            raise ValueError("仅支持 http 或 https 的 X / Twitter 单条推文链接")
        http_match = _HTTP_URL_RE.search(text)
        if http_match:
            return http_match.group(0).rstrip(_TRAILING_PUNCT)

    schemeless_match = _SCHEMELESS_URL_RE.search(text)
    if schemeless_match:
        return "https://" + schemeless_match.group(1).rstrip(_TRAILING_PUNCT)

    if re.search(r"(?<![A-Za-z0-9._-])(?:www\.)?t\.co/\S+", text, re.I):
        raise ValueError("不支持 t.co 短链，请先展开为完整的 x.com 或 twitter.com 单条推文链接")

    raise ValueError("未识别到有效的 X / Twitter 单条推文链接（格式应为 https://x.com/用户名/status/推文ID）")


def parse_single_tweet_url(raw: Any) -> ParsedTweetUrl:
    """Strictly parse a single X/Twitter tweet URL offline without network calls."""
    candidate = _extract_candidate_url(raw)
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise ValueError("推文链接格式无效，请检查后重试") from exc

    if parsed.username is not None or parsed.password is not None or parsed.port is not None:
        raise ValueError("推文链接包含不支持的认证信息或端口")

    host = (parsed.hostname or "").lower()
    if host in {"t.co", "www.t.co"}:
        raise ValueError("不支持 t.co 短链，请先展开为完整的 x.com 或 twitter.com 单条推文链接")
    if host not in SINGLE_TWEET_HOSTS:
        raise ValueError(f"不支持的链接域名 '{host or '未知'}'，仅支持 x.com 或 twitter.com 单条推文链接")

    path = re.sub(r"/+$", "", parsed.path or "")
    if _ANON_STATUS_PATH_RE.fullmatch(path):
        raise ValueError(
            "不支持缺少博主用户名的匿名推文链接（/i/status/...），请提供完整链接（https://x.com/用户名/status/推文ID）"
        )

    status_match = _STATUS_PATH_RE.fullmatch(path)
    if status_match:
        display_username = status_match.group(1)
        if len(display_username) > 15:
            raise ValueError(f"链接中的用户名 '{display_username}' 超过 X 用户名最大长度（15 位），请检查链接")
        username = display_username.lower()
        raw_tweet_id = status_match.group(2)
        tail = status_match.group(3)

        if username in RESERVED_USERNAMES:
            raise ValueError(f"无效的用户名路径 '/{display_username}'，请提供包含真实博主的推文链接")
        if not raw_tweet_id:
            raise ValueError("推文链接缺少数字推文 ID（格式应为 /status/<推文ID>）")
        if not _TWEET_ID_RE.fullmatch(raw_tweet_id):
            raise ValueError(f"推文 ID 格式无效 '{raw_tweet_id}'，必须为 5-25 位纯数字")
        if tail and not _STATUS_TAIL_RE.fullmatch(tail):
            raise ValueError(f"不支持的推文路径后缀 '/{tail}'")

        return ParsedTweetUrl(
            username=username,
            display_username=display_username,
            tweet_id=raw_tweet_id,
            tweet_url=f"https://x.com/{username}/status/{raw_tweet_id}",
            tweet_created_at=_decode_snowflake_date(raw_tweet_id),
        )

    profile_match = _PROFILE_PATH_RE.fullmatch(path)
    if profile_match:
        user_seg = profile_match.group(1).lower()
        if user_seg in RESERVED_USERNAMES:
            raise ValueError("未识别到有效的单条推文链接（不支持系统保留路径）")
        raise ValueError("不支持博主主页链接，请提供具体的单条推文链接（包含 /status/<推文ID>）")

    raise ValueError("未识别到有效的 X / Twitter 单条推文链接（格式应为 https://x.com/用户名/status/推文ID）")


def map_task_status_to_api(queue_status: str) -> str:
    """Map an internal QueueStore TaskStatus string to the external single-tweet API status."""
    key = str(queue_status or "").strip().upper()
    return _API_STATUS_MAP.get(key, "queued")


def map_task_status_to_ui(queue_status: str) -> tuple[str, int]:
    """Map an internal QueueStore TaskStatus string to (ui_status, progress_percent)."""
    key = str(queue_status or "").strip().upper()
    return _UI_STATUS_MAP.get(key, ("waiting", 0))


def _query_legacy_ledger(tweet_id: str, *, cfg: AppConfig | None = None) -> dict[str, Any] | None:
    """Best-effort read-only lookup in legacy x_downloader downloads.sqlite3."""
    tid = str(tweet_id or "").strip()
    if not tid:
        return None

    candidates: list[Path] = []
    try:
        import x_downloader as legacy_xdl

        ledger_attr = getattr(legacy_xdl, "LEDGER_FILE", None)
        if ledger_attr:
            candidates.append(Path(ledger_attr))
    except Exception:
        pass

    if cfg is not None and getattr(cfg, "xdl_home", None):
        cfg_ledger = Path(cfg.xdl_home) / "downloads.sqlite3"
        if cfg_ledger not in candidates:
            candidates.append(cfg_ledger)

    for ledger_path in candidates:
        if not ledger_path.is_file():
            continue
        con: sqlite3.Connection | None = None
        try:
            uri = ledger_path.resolve().as_uri() + "?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=5.0)
            con.row_factory = sqlite3.Row
            table_cols = {
                str(r["name"])
                for r in con.execute("PRAGMA table_info(media)").fetchall()
            }
            if not {"tweet_id", "cloud_synced", "cloud_url"}.issubset(table_cols):
                continue

            select_parts = [
                "cloud_url",
                "filename" if "filename" in table_cols else "'' AS filename",
                "cloud_file_id" if "cloud_file_id" in table_cols else "'' AS cloud_file_id",
                "size" if "size" in table_cols else "0 AS size",
                "username" if "username" in table_cols else "'' AS username",
            ]
            if "id" in table_cols:
                order_clause = "ORDER BY id ASC"
            elif "media_index" in table_cols:
                order_clause = "ORDER BY media_index ASC, rowid ASC"
            else:
                order_clause = "ORDER BY rowid ASC"

            rows = con.execute(
                f"""
                SELECT {", ".join(select_parts)}
                  FROM media
                 WHERE tweet_id = ?
                   AND cloud_synced = 1
                   AND trim(cloud_url) != ''
                 {order_clause}
                """,
                (tid,),
            ).fetchall()
            if not rows:
                continue

            primary_url = str(rows[0]["cloud_url"] or "").strip()
            if not primary_url:
                continue

            files = [
                {
                    "filename": str(row["filename"] or ""),
                    "file_id": str(row["cloud_file_id"] or ""),
                    "web_view_link": str(row["cloud_url"] or "").strip(),
                    "size_bytes": int(row["size"] or 0),
                }
                for row in rows
            ]
            ledger_user = str(rows[0]["username"] or "").strip().lstrip("@").lower()
            return {
                "drive_url": primary_url,
                "username": ledger_user,
                "files": files,
            }
        except sqlite3.Error:
            continue
        finally:
            if con is not None:
                con.close()
    return None


def _stored_result(
    *,
    tweet_id: str,
    username: str,
    tweet_url: str,
    drive_url: str,
    files: list[dict[str, Any]],
    task_id: int | None = None,
    assigned_node: str = "",
) -> dict[str, Any]:
    return {
        "ok": True,
        "tweet_id": tweet_id,
        "username": username,
        "tweet_url": tweet_url,
        "status": "stored",
        "task_status": "stored",
        "already_exists": True,
        "drive_url": drive_url,
        "files": files,
        "task_id": task_id,
        "assigned_node": assigned_node,
        "error_type": "",
        "error_message": "",
        "source": "single",
        "monitored": False,
        "title": "推文已归档",
        "message": f"推文 {tweet_id}（@{username}）已存储在 Google Drive：{drive_url}",
    }


def submit_single_tweet(
    store: QueueStore,
    raw_url: str,
    *,
    cfg: AppConfig | None = None,
    media_type: str = "all",
    max_duration: int = 0,
    estimated_bytes: int = 0,
    is_4k: bool = False,
    check_legacy_ledger: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Validate a single tweet URL, check dedup ledgers, and enqueue without monitoring the creator."""
    parsed = parse_single_tweet_url(raw_url)

    completed = store.get_completed_tweet(parsed.tweet_id)
    if completed is not None and str(completed.get("drive_primary_url") or "").strip():
        return (
            200,
            _stored_result(
                tweet_id=parsed.tweet_id,
                username=parsed.username,
                tweet_url=parsed.tweet_url,
                drive_url=str(completed["drive_primary_url"]).strip(),
                files=list(completed.get("files") or []),
                task_id=None,
                assigned_node=str(completed.get("completed_by") or ""),
            ),
        )

    if check_legacy_ledger:
        legacy = _query_legacy_ledger(parsed.tweet_id, cfg=cfg)
        if legacy is not None:
            return (
                200,
                _stored_result(
                    tweet_id=parsed.tweet_id,
                    username=parsed.username,
                    tweet_url=parsed.tweet_url,
                    drive_url=str(legacy["drive_url"]).strip(),
                    files=list(legacy["files"]),
                    task_id=None,
                ),
            )

    norm_media_type = _normalize_media_type(media_type)
    norm_max_duration = max(0, int(max_duration or 0))
    est_bytes = max(0, int(estimated_bytes or 0))

    is_heavy = False
    heavy_reason = ""
    if cfg is not None and (est_bytes > 0 or bool(is_4k)):
        probed = ProbedTweet(
            tweet_id=parsed.tweet_id,
            username=parsed.username,
            tweet_url=parsed.tweet_url,
            tweet_date=parsed.tweet_created_at,
            media=[],
            estimated_bytes=est_bytes,
            is_4k=bool(is_4k),
        )
        classification = classify_batch([probed], cfg, is_new_account_backfill=False)
        is_heavy = str(classification.tier).strip().lower() == "heavy"
        if is_heavy:
            heavy_reason = ", ".join(classification.reasons)

    max_retries = max(0, int(cfg.max_retries)) if cfg is not None else 5
    enqueue_res = store.enqueue_single_tweet_task(
        parsed.username,
        parsed.tweet_id,
        tweet_url=parsed.tweet_url,
        tweet_created_at=parsed.tweet_created_at,
        is_heavy=is_heavy,
        heavy_reason=heavy_reason,
        estimated_bytes=est_bytes,
        priority=10,
        max_retries=max_retries,
        payload={
            "media_type": norm_media_type,
            "max_duration": norm_max_duration,
            "source": "single",
            "monitored": False,
        },
    )

    action = enqueue_res["action"]
    if action == "stored":
        comp = enqueue_res["completed"] or {}
        existing_task = enqueue_res.get("task")
        return (
            200,
            _stored_result(
                tweet_id=parsed.tweet_id,
                username=parsed.username,
                tweet_url=parsed.tweet_url,
                drive_url=str(comp.get("drive_primary_url") or "").strip(),
                files=list(comp.get("files") or []),
                task_id=int(existing_task["id"]) if existing_task else None,
                assigned_node=str((existing_task or {}).get("assigned_node") or comp.get("completed_by") or ""),
            ),
        )

    task = enqueue_res["task"] or {}
    task_id = int(task["id"])
    q_status = str(task.get("status") or TaskStatus.PENDING_LIGHT.value)

    if action == "existing":
        api_status = map_task_status_to_api(q_status)
        title = "推文下载曾失败" if api_status == "failed" else "任务已在队列中"
        return (
            200,
            {
                "ok": True,
                "tweet_id": parsed.tweet_id,
                "username": parsed.username,
                "tweet_url": parsed.tweet_url,
                "status": api_status,
                "task_status": q_status,
                "already_exists": True,
                "drive_url": None,
                "files": [],
                "task_id": task_id,
                "assigned_node": str(task.get("assigned_node") or ""),
                "error_type": str(task.get("last_error_type") or ""),
                "error_message": str(task.get("last_error") or ""),
                "source": "single",
                "monitored": False,
                "title": title,
                "message": f"推文 {parsed.tweet_id}（@{parsed.username}）已在下载队列中（当前状态：{q_status}，不加入博主监控）",
            },
        )

    return (
        202,
        {
            "ok": True,
            "tweet_id": parsed.tweet_id,
            "username": parsed.username,
            "tweet_url": parsed.tweet_url,
            "status": "queued",
            "task_status": q_status,
            "already_exists": False,
            "drive_url": None,
            "files": [],
            "task_id": task_id,
            "assigned_node": str(task.get("assigned_node") or ""),
            "error_type": "",
            "error_message": "",
            "source": "single",
            "monitored": False,
            "title": "单条推文已入队",
            "message": f"已将 @{parsed.username} 的推文 {parsed.tweet_id} 加入下载队列（不会监控该博主）",
        },
    )


def get_single_tweet_status(
    store: QueueStore,
    *,
    tweet_id: str | None = None,
    raw_url: str | None = None,
    check_legacy_ledger: bool = True,
) -> dict[str, Any]:
    """Resolve current queue or completed Drive status for a single tweet."""
    raw_url_str = str(raw_url or "").strip()
    raw_tid_str = str(tweet_id or "").strip()

    default_username = ""
    default_url = ""
    if raw_url_str:
        parsed = parse_single_tweet_url(raw_url_str)
        tid = parsed.tweet_id
        default_username = parsed.username
        default_url = parsed.tweet_url
        if raw_tid_str:
            if not _TWEET_ID_RE.fullmatch(raw_tid_str):
                raise ValueError(f"推文 ID 格式无效 '{raw_tid_str}'，必须为 5-25 位纯数字")
            if raw_tid_str != tid:
                raise ValueError("传入的 tweet_id 与推文链接中的推文 ID 不一致")
    elif raw_tid_str:
        if not _TWEET_ID_RE.fullmatch(raw_tid_str):
            raise ValueError(f"推文 ID 格式无效 '{raw_tid_str}'，必须为 5-25 位纯数字")
        tid = raw_tid_str
    else:
        raise ValueError("请提供 tweet_id 或 url 参数")

    completed = store.get_completed_tweet(tid)
    task = store.get_tweet_task_by_tweet_id(tid)

    if completed is not None and str(completed.get("drive_primary_url") or "").strip():
        username = str(completed.get("username") or (task or {}).get("username") or default_username)
        tweet_url = str(
            completed.get("tweet_url")
            or (task or {}).get("tweet_url")
            or default_url
            or (f"https://x.com/{username}/status/{tid}" if username else "")
        )
        return {
            "ok": True,
            "found": True,
            "tweet_id": tid,
            "username": username,
            "tweet_url": tweet_url,
            "status": "stored",
            "task_status": str(task["status"]) if task is not None else "stored",
            "drive_url": str(completed["drive_primary_url"]).strip(),
            "task_id": int(task["id"]) if task is not None else None,
            "assigned_node": str((task or {}).get("assigned_node") or completed.get("completed_by") or ""),
            "error_type": "",
            "error_message": "",
            "files": list(completed.get("files") or []),
            "source": "single",
            "monitored": False,
        }

    if check_legacy_ledger:
        legacy = _query_legacy_ledger(tid)
        if legacy is not None:
            username = str(legacy.get("username") or (task or {}).get("username") or default_username)
            tweet_url = str(
                (task or {}).get("tweet_url")
                or default_url
                or (f"https://x.com/{username}/status/{tid}" if username else "")
            )
            return {
                "ok": True,
                "found": True,
                "tweet_id": tid,
                "username": username,
                "tweet_url": tweet_url,
                "status": "stored",
                "task_status": "stored",
                "drive_url": str(legacy["drive_url"]).strip(),
                "task_id": int(task["id"]) if task is not None else None,
                "assigned_node": str((task or {}).get("assigned_node") or ""),
                "error_type": "",
                "error_message": "",
                "files": list(legacy["files"]),
                "source": "single",
                "monitored": False,
            }

    if task is not None:
        username = str(task.get("username") or default_username)
        tweet_url = str(
            task.get("tweet_url")
            or default_url
            or (f"https://x.com/{username}/status/{tid}" if username else "")
        )
        q_status = str(task.get("status") or "")
        return {
            "ok": True,
            "found": True,
            "tweet_id": tid,
            "username": username,
            "tweet_url": tweet_url,
            "status": map_task_status_to_api(q_status),
            "task_status": q_status,
            "drive_url": None,
            "task_id": int(task["id"]),
            "assigned_node": str(task.get("assigned_node") or ""),
            "error_type": str(task.get("last_error_type") or ""),
            "error_message": str(task.get("last_error") or ""),
            "files": [],
            "source": "single",
            "monitored": False,
        }

    return {
        "ok": True,
        "found": False,
        "tweet_id": tid,
        "username": default_username,
        "tweet_url": default_url,
        "status": "not_found",
        "task_status": None,
        "drive_url": None,
        "task_id": None,
        "assigned_node": "",
        "error_type": "",
        "error_message": "",
        "files": [],
        "source": "single",
        "monitored": False,
    }


__all__ = [
    "ParsedTweetUrl",
    "RESERVED_USERNAMES",
    "SINGLE_TWEET_HOSTS",
    "get_single_tweet_status",
    "map_task_status_to_api",
    "map_task_status_to_ui",
    "parse_single_tweet_url",
    "submit_single_tweet",
]
