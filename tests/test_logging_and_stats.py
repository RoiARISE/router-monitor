import json
import tempfile
from datetime import datetime
from pathlib import Path

from router_monitor.logging_utils import JsonlLogger, load_jsonl_reverse, read_jsonl_reverse_iter
from router_monitor.stats import (
    format_daily_stability_message,
    format_stats_message,
    get_daily_ping_stats,
    get_reboot_stats,
)


def test_log_event_writes_jsonl_line():
    with tempfile.TemporaryDirectory() as tmp:
        events_path = Path(tmp) / "events.jsonl"
        reboots_path = Path(tmp) / "reboots.jsonl"
        logger = JsonlLogger(str(events_path), str(reboots_path))

        logger.log_event("router_down_confirmed", fail_count=6)

        lines = events_path.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["event"] == "router_down_confirmed"
        assert entry["fail_count"] == 6
        assert "timestamp" in entry


def test_log_reboot_writes_separate_file():
    with tempfile.TemporaryDirectory() as tmp:
        events_path = Path(tmp) / "events.jsonl"
        reboots_path = Path(tmp) / "reboots.jsonl"
        logger = JsonlLogger(str(events_path), str(reboots_path))

        logger.log_reboot(attempt=1)
        logger.log_event("some_other_event")

        reboot_lines = reboots_path.read_text(encoding="utf-8").strip().splitlines()
        assert len(reboot_lines) == 1
        assert not events_path.exists() or "reboot" not in [
            json.loads(l)["event"] for l in events_path.read_text().strip().splitlines()
        ]


def test_creates_parent_directories():
    with tempfile.TemporaryDirectory() as tmp:
        nested = Path(tmp) / "a" / "b" / "events.jsonl"
        reboots = Path(tmp) / "a" / "b" / "reboots.jsonl"
        logger = JsonlLogger(str(nested), str(reboots))
        logger.log_event("x")
        assert nested.exists()


def test_get_reboot_stats_empty_when_file_missing():
    stats = get_reboot_stats("/nonexistent/path/reboots.jsonl")
    assert stats == {"today": 0, "month": 0, "total": 0}


def test_get_reboot_stats_counts_correctly():
    with tempfile.TemporaryDirectory() as tmp:
        reboots_path = Path(tmp) / "reboots.jsonl"
        now = datetime(2026, 6, 20, 15, 0, 0)

        entries = [
            {"timestamp": "2026-06-20T10:00:00+09:00"},   # today
            {"timestamp": "2026-06-20T11:00:00+09:00"},   # today
            {"timestamp": "2026-06-15T09:00:00+09:00"},   # this month, not today
            {"timestamp": "2026-05-01T09:00:00+09:00"},   # not this month
            {"timestamp": "2025-01-01T09:00:00+09:00"},   # last year
        ]
        with open(reboots_path, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

        stats = get_reboot_stats(str(reboots_path), now=now)
        assert stats == {"today": 2, "month": 3, "total": 5}


def test_get_reboot_stats_skips_malformed_lines():
    with tempfile.TemporaryDirectory() as tmp:
        reboots_path = Path(tmp) / "reboots.jsonl"
        with open(reboots_path, "w", encoding="utf-8") as f:
            f.write('{"timestamp": "2026-06-20T10:00:00+09:00"}\n')
            f.write("not valid json\n")
            f.write('{"timestamp": "2026-06-20T11:00:00+09:00"}\n')

        now = datetime(2026, 6, 20, 15, 0, 0)
        stats = get_reboot_stats(str(reboots_path), now=now)
        assert stats["total"] == 2


def test_format_stats_message():
    msg = format_stats_message({"today": 2, "month": 7, "total": 53})
    assert "2" in msg and "7" in msg and "53" in msg


def test_logger_handles_write_failure_gracefully(tmp_path):
    bad_path = str(tmp_path)
    logger = JsonlLogger(bad_path, bad_path)
    # 例外が送出されずに処理が継続すること
    logger.log_event("test_event", foo="bar")
    logger.log_reboot(foo="bar")


def test_events_log_rotation_and_reverse_reading_across_backups(tmp_path):
    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"
    logger = JsonlLogger(str(events_path), str(reboots_path), max_bytes=200, backup_count=2)

    for i in range(15):
        logger.log_event("ping_cycle", seq=i)
    # reboots は max_bytes を超えてもローテーションしない
    for i in range(10):
        logger.log_reboot(seq=i)

    assert events_path.exists()
    assert (tmp_path / "events.jsonl.1").exists()
    assert (tmp_path / "events.jsonl.2").exists()
    assert not (tmp_path / "events.jsonl.3").exists()
    assert not (tmp_path / "reboots.jsonl.1").exists()

    # 逆順読み込みで最新からローテーション世代へ連続取得できること
    entries = list(read_jsonl_reverse_iter(str(events_path), buf_size=32))
    seqs = [e["seq"] for e in entries]
    assert seqs[0] == 14
    assert seqs == sorted(seqs, reverse=True)
    assert len(seqs) >= 4


def test_read_jsonl_reverse_iter_skips_non_dict_json(tmp_path):
    p = tmp_path / "events.jsonl"
    p.write_text('123\n["a"]\n{"event": "ok", "n": 1}\n"str"\n', encoding="utf-8")
    items = list(read_jsonl_reverse_iter(str(p), buf_size=16))
    assert items == [{"event": "ok", "n": 1}]


def test_load_jsonl_reverse_predicate_and_max_scan(tmp_path):
    p = tmp_path / "events.jsonl"
    lines = [json.dumps({"event": "important", "id": 1})]
    for i in range(20):
        lines.append(json.dumps({"event": "ping_cycle", "router_ok": True, "external_ok": True, "id": i}))
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    found = load_jsonl_reverse(str(p), limit=5, predicate=lambda e: e.get("event") != "ping_cycle")
    assert found == [{"event": "important", "id": 1}]

    capped = load_jsonl_reverse(str(p), limit=5, predicate=lambda e: e.get("event") != "ping_cycle", max_scan=5)
    assert capped == []


def test_get_daily_ping_stats_ignores_missing_timestamp_and_formats():
    with tempfile.TemporaryDirectory() as tmp:
        events_path = Path(tmp) / "events.jsonl"
        entries = [
            {"timestamp": "2026-06-19T23:59:00+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False},
            {"timestamp": "2026-06-20T01:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
            {"event": "ping_cycle", "router_ok": False, "external_ok": False},  # timestamp 欠損
            {"timestamp": "2026-06-20T02:00:00+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False},
            {"timestamp": "2026-06-21T00:01:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        ]
        events_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

        dt = datetime(2026, 6, 20, 12, 0, 0)
        stats = get_daily_ping_stats(str(events_path), dt)
        assert stats == {"total_cycles": 2, "router_false": 1, "external_false": 1}

        msg = format_daily_stability_message(stats, dt, reboot_count=1)
        assert "2026/06/20" in msg
        assert "不安定あり" in msg
        assert "ルーター再起動: 1回" in msg

        empty_msg = format_daily_stability_message(
            {"total_cycles": 0, "router_false": 0, "external_false": 0}, dt
        )
        assert "通信記録がありません" in empty_msg


def test_read_jsonl_reverse_handles_concurrent_file_deletion(tmp_path):
    from unittest.mock import patch
    from router_monitor.logging_utils import _iter_single_jsonl_reverse

    p = tmp_path / "events.jsonl.1"
    p.write_text('{"event": "ok"}\n', encoding="utf-8")

    with patch("builtins.open", side_effect=FileNotFoundError("rotated away")):
        assert list(_iter_single_jsonl_reverse(p)) == []

