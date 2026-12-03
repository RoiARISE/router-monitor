"""
Entry point for the router monitor. Wires together:
  - config (config.yaml + .env)
  - checkers (ping / arp)
  - RouterStateMachine + UpstreamStateMachine
  - RelayController (Home Assistant)
  - Notifier (Discord / Misskey)
  - JsonlLogger + stats

This file intentionally contains no business logic of its own beyond
"call things in the right order". All decision logic lives in the state
machines so it stays unit-testable without a real network or HA.
"""

import argparse
import errno
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Optional

fcntl: Any = None
try:
    import fcntl as _fcntl
    fcntl = _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    pass

from router_monitor.cli_utils import add_config_args
from router_monitor.config import load_config, Config
from router_monitor.events import format_reboot_reason_notify
from router_monitor.checkers import (
    ping_targets_parallel,
    arp_check,
    host_link_ok,
    nm_connectivity,
    bluetooth_powered,
)
from router_monitor.state_machines.presenter import format_power_cycle_executed
from router_monitor.state_machines.router_sm import RouterStateMachine, RouterState
from router_monitor.state_machines.upstream_sm import UpstreamStateMachine
from router_monitor.relay.home_assistant import RelayController
from router_monitor.notify import Notifier
from router_monitor.logging_utils import (
    JsonlLogger,
    load_jsonl_reverse,
    read_jsonl_reverse_iter,
)
from router_monitor.stats import (
    calc_daily_max_scan,
    calc_success_rate,
    get_reboot_stats,
    format_stats_message,
    get_daily_ping_stats,
    format_daily_stability_message,
)

# Local fallback logger, separate from the JSON Lines event log, so that
# even if JsonlLogger itself fails (e.g. disk full) operators can still
# see what happened via `journalctl -u router-monitor`.
# logging.basicConfig() is intentionally NOT called at import time to avoid
# polluting the root logger when imported by tests or tools.
syslog = logging.getLogger("router_monitor")


def _configure_logging(level: int = logging.INFO) -> None:
    """CLI 起動時にのみルートロガーと syslog を設定する（インポート副作用防止）。"""
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger().setLevel(level)
    syslog.setLevel(level)

_ERROR_EVENTS = frozenset({
    "power_cycle_request_failed",
    "power_cycle_request_timed_out",
    "entered_failed",
    "daily_report_error",
    "cycle_error",
    "relay_ensure_on_failed",
    "relay_power_cycle_on_recovery_failed",
    "relay_stuck_off_detected",
    "relay_stuck_off_recovery_failed",
    "startup_ensure_on_failed_marked_stuck_off",
    "discord_notify_failed",
    "misskey_notify_failed",
    "notify_permanent_error_dropped",
})

_WARNING_EVENTS = frozenset({
    "router_down_confirmed",
    "upstream_down",
    "upstream_prolonged_outage_detected",
    "verifying_timed_out_returning_to_down",
    "verifying_duration_exceeded_returning_to_down",
    "retry_limit_reached_skipping_power_cycle",
    "reboot_skipped_due_to_lock",
    "relay_set_state_attempt_failed",
    "relay_unexpected_off_detected_recovering",
    "power_cycle_skipped_while_relay_stuck_off",
    "power_cycle_blocked_while_relay_stuck_off",
    "contradictory_ping_in_down_skipping_power_cycle",
    "pending_notifications_dropped",
    "notify_pending_dropped",
})


def _event_syslog_level(event: str) -> int:
    """イベント種別に応じた syslog (journalctl) 出力レベルを返す。"""
    if event in _ERROR_EVENTS:
        return logging.ERROR
    if event in _WARNING_EVENTS:
        return logging.WARNING
    if event.endswith(("_error", "_failed")):
        return logging.ERROR
    if "recovered" in event:
        return logging.INFO
    if "down" in event or "retry" in event or "timed_out" in event:
        return logging.WARNING
    return logging.INFO


def _mirror_event_to_syslog(event: str, **fields) -> None:
    """ping_cycle 以外の重要イベントを適切なログレベルで syslog (journalctl) へ出力する。"""
    if event == "ping_cycle":
        return
    level = _event_syslog_level(event)
    if fields:
        detail = " ".join(f"{k}={v}" for k, v in fields.items())
        syslog.log(level, "[event] %s %s", event, detail)
    else:
        syslog.log(level, "[event] %s", event)


def _attach_syslog_mirror(jlog: JsonlLogger) -> None:
    """JsonlLogger.log_event をラップし、ping_cycle 以外の重要イベントを syslog へもミラーする。"""
    orig_log_event = jlog.log_event

    def _mirrored_log_event(event: str, **fields) -> None:
        orig_log_event(event, **fields)
        _mirror_event_to_syslog(event, **fields)

    setattr(jlog, "log_event", _mirrored_log_event)


class _OnlineAwareNotifierAdapter:
    """最新サイクルの external_ok に応じて通常通知をオフライン保留する Notifier アダプタ。
    urgent=True または force=True の通知はオフライン時でも即時送信を試行する。"""

    def __init__(self, notifier: Notifier):
        self._notifier = notifier
        self.online: bool = True

    def __call__(
        self,
        message: str,
        force: bool = False,
        *,
        urgent: bool = False,
    ) -> bool:
        defer = not (urgent or force)
        return self._notifier.send(
            message,
            force=force,
            urgent=urgent,
            defer_if_offline=defer,
            online=self.online,
        )


def _compute_next_wait(
    next_tick: float,
    now: float,
    interval: float,
) -> tuple[float, float]:
    """ドリフト防止待機秒数と次回目標時刻を返す（大幅遅延時は現在基準に追従しバースト防止）。"""
    wait_sec = next_tick - now
    if wait_sec > 0.0:
        return wait_sec, next_tick + interval
    return 0.0, now + interval


def _parse_daily_report_time(time_str: str) -> dtime:
    """HH:MM 文字列を datetime.time へ変換する（不正時は 08:00 にフォールバック）。"""
    try:
        h_str, m_str = str(time_str).strip().split(":")
        return dtime(int(h_str), int(m_str))
    except Exception:
        return dtime(8, 0)


class InstanceLockError(RuntimeError):
    """別インスタンスが既に単一インスタンスロックを保持している場合の例外。"""


def _acquire_instance_lock(lock_path: Path):
    """
    fcntl.flock(LOCK_EX | LOCK_NB) により単一インスタンスロックを取得する。
    取得成功時はロック保持中のファイルオブジェクトを返す（非 POSIX 環境では None）。
    別プロセスが既にロック保持中の場合は InstanceLockError を送出する。
    """
    if fcntl is None:
        return None
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        lock_file = os.fdopen(fd, "r+", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        lock_file.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise InstanceLockError(
                f"another router-monitor instance is already running (lock: {lock_path})"
            ) from exc
        raise
    try:
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(f"{os.getpid()}\n")
        lock_file.flush()
    except OSError:
        pass
    return lock_file


def _release_instance_lock(lock_file) -> None:
    """保持している単一インスタンスロックを安全に解放する。"""
    if lock_file is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            lock_file.close()
        except OSError:
            pass


def _parse_iso_datetime(ts: str) -> datetime:
    """ISO 8601 文字列（末尾 Z 含む）を datetime へパースする。"""
    normalized = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    return datetime.fromisoformat(normalized)


def _parse_entry_local_date(ts: object, local_tz) -> Optional[date]:
    """ISO 8601 タイムスタンプ文字列をローカル TZ の date に正規化する。"""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = _parse_iso_datetime(ts)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(local_tz)
    return dt.date()


def _state_file_path(config: Config) -> Path:
    """クラッシュ跨ぎの状態永続化ファイルパスを返す。"""
    return Path(config.logging.reboots_path).with_name(".router_state.json")


def _save_persisted_state(
    state_path: Path,
    router_sm: RouterStateMachine,
    now_epoch: Optional[float] = None,
) -> bool:
    """ステートマシンの重要状態を 0600 権限の一時ファイル＋fsync＋os.replace で原子的に保存する。"""
    tmp_path: Optional[Path] = None
    try:
        payload = router_sm.export_persisted_state(now_epoch=now_epoch)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_name = f".{state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp_path = state_path.parent / tmp_name
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            if os.name == "posix" and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            f = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, state_path)
        tmp_path = None
        return True
    except Exception as exc:
        syslog.warning("failed to persist router state (%s): %s", state_path, exc)
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False


def _load_persisted_state(
    state_path: Path,
    router_sm: RouterStateMachine,
    now_epoch: Optional[float] = None,
) -> bool:
    """永続化された状態ファイルを読み込み RouterStateMachine へ復元する。"""
    if not state_path.is_file():
        return False
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
        return router_sm.restore_persisted_state(raw, now_epoch=now_epoch)
    except Exception as exc:
        syslog.warning("failed to load persisted router state (%s): %s", state_path, exc)
        return False


def _state_snapshot(router_sm: RouterStateMachine) -> tuple:
    """永続化対象フィールドの変化検知用スナップショットを返す。"""
    return (
        router_sm.state,
        router_sm.retry_count,
        router_sm.relay_fail_count,
        router_sm.relay_stuck_off,
        router_sm.last_reboot_time,
        router_sm._session_start_time,
    )


def _restore_reboot_lock_on_startup(
    config: Config,
    router_sm: RouterStateMachine,
    now: Optional[datetime] = None,
) -> bool:
    """起動時に直近の再起動ログから経過秒数を復元し、reboot_lock_seconds を引き継ぐ。"""
    if config.thresholds.reboot_lock_seconds <= 0:
        return False
    try:
        entries = load_jsonl_reverse(config.logging.reboots_path, limit=1)
        if not entries:
            return False
        ts_raw = entries[0].get("timestamp")
        if not isinstance(ts_raw, str) or not ts_raw:
            return False
        reboot_dt = _parse_iso_datetime(ts_raw)
        current_dt = now if now is not None else datetime.now().astimezone()
        if reboot_dt.tzinfo is None:
            reboot_dt = reboot_dt.replace(tzinfo=current_dt.tzinfo)
        else:
            reboot_dt = reboot_dt.astimezone(current_dt.tzinfo)
        elapsed = (current_dt - reboot_dt).total_seconds()
        if 0 <= elapsed < config.thresholds.reboot_lock_seconds:
            router_sm.restore_last_reboot_elapsed(elapsed)
            syslog.info(
                "restored reboot lock from last reboot %.1fs ago (lock=%ss)",
                elapsed,
                config.thresholds.reboot_lock_seconds,
            )
            return True
    except Exception as exc:
        syslog.warning("failed to restore reboot lock on startup: %s", exc)
    return False


def _make_stop_signal_handler(
    stop_event: threading.Event,
    signal_state: dict,
):
    """非再入安全な停止シグナルハンドラを生成する（I/O やロギングを行わない）。"""

    def _handle_stop_signal(signum, _frame) -> None:
        if signal_state.get("signum") is None:
            signal_state["signum"] = signum
        stop_event.set()

    return _handle_stop_signal


def run_cycle(
    config: Config,
    router_sm: RouterStateMachine,
    upstream_sm: UpstreamStateMachine,
    jlog: JsonlLogger,
    notifier: Optional[Notifier] = None,
    stop_event: Optional[threading.Event] = None,
) -> None:
    is_real_sm = isinstance(router_sm, RouterStateMachine)
    before_snapshot = _state_snapshot(router_sm) if is_real_sm else None

    if getattr(router_sm, "relay_stuck_off", False) is True:
        if stop_event is not None and stop_event.is_set():
            jlog.log_event("stuck_off_recovery_skipped_due_to_stop")
            return
        recovered = router_sm.try_recover_stuck_off()
        if is_real_sm and _state_snapshot(router_sm) != before_snapshot:
            _save_persisted_state(_state_file_path(config), router_sm)
            before_snapshot = _state_snapshot(router_sm)
        if not recovered:
            return

    all_hosts = [config.ping_targets.router_lan_ip, *config.ping_targets.external]
    ping_results = ping_targets_parallel(all_hosts)

    router_ok, router_ping_ms = ping_results.get(
        config.ping_targets.router_lan_ip, (False, None)
    )

    external_ok = False
    external_ping_ms = None
    external_host: Optional[str] = None
    for host in config.ping_targets.external:
        ok, rtt_ms = ping_results.get(host, (False, None))
        if ok:
            external_ok = True
            external_ping_ms = rtt_ms
            external_host = host
            break

    # 最新サイクルのオンライン状態を Notifier アダプタへ反映（外部不通時の通常通知を非同期保留）
    for sm in (router_sm, upstream_sm):
        notify_fn = getattr(sm, "notify", None)
        if isinstance(notify_fn, _OnlineAwareNotifierAdapter):
            notify_fn.online = external_ok

    if external_ok and notifier is not None:
        notifier.flush_pending()

    arp_result = None
    if config.arp.enabled and not router_ok:
        # Diagnostic only. Per design: ARP failures (including the
        # arping binary being unavailable) NEVER affect the reboot
        # decision. We only ever log the result here.
        arp_result = arp_check(config.ping_targets.router_lan_ip, config.arp.interface)
        jlog.log_event("arp_diagnostic", result=arp_result)

    # H-13: 正常サイクルでは重い nmcli 呼び出しをスキップし、外部不通時のみ実行する
    conn = None if external_ok else nm_connectivity()

    upstream_sm.tick(router_ok, external_ok, nm_connectivity=conn)
    router_sm.tick(router_ok, external_ok, connectivity=conn)

    raw_fail_count = getattr(router_sm, "fail_count", None)
    fail_count = (
        raw_fail_count
        if isinstance(raw_fail_count, int) and not isinstance(raw_fail_count, bool)
        else None
    )

    jlog.log_event(
        "ping_cycle",
        router_ok=router_ok,
        external_ok=external_ok,
        router_ping_ms=router_ping_ms,
        external_ping_ms=external_ping_ms,
        external_host=external_host,
        fail_count=fail_count,
        router_state=router_sm.state.value,
        upstream_state=upstream_sm.state.value,
        nm_connectivity=conn,
        bt_powered=bluetooth_powered(),
    )

    command = router_sm.pending_power_cycle_command() if is_real_sm else None
    if command is not None or router_sm.awaiting_power_cycle:
        if stop_event is not None and stop_event.is_set():
            syslog.info("stop requested; skipping new power cycle")
            jlog.log_event("power_cycle_skipped_due_to_stop")
            if is_real_sm and _state_snapshot(router_sm) != before_snapshot:
                _save_persisted_state(_state_file_path(config), router_sm)
            return
        reason = command.reason if command is not None else router_sm.reboot_reason
        if command is not None:
            success = router_sm.execute_power_cycle(command)
        else:
            success = router_sm.perform_power_cycle()
        if success:
            jlog.log_reboot(
                attempt=router_sm.retry_count,
                off_duration_seconds=config.power_cycle.off_duration_seconds,
                reason=reason,
            )
            stats = get_reboot_stats(config.logging.reboots_path)
            reason_str = format_reboot_reason_notify(reason)
            router_sm.notify(
                format_power_cycle_executed(reason_str, format_stats_message(stats))
            )

    if is_real_sm and _state_snapshot(router_sm) != before_snapshot:
        _save_persisted_state(_state_file_path(config), router_sm)


def _maybe_send_daily_report(
    config: Config,
    jlog: JsonlLogger,
    notifier: Notifier,
    report_date: date,
    today: date,
    *,
    now_time: Optional[dtime] = None,
    precomputed_ping_stats: Optional[dict] = None,
) -> date:
    """日付が進んでおり、かつ送信時刻（daily_report_time）に到達していれば
    前日の安定レポートを生成・通知し、新しい日付を返す。"""
    if today <= report_date:
        return report_date

    current_time = now_time if now_time is not None else datetime.now().astimezone().time()
    target_time = _parse_daily_report_time(
        getattr(config.notify, "daily_report_time", "08:00")
    )
    if current_time < target_time:
        return report_date

    try:
        yesterday = datetime.combine(report_date, dtime.min).astimezone()
        ping_stats = (
            precomputed_ping_stats
            if precomputed_ping_stats is not None
            else get_daily_ping_stats(config.logging.events_path, yesterday)
        )
        reboot_stats = get_reboot_stats(config.logging.reboots_path, yesterday)
        msg = format_daily_stability_message(
            ping_stats, yesterday, reboot_count=reboot_stats["today"]
        )
        result = notifier.send(msg, force=True)
        delivered = result is not False
        total_cycles = int(ping_stats.get("total_cycles", 0))
        router_fail = int(ping_stats.get("router_false", 0))
        external_fail = int(ping_stats.get("external_false", 0))
        router_ok_count = max(0, total_cycles - router_fail)
        external_ok_count = max(0, total_cycles - external_fail)
        jlog.log_event(
            "daily_stability_report",
            date=report_date.isoformat(),
            report_date=report_date.isoformat(),
            reboot_count=reboot_stats["today"],
            delivered=delivered,
            router_ok=router_ok_count,
            router_fail=router_fail,
            external_ok=external_ok_count,
            external_fail=external_fail,
            router_success_rate=calc_success_rate(total_cycles, router_fail),
            external_success_rate=calc_success_rate(total_cycles, external_fail),
            **ping_stats,
        )
        if delivered:
            syslog.info("daily report: %s", msg)
        else:
            syslog.warning(
                "daily report delivery failed (queued for retry): %s",
                report_date.isoformat(),
            )
    except Exception as exc:
        syslog.exception("failed to generate or send daily stability report")
        jlog.log_event(
            "daily_report_error",
            date=report_date.isoformat(),
            error_type=type(exc).__name__,
            error=str(exc),
        )

    return today


def _check_missed_daily_report_on_startup(
    config: Config,
    jlog: JsonlLogger,
    notifier: Notifier,
    today: date,
    max_scan: Optional[int] = None,
    *,
    now_time: Optional[dtime] = None,
) -> date:
    """起動時に前日の日次安定レポートが未送信（0時跨ぎ停止等）であれば 1 パス走査で
    集計し補完する。送信時刻前の場合は送信を保留し yesterday_date を返す。"""
    if max_scan is None:
        interval = max(1, int(getattr(config, "interval_seconds", 30) or 30))
        max_scan = calc_daily_max_scan(interval)

    yesterday_date = today - timedelta(days=1)
    yesterday_str = yesterday_date.isoformat()
    local_tz = datetime.now().astimezone().tzinfo
    current_time = now_time if now_time is not None else datetime.now().astimezone().time()
    target_time = _parse_daily_report_time(
        getattr(config.notify, "daily_report_time", "08:00")
    )

    total_cycles = 0
    router_false = 0
    external_false = 0
    consecutive_older = 0
    older_break_threshold = 5

    try:
        for idx, entry in enumerate(read_jsonl_reverse_iter(config.logging.events_path)):
            if idx >= max_scan:
                break
            event = entry.get("event")
            if (
                event == "daily_stability_report"
                and (
                    entry.get("date") == yesterday_str
                    or entry.get("report_date") == yesterday_str
                )
                and entry.get("delivered", True) is True
            ):
                return today
            ts_date = _parse_entry_local_date(entry.get("timestamp"), local_tz)
            if ts_date is not None:
                if ts_date < yesterday_date:
                    consecutive_older += 1
                    if consecutive_older >= older_break_threshold:
                        break
                else:
                    consecutive_older = 0
                    if ts_date == yesterday_date and event == "ping_cycle":
                        total_cycles += 1
                        if not entry.get("router_ok", True):
                            router_false += 1
                        if not entry.get("external_ok", True):
                            external_false += 1

        if total_cycles > 0:
            if current_time < target_time:
                return yesterday_date
            ping_stats = {
                "total_cycles": total_cycles,
                "router_false": router_false,
                "external_false": external_false,
            }
            return _maybe_send_daily_report(
                config,
                jlog,
                notifier,
                yesterday_date,
                today,
                now_time=current_time,
                precomputed_ping_stats=ping_stats,
            )
    except Exception as exc:
        syslog.warning("startup missed daily report check failed: %s", exc)
    return today


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Router auto-recovery monitor")
    add_config_args(parser)
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        type=str.upper,
        help="標準出力 (journalctl) のログ出力レベル (既定: INFO)",
    )
    args = parser.parse_args(argv)

    log_level = getattr(logging, args.log_level, logging.INFO)
    _configure_logging(log_level)

    try:
        config = load_config(args.config, args.env)
    except (ValueError, FileNotFoundError) as exc:
        syslog.error("config error: %s", exc)
        print(f"error: config error: {exc}", file=sys.stderr)
        return 1

    lock_path = Path(config.logging.events_path).parent / ".router-monitor.lock"
    try:
        instance_lock = _acquire_instance_lock(lock_path)
    except InstanceLockError as exc:
        syslog.error("%s", exc)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        syslog.error("failed to acquire instance lock (%s): %s", lock_path, exc)
        print(
            f"error: failed to acquire instance lock ({lock_path}): {exc}",
            file=sys.stderr,
        )
        return 1

    relay: Optional[RelayController] = None
    notifier: Optional[Notifier] = None
    router_sm: Optional[RouterStateMachine] = None
    state_path = _state_file_path(config)
    try:
        jlog = JsonlLogger(
            config.logging.events_path,
            config.logging.reboots_path,
            max_bytes=config.logging.events_max_bytes,
            backup_count=config.logging.events_backup_count,
            state_events_path=config.logging.state_events_path,
        )
        _attach_syslog_mirror(jlog)

        relay = RelayController.from_config(config, logger=jlog.as_logger_fn())

        startup_ensure_on_failed = False
        try:
            relay.ensure_on()
        except Exception as exc:
            syslog.warning("relay.ensure_on during startup failed: %s", exc)
            startup_ensure_on_failed = True

        notifier = Notifier.from_config(config.notify, logger=jlog.as_logger_fn())
        notify_adapter = _OnlineAwareNotifierAdapter(notifier)

        router_sm = RouterStateMachine.from_config(
            config,
            host_link_ok=host_link_ok,
            connectivity=nm_connectivity,
            relay=relay,
            logger=jlog.as_logger_fn(),
            notifier=notify_adapter,
        )
        _load_persisted_state(state_path, router_sm)
        if router_sm.last_reboot_time is None:
            _restore_reboot_lock_on_startup(config, router_sm)
        if startup_ensure_on_failed:
            router_sm.relay_stuck_off = True
            jlog.log_event("startup_ensure_on_failed_marked_stuck_off")
            _save_persisted_state(state_path, router_sm)

        upstream_sm = UpstreamStateMachine.from_config(
            config,
            logger=jlog.as_logger_fn(),
            notifier=notify_adapter,
        )

        stop_event = threading.Event()
        stop_signal_state: dict[str, Optional[int]] = {"signum": None}
        _handle_stop_signal = _make_stop_signal_handler(stop_event, stop_signal_state)

        signal.signal(signal.SIGTERM, _handle_stop_signal)
        signal.signal(signal.SIGINT, _handle_stop_signal)

        syslog.info("router-monitor starting; interval=%ss", config.interval_seconds)
        jlog.log_event("monitor_started")

        # 日次安定レポート用: 現在の日付を記録し、daily_report_time 以降に前日分を出力する
        startup_now = datetime.now().astimezone()
        _report_date = _check_missed_daily_report_on_startup(
            config,
            jlog,
            notifier,
            startup_now.date(),
            now_time=startup_now.time(),
        )

        next_tick = time.monotonic() + config.interval_seconds
        while not stop_event.is_set():
            now_dt = datetime.now().astimezone()
            _report_date = _maybe_send_daily_report(
                config,
                jlog,
                notifier,
                _report_date,
                now_dt.date(),
                now_time=now_dt.time(),
            )

            try:
                run_cycle(
                    config,
                    router_sm,
                    upstream_sm,
                    jlog,
                    notifier=notifier,
                    stop_event=stop_event,
                )
            except Exception as exc:
                # A single bad cycle (e.g. transient ping subprocess
                # error) must not kill the whole service; systemd
                # Restart=always is the last line of defense, but we
                # should not rely on a crash-loop for routine hiccups.
                syslog.exception("unhandled error during monitoring cycle")
                jlog.log_event(
                    "cycle_error",
                    error_type=type(exc).__name__,
                    error=str(exc),
                )

            wait_sec, next_tick = _compute_next_wait(
                next_tick, time.monotonic(), config.interval_seconds
            )
            stop_event.wait(timeout=wait_sec)

        received_signum = stop_signal_state["signum"]
        if received_signum is not None:
            try:
                sig_name = signal.Signals(received_signum).name
            except ValueError:
                sig_name = str(received_signum)
            syslog.info("received %s; shutting down", sig_name)

        jlog.log_event("monitor_stopped")
        syslog.info("router-monitor stopped")
        return 0
    finally:
        if router_sm is not None:
            _save_persisted_state(state_path, router_sm)
        if relay is not None:
            try:
                relay.close()
            except Exception as exc:
                syslog.debug("relay.close failed: %s", exc)
        if notifier is not None:
            try:
                notifier.close()
            except Exception as exc:
                syslog.debug("notifier.close failed: %s", exc)
        _release_instance_lock(instance_lock)


if __name__ == "__main__":
    sys.exit(main())