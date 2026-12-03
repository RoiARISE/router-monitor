from enum import Enum

from router_monitor.events import EVENT_BADGES, EVENT_META, EventName, get_event_label


def test_event_name_enum_matches_event_meta_and_badges():
    assert issubclass(EventName, str)
    assert issubclass(EventName, Enum)

    enum_values = {member.value for member in EventName}
    assert enum_values == set(EVENT_META.keys())
    assert set(EVENT_BADGES.keys()) == set(EVENT_META.keys())

    for name, meta in EVENT_META.items():
        assert isinstance(name, str) and name
        assert isinstance(meta.get("label"), str) and meta["label"].strip()
        assert meta["badge"].startswith("badge-")
        assert isinstance(meta["cli_style"], str) and meta["cli_style"]
        assert EVENT_BADGES[name] == meta["badge"]
        assert get_event_label(name) == meta["label"]


def test_event_name_includes_notify_and_phase2_phase3_events():
    required = {
        "discord_notify_failed",
        "misskey_notify_failed",
        "relay_stuck_off_detected",
        "relay_stuck_off_recovery_failed",
        "relay_stuck_off_recovered",
        "startup_ensure_on_failed_marked_stuck_off",
        "power_cycle_skipped_due_to_stop",
        "power_cycle_skipped_stopping",
        "stuck_off_recovery_skipped_due_to_stop",
        "power_cycle_skipped_while_relay_stuck_off",
        "power_cycle_blocked_while_relay_stuck_off",
        "contradictory_ping_in_down_skipping_power_cycle",
        "host_link_down_cancelling_upstream_power_cycle",
        "verifying_duration_exceeded_returning_to_down",
        "notify_pending_dropped",
        "notify_permanent_error_dropped",
        "daily_stability_report",
        "daily_report_error",
        "cycle_error",
        "reboot",
        "quality_degraded",
        "quality_recovered",
        "wan_ip_changed",
    }
    enum_values = {member.value for member in EventName}
    assert required.issubset(enum_values)
    assert required.issubset(EVENT_META.keys())
    assert EventName.DISCORD_NOTIFY_FAILED == "discord_notify_failed"
    assert EventName.MISSKEY_NOTIFY_FAILED == "misskey_notify_failed"
    assert EventName.RELAY_STUCK_OFF_DETECTED == "relay_stuck_off_detected"
    assert EventName.RELAY_STUCK_OFF_RECOVERED == "relay_stuck_off_recovered"
    assert get_event_label("ping_cycle") == "定期監視"
    assert get_event_label("unknown_custom_event") == "unknown_custom_event"
