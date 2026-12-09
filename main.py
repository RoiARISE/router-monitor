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
import concurrent.futures
import ctypes
import errno
import gc
import inspect
import ipaddress
import json
import logging
import os
import shutil
import signal
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path
from typing import Any, Optional, cast

from router_monitor.checkers import (
    PingProbeError,
    arp_check,
    bluetooth_powered,
    host_link_ok,
    nm_connectivity,
    ping_targets_parallel,
    ping_with_rtt,
)
from router_monitor.cli_utils import add_config_args
from router_monitor.config import Config, load_config
from router_monitor.events import format_reboot_reason_notify
from router_monitor.logging_utils import (
    JsonlLogger,
    load_jsonl_reverse,
    read_jsonl_reverse_iter,
)
from router_monitor.notify import Notifier
from router_monitor.probes import (
    ProbeResult,
    check_dns_targets,
    check_wan_ips,
    http_check,
    ping_targets_detailed,
    wan_ip_change_key,
)
from router_monitor.quality import QualityEvaluator
from router_monitor.relay.home_assistant import RelayController
from router_monitor.scheduler import TaskScheduler
from router_monitor.state_machines.presenter import (
    format_power_cycle_executed,
    format_relay_stuck_off_detected,
)
from router_monitor.state_machines.router_sm import RouterState, RouterStateMachine
from router_monitor.state_machines.upstream_sm import UpstreamState, UpstreamStateMachine
from router_monitor.stats import (
    calc_daily_max_scan,
    calc_success_rate,
    format_daily_stability_message,
    format_stats_message,
    get_daily_ping_stats,
    get_daily_quality_stats,
    get_reboot_stats,
)
from router_monitor.storage import SqliteStore

fcntl: Any = None
try:
    import fcntl as _fcntl
    fcntl = _fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    pass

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


def _sanitize_syslog_value(value: Any) -> str:
    """syslog 出力値に含まれる改行文字をエスケープしてログ行偽造を防ぐ。"""
    return str(value).replace("\r", "\\r").replace("\n", "\\n")


def _mirror_event_to_syslog(event: str, **fields) -> None:
    """ping_cycle 以外の重要イベントを適切なログレベルで syslog (journalctl) へ出力する。"""
    if event == "ping_cycle":
        return
    level = _event_syslog_level(event)
    safe_event = _sanitize_syslog_value(event)
    if fields:
        detail = " ".join(f"{k}={_sanitize_syslog_value(v)}" for k, v in fields.items())
        syslog.log(level, "[event] %s %s", safe_event, detail)
    else:
        syslog.log(level, "[event] %s", safe_event)


def _attach_syslog_mirror(
    jlog: JsonlLogger,
    store: Optional[SqliteStore] = None,
) -> None:
    """JsonlLogger.log_event をラップし、ping_cycle 以外の重要イベントを syslog / SQLite へもミラーする。"""
    orig_log_event = jlog.log_event

    def _mirrored_log_event(event: str, **fields) -> None:
        orig_log_event(event, **fields)
        _mirror_event_to_syslog(event, **fields)
        if store is not None and event != "ping_cycle":
            try:
                store.record_cycle_batch(
                    events=[{"ts": time.time(), "event": event, "fields": fields}]
                )
            except Exception as exc:
                syslog.warning("failed to mirror event %s to sqlite: %s", event, exc)

    cast(Any, jlog).log_event = _mirrored_log_event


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
    fd = os.open(
        lock_path,
        os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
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
    """ISO 8601 文字列（末尾 Z/z 含む）を datetime へパースする。"""
    normalized = ts[:-1] + "+00:00" if ts.endswith(("Z", "z")) else ts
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


_MAINTENANCE_INTERVAL_SECONDS = 3600.0
_QUALITY_EVAL_LOCK = threading.Lock()


def _should_suppress_quality(
    router_sm: Any,
    upstream_sm: Any,
    *,
    router_ok: bool = True,
    external_ok: bool = True,
    partial_upstream_ok: bool = False,
) -> bool:
    """ルーター障害・上流完全全断・NIC断中は品質アラートの評価・発報を抑制する。

    IPv4/IPv6 片系断（partial_upstream_ok=True）は専用ルールで検知したいため抑制しない。
    """
    if getattr(router_sm, "state", None) != RouterState.NORMAL:
        return True
    if getattr(upstream_sm, "state", None) == UpstreamState.DOWN:
        return True
    if not router_ok and not external_ok:
        return True
    if not external_ok and not partial_upstream_ok:
        return True
    if isinstance(router_sm, RouterStateMachine) and not router_sm.host_link_ok():
        return True
    return False


def _evaluate_quality_safe(
    quality_evaluator: Optional[QualityEvaluator],
    results: list[ProbeResult],
    *,
    suppress: bool,
    label: str,
) -> None:
    if quality_evaluator is None or not results:
        return
    deferred_messages: list[str] = []
    try:
        with _QUALITY_EVAL_LOCK:
            eval_params = inspect.signature(quality_evaluator.evaluate).parameters
            if "deferred_notifications" in eval_params:
                quality_evaluator.evaluate(
                    results,
                    suppress=suppress,
                    deferred_notifications=deferred_messages,
                )
            else:
                quality_evaluator.evaluate(results, suppress=suppress)
    except Exception as exc:
        syslog.warning("quality_evaluator.evaluate failed for %s: %s", label, exc)
        return

    for msg in deferred_messages:
        try:
            quality_evaluator._safe_notify(msg)
        except Exception as exc:
            syslog.warning("quality notification failed for %s: %s", label, exc)


def _infer_ipv4_or_none(host: str) -> Optional[int]:
    """IPv4 リテラルなら 4、それ以外（ホスト名等）なら None を返す。"""
    try:
        return 4 if ipaddress.ip_address(host).version == 4 else None
    except ValueError:
        return None


def _persist_cycle_batch(
    store: Optional[SqliteStore],
    samples: list[dict[str, Any]],
    reboots: list[dict[str, Any]],
) -> None:
    """サイクルのサンプル・再起動記録を SQLite へ安全に保存する（失敗しても監視を止めない）。"""
    if store is None or (not samples and not reboots):
        return
    try:
        store.record_cycle_batch(samples=samples, reboots=reboots)
    except Exception as exc:
        syslog.warning("failed to persist cycle batch to sqlite: %s", exc)


def _trim_process_memory() -> None:
    """glibc の malloc_trim(0) が利用可能であれば未参照ヒープページを OS へ返却する。"""
    gc.collect()
    if sys.platform != "linux":
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        trim_fn = getattr(libc, "malloc_trim", None)
        if trim_fn is not None:
            trim_fn(0)
    except Exception:
        # musl / 非標準 libc 等では存在しないため無視する
        pass


def _run_storage_maintenance(
    store: SqliteStore,
    retention_days: int,
    *,
    since_ts: Optional[float] = None,
    since_day: Optional[str] = None,
    vacuum: bool = False,
) -> None:
    """時間・日次ロールアップ集計（増分対応）と古い生サンプルのパージを安全に実行する。"""
    try:
        effective_since_ts = (time.time() - 7200.0) if since_ts is None else since_ts
        effective_since_day = (
            (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
            if since_day is None
            else since_day
        )
        store.compute_hourly_rollups(since_ts=effective_since_ts)
        store.compute_daily_rollups(since_day=effective_since_day)
        store.purge_old_samples(retention_days, vacuum=vacuum)
        store.shrink_memory()
        _trim_process_memory()
    except Exception as exc:
        syslog.warning("sqlite maintenance failed: %s", exc)


def build_quality_scheduler(
    config: Config,
    store: Optional[SqliteStore],
    jlog: JsonlLogger,
    *,
    quality_evaluator: Optional[QualityEvaluator] = None,
    suppress_fn: Optional[Any] = None,
) -> Optional[TaskScheduler]:
    """有効な品質診断プローブ（DNS / HTTP / WAN IP）用の TaskScheduler を構築する。"""
    qm = config.quality_monitor
    if not (qm.dns.enabled or qm.http.enabled or qm.wan_ip.enabled):
        return None

    scheduler = TaskScheduler(max_workers=4)

    if qm.dns.enabled:
        dns_cfg = qm.dns
        router_srv = config.ping_targets.router_lan_ip if dns_cfg.check_router_dns else None
        dns_timeout = max(5.0, dns_cfg.timeout_seconds * 2 + 2.0)

        def _run_dns_task():
            results = check_dns_targets(
                router_srv,
                dns_cfg.external_servers,
                dns_cfg.query_domain,
                timeout=float(dns_cfg.timeout_seconds),
            )
            if store is not None and results:
                try:
                    store.insert_probe_samples([r.to_sample_dict() for r in results])
                except Exception as exc:
                    syslog.warning("failed to persist dns samples to sqlite: %s", exc)
            suppress = bool(suppress_fn()) if suppress_fn is not None else False
            _evaluate_quality_safe(quality_evaluator, results, suppress=suppress, label="dns")
            return results

        scheduler.register(
            "dns",
            float(dns_cfg.interval_seconds),
            _run_dns_task,
            timeout_seconds=dns_timeout,
        )

    if qm.http.enabled:
        http_cfg = qm.http
        http_timeout = max(10.0, http_cfg.timeout_seconds * 2 + 2.0)

        def _run_http_task():
            targets = http_cfg.targets
            if not targets:
                return []
            if len(targets) == 1:
                t = targets[0]
                results = [
                    http_check(
                        t.url,
                        name=t.name,
                        expected_status=t.expected_status,
                        timeout=float(http_cfg.timeout_seconds),
                    )
                ]
            else:
                max_workers = min(len(targets), 8)
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [
                        executor.submit(
                            http_check,
                            t.url,
                            name=t.name,
                            expected_status=t.expected_status,
                            timeout=float(http_cfg.timeout_seconds),
                        )
                        for t in targets
                    ]
                    results = [f.result() for f in futures]
            if store is not None and results:
                try:
                    store.insert_probe_samples([r.to_sample_dict() for r in results])
                except Exception as exc:
                    syslog.warning("failed to persist http samples to sqlite: %s", exc)
            suppress = bool(suppress_fn()) if suppress_fn is not None else False
            _evaluate_quality_safe(quality_evaluator, results, suppress=suppress, label="http")
            return results

        scheduler.register(
            "http",
            float(http_cfg.interval_seconds),
            _run_http_task,
            timeout_seconds=http_timeout,
        )

    if qm.wan_ip.enabled:
        wan_cfg = qm.wan_ip
        wan_timeout = max(10.0, wan_cfg.timeout_seconds * 2 + 2.0)
        last_wan_ips: dict[int, Optional[str]] = {}
        if store is not None:
            try:
                for ver, row in store.get_latest_wan_ips().items():
                    last_wan_ips[ver] = row.get("ip_address")
            except Exception as exc:
                syslog.warning("failed to load latest wan ips from sqlite: %s", exc)

        def _run_wan_ip_task():
            v4_url = wan_cfg.v4_url or None
            v6_url = wan_cfg.v6_url or None
            res = check_wan_ips(v4_url, v6_url, timeout=float(wan_cfg.timeout_seconds))
            for ip_ver, (ip_addr, err) in res.items():
                if not ip_addr:
                    if err:
                        syslog.debug("wan_ip v%s check failed: %s", ip_ver, err)
                    continue
                prev_ip = last_wan_ips.get(ip_ver)
                src_url = v4_url if ip_ver == 4 else v6_url
                if store is not None:
                    try:
                        store.record_wan_ip(ip_ver, ip_addr, source=src_url)
                    except Exception as exc:
                        syslog.warning("failed to record wan_ip to sqlite: %s", exc)
                if prev_ip is not None and (
                    wan_ip_change_key(prev_ip, ip_ver) != wan_ip_change_key(ip_addr, ip_ver)
                ):
                    jlog.log_event(
                        "wan_ip_changed",
                        ip_version=ip_ver,
                        ip_address=ip_addr,
                        previous_ip=prev_ip,
                    )
                last_wan_ips[ip_ver] = ip_addr
            return res

        scheduler.register(
            "wan_ip",
            float(wan_cfg.interval_seconds),
            _run_wan_ip_task,
            timeout_seconds=wan_timeout,
        )

    return scheduler


def run_cycle(
    config: Config,
    router_sm: RouterStateMachine,
    upstream_sm: UpstreamStateMachine,
    jlog: JsonlLogger,
    notifier: Optional[Notifier] = None,
    stop_event: Optional[threading.Event] = None,
    store: Optional[SqliteStore] = None,
    scheduler: Optional[TaskScheduler] = None,
    quality_evaluator: Optional[QualityEvaluator] = None,
    cycle_status: Optional[dict[str, bool]] = None,
) -> None:
    is_real_sm = isinstance(router_sm, RouterStateMachine)
    before_snapshot = _state_snapshot(router_sm) if is_real_sm else None
    reboots_to_store: list[dict[str, Any]] = []

    def _record_reboot(reason_val: str) -> None:
        jlog.log_reboot(
            attempt=router_sm.retry_count,
            off_duration_seconds=config.power_cycle.off_duration_seconds,
            reason=reason_val,
        )
        if store is not None:
            reboots_to_store.append(
                {
                    "ts": time.time(),
                    "attempt": router_sm.retry_count,
                    "off_duration_seconds": config.power_cycle.off_duration_seconds,
                    "reason": reason_val,
                }
            )

    if getattr(router_sm, "relay_stuck_off", False) is True:
        if stop_event is not None and stop_event.is_set():
            jlog.log_event("stuck_off_recovery_skipped_due_to_stop")
            return
        recovered = router_sm.try_recover_stuck_off()
        if recovered:
            recovered_reason = getattr(router_sm, "last_recovered_reboot_reason", None)
            if isinstance(recovered_reason, str) and recovered_reason:
                _record_reboot(recovered_reason)
                router_sm.last_recovered_reboot_reason = None
        if is_real_sm and _state_snapshot(router_sm) != before_snapshot:
            _save_persisted_state(_state_file_path(config), router_sm)
            before_snapshot = _state_snapshot(router_sm)
        # ensure_on() に失敗しても、HA 一時不通で死活監視全体が止まるのを防ぐため
        # 通常の Ping 観測・記録は継続する（電源サイクル実行のみ抑止される）。

    icmp_cfg = config.quality_monitor.icmp
    use_detailed = icmp_cfg.count > 1 or bool(icmp_cfg.external_v6)
    samples_to_store: list[dict[str, Any]] = []
    icmp_probe_results: list[ProbeResult] = []
    extra_cycle_fields: dict[str, Any] = {}
    partial_upstream_ok = False

    if not use_detailed:
        all_hosts = [config.ping_targets.router_lan_ip, *config.ping_targets.external]
        simple_probe_errors: dict[str, str] = {}
        try:
            ptp_params = inspect.signature(ping_targets_parallel).parameters
            if "raise_on_probe_error" in ptp_params and "probe_errors" in ptp_params:
                ping_results = ping_targets_parallel(
                    all_hosts,
                    raise_on_probe_error=True,
                    probe_errors=simple_probe_errors,
                )
            elif "raise_on_probe_error" in ptp_params:
                ping_results = ping_targets_parallel(all_hosts, raise_on_probe_error=True)
            else:
                ping_results = ping_targets_parallel(all_hosts)
        except PingProbeError as exc:
            syslog.error(
                "ICMP probe execution failed (%s); skipping state machine tick to avoid false reboot",
                exc,
            )
            jlog.log_event(
                "ping_probe_error",
                router_probe_error=True,
                external_probe_error=True,
                errors=[str(exc)],
            )
            _persist_cycle_batch(store, samples_to_store, reboots_to_store)
            return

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

        router_probe_error = config.ping_targets.router_lan_ip in simple_probe_errors
        external_probe_error = bool(
            config.ping_targets.external
            and not external_ok
            and all(host in simple_probe_errors for host in config.ping_targets.external)
        )
        # ルーター自身が probe_error のとき、またはルーター応答あり＋外部全件 probe_error のときのみ tick スキップ
        # （ルーター自身が正常プローブで応答なしならルーター障害カウントを止めない）
        if router_probe_error or (router_ok and external_probe_error):
            err_list = sorted(set(simple_probe_errors.values()))
            syslog.error(
                "ICMP probe execution failed (router_probe_error=%s, external_probe_error=%s, errors=%s); "
                "skipping state machine tick to avoid false reboot",
                router_probe_error,
                external_probe_error,
                err_list,
            )
            jlog.log_event(
                "ping_probe_error",
                router_probe_error=router_probe_error,
                external_probe_error=external_probe_error,
                errors=err_list,
            )
            _persist_cycle_batch(store, samples_to_store, reboots_to_store)
            return

        if store is not None or quality_evaluator is not None:
            now_ts = time.time()
            icmp_probe_results.append(
                ProbeResult(
                    probe_type="icmp_router",
                    target=config.ping_targets.router_lan_ip,
                    ok=router_ok,
                    latency_ms=router_ping_ms,
                    loss_pct=0.0 if router_ok else 100.0,
                    ts=now_ts,
                    probe_error=router_probe_error,
                )
            )
            for host in config.ping_targets.external:
                ok, rtt_ms = ping_results.get(host, (False, None))
                icmp_probe_results.append(
                    ProbeResult(
                        probe_type="icmp_v4",
                        target=host,
                        ok=ok,
                        latency_ms=rtt_ms,
                        loss_pct=0.0 if ok else 100.0,
                        ts=now_ts,
                        probe_error=host in simple_probe_errors,
                    )
                )
            if store is not None:
                samples_to_store = [r.to_sample_dict() for r in icmp_probe_results]
    else:
        targets: list[tuple[str, str, Optional[int]]] = [
            (
                "icmp_router",
                config.ping_targets.router_lan_ip,
                _infer_ipv4_or_none(config.ping_targets.router_lan_ip),
            )
        ]
        for host in config.ping_targets.external:
            targets.append(("icmp_v4", host, _infer_ipv4_or_none(host)))
        for host in icmp_cfg.external_v6:
            targets.append(("icmp_v6", host, 6))

        detailed_results = ping_targets_detailed(
            targets,
            count=icmp_cfg.count,
            interval_ms=icmp_cfg.interval_ms,
        )

        router_res = detailed_results.get(("icmp_router", config.ping_targets.router_lan_ip))
        router_ok = bool(router_res.ok) if router_res is not None else False
        router_ping_ms = router_res.latency_ms if router_res is not None else None
        extra_cycle_fields["router_loss_pct"] = router_res.loss_pct if router_res is not None else None
        extra_cycle_fields["router_jitter_ms"] = router_res.jitter_ms if router_res is not None else None

        ext_v4_results = [
            detailed_results[("icmp_v4", host)]
            for host in config.ping_targets.external
            if ("icmp_v4", host) in detailed_results
        ]
        external_v4_ok = False
        external_ping_ms = None
        external_host = None
        external_loss_pct: Optional[float] = None
        external_jitter_ms: Optional[float] = None
        for res in ext_v4_results:
            if res.ok:
                external_v4_ok = True
                external_ping_ms = res.latency_ms
                external_host = res.target
                external_loss_pct = res.loss_pct
                external_jitter_ms = res.jitter_ms
                break
        if not external_v4_ok and ext_v4_results:
            external_loss_pct = ext_v4_results[0].loss_pct
            external_jitter_ms = ext_v4_results[0].jitter_ms

        ext_v6_results = [
            detailed_results[("icmp_v6", host)]
            for host in icmp_cfg.external_v6
            if ("icmp_v6", host) in detailed_results
        ]
        external_v6_ok: Optional[bool] = None
        external_v6_ping_ms: Optional[float] = None
        external_v6_loss_pct: Optional[float] = None
        if ext_v6_results:
            external_v6_ok = False
            for res in ext_v6_results:
                if res.ok:
                    external_v6_ok = True
                    external_v6_ping_ms = res.latency_ms
                    external_v6_loss_pct = res.loss_pct
                    break
            if not external_v6_ok:
                external_v6_loss_pct = ext_v6_results[0].loss_pct

        external_ok = external_v4_ok if config.ping_targets.external else bool(external_v6_ok)
        if not config.ping_targets.external and external_v6_ok:
            external_ping_ms = external_v6_ping_ms
        # IPv4 が不通でも IPv6 外部疎通が正常な片系断では、生きている IPv6 セッションを巻き添えにしない
        partial_upstream_ok = bool(
            config.ping_targets.external
            and not external_v4_ok
            and external_v6_ok is True
        )

        extra_cycle_fields["external_loss_pct"] = external_loss_pct
        extra_cycle_fields["external_jitter_ms"] = external_jitter_ms
        if icmp_cfg.external_v6:
            extra_cycle_fields["external_v6_ok"] = external_v6_ok
            extra_cycle_fields["external_v6_ping_ms"] = external_v6_ping_ms
            extra_cycle_fields["external_v6_loss_pct"] = external_v6_loss_pct

        icmp_probe_results = list(detailed_results.values())

        router_probe_error = bool(router_res is not None and router_res.probe_error)
        primary_ext_results = ext_v4_results if config.ping_targets.external else ext_v6_results
        external_probe_error = bool(
            primary_ext_results
            and not external_ok
            and all(res.probe_error for res in primary_ext_results)
        )
        if router_probe_error or (router_ok and external_probe_error):
            probe_errors = sorted(
                {
                    res.error
                    for res in icmp_probe_results
                    if res.probe_error and res.error
                }
            )
            syslog.error(
                "ICMP probe execution failed (router_probe_error=%s, external_probe_error=%s, errors=%s); "
                "skipping state machine tick to avoid false reboot",
                router_probe_error,
                external_probe_error,
                probe_errors,
            )
            jlog.log_event(
                "ping_probe_error",
                router_probe_error=router_probe_error,
                external_probe_error=external_probe_error,
                errors=probe_errors,
            )
            _persist_cycle_batch(store, samples_to_store, reboots_to_store)
            return

        if store is not None:
            samples_to_store = [res.to_sample_dict() for res in icmp_probe_results]

    # ルーター自身が Ping に応答しているなら電源は確実に ON なので、誤判定/残留していた relay_stuck_off を解除する
    if router_ok and getattr(router_sm, "relay_stuck_off", False) is True:
        if is_real_sm:
            recovered_reason = router_sm.clear_stuck_off_by_router_ping()
            if isinstance(recovered_reason, str) and recovered_reason:
                _record_reboot(recovered_reason)
                router_sm.last_recovered_reboot_reason = None
        else:
            router_sm.relay_stuck_off = False
        if notifier is not None and hasattr(notifier, "cancel_pending"):
            stuck_off_msg = format_relay_stuck_off_detected()
            notifier.cancel_pending(lambda m: stuck_off_msg in m)
        jlog.log_event("relay_stuck_off_cleared_by_router_ping")
        if is_real_sm and _state_snapshot(router_sm) != before_snapshot:
            _save_persisted_state(_state_file_path(config), router_sm)
            before_snapshot = _state_snapshot(router_sm)

    if cycle_status is not None:
        cycle_status["router_ok"] = router_ok
        cycle_status["external_ok"] = external_ok
        cycle_status["partial_upstream_ok"] = partial_upstream_ok

    # 最新サイクルのオンライン状態を Notifier アダプタへ反映（外部不通時の通常通知を非同期保留）
    for sm in (router_sm, upstream_sm):
        notify_fn = getattr(sm, "notify", None)
        if isinstance(notify_fn, _OnlineAwareNotifierAdapter):
            notify_fn.online = external_ok

    arp_result = None
    if config.arp.enabled and not router_ok:
        # Diagnostic only. Per design: ARP failures (including the
        # arping binary being unavailable) NEVER affect the reboot
        # decision. We only ever log the result here.
        arp_result = arp_check(config.ping_targets.router_lan_ip, config.arp.interface)
        jlog.log_event("arp_diagnostic", result=arp_result)

    # H-13: 正常サイクルでは重い nmcli 呼び出しをスキップし、外部不通時のみ実行する
    conn = None if external_ok else nm_connectivity()

    if partial_upstream_ok and "partial_upstream_ok" in inspect.signature(upstream_sm.tick).parameters:
        upstream_sm.tick(router_ok, external_ok, nm_connectivity=conn, partial_upstream_ok=True)
    else:
        upstream_sm.tick(router_ok, external_ok, nm_connectivity=conn)
    if partial_upstream_ok and "partial_upstream_ok" in inspect.signature(router_sm.tick).parameters:
        router_sm.tick(router_ok, external_ok, connectivity=conn, partial_upstream_ok=True)
    else:
        router_sm.tick(router_ok, external_ok, connectivity=conn)

    if quality_evaluator is not None and icmp_probe_results:
        suppress_quality = _should_suppress_quality(
            router_sm,
            upstream_sm,
            router_ok=router_ok,
            external_ok=external_ok,
            partial_upstream_ok=partial_upstream_ok,
        )
        _evaluate_quality_safe(
            quality_evaluator,
            icmp_probe_results,
            suppress=suppress_quality,
            label="icmp",
        )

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
        **extra_cycle_fields,
    )

    command = router_sm.pending_power_cycle_command() if is_real_sm else None
    if command is not None or router_sm.awaiting_power_cycle:
        if stop_event is not None and stop_event.is_set():
            syslog.info("stop requested; skipping new power cycle")
            jlog.log_event("power_cycle_skipped_due_to_stop")
            _persist_cycle_batch(store, samples_to_store, reboots_to_store)
            if is_real_sm and _state_snapshot(router_sm) != before_snapshot:
                _save_persisted_state(_state_file_path(config), router_sm)
            return
        reason = command.reason if command is not None else router_sm.reboot_reason
        if is_real_sm:
            # 電源サイクル実行中の SIGKILL / 停電を次回起動時に判別できるよう事前永続化
            router_sm.power_cycle_in_flight = True
            _save_persisted_state(_state_file_path(config), router_sm)
        if command is not None:
            exec_params = inspect.signature(router_sm.execute_power_cycle).parameters
            if stop_event is not None and "stop_event" in exec_params:
                success = router_sm.execute_power_cycle(command, stop_event=stop_event)
            else:
                success = router_sm.execute_power_cycle(command)
        else:
            success = router_sm.perform_power_cycle()
        if success:
            _record_reboot(reason)
            stats = get_reboot_stats(config.logging.reboots_path)
            reason_str = format_reboot_reason_notify(reason)
            router_sm.notify(
                format_power_cycle_executed(reason_str, format_stats_message(stats))
            )

    _persist_cycle_batch(store, samples_to_store, reboots_to_store)

    if is_real_sm and _state_snapshot(router_sm) != before_snapshot:
        _save_persisted_state(_state_file_path(config), router_sm)

    # 状態機械の判定・電源サイクル完了後に保留通知を少量ずつ再送する（監視ループの長時間ブロックを防止）
    if external_ok and notifier is not None and (stop_event is None or not stop_event.is_set()):
        try:
            flush_params = inspect.signature(notifier.flush_pending).parameters
            if "max_items" in flush_params:
                notifier.flush_pending(max_items=5)
            else:
                notifier.flush_pending()
        except Exception as exc:
            syslog.warning("notifier.flush_pending failed: %s", exc)

    if scheduler is not None and (stop_event is None or not stop_event.is_set()):
        try:
            scheduler.run_due()
        except Exception as exc:
            syslog.warning("quality scheduler run_due failed: %s", exc)


def _maybe_send_daily_report(
    config: Config,
    jlog: JsonlLogger,
    notifier: Notifier,
    report_date: date,
    today: date,
    *,
    now_time: Optional[dtime] = None,
    precomputed_ping_stats: Optional[dict] = None,
    retry_state: Optional[dict[str, Any]] = None,
    max_retries: int = 3,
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
            else get_daily_ping_stats(
                config.logging.events_path,
                yesterday,
                state_events_path=config.logging.state_events_path,
            )
        )
        reboot_stats = get_reboot_stats(config.logging.reboots_path, yesterday)
        quality_stats = None
        if config.storage.enabled and config.storage.sqlite_path:
            try:
                quality_stats = get_daily_quality_stats(
                    config.storage.sqlite_path, report_date
                )
            except Exception as exc:
                syslog.warning("failed to load daily quality stats: %s", exc)
        msg = format_daily_stability_message(
            ping_stats,
            yesterday,
            reboot_count=reboot_stats["today"],
            quality_stats=quality_stats,
        )
        total_cycles = int(ping_stats.get("total_cycles", 0))
        router_fail = int(ping_stats.get("router_false", 0))
        external_fail = int(ping_stats.get("external_false", 0))
        router_ok_count = max(0, total_cycles - router_fail)
        external_ok_count = max(0, total_cycles - external_fail)
        report_payload = {
            "date": report_date.isoformat(),
            "report_date": report_date.isoformat(),
            "reboot_count": reboot_stats["today"],
            "router_ok": router_ok_count,
            "router_fail": router_fail,
            "external_ok": external_ok_count,
            "external_fail": external_fail,
            "router_success_rate": calc_success_rate(total_cycles, router_fail),
            "external_success_rate": calc_success_rate(total_cycles, external_fail),
            **ping_stats,
        }

        delivered_logged = {"done": False}

        def _on_pending_delivered() -> None:
            if delivered_logged["done"]:
                return
            delivered_logged["done"] = True
            try:
                jlog.log_event(
                    "daily_stability_report",
                    delivered=True,
                    redelivered=True,
                    **report_payload,
                )
            except Exception as exc:
                syslog.warning("failed to log redelivered daily report: %s", exc)

        send_params = inspect.signature(notifier.send).parameters
        if "on_delivered" in send_params:
            result = notifier.send(msg, force=True, on_delivered=_on_pending_delivered)
        else:
            result = notifier.send(msg, force=True)
        delivered = result is not False
        if delivered:
            delivered_logged["done"] = True
        jlog.log_event(
            "daily_stability_report",
            delivered=delivered,
            **report_payload,
        )
        if delivered:
            syslog.info("daily report: %s", msg)
        else:
            syslog.warning(
                "daily report delivery failed (queued for retry): %s",
                report_date.isoformat(),
            )
        if retry_state is not None:
            retry_state.clear()
        return today
    except Exception as exc:
        syslog.exception("failed to generate or send daily stability report")
        jlog.log_event(
            "daily_report_error",
            date=report_date.isoformat(),
            error_type=type(exc).__name__,
            error=str(exc),
        )
        if retry_state is not None and max_retries > 1:
            key = report_date.isoformat()
            attempts = int(retry_state.get(key, 0)) + 1
            retry_state[key] = attempts
            if attempts < max_retries:
                return report_date
            retry_state.clear()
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

    if shutil.which("ping") is None:
        msg = "required command 'ping' not found in PATH"
        syslog.error("%s", msg)
        print(f"error: {msg}", file=sys.stderr)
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
    store: Optional[SqliteStore] = None
    quality_scheduler: Optional[TaskScheduler] = None
    state_path = _state_file_path(config)
    try:
        if config.storage.enabled and config.storage.sqlite_path:
            try:
                Path(config.storage.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
                store = SqliteStore(config.storage.sqlite_path)
                try:
                    closed_incidents = store.resolve_stale_open_incidents()
                    if closed_incidents > 0:
                        syslog.info(
                            "resolved %d stale open quality incident(s) on startup",
                            closed_incidents,
                        )
                except Exception as exc:
                    syslog.warning("failed to resolve stale open incidents: %s", exc)
            except Exception as exc:
                syslog.warning(
                    "failed to initialize sqlite store (%s): %s",
                    config.storage.sqlite_path,
                    exc,
                )

        jlog = JsonlLogger(
            config.logging.events_path,
            config.logging.reboots_path,
            max_bytes=config.logging.events_max_bytes,
            backup_count=config.logging.events_backup_count,
            state_events_path=config.logging.state_events_path,
        )
        _attach_syslog_mirror(jlog, store=store)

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
            # HA 起動待ち・一時不通で誤って「電源 OFF 放置」と誤認しないよう、まずルーターへの Ping を確認する
            router_alive = False
            try:
                router_alive, _ = ping_with_rtt(config.ping_targets.router_lan_ip, timeout=2)
            except Exception:
                router_alive = False
            if router_alive:
                router_sm.relay_stuck_off = False
                router_sm.power_cycle_in_flight = False
                jlog.log_event("startup_ensure_on_failed_router_alive")
                _save_persisted_state(state_path, router_sm)
            elif router_sm.relay_stuck_off or router_sm.power_cycle_in_flight:
                # 前回プロセスが電源サイクル実行中または stuck_off 中に終了していた真の危険ケース
                router_sm.relay_stuck_off = True
                jlog.log_event("startup_ensure_on_failed_marked_stuck_off")
                _save_persisted_state(state_path, router_sm)
                notifier.send(format_relay_stuck_off_detected(), urgent=True)
            else:
                # 停電復電・ホスト再起動時の HA / ルーター起動待ちでは深夜貫通の偽緊急通知を出さず、
                # 警告ログのみ記録して通常監視ループへ委ねる。
                jlog.log_event("startup_ensure_on_failed_pending_check")
        elif router_sm.relay_stuck_off or router_sm.power_cycle_in_flight:
            # 起動直前の relay.ensure_on() が成功しているため、永続化されていた relay_stuck_off は解消済み
            router_sm.relay_stuck_off = False
            router_sm.power_cycle_in_flight = False
            jlog.log_event("relay_stuck_off_recovered", source="startup_ensure_on")
            _save_persisted_state(state_path, router_sm)

        upstream_sm = UpstreamStateMachine.from_config(
            config,
            logger=jlog.as_logger_fn(),
            notifier=notify_adapter,
        )
        quality_evaluator = QualityEvaluator.from_config(
            config,
            store=store,
            logger=jlog.as_logger_fn(),
            notifier=notify_adapter,
        )

        cycle_status: dict[str, bool] = {
            "router_ok": True,
            "external_ok": True,
            "partial_upstream_ok": False,
        }

        def _suppress_quality() -> bool:
            return _should_suppress_quality(
                router_sm,
                upstream_sm,
                router_ok=cycle_status["router_ok"],
                external_ok=cycle_status["external_ok"],
                partial_upstream_ok=cycle_status["partial_upstream_ok"],
            )

        quality_scheduler = build_quality_scheduler(
            config,
            store,
            jlog,
            quality_evaluator=quality_evaluator,
            suppress_fn=_suppress_quality,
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

        if store is not None:
            _run_storage_maintenance(
                store,
                config.storage.raw_retention_days,
                since_ts=time.time() - 86400.0,
                since_day=(datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d"),
                vacuum=False,
            )

        next_tick = time.monotonic() + config.interval_seconds
        next_maintenance = time.monotonic() + _MAINTENANCE_INTERVAL_SECONDS
        next_vacuum = time.monotonic() + 86400.0
        daily_report_retry_state: dict[str, Any] = {}
        while not stop_event.is_set():
            now_dt = datetime.now().astimezone()
            _report_date = _maybe_send_daily_report(
                config,
                jlog,
                notifier,
                _report_date,
                now_dt.date(),
                now_time=now_dt.time(),
                retry_state=daily_report_retry_state,
            )

            try:
                cycle_kwargs: dict[str, Any] = {
                    "notifier": notifier,
                    "stop_event": stop_event,
                }
                run_cycle_params = inspect.signature(run_cycle).parameters
                if store is not None and "store" in run_cycle_params:
                    cycle_kwargs["store"] = store
                if quality_scheduler is not None and "scheduler" in run_cycle_params:
                    cycle_kwargs["scheduler"] = quality_scheduler
                if quality_evaluator is not None and "quality_evaluator" in run_cycle_params:
                    cycle_kwargs["quality_evaluator"] = quality_evaluator
                if "cycle_status" in run_cycle_params:
                    cycle_kwargs["cycle_status"] = cycle_status
                run_cycle(
                    config,
                    router_sm,
                    upstream_sm,
                    jlog,
                    **cycle_kwargs,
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

            if store is not None and time.monotonic() >= next_maintenance:
                do_vacuum = time.monotonic() >= next_vacuum
                _run_storage_maintenance(
                    store,
                    config.storage.raw_retention_days,
                    vacuum=do_vacuum,
                )
                now_mono = time.monotonic()
                next_maintenance = now_mono + _MAINTENANCE_INTERVAL_SECONDS
                if do_vacuum:
                    next_vacuum = now_mono + 86400.0

            if not stop_event.is_set() and router_sm is not None:
                # 直前サイクル完了後の待機に入る時点でリセットし、後続サイクル中の SIGTERM では
                # シャットダウン時の最終 ensure_on(max_retries=1) 安全弁が確実に機能するようにする
                router_sm.last_power_cycle_on_recovery_failed = False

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

        if (
            router_sm is not None
            and router_sm.relay_stuck_off
            and not getattr(router_sm, "last_power_cycle_on_recovery_failed", False)
        ):
            syslog.warning("shutting down with relay_stuck_off=True; attempting final ensure_on()")
            if not router_sm.try_recover_stuck_off(max_retries=1):
                syslog.error("final ensure_on() before shutdown failed; plug may remain OFF")
                if notifier is not None:
                    notifier.send(format_relay_stuck_off_detected(), urgent=True)
            _save_persisted_state(state_path, router_sm)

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
        if quality_scheduler is not None:
            try:
                quality_scheduler.close(wait=False, timeout=5.0)
            except Exception as exc:
                syslog.debug("quality_scheduler.close failed: %s", exc)
        if store is not None:
            try:
                store.close()
            except Exception as exc:
                syslog.debug("store.close failed: %s", exc)
        _release_instance_lock(instance_lock)


if __name__ == "__main__":
    sys.exit(main())
