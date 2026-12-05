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
    is_state_event,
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

    assert is_state_event({"event": "ping_cycle", "router_ok": True, "external_ok": True}) is False
    assert is_state_event({"event": "ping_cycle", "router_ok": False, "external_ok": False}) is False
    assert is_state_event({"event": "monitor_started"}) is True
    assert is_state_event({"event": "router_down_confirmed"}) is True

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


def test_add_config_args_default_and_custom_help():
    parser = argparse.ArgumentParser()
    add_config_args(parser)
    help_text = parser.format_help()
    assert "config.yaml のパス" in help_text
    assert ".env のパス" in help_text

    custom_parser = argparse.ArgumentParser()
    add_config_args(
        custom_parser,
        config_help="カスタム設定ファイル",
        env_help="カスタム環境ファイル",
    )
    custom_help = custom_parser.format_help()
    assert "カスタム設定ファイル" in custom_help
    assert "カスタム環境ファイル" in custom_help
    assert "config.yaml のパス" not in custom_help
    assert ".env のパス" not in custom_help


def test_load_env_values_fallback_parser_and_error_handling(tmp_path):
    from unittest.mock import patch

    from router_monitor import cli_utils

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# comment line",
                "export HA_TOKEN=my_token_123 # trailing comment",
                "export   PLAIN_VAL=hello_world\t# tab comment",
                "HASH_IN_VAL=abc#123",
                'QUOTED_HASH="value # kept" # trailing after quote',
                "SINGLE_QUOTED='single # kept'",
                "export_key=not_export_prefix",
                "ONLY_COMMENT=# just comment",
                "EMPTY_VAL=",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with patch.object(cli_utils, "dotenv_values", None):
        vals = cli_utils.load_env_values(env_file)

    assert vals["HA_TOKEN"] == "my_token_123"
    assert vals["PLAIN_VAL"] == "hello_world"
    assert vals["HASH_IN_VAL"] == "abc#123"
    assert vals["QUOTED_HASH"] == "value # kept"
    assert vals["SINGLE_QUOTED"] == "single # kept"
    assert vals["export_key"] == "not_export_prefix"
    assert vals["ONLY_COMMENT"] == ""
    assert vals["EMPTY_VAL"] == ""

    # Invalid UTF-8 bytes -> returns empty dict safely instead of crashing
    bad_utf8 = tmp_path / "bad_utf8.env"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x01")
    with patch.object(cli_utils, "dotenv_values", None):
        assert cli_utils.load_env_values(bad_utf8) == {}

    # OSError during read -> returns empty dict safely
    with (
        patch.object(cli_utils, "dotenv_values", None),
        patch("builtins.open", side_effect=PermissionError("denied")),
    ):
        assert cli_utils.load_env_values(env_file) == {}


def test_env_module_reexports_and_types_module(tmp_path):
    from router_monitor import cli_utils, env
    from router_monitor import types as rm_types

    assert cli_utils.PROJECT_ROOT == env.PROJECT_ROOT
    env_file = tmp_path / ".env"
    env_file.write_text("KEY=value\n", encoding="utf-8")
    assert env.load_env_values(env_file) == {"KEY": "value"}

    for attr in (
        "EventLogger",
        "NotifyFn",
        "SleepFn",
        "TimeFn",
        "HostLinkFn",
        "ArpCheckFn",
        "RebootLogFn",
        "RelayProtocol",
        "NotifierProtocol",
    ):
        assert hasattr(rm_types, attr)


