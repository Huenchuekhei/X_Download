"""Box by Simular lifecycle controller and driver implementations (CLI, HTTP, SSH)."""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Protocol, runtime_checkable

from xdl.config import AppConfig
from xdl.db import QueueStore
from xdl.errors import BoxLifecycleError, ErrorType
from xdl.redact import redact_text, register_secrets

logger = logging.getLogger("xdl.box_controller")


@runtime_checkable
class RemoteWorkerDriver(Protocol):
    """Driver interface for probing and running NDJSON batches on a remote worker."""

    def wake(self, timeout_sec: int) -> None: ...

    def sleep(self) -> None: ...

    def status(self) -> str: ...

    def ping(self) -> bool: ...

    def exec_batch(
        self,
        manifest: dict[str, Any],
        on_event: Callable[[dict[str, Any]], None],
        timeout_sec: int,
    ) -> int: ...


@runtime_checkable
class BoxDriver(RemoteWorkerDriver, Protocol):
    """Driver interface for waking, sleeping, probing, and running batches on Box."""


def _split_cli_command(cli_bin: str) -> list[str]:
    raw = (cli_bin or "simular-box").strip() or "simular-box"
    tokens = shlex.split(raw, posix=(os.name != "nt"))
    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    return cleaned or ["simular-box"]


def _extract_status_from_payload(payload: Any, box_name: str) -> str:
    if isinstance(payload, dict):
        if "boxes" in payload and isinstance(payload["boxes"], list):
            return _extract_status_from_payload(payload["boxes"], box_name)
        if "data" in payload and isinstance(payload["data"], (list, dict)):
            return _extract_status_from_payload(payload["data"], box_name)
        for key in ("status", "state"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
    elif isinstance(payload, list):
        target = (box_name or "").strip().lower()
        for item in payload:
            if not isinstance(item, dict):
                continue
            item_name = str(item.get("name") or item.get("id") or item.get("box_name") or "").strip().lower()
            if not target or item_name == target:
                for key in ("status", "state"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip().lower()
        if len(payload) == 1 and isinstance(payload[0], dict):
            for key in ("status", "state"):
                val = payload[0].get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip().lower()
    return "unknown"


def _stream_ndjson_process(
    cmd: list[str],
    *,
    env: dict[str, str],
    stdin_payload: str,
    on_event: Callable[[dict[str, Any]], None],
    timeout_sec: int,
    error_prefix: str,
) -> int:
    """Spawn a subprocess, feed stdin, stream stdout NDJSON lines to on_event in real time."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )

    stderr_chunks: list[str] = []

    def _write_stdin() -> None:
        if proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin_payload)
            proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                stderr_chunks.append(line)
        except OSError:
            pass

    stdin_thread = threading.Thread(target=_write_stdin, daemon=True)
    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stdin_thread.start()
    stderr_thread.start()

    timeout_val = max(0.05, float(timeout_sec))
    deadline = time.monotonic() + timeout_val
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    watchdog = threading.Timer(timeout_val, _on_timeout)
    watchdog.daemon = True
    watchdog.start()

    try:
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                if timed_out.is_set() or time.monotonic() > deadline:
                    timed_out.set()
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    raise BoxLifecycleError(
                        ErrorType.BOX_LIFECYCLE_ERROR,
                        f"{error_prefix}: batch timed out after {timeout_sec}s",
                    )
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    logger.info("%s stdout: %s", error_prefix, redact_text(line))
                    continue
                if isinstance(event, dict):
                    on_event(event)

        if timed_out.is_set():
            try:
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"{error_prefix}: batch timed out after {timeout_sec}s",
            )

        remaining = max(0.1, deadline - time.monotonic())
        try:
            rc = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"{error_prefix}: batch timed out after {timeout_sec}s",
            ) from exc

        if timed_out.is_set():
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"{error_prefix}: batch timed out after {timeout_sec}s",
            )
    finally:
        watchdog.cancel()
        stdin_thread.join(timeout=2.0)
        stderr_thread.join(timeout=2.0)

    if stderr_chunks:
        safe_stderr = redact_text("".join(stderr_chunks).strip())
        if safe_stderr:
            logger.debug("%s stderr: %s", error_prefix, safe_stderr)
    return int(rc)


class SimularCliBoxDriver:
    """Primary Box driver wrapping `simular-box` or `npx @simular-ai/box` CLI."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        if cfg.box_token:
            register_secrets(cfg.box_token)
        self._cli_prefix = _split_cli_command(cfg.box_cli_bin)

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.cfg.box_token:
            env["BOX_TOKEN"] = self.cfg.box_token
        return env

    def _run_cli(self, args: list[str], *, timeout_sec: int) -> subprocess.CompletedProcess[str]:
        cmd = [*self._cli_prefix, *args]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(1, int(timeout_sec)),
                env=self._build_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"Box CLI command {' '.join(args)} timed out after {timeout_sec}s",
            ) from exc
        except OSError as exc:
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"Box CLI command {' '.join(args)} failed to execute: {redact_text(str(exc))}",
            ) from exc

        if res.returncode != 0:
            err_detail = redact_text((res.stderr or res.stdout or "").strip())
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"Box CLI {' '.join(args)} exited {res.returncode}: {err_detail}",
            )
        return res

    def wake(self, timeout_sec: int) -> None:
        self._run_cli(["wake", self.cfg.box_name], timeout_sec=timeout_sec)

    def sleep(self) -> None:
        self._run_cli(["sleep", self.cfg.box_name], timeout_sec=max(30, int(self.cfg.box_wake_timeout_sec)))

    def status(self) -> str:
        res = self._run_cli(["ls", "--json"], timeout_sec=30)
        raw = (res.stdout or "").strip()
        if not raw:
            return "unknown"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return "unknown"
        return _extract_status_from_payload(payload, self.cfg.box_name)

    def ping(self) -> bool:
        try:
            self._run_cli(["exec", self.cfg.box_name, "--", "echo", "ok"], timeout_sec=30)
            return True
        except BoxLifecycleError:
            return False

    def exec_batch(
        self,
        manifest: dict[str, Any],
        on_event: Callable[[dict[str, Any]], None],
        timeout_sec: int,
    ) -> int:
        repo_dir = (self.cfg.box_remote_repo_dir or "/opt/X_Download").rstrip("/")
        remote_script = f"{repo_dir}/deploy/box/run_batch.sh"
        cmd = [*self._cli_prefix, "exec", self.cfg.box_name, "--", "bash", remote_script]
        stdin_payload = json.dumps(manifest, ensure_ascii=False) + "\n"
        return _stream_ndjson_process(
            cmd,
            env=self._build_env(),
            stdin_payload=stdin_payload,
            on_event=on_event,
            timeout_sec=timeout_sec,
            error_prefix="Box CLI exec_batch",
        )


class BaseSshWorkerDriver:
    """Shared SSH worker driver supporting custom port/key, ping probes, and NDJSON exec_batch."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        ssh_host: str,
        ssh_port: int = 22,
        ssh_user: str = "root",
        ssh_key_path: str = "",
        remote_repo_dir: str = "/opt/X_Download",
        remote_batch_script_rel: str = "deploy/box/run_batch.sh",
        error_prefix: str = "SSH exec_batch",
    ) -> None:
        self.cfg = cfg
        self.ssh_host = (ssh_host or "").strip()
        self.ssh_port = max(1, min(65535, int(ssh_port or 22)))
        self.ssh_user = (ssh_user or "root").strip() or "root"
        self.ssh_key_path = (ssh_key_path or "").strip()
        self.remote_repo_dir = (remote_repo_dir or "/opt/X_Download").rstrip("/") or "/opt/X_Download"
        self.remote_batch_script_rel = remote_batch_script_rel.lstrip("/")
        self.error_prefix = error_prefix

    def _ssh_base_cmd(self) -> list[str]:
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ConnectTimeout=15",
        ]
        if self.ssh_port != 22:
            cmd.extend(["-p", str(self.ssh_port)])
        if self.ssh_key_path:
            cmd.extend(["-i", str(self.ssh_key_path)])
        target = f"{self.ssh_user}@{self.ssh_host}"
        cmd.append(target)
        return cmd

    def wake(self, timeout_sec: int) -> None:
        return None

    def sleep(self) -> None:
        return None

    def status(self) -> str:
        return "online" if self.ping() else "offline"

    def ping(self, timeout_sec: int | None = None) -> bool:
        if not self.ssh_host:
            return False
        probe_timeout = max(1, int(timeout_sec if timeout_sec is not None else 15))
        cmd = [*self._ssh_base_cmd(), "true"]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=probe_timeout)
            return res.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def exec_batch(
        self,
        manifest: dict[str, Any],
        on_event: Callable[[dict[str, Any]], None],
        timeout_sec: int,
    ) -> int:
        if not self.ssh_host:
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"{self.error_prefix}: SSH host is not configured",
            )
        remote_script = f"{self.remote_repo_dir}/{self.remote_batch_script_rel}"
        remote_cmd = f"bash {shlex.quote(remote_script)}"
        cmd = [*self._ssh_base_cmd(), remote_cmd]
        stdin_payload = json.dumps(manifest, ensure_ascii=False) + "\n"
        return _stream_ndjson_process(
            cmd,
            env=dict(os.environ),
            stdin_payload=stdin_payload,
            on_event=on_event,
            timeout_sec=timeout_sec,
            error_prefix=self.error_prefix,
        )


class SshBoxDriver(BaseSshWorkerDriver):
    """Reserved Box driver executing batches over SSH to BOX_SSH_USER@BOX_SSH_HOST."""

    def __init__(self, cfg: AppConfig) -> None:
        super().__init__(
            cfg,
            ssh_host=cfg.box_ssh_host,
            ssh_port=22,
            ssh_user=cfg.box_ssh_user,
            ssh_key_path=cfg.box_ssh_key_path,
            remote_repo_dir=cfg.box_remote_repo_dir,
            remote_batch_script_rel="deploy/box/run_batch.sh",
            error_prefix="Box SSH exec_batch",
        )

    def wake(self, timeout_sec: int) -> None:
        deadline = time.monotonic() + max(1, int(timeout_sec))
        while time.monotonic() < deadline:
            if self.ping():
                return
            time.sleep(2.0)
        raise BoxLifecycleError(
            ErrorType.BOX_LIFECYCLE_ERROR,
            "SSH Box driver timed out waiting for Box host to become reachable",
        )

    def sleep(self) -> None:
        logger.debug("SshBoxDriver.sleep() called (no native SSH sleep control; skipping remote shutdown)")

    def status(self) -> str:
        return "running" if self.ping() else "sleeping"

    def ping(self, timeout_sec: int | None = None) -> bool:
        return super().ping(timeout_sec=20 if timeout_sec is None else timeout_sec)


class AltareDriver(BaseSshWorkerDriver):
    """Always-on remote SSH worker driver for Altare VPS."""

    def __init__(self, cfg: AppConfig) -> None:
        super().__init__(
            cfg,
            ssh_host=cfg.altare_ssh_host,
            ssh_port=cfg.altare_ssh_port,
            ssh_user=cfg.altare_ssh_user,
            ssh_key_path=cfg.altare_ssh_key_path,
            remote_repo_dir=cfg.altare_remote_repo_dir,
            remote_batch_script_rel="deploy/altare/run_batch.sh",
            error_prefix="Altare SSH exec_batch",
        )

    def wake(self, timeout_sec: int) -> None:
        return None

    def sleep(self) -> None:
        return None

    def status(self) -> str:
        return "online" if self.ping() else "offline"


def create_altare_driver(cfg: AppConfig) -> AltareDriver:
    """Instantiate the Altare remote SSH worker driver."""
    return AltareDriver(cfg)


class HttpBoxDriver:
    """Reserved Box driver using BOX_WAKE_URL / BOX_SLEEP_URL / BOX_STATUS_URL + SSH batch fallback."""

    def __init__(self, cfg: AppConfig, *, ssh_fallback: SshBoxDriver | None = None) -> None:
        self.cfg = cfg
        if cfg.box_token:
            register_secrets(cfg.box_token)
        self._ssh = ssh_fallback or SshBoxDriver(cfg)

    def _resolve_url(self, explicit_url: str, suffix: str) -> str:
        url = (explicit_url or "").strip()
        if url:
            return url
        base = (self.cfg.box_api_base_url or "").strip().rstrip("/")
        if base:
            return f"{base}/{suffix.lstrip('/')}"
        raise BoxLifecycleError(
            ErrorType.BOX_LIFECYCLE_ERROR,
            f"HTTP Box driver missing URL for '{suffix}' operation",
        )

    def _request_json(
        self,
        url: str,
        *,
        method: str = "POST",
        payload: dict[str, Any] | None = None,
        timeout_sec: int = 30,
    ) -> Any:
        body: bytes | None = None
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.cfg.box_token:
            headers["Authorization"] = f"Bearer {self.cfg.box_token}"
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=max(1, int(timeout_sec))) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return {}
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    return {"raw": raw}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"HTTP Box API {method} failed with status {exc.code}: {redact_text(err_body)}",
            ) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise BoxLifecycleError(
                ErrorType.BOX_LIFECYCLE_ERROR,
                f"HTTP Box API {method} error: {redact_text(str(exc))}",
            ) from exc

    def wake(self, timeout_sec: int) -> None:
        url = self._resolve_url(self.cfg.box_wake_url, "wake")
        self._request_json(url, method="POST", payload={"name": self.cfg.box_name}, timeout_sec=timeout_sec)

    def sleep(self) -> None:
        url = self._resolve_url(self.cfg.box_sleep_url, "sleep")
        self._request_json(
            url,
            method="POST",
            payload={"name": self.cfg.box_name},
            timeout_sec=max(30, int(self.cfg.box_wake_timeout_sec)),
        )

    def status(self) -> str:
        url = self._resolve_url(self.cfg.box_status_url, "status")
        payload = self._request_json(url, method="GET", payload=None, timeout_sec=30)
        return _extract_status_from_payload(payload, self.cfg.box_name)

    def ping(self) -> bool:
        if self._ssh.ping():
            return True
        try:
            return self.status() in {"running", "awake", "ready", "started"}
        except BoxLifecycleError:
            return False

    def exec_batch(
        self,
        manifest: dict[str, Any],
        on_event: Callable[[dict[str, Any]], None],
        timeout_sec: int,
    ) -> int:
        return self._ssh.exec_batch(manifest, on_event, timeout_sec)


def create_box_driver(cfg: AppConfig) -> BoxDriver:
    """Instantiate the configured BoxDriver (cli | http | ssh)."""
    mode = (cfg.box_driver or "cli").strip().lower()
    if mode == "cli":
        return SimularCliBoxDriver(cfg)
    if mode == "http":
        return HttpBoxDriver(cfg)
    if mode == "ssh":
        return SshBoxDriver(cfg)
    raise BoxLifecycleError(ErrorType.BOX_LIFECYCLE_ERROR, f"Unsupported box_driver: {cfg.box_driver!r}")


class BoxController:
    """Manages Box wake -> batch -> immediate sleep and the 14-day anti-deletion keepalive."""

    def __init__(
        self,
        cfg: AppConfig,
        store: QueueStore,
        driver: BoxDriver | None = None,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.driver: BoxDriver = driver or create_box_driver(cfg)
        self.sleep_fn = sleep_fn
        self.time_fn = time_fn

    def sleep_with_retry(self, *, now: float | None = None) -> None:
        """Sleep Box with bounded exponential backoff retries."""
        max_attempts = max(1, int(self.cfg.box_sleep_retry_max))
        last_exc: Exception | None = None

        for attempt in range(max_attempts):
            try:
                self.driver.sleep()
                ts = float(now) if now is not None else float(self.time_fn())
                self.store.set_state("box_status", "sleeping")
                self.store.set_state("box_last_sleep_at", str(ts))
                self.store.set_state("box_awake_since", "")
                return
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Box sleep attempt %d/%d failed: %s",
                    attempt + 1,
                    max_attempts,
                    redact_text(str(exc)),
                )
                if attempt + 1 < max_attempts:
                    self.sleep_fn(min(10.0, float(2**attempt)))

        self.store.set_state("box_status", "sleep_failed")
        raise BoxLifecycleError(
            ErrorType.BOX_LIFECYCLE_ERROR,
            f"Box failed to sleep after {max_attempts} attempts: {redact_text(str(last_exc or 'unknown'))}",
        )

    def _add_awake_seconds(self, duration_sec: float, *, ts: float) -> None:
        if duration_sec <= 0.0:
            return
        month_key = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m")
        prev_month = self.store.get_state("box_awake_month", "")
        if prev_month and prev_month != month_key:
            base_total = 0.0
        else:
            raw_total = self.store.get_state("box_total_awake_seconds_month", "0") or "0"
            try:
                base_total = float(raw_total)
            except ValueError:
                base_total = 0.0
        self.store.set_state("box_awake_month", month_key)
        self.store.set_state("box_total_awake_seconds_month", str(round(base_total + duration_sec, 3)))

    def run_heavy_batch(
        self,
        tasks: list[dict[str, Any]],
        on_event: Callable[[dict[str, Any]], None],
        *,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Wake Box, execute batch streaming NDJSON events, and immediately sleep Box in finally."""
        bid = batch_id or f"box_{int(self.time_fn())}"
        manifest = {"batch_id": bid, "tasks": list(tasks)}

        wake_ts: float | None = None
        exit_code = -1
        in_flight_exc: Exception | None = None

        self.store.set_state("box_status", "waking")
        try:
            self.driver.wake(int(self.cfg.box_wake_timeout_sec))
            wake_ts = float(self.time_fn())
            self.store.set_state("box_status", "running")
            self.store.set_state("box_last_wake_at", str(wake_ts))
            self.store.set_state("box_awake_since", str(wake_ts))

            exit_code = self.driver.exec_batch(
                manifest,
                on_event,
                int(self.cfg.box_max_awake_sec),
            )
        except Exception as exc:
            in_flight_exc = exc
            raise
        finally:
            sleep_exc: Exception | None = None
            try:
                self.sleep_with_retry()
            except Exception as exc:
                sleep_exc = exc
                logger.error("Failed to sleep Box after batch %s: %s", bid, redact_text(str(exc)))

            end_ts = float(self.time_fn())
            if wake_ts is not None:
                self._add_awake_seconds(max(0.0, end_ts - wake_ts), ts=end_ts)

            if sleep_exc is not None and in_flight_exc is None:
                raise sleep_exc

        return {
            "batch_id": bid,
            "exit_code": exit_code,
            "task_count": len(tasks),
            "awake_seconds": max(0.0, float(self.time_fn()) - (wake_ts or float(self.time_fn()))),
        }

    def check_and_run_keepalive(self, *, now: float | None = None) -> dict[str, Any]:
        """Run 14-day anti-deletion keepalive when Box has slept >= box_keepalive_interval_days."""
        if not self.cfg.box_enabled:
            return {"triggered": False, "ok": True, "reason": "box_disabled"}

        now_ts = float(self.time_fn()) if now is None else float(now)
        box_status = self.store.get_state("box_status", "sleeping") or "sleeping"
        if box_status != "sleeping":
            return {"triggered": False, "ok": True, "reason": f"box_status={box_status}"}

        last_wake_raw = self.store.get_state("box_last_wake_at")
        if not last_wake_raw:
            self.store.set_state("box_last_wake_at", str(now_ts))
            return {"triggered": False, "ok": True, "reason": "initialized_last_wake"}

        try:
            last_wake = float(last_wake_raw)
        except ValueError:
            self.store.set_state("box_last_wake_at", str(now_ts))
            return {"triggered": False, "ok": True, "reason": "reset_invalid_last_wake"}

        interval_sec = float(self.cfg.box_keepalive_interval_days) * 86400.0
        elapsed = now_ts - last_wake
        if elapsed < interval_sec:
            return {
                "triggered": False,
                "ok": True,
                "reason": "not_due",
                "elapsed_sec": elapsed,
                "interval_sec": interval_sec,
            }

        ok = False
        err_msg = ""
        wake_succeeded = False
        try:
            self.store.set_state("box_status", "waking")
            self.driver.wake(int(self.cfg.box_wake_timeout_sec))
            wake_succeeded = True
            self.store.set_state("box_status", "keepalive")
            if not self.driver.ping():
                raise BoxLifecycleError(ErrorType.BOX_LIFECYCLE_ERROR, "Box keepalive ping returned False")
            self.sleep_fn(float(self.cfg.box_keepalive_hold_sec))
            done_ts = float(now) if now is not None else float(self.time_fn())
            self.store.set_state("box_last_wake_at", str(done_ts))
            self.store.set_state("box_last_keepalive_at", str(done_ts))
            self.store.set_state("box_keepalive_fail_count", "0")
            self.store.set_state("box_last_keepalive_error", "")
            ok = True
        except Exception as exc:
            err_msg = redact_text(str(exc))
            prev_fails_raw = self.store.get_state("box_keepalive_fail_count", "0") or "0"
            try:
                prev_fails = int(prev_fails_raw)
            except ValueError:
                prev_fails = 0
            new_fails = prev_fails + 1
            self.store.set_state("box_keepalive_fail_count", str(new_fails))
            self.store.set_state("box_last_keepalive_error", err_msg)
            logger.error("Box keepalive failed (count=%d): %s", new_fails, err_msg)
        finally:
            try:
                self.sleep_with_retry(now=now_ts if now is not None else None)
            except Exception as sleep_exc:
                logger.error("Box keepalive sleep failed: %s", redact_text(str(sleep_exc)))
                if ok:
                    ok = False
                    err_msg = redact_text(str(sleep_exc))
            if wake_succeeded:
                hold = float(self.cfg.box_keepalive_hold_sec) if ok else 0.0
                self._add_awake_seconds(hold, ts=now_ts)

        if not ok:
            return {
                "triggered": True,
                "ok": False,
                "error": err_msg,
                "fail_count": int(self.store.get_state("box_keepalive_fail_count", "1") or "1"),
            }
        return {
            "triggered": True,
            "ok": True,
            "last_wake_at": float(self.store.get_state("box_last_wake_at") or now_ts),
        }

    def ensure_orphan_asleep(self) -> bool:
        """Sleep Box if previous run crashed leaving box_status non-sleeping."""
        status = self.store.get_state("box_status")
        if status in (None, "", "sleeping"):
            return False
        self.sleep_with_retry()
        return True


__all__ = [
    "AltareDriver",
    "BaseSshWorkerDriver",
    "BoxController",
    "BoxDriver",
    "HttpBoxDriver",
    "RemoteWorkerDriver",
    "SimularCliBoxDriver",
    "SshBoxDriver",
    "create_altare_driver",
    "create_box_driver",
]
