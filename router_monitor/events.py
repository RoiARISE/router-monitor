"""
router-monitor 全体で共有するイベント種別・再起動理由のメタデータ定義。
Web ダッシュボード・CLI ツール・通知文面で定義を単一ソース化する。
"""

from enum import Enum
from typing import Dict


class EventName(str, Enum):
    MONITOR_STARTED = "monitor_started"
    MONITOR_STOPPED = "monitor_stopped"
    PING_CYCLE = "ping_cycle"
    REBOOT = "reboot"
    ROUTER_DOWN_CONFIRMED = "router_down_confirmed"
    POWER_CYCLE_REQUEST_STARTED = "power_cycle_request_started"
    POWER_CYCLE_REQUEST_SUCCEEDED = "power_cycle_request_succeeded"
    POWER_CYCLE_REQUEST_FAILED = "power_cycle_request_failed"
    POWER_CYCLE_REQUEST_TIMED_OUT = "power_cycle_request_timed_out"
    POWER_CYCLE_SKIPPED_DUE_TO_STOP = "power_cycle_skipped_due_to_stop"
    POWER_CYCLE_SKIPPED_STOPPING = "power_cycle_skipped_stopping"
    POWER_CYCLE_SKIPPED_WHILE_RELAY_STUCK_OFF = "power_cycle_skipped_while_relay_stuck_off"
    POWER_CYCLE_BLOCKED_WHILE_RELAY_STUCK_OFF = "power_cycle_blocked_while_relay_stuck_off"
    FAILURE_SESSION_CLOSED = "failure_session_closed"
    ENTERED_FAILED = "entered_failed"
    ENTERED_VERIFYING = "entered_verifying"
    VERIFYING_TIMED_OUT_RETURNING_TO_DOWN = "verifying_timed_out_returning_to_down"
    VERIFYING_DURATION_EXCEEDED_RETURNING_TO_DOWN = "verifying_duration_exceeded_returning_to_down"
    RESUMED_MONITORING_FROM_FAILED = "resumed_monitoring_from_failed"
    SESSION_RESET_AFTER_SUSTAINED_OUTAGE = "session_reset_after_sustained_outage"
    UPSTREAM_DOWN = "upstream_down"
    UPSTREAM_RECOVERED = "upstream_recovered"
    UPSTREAM_PROLONGED_OUTAGE_DETECTED = "upstream_prolonged_outage_detected"
    UPSTREAM_STATE_INDETERMINATE_ROUTER_DOWN = "upstream_state_indeterminate_router_down"
    ROUTER_UP_BUT_UPSTREAM_DOWN_CANCELLING_POWER_CYCLE = "router_up_but_upstream_down_cancelling_power_cycle"
    HOST_LINK_DOWN_CANCELLING_UPSTREAM_POWER_CYCLE = "host_link_down_cancelling_upstream_power_cycle"
    HOST_LINK_DOWN_CANCELLING_POWER_CYCLE = "host_link_down_cancelling_power_cycle"
    HOST_LINK_DOWN_SKIPPING_ROUTER_FAILURE = "host_link_down_skipping_router_failure"
    CONTRADICTORY_PING_IN_DOWN_SKIPPING_POWER_CYCLE = "contradictory_ping_in_down_skipping_power_cycle"
    ROUTER_RECOVERED_FROM_DOWN_WITHOUT_POWER_CYCLE = "router_recovered_from_down_without_power_cycle"
    PERSISTED_FAILED_STATE_SKIPPED = "persisted_failed_state_skipped"
    PING_PROBE_ERROR = "ping_probe_error"
    DAILY_STABILITY_REPORT = "daily_stability_report"
    DAILY_REPORT_ERROR = "daily_report_error"
    REBOOT_SKIPPED_DUE_TO_LOCK = "reboot_skipped_due_to_lock"
    RETRY_LIMIT_REACHED_SKIPPING_POWER_CYCLE = "retry_limit_reached_skipping_power_cycle"
    ARP_DIAGNOSTIC = "arp_diagnostic"
    CYCLE_ERROR = "cycle_error"
    RELAY_SET_STATE_SUCCEEDED = "relay_set_state_succeeded"
    RELAY_SET_STATE_ATTEMPT_FAILED = "relay_set_state_attempt_failed"
    RELAY_UNEXPECTED_OFF_DETECTED_RECOVERING = "relay_unexpected_off_detected_recovering"
    RELAY_ENSURE_ON_FAILED = "relay_ensure_on_failed"
    RELAY_POWER_CYCLE_ON_RECOVERY_FAILED = "relay_power_cycle_on_recovery_failed"
    RELAY_STUCK_OFF_DETECTED = "relay_stuck_off_detected"
    RELAY_STUCK_OFF_RECOVERY_FAILED = "relay_stuck_off_recovery_failed"
    RELAY_STUCK_OFF_RECOVERED = "relay_stuck_off_recovered"
    RELAY_STUCK_OFF_CLEARED_BY_ROUTER_PING = "relay_stuck_off_cleared_by_router_ping"
    STARTUP_ENSURE_ON_FAILED_MARKED_STUCK_OFF = "startup_ensure_on_failed_marked_stuck_off"
    STARTUP_ENSURE_ON_FAILED_ROUTER_ALIVE = "startup_ensure_on_failed_router_alive"
    STARTUP_RESTORED_STUCK_OFF_NOTIFYING = "startup_restored_stuck_off_notifying"
    STUCK_OFF_RECOVERY_SKIPPED_DUE_TO_STOP = "stuck_off_recovery_skipped_due_to_stop"
    DISCORD_NOTIFY_FAILED = "discord_notify_failed"
    MISSKEY_NOTIFY_FAILED = "misskey_notify_failed"
    NOTIFICATION_SUPPRESSED_QUIET_HOURS = "notification_suppressed_quiet_hours"
    PENDING_NOTIFICATIONS_FLUSHED = "pending_notifications_flushed"
    PENDING_NOTIFICATIONS_DROPPED = "pending_notifications_dropped"
    NOTIFY_PENDING_DROPPED = "notify_pending_dropped"
    NOTIFY_PERMANENT_ERROR_DROPPED = "notify_permanent_error_dropped"
    QUALITY_DEGRADED = "quality_degraded"
    QUALITY_RECOVERED = "quality_recovered"
    WAN_IP_CHANGED = "wan_ip_changed"


EVENT_META: Dict[str, Dict[str, str]] = {
    EventName.MONITOR_STARTED.value:                                    {"label": "監視開始",                       "badge": "badge-gray",   "cli_style": "gray"},
    EventName.MONITOR_STOPPED.value:                                    {"label": "監視停止",                       "badge": "badge-gray",   "cli_style": "gray"},
    EventName.PING_CYCLE.value:                                         {"label": "定期監視",                       "badge": "badge-gray",   "cli_style": "dim"},
    EventName.REBOOT.value:                                             {"label": "ルーター再起動",                 "badge": "badge-blue",   "cli_style": "blue"},
    EventName.ROUTER_DOWN_CONFIRMED.value:                              {"label": "ルーター無応答確定",             "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.POWER_CYCLE_REQUEST_STARTED.value:                        {"label": "電源サイクル開始",               "badge": "badge-orange", "cli_style": "yellow"},
    EventName.POWER_CYCLE_REQUEST_SUCCEEDED.value:                      {"label": "電源サイクル成功",               "badge": "badge-blue",   "cli_style": "blue"},
    EventName.POWER_CYCLE_REQUEST_FAILED.value:                         {"label": "電源サイクル失敗",               "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.POWER_CYCLE_REQUEST_TIMED_OUT.value:                      {"label": "電源サイクル応答タイムアウト",   "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.POWER_CYCLE_SKIPPED_DUE_TO_STOP.value:                    {"label": "停止中のため再起動スキップ",     "badge": "badge-gray",   "cli_style": "gray"},
    EventName.POWER_CYCLE_SKIPPED_STOPPING.value:                       {"label": "停止処理中のため再起動スキップ", "badge": "badge-gray",   "cli_style": "gray"},
    EventName.POWER_CYCLE_SKIPPED_WHILE_RELAY_STUCK_OFF.value:          {"label": "電源OFF放置中のためスキップ",    "badge": "badge-orange", "cli_style": "yellow"},
    EventName.POWER_CYCLE_BLOCKED_WHILE_RELAY_STUCK_OFF.value:          {"label": "電源OFF放置中のため電源断抑止",  "badge": "badge-orange", "cli_style": "yellow"},
    EventName.FAILURE_SESSION_CLOSED.value:                             {"label": "障害復旧完了",                   "badge": "badge-green",  "cli_style": "bold_green"},
    EventName.ENTERED_FAILED.value:                                     {"label": "復旧失敗",                       "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.ENTERED_VERIFYING.value:                                  {"label": "復旧確認開始",                   "badge": "badge-blue",   "cli_style": "blue"},
    EventName.VERIFYING_TIMED_OUT_RETURNING_TO_DOWN.value:              {"label": "復旧確認失敗・再無応答",         "badge": "badge-orange", "cli_style": "yellow"},
    EventName.VERIFYING_DURATION_EXCEEDED_RETURNING_TO_DOWN.value:      {"label": "復旧確認上限超過・再無応答",     "badge": "badge-orange", "cli_style": "yellow"},
    EventName.RESUMED_MONITORING_FROM_FAILED.value:                     {"label": "復旧失敗から監視再開",           "badge": "badge-orange", "cli_style": "yellow"},
    EventName.SESSION_RESET_AFTER_SUSTAINED_OUTAGE.value:               {"label": "長期障害セッションリセット",     "badge": "badge-blue",   "cli_style": "cyan"},
    EventName.UPSTREAM_DOWN.value:                                      {"label": "外部回線不通",                   "badge": "badge-orange", "cli_style": "yellow"},
    EventName.UPSTREAM_RECOVERED.value:                                 {"label": "外部回線復旧",                   "badge": "badge-green",  "cli_style": "green"},
    EventName.UPSTREAM_PROLONGED_OUTAGE_DETECTED.value:                 {"label": "外部回線長時間不通検知",         "badge": "badge-orange", "cli_style": "yellow"},
    EventName.UPSTREAM_STATE_INDETERMINATE_ROUTER_DOWN.value:           {"label": "外部状態保留（ルーター無応答）", "badge": "badge-gray",   "cli_style": "gray"},
    EventName.ROUTER_UP_BUT_UPSTREAM_DOWN_CANCELLING_POWER_CYCLE.value: {"label": "ルーター復帰・外部不通で中止",   "badge": "badge-gray",   "cli_style": "gray"},
    EventName.HOST_LINK_DOWN_CANCELLING_UPSTREAM_POWER_CYCLE.value:     {"label": "ホストNIC断のため再起動中止",    "badge": "badge-gray",   "cli_style": "gray"},
    EventName.HOST_LINK_DOWN_CANCELLING_POWER_CYCLE.value:              {"label": "ホストNIC断のため電源操作中止",  "badge": "badge-gray",   "cli_style": "gray"},
    EventName.HOST_LINK_DOWN_SKIPPING_ROUTER_FAILURE.value:             {"label": "ホストNIC断のため異常判定見送り","badge": "badge-gray",   "cli_style": "gray"},
    EventName.CONTRADICTORY_PING_IN_DOWN_SKIPPING_POWER_CYCLE.value:    {"label": "矛盾応答のため再起動スキップ",   "badge": "badge-orange", "cli_style": "yellow"},
    EventName.ROUTER_RECOVERED_FROM_DOWN_WITHOUT_POWER_CYCLE.value:     {"label": "再起動不要で自然回復",           "badge": "badge-green",  "cli_style": "green"},
    EventName.PERSISTED_FAILED_STATE_SKIPPED.value:                     {"label": "永続化FAILED状態の復元見送り",   "badge": "badge-gray",   "cli_style": "gray"},
    EventName.PING_PROBE_ERROR.value:                                   {"label": "ICMPプローブ実行エラー",         "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.DAILY_STABILITY_REPORT.value:                             {"label": "日次安定レポート",               "badge": "badge-purple", "cli_style": "magenta"},
    EventName.DAILY_REPORT_ERROR.value:                                 {"label": "日次レポートエラー",             "badge": "badge-red",    "cli_style": "red"},
    EventName.REBOOT_SKIPPED_DUE_TO_LOCK.value:                         {"label": "再起動ロック中のためスキップ",   "badge": "badge-gray",   "cli_style": "gray"},
    EventName.RETRY_LIMIT_REACHED_SKIPPING_POWER_CYCLE.value:           {"label": "リトライ上限到達でスキップ",     "badge": "badge-red",    "cli_style": "red"},
    EventName.ARP_DIAGNOSTIC.value:                                     {"label": "ARP診断",                        "badge": "badge-gray",   "cli_style": "gray"},
    EventName.CYCLE_ERROR.value:                                        {"label": "監視サイクルエラー",             "badge": "badge-red",    "cli_style": "red"},
    EventName.RELAY_SET_STATE_SUCCEEDED.value:                          {"label": "リレー状態変更成功",             "badge": "badge-blue",   "cli_style": "blue"},
    EventName.RELAY_SET_STATE_ATTEMPT_FAILED.value:                     {"label": "リレー状態変更リトライ",         "badge": "badge-orange", "cli_style": "yellow"},
    EventName.RELAY_UNEXPECTED_OFF_DETECTED_RECOVERING.value:           {"label": "意図しない電源OFF検知・復旧",    "badge": "badge-orange", "cli_style": "yellow"},
    EventName.RELAY_ENSURE_ON_FAILED.value:                             {"label": "リレーON確認失敗",               "badge": "badge-red",    "cli_style": "red"},
    EventName.RELAY_POWER_CYCLE_ON_RECOVERY_FAILED.value:               {"label": "電源サイクル後ON復旧失敗",       "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.RELAY_STUCK_OFF_DETECTED.value:                           {"label": "電源OFF放置検知",                "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.RELAY_STUCK_OFF_RECOVERY_FAILED.value:                    {"label": "電源OFF放置復旧失敗",            "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.RELAY_STUCK_OFF_RECOVERED.value:                          {"label": "電源OFF放置から復旧",            "badge": "badge-green",  "cli_style": "bold_green"},
    EventName.RELAY_STUCK_OFF_CLEARED_BY_ROUTER_PING.value:             {"label": "ルーター応答によりOFF放置解除",  "badge": "badge-green",  "cli_style": "green"},
    EventName.STARTUP_ENSURE_ON_FAILED_MARKED_STUCK_OFF.value:          {"label": "起動時ON確認失敗・OFF放置",      "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.STARTUP_ENSURE_ON_FAILED_ROUTER_ALIVE.value:              {"label": "起動時HA接続失敗（ルーター正常）","badge": "badge-orange", "cli_style": "yellow"},
    EventName.STARTUP_RESTORED_STUCK_OFF_NOTIFYING.value:               {"label": "起動時OFF放置状態を再通知",      "badge": "badge-red",    "cli_style": "bold_red"},
    EventName.STUCK_OFF_RECOVERY_SKIPPED_DUE_TO_STOP.value:             {"label": "停止中のためOFF放置復旧スキップ","badge": "badge-gray",   "cli_style": "gray"},
    EventName.DISCORD_NOTIFY_FAILED.value:                              {"label": "Discord通知失敗",                "badge": "badge-red",    "cli_style": "red"},
    EventName.MISSKEY_NOTIFY_FAILED.value:                              {"label": "Misskey通知失敗",                "badge": "badge-red",    "cli_style": "red"},
    EventName.NOTIFICATION_SUPPRESSED_QUIET_HOURS.value:                {"label": "夜間通知抑制（保留）",           "badge": "badge-gray",   "cli_style": "gray"},
    EventName.PENDING_NOTIFICATIONS_FLUSHED.value:                      {"label": "保留通知再送成功",               "badge": "badge-blue",   "cli_style": "cyan"},
    EventName.PENDING_NOTIFICATIONS_DROPPED.value:                      {"label": "保留通知破棄",                   "badge": "badge-orange", "cli_style": "yellow"},
    EventName.NOTIFY_PENDING_DROPPED.value:                             {"label": "保留キュー上限超過破棄",         "badge": "badge-orange", "cli_style": "yellow"},
    EventName.NOTIFY_PERMANENT_ERROR_DROPPED.value:                     {"label": "通知恒久エラー破棄",             "badge": "badge-red",    "cli_style": "red"},
    EventName.QUALITY_DEGRADED.value:                                   {"label": "回線品質の悪化を検知",           "badge": "badge-orange", "cli_style": "yellow"},
    EventName.QUALITY_RECOVERED.value:                                  {"label": "回線品質が復旧",                 "badge": "badge-green",  "cli_style": "green"},
    EventName.WAN_IP_CHANGED.value:                                     {"label": "WAN グローバル IP 変更",         "badge": "badge-blue",   "cli_style": "cyan"},
}

EVENT_BADGES: Dict[str, str] = {k: v["badge"] for k, v in EVENT_META.items()}


def get_event_label(event: str) -> str:
    """イベント名の短い日本語ラベルを返す。未登録イベントは元のイベント名を返す。"""
    meta = EVENT_META.get(event)
    if meta and "label" in meta:
        return meta["label"]
    return event


def is_notable_event(entry: dict) -> bool:
    """正常な ping_cycle を除いた注目すべきイベントか判定する。"""
    return (
        entry.get("event") != "ping_cycle"
        or entry.get("router_ok") is False
        or entry.get("external_ok") is False
    )


def is_state_event(entry: dict) -> bool:
    """ping_cycle を完全に除いた状態遷移・重要イベントか判定する。"""
    return entry.get("event") != "ping_cycle"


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
