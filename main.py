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
import logging
import signal
import sys
import threading
from datetime import date, datetime, time as dtime, timedelta
from typing import Optional

from router_monitor.cli_utils import add_config_args
from router_monitor.config import load_config, Config
from router_monitor.events import format_reboot_reason_notify
from router_monitor.checkers import (
    ping_with_rtt,
    arp_check,
    host_link_ok,
    nm_connectivity,
    bluetooth_powered,
)
from router_monitor.state_machines.router_sm import RouterStateMachine, RouterState
from router_monitor.state_machines.upstream_sm import UpstreamStateMachine
from router_monitor.relay.home_assistant import RelayController
from router_monitor.notify import Notifier
from router_monitor.logging_utils import JsonlLogger, read_jsonl_reverse_iter
from router_monitor.stats import (
    get_reboot_stats,
    format_stats_message,
    get_daily_ping_stats,
    format_daily_stability_message,
)

# Local fallback log, separate from the JSON Lines event log, so that
# even if JsonlLogger itself fails (e.g. disk full) operators can still
# see what happened via `journalctl -u router-monitor`.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
syslog = logging.getLogger("router_monitor")


def run_cycle(
    config: Config,
    router_sm: RouterStateMachine,
    upstream_sm: UpstreamStateMachine,
    jlog: JsonlLogger,
    notifier: Optional[Notifier] = None,
) -> None:
    router_ok, router_ping_ms = ping_with_rtt(config.ping_targets.router_lan_ip)

    external_ok = False
    external_ping_ms = None
    for host in config.ping_targets.external:
        ok, rtt_ms = ping_with_rtt(host)
        if ok:
            external_ok = True
            external_ping_ms = rtt_ms
            break

    if external_ok and notifier is not None:
        notifier.flush_pending()

    arp_result = None
    if config.arp.enabled and not router_ok:
        # Diagnostic only. Per design: ARP failures (including the
        # arping binary being unavailable) NEVER affect the reboot
        # decision. We only ever log the result here.
        arp_result = arp_check(config.ping_targets.router_lan_ip, config.arp.interface)
        jlog.log_event("arp_diagnostic", result=arp_result)

    conn = nm_connectivity()

    jlog.log_event(
        "ping_cycle",
        router_ok=router_ok,
        external_ok=external_ok,
        router_ping_ms=router_ping_ms,
        external_ping_ms=external_ping_ms,
        router_state=router_sm.state.value,
        upstream_state=upstream_sm.state.value,
        nm_connectivity=conn,
        bt_powered=bluetooth_powered(),
    )

    upstream_sm.tick(router_ok, external_ok)
    router_sm.tick(router_ok, external_ok, connectivity=conn)

    if router_sm.awaiting_power_cycle:
        reason = router_sm.reboot_reason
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
                f"🔁 ルーターを再起動しました{reason_str}\n{format_stats_message(stats)}"
            )


def _maybe_send_daily_report(
    config: Config,
    jlog: JsonlLogger,
    notifier: Notifier,
    report_date: date,
    today: date,
) -> date:
    """日付が変わっていれば前日の安定レポートを生成・通知し、新しい日付を返す。"""
    if today == report_date:
        return report_date

    try:
        yesterday = datetime.combine(report_date, dtime.min).astimezone()
        ping_stats = get_daily_ping_stats(config.logging.events_path, yesterday)
        reboot_stats = get_reboot_stats(config.logging.reboots_path, yesterday)
        msg = format_daily_stability_message(
            ping_stats, yesterday, reboot_count=reboot_stats["today"]
        )
        jlog.log_event(
            "daily_stability_report",
            date=report_date.isoformat(),
            reboot_count=reboot_stats["today"],
            **ping_stats,
        )
        notifier.send(msg, force=True)
        syslog.info("daily report: %s", msg)
    except Exception:
        syslog.exception("failed to generate or send daily stability report")
        jlog.log_event("daily_report_error", date=report_date.isoformat())

    return today


def _check_missed_daily_report_on_startup(
    config: Config,
    jlog: JsonlLogger,
    notifier: Notifier,
    today: date,
    max_scan: int = 20000,
) -> None:
    """起動時に前日の日次安定レポートが未送信（0時跨ぎ停止等）であれば補完送信する。"""
    yesterday_date = today - timedelta(days=1)
    yesterday_str = yesterday_date.isoformat()
    has_yesterday_ping = False

    try:
        for idx, entry in enumerate(read_jsonl_reverse_iter(config.logging.events_path)):
            if idx >= max_scan:
                break
            event = entry.get("event")
            if event == "daily_stability_report" and entry.get("date") == yesterday_str:
                return
            ts = entry.get("timestamp")
            if isinstance(ts, str) and len(ts) >= 10:
                ts_date = ts[:10]
                if ts_date < yesterday_str:
                    break
                if ts_date == yesterday_str and event == "ping_cycle":
                    has_yesterday_ping = True

        if has_yesterday_ping:
            _maybe_send_daily_report(config, jlog, notifier, yesterday_date, today)
    except Exception as exc:
        syslog.warning("startup missed daily report check failed: %s", exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="TL-WR902AC auto-recovery monitor")
    add_config_args(parser)
    args = parser.parse_args()

    try:
        config = load_config(args.config, args.env)
    except (ValueError, FileNotFoundError) as exc:
        syslog.error("config error: %s", exc)
        return 1

    jlog = JsonlLogger(
        config.logging.events_path,
        config.logging.reboots_path,
        max_bytes=config.logging.events_max_bytes,
        backup_count=config.logging.events_backup_count,
    )

    relay = RelayController(
        base_url=config.home_assistant.base_url,
        token=config.home_assistant.token,
        entity_id=config.home_assistant.entity_id,
        timeout_seconds=config.home_assistant.request_timeout_seconds,
        retries=config.home_assistant.retries,
        retry_interval_seconds=config.home_assistant.retry_interval_seconds,
        logger=jlog.as_logger_fn(),
    )

    try:
        relay.ensure_on()
    except Exception as exc:
        syslog.warning("relay.ensure_on during startup failed: %s", exc)

    notifier = Notifier.from_config(config.notify, logger=jlog.as_logger_fn())

    router_sm = RouterStateMachine(
        fail_threshold=config.thresholds.fail_threshold,
        cooldown_seconds=config.thresholds.cooldown_seconds,
        reboot_lock_seconds=config.thresholds.reboot_lock_seconds,
        max_retry=config.thresholds.max_retry,
        verify_success_required=config.thresholds.verify_success_required,
        failed_resume_seconds=config.thresholds.failed_resume_seconds,
        off_duration_seconds=config.power_cycle.off_duration_seconds,
        upstream_reboot_after_seconds=config.thresholds.upstream_reboot_after_seconds,
        upstream_reboot_after_seconds_limited=config.thresholds.upstream_reboot_after_seconds_limited,
        session_reset_seconds=config.thresholds.session_reset_seconds,
        host_link_ok=host_link_ok,
        connectivity=nm_connectivity,
        relay=relay,
        logger=jlog.as_logger_fn(),
        notifier=notifier.as_notifier_fn(),
    )

    upstream_sm = UpstreamStateMachine(
        fail_threshold=config.thresholds.fail_threshold,
        upstream_reboot_after_seconds=config.thresholds.upstream_reboot_after_seconds,
        logger=jlog.as_logger_fn(),
        notifier=notifier.as_notifier_fn(),
    )

    stop_event = threading.Event()

    def _handle_stop_signal(signum, _frame) -> None:
        sig_name = signal.Signals(signum).name
        syslog.info("received %s; shutting down after current cycle...", sig_name)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)

    syslog.info("router-monitor starting; interval=%ss", config.interval_seconds)
    jlog.log_event("monitor_started")

    # 日次安定レポート用: 現在の日付を記録し、日付が変わったら前日分を出力する
    _report_date = datetime.now().astimezone().date()
    _check_missed_daily_report_on_startup(config, jlog, notifier, _report_date)

    while not stop_event.is_set():
        today = datetime.now().astimezone().date()
        _report_date = _maybe_send_daily_report(
            config, jlog, notifier, _report_date, today
        )

        try:
            run_cycle(config, router_sm, upstream_sm, jlog, notifier=notifier)
        except Exception:
            # A single bad cycle (e.g. transient ping subprocess
            # error) must not kill the whole service; systemd
            # Restart=always is the last line of defense, but we
            # should not rely on a crash-loop for routine hiccups.
            syslog.exception("unhandled error during monitoring cycle")
            jlog.log_event("cycle_error")

        stop_event.wait(timeout=config.interval_seconds)

    jlog.log_event("monitor_stopped")
    syslog.info("router-monitor stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())