"""Management CLI for distributed X_Download (`python -m xdl.cli`)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from xdl.box_controller import BoxController
from xdl.config import AppConfig, load_config
from xdl.db import QueueStore
from xdl.logging_setup import setup_logging
from xdl.redact import redact_text
from xdl.scheduler import Scheduler


def _print_output(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (dict, list)):
                print(f"{k}: {json.dumps(v, ensure_ascii=False)}")
            else:
                print(f"{k}: {v}")
    elif isinstance(data, list):
        for item in data:
            print(json.dumps(item, ensure_ascii=False))
    else:
        print(data)


def _remove_account(store: QueueStore, username: str) -> bool:
    norm = username.strip().lstrip("@").lower()
    if not norm:
        return False
    if hasattr(store, "_conn") and hasattr(store, "_lock"):
        with store._lock:
            with store._conn:
                cur = store._conn.execute("DELETE FROM accounts WHERE username = ?", (norm,))
                return cur.rowcount > 0
    existing = store.get_account(norm)
    if existing is None:
        return False
    store.upsert_account(norm, enabled=False)
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m xdl.cli", description="X_Download cloud CLI")
    parser.add_argument("--env", type=str, default=None, help="Path to .env file")
    parser.add_argument("--json", action="store_true", help="Output JSON")

    sub = parser.add_subparsers(dest="command", required=True)

    # status
    sub.add_parser("status", help="Show queue, account, and Box status")

    # account add|list|remove
    acct_parser = sub.add_parser("account", help="Manage watched X accounts")
    acct_sub = acct_parser.add_subparsers(dest="account_cmd", required=True)

    acct_add = acct_sub.add_parser("add", help="Add or update a watched account")
    acct_add.add_argument("username", type=str, help="X username (with or without @)")
    acct_add.add_argument("--protected", action="store_true", help="Mark account as protected (HK proxy)")
    acct_add.add_argument("--disabled", action="store_true", help="Create/update as disabled")
    acct_add.add_argument("--media-type", type=str, default=None, help="all | video | image")
    acct_add.add_argument("--max-duration", type=int, default=None, help="Max video duration in seconds")

    acct_list = acct_sub.add_parser("list", help="List configured accounts")
    acct_list.add_argument("--enabled-only", action="store_true", help="Only show enabled accounts")

    acct_rm = acct_sub.add_parser("remove", help="Remove a watched account")
    acct_rm.add_argument("username", type=str, help="X username to remove")

    # sync-now
    sync_parser = sub.add_parser("sync-now", help="Run incremental sync immediately")
    sync_parser.add_argument("--user", type=str, default=None, help="Sync a single username only")
    sync_parser.add_argument("--flush-heavy", action="store_true", help="Flush heavy batch immediately after sync")

    # retry
    retry_parser = sub.add_parser("retry", help="Requeue failed/dead-letter tasks for retry")
    retry_parser.add_argument("--id", dest="task_ids", type=int, action="append", default=None, help="Task ID(s) to retry")
    retry_parser.add_argument(
        "--no-dead-letter",
        action="store_true",
        help="Exclude DEAD_LETTER tasks when retrying",
    )

    # flush-heavy
    sub.add_parser("flush-heavy", help="Force flush PENDING_HEAVY tasks to Box now")

    # box status|wake|sleep|keepalive
    box_parser = sub.add_parser("box", help="Control and inspect Box by Simular")
    box_sub = box_parser.add_subparsers(dest="box_cmd", required=True)
    box_sub.add_parser("status", help="Show Box status (DB + driver)")
    box_sub.add_parser("wake", help="Wake Box manually")
    box_sub.add_parser("sleep", help="Sleep Box manually")
    ka_parser = box_sub.add_parser("keepalive", help="Check/run 14-day Box anti-deletion keepalive")
    ka_parser.add_argument("--force", action="store_true", help="Force keepalive wake/ping/sleep now")

    return parser


def _handle_command(
    args: argparse.Namespace,
    cfg: AppConfig,
    store: QueueStore,
    scheduler: Scheduler,
    box_ctrl: BoxController,
) -> tuple[int, Any]:
    cmd = args.command

    if cmd == "status":
        summary = store.summary()
        box_state = {
            "box_status": store.get_state("box_status", "sleeping"),
            "box_last_wake_at": store.get_state("box_last_wake_at", ""),
            "box_last_sleep_at": store.get_state("box_last_sleep_at", ""),
            "box_last_keepalive_at": store.get_state("box_last_keepalive_at", ""),
            "box_keepalive_fail_count": store.get_state("box_keepalive_fail_count", "0"),
            "box_total_awake_seconds_month": store.get_state("box_total_awake_seconds_month", "0"),
            "next_incremental_sync_at": store.get_state("next_incremental_sync_at", ""),
            "x_cooldown_until": store.get_state("x_cooldown_until", ""),
        }
        return 0, {"queue": summary, "state": box_state}

    if cmd == "account":
        if args.account_cmd == "add":
            acct = store.upsert_account(
                args.username,
                protected=True if args.protected else None,
                enabled=False if args.disabled else True,
                media_type=args.media_type,
                max_duration=args.max_duration,
            )
            return 0, acct
        if args.account_cmd == "list":
            accounts = store.list_accounts(enabled_only=bool(args.enabled_only))
            return 0, {"accounts": accounts, "count": len(accounts)}
        if args.account_cmd == "remove":
            removed = _remove_account(store, args.username)
            return (0 if removed else 1), {
                "username": args.username.strip().lstrip("@").lower(),
                "removed": removed,
            }

    if cmd == "sync-now":
        res = scheduler.run_incremental_sync(only_user=args.user)
        if args.flush_heavy:
            res["heavy_flush"] = scheduler.dispatch_heavy_batch_if_ready(force=True)
        return 0, res

    if cmd == "retry":
        count = store.reset_failed_tasks_for_retry(
            task_ids=args.task_ids,
            include_dead_letter=not bool(args.no_dead_letter),
        )
        return 0, {"requeued": count}

    if cmd == "flush-heavy":
        res = scheduler.dispatch_heavy_batch_if_ready(force=True)
        if res is None:
            return 0, {"flushed": False, "reason": "no_pending_heavy_or_box_disabled"}
        return (0 if res.get("ok", True) else 2), res

    if cmd == "box":
        if args.box_cmd == "status":
            driver_status = "unknown"
            driver_error = ""
            try:
                driver_status = box_ctrl.driver.status()
            except Exception as exc:
                driver_error = redact_text(str(exc))
            return 0, {
                "db_box_status": store.get_state("box_status", "sleeping"),
                "driver_status": driver_status,
                "driver_error": driver_error,
                "box_last_wake_at": store.get_state("box_last_wake_at", ""),
                "box_last_sleep_at": store.get_state("box_last_sleep_at", ""),
                "box_last_keepalive_at": store.get_state("box_last_keepalive_at", ""),
                "box_keepalive_fail_count": store.get_state("box_keepalive_fail_count", "0"),
                "box_total_awake_seconds_month": store.get_state("box_total_awake_seconds_month", "0"),
            }
        if args.box_cmd == "wake":
            box_ctrl.store.set_state("box_status", "waking")
            box_ctrl.driver.wake(int(cfg.box_wake_timeout_sec))
            now_ts = time.time()
            box_ctrl.store.set_state("box_status", "running")
            box_ctrl.store.set_state("box_last_wake_at", str(now_ts))
            box_ctrl.store.set_state("box_awake_since", str(now_ts))
            return 0, {"ok": True, "box_status": "running", "woke_at": now_ts}
        if args.box_cmd == "sleep":
            box_ctrl.sleep_with_retry()
            return 0, {"ok": True, "box_status": "sleeping"}
        if args.box_cmd == "keepalive":
            if args.force:
                now_ts = time.time()
                store.set_state(
                    "box_last_wake_at",
                    str(now_ts - float(cfg.box_keepalive_interval_days) * 86400.0 - 1.0),
                )
                res = box_ctrl.check_and_run_keepalive(now=now_ts)
            else:
                res = box_ctrl.check_and_run_keepalive()
            return (0 if res.get("ok", True) else 1), res

    return 1, {"error": f"Unknown command: {cmd}"}


def main(
    argv: list[str] | None = None,
    *,
    cfg: AppConfig | None = None,
    scheduler: Scheduler | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    active_cfg = cfg or load_config(env_path=args.env)
    setup_logging(active_cfg, component="xdl-cli")

    owns_store = scheduler is None
    active_scheduler = scheduler or Scheduler(active_cfg)
    try:
        rc, output = _handle_command(
            args,
            active_cfg,
            active_scheduler.store,
            active_scheduler,
            active_scheduler.box_controller,
        )
        _print_output(output, as_json=bool(args.json))
        return rc
    except Exception as exc:
        err = {"error": redact_text(str(exc))}
        if args.json:
            print(json.dumps(err, ensure_ascii=False))
        else:
            print(f"Error: {err['error']}", file=sys.stderr)
        return 1
    finally:
        if owns_store:
            active_scheduler.store.close()


if __name__ == "__main__":
    raise SystemExit(main())
