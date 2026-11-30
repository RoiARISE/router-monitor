import argparse

from router_monitor.cli_utils import (
    PROJECT_ROOT,
    add_config_args,
    display_width,
    pad_display,
    style_text,
)
from router_monitor.events import (
    EVENT_BADGES,
    EVENT_META,
    format_reboot_reason_notify,
    get_reboot_reason_meta,
    is_notable_event,
)


def test_event_meta_and_badges_consistency():
    assert set(EVENT_BADGES.keys()) == set(EVENT_META.keys())
    for meta in EVENT_META.values():
        assert meta["badge"].startswith("badge-")
        assert "cli_style" in meta


def test_is_notable_event_and_reboot_reason_helpers():
    assert is_notable_event({"event": "ping_cycle", "router_ok": True, "external_ok": True}) is False
    assert is_notable_event({"event": "ping_cycle", "router_ok": False, "external_ok": True}) is True
    assert is_notable_event({"event": "monitor_started"}) is True

    assert "外部回線" in format_reboot_reason_notify("upstream_prolonged")
    assert "ルーター無応答" in format_reboot_reason_notify("router_unresponsive")
    assert get_reboot_reason_meta("unknown_reason")["short"] == "ルーター無応答(従来)"


def test_cli_utils_display_width_pad_style_and_args():
    assert display_width("⚠️") >= 1
    assert display_width("\033[1mテスト\033[0m") == 6
    assert pad_display("A", 5, "^") == "  A  "
    assert style_text("bold_red", "ERR", use_color=False) == "ERR"
    assert "\033[91m" in style_text("bold_red", "ERR", use_color=True)

    parser = argparse.ArgumentParser()
    add_config_args(parser)
    args = parser.parse_args([])
    assert args.config == str(PROJECT_ROOT / "config.yaml")
    assert args.env == str(PROJECT_ROOT / ".env")
