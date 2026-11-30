"""
router-monitor 全体で共有するイベント種別・再起動理由のメタデータ定義。
Web ダッシュボード・CLI ツール・通知文面で定義を単一ソース化する。
"""

from typing import Dict

EVENT_META: Dict[str, Dict[str, str]] = {
    "monitor_started":                                    {"badge": "badge-gray",   "cli_style": "gray"},
    "monitor_stopped":                                    {"badge": "badge-gray",   "cli_style": "gray"},
    "ping_cycle":                                         {"badge": "badge-gray",   "cli_style": "dim"},
    "router_down_confirmed":                              {"badge": "badge-red",    "cli_style": "bold_red"},
    "power_cycle_request_started":                        {"badge": "badge-orange", "cli_style": "yellow"},
    "power_cycle_request_succeeded":                      {"badge": "badge-blue",   "cli_style": "blue"},
    "power_cycle_request_failed":                         {"badge": "badge-red",    "cli_style": "bold_red"},
    "power_cycle_request_timed_out":                      {"badge": "badge-red",    "cli_style": "bold_red"},
    "failure_session_closed":                             {"badge": "badge-green",  "cli_style": "bold_green"},
    "entered_failed":                                     {"badge": "badge-red",    "cli_style": "bold_red"},
    "entered_verifying":                                  {"badge": "badge-blue",   "cli_style": "blue"},
    "verifying_timed_out_returning_to_down":              {"badge": "badge-orange", "cli_style": "yellow"},
    "resumed_monitoring_from_failed":                     {"badge": "badge-orange", "cli_style": "yellow"},
    "session_reset_after_sustained_outage":               {"badge": "badge-blue",   "cli_style": "cyan"},
    "upstream_down":                                      {"badge": "badge-orange", "cli_style": "yellow"},
    "upstream_recovered":                                 {"badge": "badge-green",  "cli_style": "green"},
    "upstream_prolonged_outage_detected":                 {"badge": "badge-orange", "cli_style": "yellow"},
    "upstream_state_indeterminate_router_down":           {"badge": "badge-gray",   "cli_style": "gray"},
    "router_up_but_upstream_down_cancelling_power_cycle": {"badge": "badge-gray",   "cli_style": "gray"},
    "router_recovered_from_down_without_power_cycle":     {"badge": "badge-green",  "cli_style": "green"},
    "daily_stability_report":                             {"badge": "badge-purple", "cli_style": "magenta"},
    "daily_report_error":                                 {"badge": "badge-red",    "cli_style": "red"},
    "reboot_skipped_due_to_lock":                         {"badge": "badge-gray",   "cli_style": "gray"},
    "retry_limit_reached_skipping_power_cycle":           {"badge": "badge-red",    "cli_style": "red"},
    "arp_diagnostic":                                     {"badge": "badge-gray",   "cli_style": "gray"},
    "cycle_error":                                        {"badge": "badge-red",    "cli_style": "red"},
    "relay_set_state_succeeded":                          {"badge": "badge-blue",   "cli_style": "blue"},
    "relay_set_state_attempt_failed":                     {"badge": "badge-orange", "cli_style": "yellow"},
    "relay_unexpected_off_detected_recovering":           {"badge": "badge-orange", "cli_style": "yellow"},
    "relay_ensure_on_failed":                             {"badge": "badge-red",    "cli_style": "red"},
    "relay_power_cycle_on_recovery_failed":               {"badge": "badge-red",    "cli_style": "bold_red"},
    "notification_suppressed_quiet_hours":                {"badge": "badge-gray",   "cli_style": "gray"},
    "pending_notifications_flushed":                      {"badge": "badge-blue",   "cli_style": "cyan"},
    "pending_notifications_dropped":                      {"badge": "badge-orange", "cli_style": "yellow"},
}

EVENT_BADGES: Dict[str, str] = {k: v["badge"] for k, v in EVENT_META.items()}


def is_notable_event(entry: dict) -> bool:
    """正常な ping_cycle を除いた注目すべきイベントか判定する。"""
    return (
        entry.get("event") != "ping_cycle"
        or entry.get("router_ok") is False
        or entry.get("external_ok") is False
    )


REBOOT_REASON_META: Dict[str, Dict[str, str]] = {
    "upstream_prolonged": {
        "notify": "（外部回線の長時間不通を検知）",
        "short": "外部不通(長時間)",
        "badge": "badge-orange",
        "cli_style": "yellow",
    },
    "router_unresponsive": {
        "notify": "（ルーター無応答を検知）",
        "short": "ルーター無応答",
        "badge": "badge-red",
        "cli_style": "red",
    },
}

DEFAULT_REBOOT_REASON_META: Dict[str, str] = {
    "notify": "（ルーター無応答を検知）",
    "short": "ルーター無応答(従来)",
    "badge": "badge-gray",
    "cli_style": "gray",
}


def format_reboot_reason_notify(reason: str) -> str:
    """通知メッセージ用の再起動理由ラベルを返す。"""
    return get_reboot_reason_meta(reason)["notify"]


def get_reboot_reason_meta(reason: str) -> Dict[str, str]:
    """再起動理由のメタ情報辞書を返す。"""
    return REBOOT_REASON_META.get(reason, DEFAULT_REBOOT_REASON_META)
