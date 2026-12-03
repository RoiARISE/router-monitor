import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import query
from tests.conftest import make_config

FIXED_TZ = timezone(timedelta(hours=9))
FIXED_NOW = datetime(2026, 7, 15, 12, 0, 0, tzinfo=FIXED_TZ)
FIXED_TODAY = "2026-07-15"
FIXED_YESTERDAY = "2026-07-14"


def test_display_width_and_pad_display():
    assert query.display_width("abc") == 3
    assert query.display_width("再起動") == 6
    assert query.display_width("\033[92mOK\033[0m") == 2
    padded = query.pad_display("\033[92mOK\033[0m", 6)
    assert query.display_width(padded) == 6
    assert padded.endswith("    ")


def test_cmd_summary_includes_percent_sign(tmp_path, capsys):
    cfg = make_config(tmp_path)
    entries = [
        {"timestamp": f"{FIXED_TODAY}T10:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        {"timestamp": f"{FIXED_TODAY}T10:00:30+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False},
    ]
    Path(cfg.logging.events_path).write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    rc = query.cmd_summary(cfg, now=FIXED_NOW, use_color=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "50.0%" in out
    assert "不安定" in out


def test_cmd_events_finds_notable_events_past_many_normal_pings(tmp_path, capsys):
    cfg = make_config(tmp_path)
    entries = [{"timestamp": "2026-06-20T00:00:00+09:00", "event": "monitor_started"}]
    for _ in range(200):
        entries.append(
            {
                "timestamp": "2026-06-20T01:00:00+09:00",
                "event": "ping_cycle",
                "router_ok": True,
                "external_ok": True,
            }
        )
    Path(cfg.logging.events_path).write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    query.cmd_events(cfg, limit=10, show_all=False)
    out = capsys.readouterr().out
    assert "monitor_started" in out
    assert "1 件" in out


def _write_minimal_yaml(tmp_dir: Path) -> Path:
    cfg_file = tmp_dir / "config.yaml"
    cfg_file.write_text(
        """
ping_targets:
  router_lan_ip: "192.168.0.1"
  external:
    - "1.1.1.1"
thresholds:
  fail_threshold: 6
  cooldown_seconds: 90
  reboot_lock_seconds: 300
  max_retry: 3
  verify_success_required: 3
interval_seconds: 30
power_cycle:
  off_duration_seconds: 30
home_assistant:
  base_url: "http://localhost:8123"
  entity_id: "switch.test"
  request_timeout_seconds: 10
  retries: 1
  retry_interval_seconds: 1
notify:
  discord_enabled: false
  misskey_enabled: false
logging:
  events_path: "events.jsonl"
  reboots_path: "reboots.jsonl"
""",
        encoding="utf-8",
    )
    return cfg_file


def test_main_loads_config_without_env_or_ha_token(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("HA_TOKEN", raising=False)
    cfg_file = _write_minimal_yaml(tmp_path)
    missing_env = tmp_path / "missing.env"

    rc = query.main(["--config", str(cfg_file), "--env", str(missing_env), "--no-color"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "統計サマリー" in out


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["--date", ""],
        ["--date", "2026-99-99"],
        ["--date", "2026-7-1"],
        ["--date", "invalid"],
        ["--events", "0"],
        ["--events", "-5"],
        ["--events", "10001"],
        ["--reboots", "--limit", "0"],
        ["--reboots", "--limit", "10001"],
        ["--events", "10", "--all", "--important"],
        ["--event", "   "],
    ],
)
def test_main_invalid_args_return_2_and_write_stderr(tmp_path, bad_argv, capsys):
    cfg_file = _write_minimal_yaml(tmp_path)
    rc = query.main(["--config", str(cfg_file), "--env", str(tmp_path / "none.env"), *bad_argv])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.err.strip() != ""


@pytest.mark.parametrize(
    "conflict_argv",
    [
        ["--today", "--reboots"],
        ["--today", "--date", "2026-07-01"],
        ["--events", "10", "--reboots"],
    ],
)
def test_main_mutually_exclusive_modes_exit_2(conflict_argv, capsys):
    with pytest.raises(SystemExit) as exc_info:
        query.main(conflict_argv)
    assert exc_info.value.code == 2
    assert capsys.readouterr().err.strip() != ""


def test_important_uses_state_events_and_shows_truncated_warning(tmp_path, capsys):
    cfg = make_config(tmp_path)
    state_entries = [
        {"timestamp": "2026-06-20T00:00:00+09:00", "event": "monitor_started"},
        {"timestamp": "2026-06-20T01:00:00+09:00", "event": "router_down_confirmed"},
    ]
    Path(cfg.logging.state_events_path).write_text(
        "\n".join(json.dumps(e) for e in state_entries) + "\n", encoding="utf-8"
    )
    # events.jsonl has only ping_cycle to verify state_events_path was preferred
    Path(cfg.logging.events_path).write_text(
        json.dumps({"timestamp": "2026-06-20T02:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True}) + "\n",
        encoding="utf-8",
    )

    rc = query.cmd_events(cfg, limit=10, important=True, use_color=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "router_down_confirmed" in out
    assert "monitor_started" in out
    assert "ping_cycle" not in out

    # Truncated warning shown when max_scan reached
    with patch.object(query, "MAX_EVENTS_SCAN", 1):
        rc2 = query.cmd_events(cfg, limit=10, important=True, use_color=False)
        assert rc2 == 0
        out2 = capsys.readouterr().out
        assert "走査上限" in out2


def test_event_filter_and_json_outputs(tmp_path, capsys):
    cfg_file = _write_minimal_yaml(tmp_path)
    events = [
        {"timestamp": f"{FIXED_TODAY}T09:00:00+09:00", "event": "monitor_started"},
        {"timestamp": f"{FIXED_TODAY}T09:00:30+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        {"timestamp": f"{FIXED_TODAY}T09:01:00+09:00", "event": "router_down_confirmed", "fail_count": 6},
    ]
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    (tmp_path / "reboots.jsonl").write_text(
        json.dumps({"timestamp": f"{FIXED_TODAY}T09:01:10+09:00", "event": "reboot", "attempt": 1, "off_duration_seconds": 30, "reason": "router_unresponsive"}) + "\n",
        encoding="utf-8",
    )

    base = ["--config", str(cfg_file), "--env", str(tmp_path / "none.env")]

    # --event + --json
    assert query.main([*base, "--event", "router_down_confirmed", "--json"]) == 0
    ev_data = json.loads(capsys.readouterr().out)
    assert ev_data["count"] == 1
    assert ev_data["event_filter"] == "router_down_confirmed"
    assert ev_data["events"][0]["event"] == "router_down_confirmed"

    # summary --json (deterministic datetime)
    with patch("query.datetime") as mock_dt:
        mock_dt.now.return_value = FIXED_NOW
        mock_dt.strptime = datetime.strptime
        assert query.main([*base, "--json"]) == 0
    sum_data = json.loads(capsys.readouterr().out)
    assert sum_data["date"] == FIXED_TODAY
    assert sum_data["reboots"]["today"] == 1
    assert sum_data["ping"]["total_cycles"] == 1

    # date --json
    assert query.main([*base, "--date", FIXED_TODAY, "--json"]) == 0
    date_data = json.loads(capsys.readouterr().out)
    assert date_data["date"] == FIXED_TODAY
    assert date_data["reboot_count"] == 1

    # reboots --json
    assert query.main([*base, "--reboots", "--json"]) == 0
    rb_data = json.loads(capsys.readouterr().out)
    assert rb_data["count"] == 1
    assert rb_data["reboots"][0]["reason"] == "router_unresponsive"


def test_no_color_flag_and_env_var(tmp_path, monkeypatch, capsys):
    cfg_file = _write_minimal_yaml(tmp_path)
    base = ["--config", str(cfg_file), "--env", str(tmp_path / "none.env")]

    with patch("query.supports_color", return_value=True):
        monkeypatch.delenv("NO_COLOR", raising=False)
        assert query.main([*base, "--no-color"]) == 0
        out_flag = capsys.readouterr().out
        assert "\033[" not in out_flag

        monkeypatch.setenv("NO_COLOR", "1")
        assert query.main(base) == 0
        out_env = capsys.readouterr().out
        assert "\033[" not in out_env


def test_non_string_jsonl_and_control_ansi_sanitization(tmp_path, capsys):
    cfg = make_config(tmp_path)
    malformed_events = [
        {
            "timestamp": 1234567890,
            "event": None,
            "detail": "\x1b[31mINJECTED\x1b[0m\x07\x00\nNEXT",
            "list_val": [1, 2],
        },
        {
            "timestamp": ["bad"],
            "event": 42,
            "router_ping_ms": None,
        },
    ]
    Path(cfg.logging.events_path).write_text(
        "\n".join(json.dumps(e) for e in malformed_events) + "\n", encoding="utf-8"
    )
    malformed_reboots = [
        {
            "timestamp": None,
            "attempt": None,
            "off_duration_seconds": None,
            "reason": ["unhashable", "\x1b[31mred\x1b[0m"],
        }
    ]
    Path(cfg.logging.reboots_path).write_text(
        "\n".join(json.dumps(r) for r in malformed_reboots) + "\n", encoding="utf-8"
    )

    assert query.cmd_events(cfg, limit=10, show_all=True, use_color=False) == 0
    ev_out = capsys.readouterr().out
    assert "\x1b" not in ev_out
    assert "\x07" not in ev_out
    assert "\x00" not in ev_out
    assert "INJECTED" in ev_out

    assert query.cmd_reboots(cfg, use_color=False) == 0
    rb_out = capsys.readouterr().out
    assert "\x1b" not in rb_out
    assert "ルーター無応答(従来)" in rb_out


def test_summary_individual_reboot_colors_and_wide_box_alignment(tmp_path, capsys):
    cfg = make_config(tmp_path)

    # Reboots only in the past (today == 0, total == 2) -> today must be green, total yellow
    reboots = [
        {"timestamp": f"{FIXED_YESTERDAY}T10:00:00+09:00", "event": "reboot"},
        {"timestamp": f"{FIXED_YESTERDAY}T11:00:00+09:00", "event": "reboot"},
    ]
    Path(cfg.logging.reboots_path).write_text("\n".join(json.dumps(r) for r in reboots) + "\n", encoding="utf-8")

    # Large ping counts (3-4 digits) to ensure box right border never overflows
    with (
        patch(
            "query.get_reboot_stats",
            return_value={"today": 0, "month": 120, "total": 1234},
        ),
        patch(
            "query.get_daily_ping_stats",
            return_value={
                "total_cycles": 2880,
                "router_false": 123,
                "external_false": 456,
                "date": FIXED_TODAY,
            },
        ),
    ):
        assert query.cmd_summary(cfg, now=FIXED_NOW, use_color=True) == 0
        out = capsys.readouterr().out

    # Today=0 is green (\033[92m), while month=120 / total=1234 are yellow (\033[93m)
    assert "\033[92m0回\033[0m" in out
    assert "\033[93m120回\033[0m" in out
    assert "\033[93m1234回\033[0m" in out

    # Every box line (┌, │, └) must have identical display width
    box_lines = [line for line in out.splitlines() if line.startswith(("┌", "│", "└"))]
    assert len(box_lines) >= 6
    widths = {query.display_width(line) for line in box_lines}
    assert len(widths) == 1


def test_events_dynamic_column_width_for_50_char_event_name(tmp_path, capsys):
    cfg = make_config(tmp_path)
    long_name = "router_up_but_upstream_down_cancelling_power_cycle"
    assert len(long_name) == 50
    entries = [
        {"timestamp": "2026-06-20T00:00:00+09:00", "event": long_name, "k": "v1"},
        {"timestamp": "2026-06-20T00:01:00+09:00", "event": "monitor_started", "k": "v2"},
    ]
    Path(cfg.logging.events_path).write_text(
        "\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8"
    )

    assert query.cmd_events(cfg, limit=10, show_all=True, use_color=False) == 0
    out = capsys.readouterr().out
    data_lines = [line for line in out.splitlines() if "k=v" in line]
    assert len(data_lines) == 2
    # The "k=" detail column starts at the exact same horizontal offset for both rows
    assert data_lines[0].index("k=v") == data_lines[1].index("k=v")


def test_query_fmt_event_val():
    assert query._fmt_event_val("router_ping_ms", 1.23) == "1.23ms"
    assert query._fmt_event_val("external_ping_ms", None) == "-"
    assert query._fmt_event_val("router_ok", True) == "True"


def test_main_handles_permission_error_and_oserror_gracefully(tmp_path, capsys):
    cfg_file = _write_minimal_yaml(tmp_path)
    base = ["--config", str(cfg_file), "--env", str(tmp_path / "none.env"), "--no-color"]

    with patch("query.load_jsonl_reverse_with_meta", side_effect=PermissionError("Permission denied: events.jsonl")):
        rc = query.main([*base, "--events", "10"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "アクセス権限がありません" in captured.err
    assert "Permission denied" in captured.err

    with patch("query.get_reboot_stats", side_effect=OSError("I/O error")):
        rc2 = query.main(base)
    assert rc2 == 1
    captured2 = capsys.readouterr()
    assert "読み込みに失敗しました" in captured2.err
    assert "I/O error" in captured2.err



