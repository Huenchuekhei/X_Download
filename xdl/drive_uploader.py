"""Google Drive archive path formatting, rclone copy upload, and strict link verification."""

from __future__ import annotations

import configparser
import inspect
import json
import logging
import mimetypes
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from xdl.config import AppConfig
from xdl.db import QueueStore
from xdl.errors import DriveUploadError, ErrorType, classify_drive_error
from xdl.proxy_router import ProxyRouter
from xdl.redact import register_secrets

logger = logging.getLogger("xdl.drive_uploader")

_TWITTER_SNOWFLAKE_EPOCH_MS = 1288834974657
_YYYY_MM_RE = re.compile(r"^(\d{4}-\d{2})")
_MEDIA_NAME_RE = re.compile(
    r"^(?P<user>[A-Za-z0-9_]{1,15})_"
    r"(?P<date>\d{4}-\d{2}-\d{2})"
    r"(?:[ T]\d{2}[:_-]\d{2}[:_-]\d{2})?_"
    r"(?P<tweet>\d{15,20})_"
    r"(?P<num>\d+)\.(?P<ext>[A-Za-z0-9]+)$"
)
_USER_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")

_RCLONE_UPLOAD_PROFILES: dict[str, dict[str, Any]] = {
    "conservative": {
        "transfers": 2,
        "checkers": 4,
        "buffer_size": "4M",
        "drive_chunk_size": "16M",
        "pacer_min_sleep": "50ms",
        "pacer_burst": 100,
    },
    "balanced": {
        "transfers": 3,
        "checkers": 6,
        "buffer_size": "8M",
        "drive_chunk_size": "32M",
        "pacer_min_sleep": "10ms",
        "pacer_burst": 200,
    },
    "fast": {
        "transfers": 6,
        "checkers": 12,
        "buffer_size": "16M",
        "drive_chunk_size": "128M",
        "pacer_min_sleep": "10ms",
        "pacer_burst": 200,
    },
}


def resolve_rclone_profile(profile: str | None) -> dict[str, Any]:
    """Return rclone transfer/buffer/chunk tuning parameters for conservative/balanced/fast."""
    key = str(profile or "balanced").strip().lower()
    if key not in _RCLONE_UPLOAD_PROFILES:
        key = "balanced"
    cfg = dict(_RCLONE_UPLOAD_PROFILES[key])
    cfg["profile"] = key
    return cfg


@dataclass
class UploadedFileRecord:
    """Verified Google Drive file metadata ready for QueueStore persistence."""

    filename: str
    file_id: str
    web_view_link: str
    drive_path: str
    size_bytes: int
    mime_type: str

    def to_db_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "file_id": self.file_id,
            "web_view_link": self.web_view_link,
            "drive_path": self.drive_path,
            "size_bytes": self.size_bytes,
            "mime_type": self.mime_type,
        }


def _decode_snowflake_datetime(tweet_id: str) -> datetime | None:
    raw = str(tweet_id or "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) >= 15:
        val = int(raw)
        if val > 4194304:
            ts_sec = ((val >> 22) + _TWITTER_SNOWFLAKE_EPOCH_MS) / 1000.0
            try:
                return datetime.fromtimestamp(ts_sec, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                return None
    return None


def extract_tweet_month(
    tweet_date: str = "",
    tweet_id: str = "",
    *,
    date_source: str = "tweet",
    now: datetime | None = None,
) -> str:
    """Extract YYYY-MM archive month from tweet_date or Twitter Snowflake ID, or fallback to now."""
    current_now = now or datetime.now(timezone.utc)
    if str(date_source or "tweet").strip().lower() == "tweet":
        cleaned = str(tweet_date or "").strip()
        match = _YYYY_MM_RE.match(cleaned)
        if match:
            return match.group(1)
        snowflake_dt = _decode_snowflake_datetime(tweet_id)
        if snowflake_dt is not None:
            return snowflake_dt.strftime("%Y-%m")
    return current_now.strftime("%Y-%m")


def format_archive_subpath(
    username: str,
    tweet_date: str,
    cfg: AppConfig,
    *,
    tweet_id: str = "",
    now: datetime | None = None,
) -> tuple[str, str, str]:
    """Return (f'@{clean_user}', month_str, f'{remote}:{root}/@{clean_user}/{month_str}')."""
    clean_user = str(username or "").strip().lstrip("@")
    if not clean_user:
        raise ValueError("username must not be empty")
    month_str = extract_tweet_month(
        tweet_date,
        tweet_id,
        date_source=cfg.gdrive_date_source,
        now=now,
    )
    remote = str(cfg.rclone_remote or "gdrive").strip().rstrip(":")
    root_dir = str(cfg.gdrive_root_dir or "X视频归档").strip().strip("/")
    user_folder = f"@{clean_user}"
    remote_dir = f"{remote}:{root_dir}/{user_folder}/{month_str}" if root_dir else f"{remote}:{user_folder}/{month_str}"
    return user_folder, month_str, remote_dir


def _escape_drive_query(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _invoke_rclone(
    runner: Callable[..., Any] | None,
    cmd: list[str],
    env: dict[str, str],
    timeout_sec: int = 300,
) -> tuple[int, str, str]:
    if runner is None:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout_sec,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    sig = inspect.signature(runner)
    params = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    candidate_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "timeout": timeout_sec,
    }
    for key, val in candidate_kwargs.items():
        if accepts_kwargs or key in params:
            kwargs[key] = val

    result = runner(cmd, **kwargs)
    if isinstance(result, str):
        return 0, result, ""
    rc = int(getattr(result, "returncode", 0))
    stdout = str(getattr(result, "stdout", "") or "")
    stderr = str(getattr(result, "stderr", "") or "")
    return rc, stdout, stderr


def _validate_strict_records(records: list[UploadedFileRecord], expected_names: list[str]) -> None:
    if len(records) != len(expected_names):
        found_names = {r.filename for r in records}
        missing = [n for n in expected_names if n not in found_names]
        raise DriveUploadError(
            ErrorType.DRIVE_LINK_VERIFY_FAILED,
            f"Drive verification missing uploaded files: {', '.join(missing) or 'count mismatch'}",
        )
    for rec in records:
        fid = str(rec.file_id or "").strip()
        link = str(rec.web_view_link or "").strip()
        size = _safe_int(rec.size_bytes, 0)
        if not fid or not link.startswith("https://") or size <= 0:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                f"Drive strict verification failed for '{rec.filename}': "
                f"file_id={bool(fid)}, web_view_link={link!r}, size_bytes={size}",
            )


class DriveUploader:
    """Uploads tweet media via rclone copy (direct, no HK proxy) and strictly verifies Drive links."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        rclone_bin: str = "rclone",
        rclone_runner: Callable[..., Any] | None = None,
        api_request_fn: Callable[[str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.cfg = cfg
        self.rclone_bin = rclone_bin
        self._rclone_runner = rclone_runner
        self._api_request_fn = api_request_fn

    def _read_rclone_drive_meta(self) -> tuple[str | None, bool, str]:
        """Return (access_token, is_expired, root_folder_id) from rclone.conf."""
        conf_path = Path(self.cfg.rclone_config_path)
        if not conf_path.is_file():
            return None, False, "root"

        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(str(conf_path), encoding="utf-8")
        except Exception:
            return None, False, "root"

        remote_name = str(self.cfg.rclone_remote or "gdrive").strip().rstrip(":")
        if not parser.has_section(remote_name):
            return None, False, "root"
        if parser.get(remote_name, "type", fallback="").strip().lower() != "drive":
            return None, False, "root"

        root_folder_id = parser.get(remote_name, "root_folder_id", fallback="").strip() or "root"
        raw_token = parser.get(remote_name, "token", fallback="").strip()
        if not raw_token:
            return None, False, root_folder_id

        try:
            tok = json.loads(raw_token)
        except json.JSONDecodeError:
            return None, False, root_folder_id

        access_token = str(tok.get("access_token") or "").strip() or None
        if access_token:
            register_secrets(access_token)

        expired = False
        exp_raw = str(tok.get("expiry") or "").strip()
        if exp_raw:
            try:
                exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                if exp_dt.timestamp() <= time.time() + 60:
                    expired = True
            except ValueError:
                pass
        return access_token, expired, root_folder_id

    def _refresh_rclone_token(self, env: dict[str, str]) -> tuple[str | None, str]:
        conf_path = Path(self.cfg.rclone_config_path)
        remote_name = str(self.cfg.rclone_remote or "gdrive").strip().rstrip(":")
        if conf_path.is_file():
            try:
                _invoke_rclone(
                    self._rclone_runner,
                    [
                        self.rclone_bin,
                        "lsd",
                        f"{remote_name}:",
                        "--config",
                        str(conf_path),
                        "--max-depth",
                        "1",
                    ],
                    env,
                    timeout_sec=60,
                )
            except Exception:
                pass
        access_token, _, root_folder_id = self._read_rclone_drive_meta()
        return access_token, root_folder_id

    def _default_drive_api_get(self, url: str, token: str) -> dict[str, Any]:
        # Explicitly disable HTTP(S) proxy handlers so Drive API never routes through HK proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}"},
            method="GET",
        )
        with opener.open(req, timeout=30) as resp:
            raw = resp.read()
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def _drive_api_get(self, url: str, token: str, env: dict[str, str]) -> dict[str, Any]:
        if self._api_request_fn is not None:
            sig = inspect.signature(self._api_request_fn)
            has_var_pos = any(
                p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
            )
            if len(sig.parameters) <= 1 and not has_var_pos:
                return self._api_request_fn(url)
            return self._api_request_fn(url, token)

        try:
            return self._default_drive_api_get(url, token)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                try:
                    exc.close()
                except Exception:
                    pass
                refreshed, _ = self._refresh_rclone_token(env)
                if refreshed:
                    return self._default_drive_api_get(url, refreshed)
            raise

    def _verify_via_drive_api(
        self,
        *,
        local_files: list[Path],
        user_folder: str,
        month_str: str,
        remote_dir: str,
        env: dict[str, str],
        token: str,
        root_folder_id: str,
    ) -> list[UploadedFileRecord]:
        root_segments = [seg for seg in str(self.cfg.gdrive_root_dir or "X视频归档").strip().strip("/").split("/") if seg]
        segments = [*root_segments, user_folder, month_str]

        cur_id = root_folder_id or "root"
        for seg in segments:
            q = (
                f"'{_escape_drive_query(cur_id)}' in parents and "
                f"name = '{_escape_drive_query(seg)}' and "
                "mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            )
            url = "https://www.googleapis.com/drive/v3/files?" + urlencode(
                {
                    "q": q,
                    "pageSize": "10",
                    "fields": "files(id,name)",
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                }
            )
            data = self._drive_api_get(url, token, env)
            folders = data.get("files") if isinstance(data, dict) else None
            if not isinstance(folders, list) or not folders or not folders[0].get("id"):
                raise DriveUploadError(
                    ErrorType.DRIVE_LINK_VERIFY_FAILED,
                    f"Drive folder '{seg}' not found under '{cur_id}'",
                )
            cur_id = str(folders[0]["id"]).strip()

        by_name: dict[str, dict[str, Any]] = {}
        expected_names = [f.name for f in local_files]
        name_clauses = " or ".join(f"name = '{_escape_drive_query(name)}'" for name in expected_names)
        page_token = ""
        while True:
            params: dict[str, str] = {
                "q": f"'{_escape_drive_query(cur_id)}' in parents and ({name_clauses}) and trashed = false",
                "pageSize": "1000",
                "fields": "nextPageToken,files(id,name,mimeType,size,webViewLink)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            url = "https://www.googleapis.com/drive/v3/files?" + urlencode(params)
            data = self._drive_api_get(url, token, env)
            for item in data.get("files") or []:
                if isinstance(item, dict) and item.get("name"):
                    by_name[str(item["name"])] = item
            page_token = str(data.get("nextPageToken") or "").strip()
            if not page_token:
                break

        records: list[UploadedFileRecord] = []
        for local_file in local_files:
            item = by_name.get(local_file.name)
            if item is None:
                raise DriveUploadError(
                    ErrorType.DRIVE_LINK_VERIFY_FAILED,
                    f"Drive API verification did not find uploaded file '{local_file.name}' in '{remote_dir}'",
                )
            file_id = str(item.get("id") or "").strip()
            web_view_link = str(item.get("webViewLink") or "").strip()
            size_bytes = _safe_int(item.get("size"), 0)
            mime_type = (
                str(item.get("mimeType") or "").strip()
                or mimetypes.guess_type(local_file.name)[0]
                or "application/octet-stream"
            )
            records.append(
                UploadedFileRecord(
                    filename=local_file.name,
                    file_id=file_id,
                    web_view_link=web_view_link,
                    drive_path=f"{remote_dir}/{local_file.name}",
                    size_bytes=size_bytes,
                    mime_type=mime_type,
                )
            )
        _validate_strict_records(records, expected_names)
        return records

    def _verify_via_lsjson(
        self,
        *,
        local_files: list[Path],
        remote_dir: str,
        env: dict[str, str],
    ) -> list[UploadedFileRecord]:
        cmd = [
            self.rclone_bin,
            "lsjson",
            remote_dir,
            "--config",
            str(self.cfg.rclone_config_path),
            "--fast-list",
        ]
        try:
            rc, stdout, stderr = _invoke_rclone(self._rclone_runner, cmd, env, timeout_sec=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            err_type, summary = classify_drive_error(str(exc))
            raise DriveUploadError(err_type, summary) from exc

        if rc != 0:
            err_text = (stderr or stdout or f"rclone lsjson exited with code {rc}").strip()
            err_type, summary = classify_drive_error(err_text)
            raise DriveUploadError(err_type, summary)

        try:
            parsed = json.loads(stdout) if stdout.strip() else []
        except json.JSONDecodeError as exc:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                f"Invalid JSON from rclone lsjson: {exc}",
            ) from exc

        by_name: dict[str, dict[str, Any]] = {}
        if isinstance(parsed, list):
            for entry in parsed:
                if isinstance(entry, dict) and not entry.get("IsDir") and entry.get("Name"):
                    by_name[str(entry["Name"])] = entry

        expected_names = [f.name for f in local_files]
        records: list[UploadedFileRecord] = []
        for local_file in local_files:
            entry = by_name.get(local_file.name)
            if entry is None:
                raise DriveUploadError(
                    ErrorType.DRIVE_LINK_VERIFY_FAILED,
                    f"rclone lsjson did not find '{local_file.name}' in '{remote_dir}'",
                )
            file_id = str(entry.get("ID") or "").strip()
            # Only synthesize webViewLink when a real Drive file ID is returned.
            web_view_link = f"https://drive.google.com/file/d/{quote(file_id, safe='')}/view" if file_id else ""
            size_bytes = _safe_int(entry.get("Size"), 0)
            mime_type = (
                str(entry.get("MimeType") or "").strip()
                or mimetypes.guess_type(local_file.name)[0]
                or "application/octet-stream"
            )
            records.append(
                UploadedFileRecord(
                    filename=local_file.name,
                    file_id=file_id,
                    web_view_link=web_view_link,
                    drive_path=f"{remote_dir}/{local_file.name}",
                    size_bytes=size_bytes,
                    mime_type=mime_type,
                )
            )
        _validate_strict_records(records, expected_names)
        return records

    def upload_and_verify(
        self,
        local_files: list[Path],
        *,
        username: str,
        tweet_id: str,
        tweet_date: str = "",
    ) -> list[UploadedFileRecord]:
        """Upload local files via rclone copy --checksum (direct, no proxy) and strictly verify Drive links."""
        files = [Path(p) for p in (local_files or ())]
        if not files:
            raise DriveUploadError(
                ErrorType.DRIVE_UPLOAD_ERROR,
                "No local files provided for Drive upload",
            )
        for path in files:
            if not path.is_file() or path.stat().st_size <= 0:
                raise DriveUploadError(
                    ErrorType.DRIVE_UPLOAD_ERROR,
                    f"Local media file missing or empty: {path}",
                )

        user_folder, month_str, remote_dir = format_archive_subpath(
            username,
            tweet_date,
            self.cfg,
            tweet_id=tweet_id,
        )
        # Google Drive traffic must NEVER use the HK egress proxy.
        env = ProxyRouter.drive_env_without_proxy()

        by_parent: dict[Path, list[Path]] = {}
        for path in files:
            by_parent.setdefault(path.parent, []).append(path)

        tuning = resolve_rclone_profile(getattr(self.cfg, "gdrive_upload_profile", "balanced"))
        for parent_dir, grp in by_parent.items():
            cmd = [
                self.rclone_bin,
                "copy",
                str(parent_dir),
                remote_dir,
                "--config",
                str(self.cfg.rclone_config_path),
                "--checksum",
                "--transfers",
                str(tuning["transfers"]),
                "--checkers",
                str(tuning["checkers"]),
                "--buffer-size",
                str(tuning["buffer_size"]),
                "--drive-chunk-size",
                str(tuning["drive_chunk_size"]),
                "--drive-pacer-min-sleep",
                str(tuning["pacer_min_sleep"]),
                "--drive-pacer-burst",
                str(tuning["pacer_burst"]),
            ]
            for f in grp:
                cmd.extend(["--include", f"/{f.name}"])

            try:
                rc, stdout, stderr = _invoke_rclone(self._rclone_runner, cmd, env, timeout_sec=600)
            except (OSError, subprocess.TimeoutExpired) as exc:
                err_type, summary = classify_drive_error(str(exc))
                raise DriveUploadError(err_type, summary) from exc

            if rc != 0:
                err_text = (stderr or stdout or f"rclone copy exited with code {rc}").strip()
                err_type, summary = classify_drive_error(err_text)
                raise DriveUploadError(err_type, summary)

        token, expired, root_folder_id = self._read_rclone_drive_meta()
        if expired:
            refreshed, root_folder_id = self._refresh_rclone_token(env)
            if refreshed:
                token = refreshed

        if token or self._api_request_fn is not None:
            try:
                return self._verify_via_drive_api(
                    local_files=files,
                    user_folder=user_folder,
                    month_str=month_str,
                    remote_dir=remote_dir,
                    env=env,
                    token=token or "",
                    root_folder_id=root_folder_id,
                )
            except DriveUploadError:
                raise
            except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, OSError) as exc:
                err_type, summary = classify_drive_error(str(exc))
                if err_type == ErrorType.DRIVE_RATE_LIMIT:
                    raise DriveUploadError(err_type, summary) from exc
                logger.warning("Drive API v3 verification failed (%s); falling back to rclone lsjson", summary)

        return self._verify_via_lsjson(
            local_files=files,
            remote_dir=remote_dir,
            env=env,
        )

    def sync_legacy_ledger(
        self,
        username: str,
        tweet_id: str,
        records: list[UploadedFileRecord],
    ) -> int:
        """Best-effort sync of verified Drive records into legacy x_downloader ledger with localDeleted=True."""
        if not records:
            return 0
        clean_user = str(username or "").strip().lstrip("@")
        try:
            import x_downloader as legacy_xdl

            entries = [
                {
                    "filename": rec.filename,
                    "username": clean_user,
                    "cloudFileId": rec.file_id,
                    "cloudUrl": rec.web_view_link,
                    "cloudRemote": rec.drive_path,
                    "localDeleted": True,
                    "size": rec.size_bytes,
                    "mimeType": rec.mime_type,
                }
                for rec in records
            ]
            return int(legacy_xdl.mark_media_cloud_synced(entries) or 0)
        except Exception as exc:
            logger.warning("Best-effort legacy ledger sync failed for @%s tweet %s: %s", clean_user, tweet_id, exc)
            return 0

    def list_remote_archive_files(
        self,
        *,
        root_dir: str | None = None,
        user: str | None = None,
        ignore_not_found: bool = False,
    ) -> list[dict[str, Any]]:
        """Recursively list archived media files on Google Drive with file_id and web_view_link."""
        remote = str(self.cfg.rclone_remote or "gdrive").strip().rstrip(":")
        target_root = str(
            self.cfg.gdrive_root_dir if root_dir is None else root_dir
        ).strip().strip("/")
        clean_user = str(user or "").strip().lstrip("@")
        if clean_user:
            # Scan @user subfolder when scoping to a single creator under root
            base_path = f"{target_root}/@{clean_user}" if target_root else f"@{clean_user}"
        else:
            base_path = target_root
        remote_target = f"{remote}:{base_path}" if base_path else f"{remote}:"

        env = ProxyRouter.drive_env_without_proxy()
        cmd = [
            self.rclone_bin,
            "lsjson",
            "-R",
            "--files-only",
            "--fast-list",
            remote_target,
            "--config",
            str(self.cfg.rclone_config_path),
        ]
        try:
            rc, stdout, stderr = _invoke_rclone(self._rclone_runner, cmd, env, timeout_sec=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            err_type, summary = classify_drive_error(str(exc))
            raise DriveUploadError(err_type, summary) from exc

        if rc != 0:
            err_text = (stderr or stdout or f"rclone lsjson exited with code {rc}").strip()
            err_type, summary = classify_drive_error(err_text)
            lower_err = err_text.lower()
            is_missing_dir = err_type == ErrorType.NOT_FOUND_404 or any(
                tok in lower_err
                for tok in ("directory not found", "not found", "doesn't exist", "no such file", "404")
            )
            if ignore_not_found and is_missing_dir:
                return []
            raise DriveUploadError(err_type, summary)

        try:
            parsed = json.loads(stdout) if stdout.strip() else []
        except json.JSONDecodeError as exc:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                f"Invalid JSON from rclone lsjson during archive scan: {exc}",
            ) from exc

        if not isinstance(parsed, list):
            return []

        results: list[dict[str, Any]] = []
        for entry in parsed:
            if not isinstance(entry, dict) or entry.get("IsDir"):
                continue
            rel_path = str(entry.get("Path") or entry.get("Name") or "").strip().replace("\\", "/").lstrip("/")
            filename = str(entry.get("Name") or (rel_path.rsplit("/", 1)[-1] if rel_path else "")).strip()
            file_id = str(entry.get("ID") or "").strip()
            size_bytes = _safe_int(entry.get("Size"), 0)
            if not filename or not file_id or size_bytes <= 0:
                continue

            match = _MEDIA_NAME_RE.match(filename)
            parsed_user = ""
            tweet_id = ""
            tweet_date = ""
            media_index = 0
            if match:
                parsed_user = match.group("user")
                tweet_date = match.group("date")
                tweet_id = match.group("tweet")
                media_index = _safe_int(match.group("num"), 0)
            else:
                parts = [p for p in rel_path.split("/") if p]
                if parts:
                    cand = parts[0].lstrip("@")
                    if _USER_NAME_RE.fullmatch(cand):
                        parsed_user = cand
                if not parsed_user and clean_user:
                    parsed_user = clean_user

            if clean_user and parsed_user.lower() != clean_user.lower():
                continue

            drive_path = f"{remote_target.rstrip('/')}/{rel_path}" if base_path else f"{remote}:{rel_path}"
            web_view_link = f"https://drive.google.com/file/d/{quote(file_id, safe='')}/view"
            mime_type = (
                str(entry.get("MimeType") or "").strip()
                or mimetypes.guess_type(filename)[0]
                or "application/octet-stream"
            )
            results.append(
                {
                    "path": rel_path,
                    "filename": filename,
                    "username": parsed_user,
                    "tweet_id": tweet_id,
                    "tweet_date": tweet_date,
                    "media_index": media_index,
                    "file_id": file_id,
                    "web_view_link": web_view_link,
                    "size_bytes": size_bytes,
                    "mime_type": mime_type,
                    "drive_path": drive_path,
                }
            )
        return results


def _tweet_id_sort_key(tweet_id: str) -> tuple[int, str]:
    raw = str(tweet_id or "").strip()
    return (int(raw), raw) if raw.isdigit() else (0, raw)


def seed_store_from_drive(
    store: QueueStore,
    cfg: AppConfig,
    *,
    uploader: DriveUploader | None = None,
    extra_roots: list[str] | None = None,
    user: str | None = None,
    mark_backfill_completed: bool = True,
    sync_legacy_ledger: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rebuild QueueStore completed_tweets & account backfill markers from Google Drive."""
    active_uploader = uploader or DriveUploader(cfg)
    primary_root = str(cfg.gdrive_root_dir or "X视频归档").strip().strip("/")
    roots: list[str] = []
    seen_roots: set[str] = set()
    for raw_root in [primary_root, *(extra_roots or ())]:
        cleaned = str(raw_root or "").strip().strip("/")
        if cleaned and cleaned not in seen_roots:
            seen_roots.add(cleaned)
            roots.append(cleaned)

    grouped_tweets: dict[tuple[str, str], dict[str, Any]] = {}
    accounts_seen: dict[str, str] = {}
    files_scanned = 0
    unparsed_files = 0
    roots_scanned: list[str] = []

    for idx, root in enumerate(roots):
        entries = active_uploader.list_remote_archive_files(
            root_dir=root,
            user=user,
            ignore_not_found=(idx > 0),
        )
        roots_scanned.append(root)
        for item in entries:
            files_scanned += 1
            uname = str(item.get("username") or "").strip().lstrip("@")
            tid = str(item.get("tweet_id") or "").strip()
            if not uname or not tid:
                unparsed_files += 1
                continue
            ukey = uname.lower()
            accounts_seen.setdefault(ukey, uname)
            bucket = grouped_tweets.setdefault(
                (ukey, tid),
                {
                    "username": accounts_seen[ukey],
                    "tweet_id": tid,
                    "tweet_date": str(item.get("tweet_date") or ""),
                    "files": [],
                    "records": [],
                },
            )
            if not bucket["tweet_date"] and item.get("tweet_date"):
                bucket["tweet_date"] = str(item["tweet_date"])
            bucket["files"].append(
                {
                    "filename": item["filename"],
                    "file_id": item["file_id"],
                    "web_view_link": item["web_view_link"],
                    "drive_path": item["drive_path"],
                    "size_bytes": int(item["size_bytes"]),
                    "mime_type": item["mime_type"],
                    "_media_index": int(item.get("media_index") or 0),
                }
            )
            bucket["records"].append(
                UploadedFileRecord(
                    filename=item["filename"],
                    file_id=item["file_id"],
                    web_view_link=item["web_view_link"],
                    drive_path=item["drive_path"],
                    size_bytes=int(item["size_bytes"]),
                    mime_type=item["mime_type"],
                )
            )

    tweets_seeded = 0
    tweets_already_present = 0
    accounts_marked_backfilled = 0
    per_account: dict[str, dict[str, Any]] = {}

    for (_ukey, _tid), bucket in sorted(
        grouped_tweets.items(),
        key=lambda kv: (kv[0][0], _tweet_id_sort_key(kv[0][1])),
    ):
        uname = bucket["username"]
        tid = bucket["tweet_id"]
        files_sorted = sorted(
            bucket["files"],
            key=lambda f: (int(f.pop("_media_index", 0)), f["filename"]),
        )
        primary_url = files_sorted[0]["web_view_link"]
        total_bytes = sum(int(f["size_bytes"]) for f in files_sorted)

        acct_stats = per_account.setdefault(
            uname.lower(),
            {"username": uname, "tweets": 0, "seeded": 0, "files": 0, "max_tweet_id": ""},
        )
        acct_stats["tweets"] += 1
        acct_stats["files"] += len(files_sorted)
        if not acct_stats["max_tweet_id"] or _tweet_id_sort_key(tid) > _tweet_id_sort_key(acct_stats["max_tweet_id"]):
            acct_stats["max_tweet_id"] = tid

        if dry_run:
            if not store.is_tweet_completed(tid):
                tweets_seeded += 1
                acct_stats["seeded"] += 1
            else:
                tweets_already_present += 1
            continue

        inserted = store.seed_completed_tweet(
            tweet_id=tid,
            username=uname,
            drive_primary_url=primary_url,
            files=files_sorted,
            tweet_created_at=bucket["tweet_date"],
            total_bytes=total_bytes,
            completed_by="drive_seed",
        )
        if inserted:
            tweets_seeded += 1
            acct_stats["seeded"] += 1
        else:
            tweets_already_present += 1

        if sync_legacy_ledger:
            active_uploader.sync_legacy_ledger(uname, tid, bucket["records"])

    if not dry_run:
        for ukey, acct_stats in per_account.items():
            uname = acct_stats["username"]
            store.upsert_account(
                uname,
                enabled=True,
                protected=True if ukey in cfg.protected_accounts else None,
            )
            if mark_backfill_completed:
                store.mark_account_backfill_completed(uname, completed=True)
                store.update_account_sync_marker(uname, last_tweet_id=acct_stats["max_tweet_id"])
                accounts_marked_backfilled += 1

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "roots_scanned": roots_scanned,
        "files_scanned": files_scanned,
        "tweets_found": len(grouped_tweets),
        "tweets_seeded": tweets_seeded,
        "tweets_already_present": tweets_already_present,
        "accounts_found": len(per_account),
        "accounts_marked_backfilled": accounts_marked_backfilled,
        "unparsed_files": unparsed_files,
        "per_account": list(per_account.values()),
    }


__all__ = [
    "DriveUploader",
    "UploadedFileRecord",
    "extract_tweet_month",
    "format_archive_subpath",
    "resolve_rclone_profile",
    "seed_store_from_drive",
]
