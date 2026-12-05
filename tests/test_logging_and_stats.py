import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from router_monitor.logging_utils import (
    DEFAULT_REVERSE_BUF_SIZE,
    JsonlLogger,
    load_jsonl_reverse,
    load_jsonl_reverse_with_meta,
    load_state_events_reverse,
    read_jsonl_reverse_iter,
)
from router_monitor.stats import (
    format_daily_stability_message,
    format_stats_message,
    get_daily_ping_stats,
    get_latest_ping_status,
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
            json.loads(line)["event"] for line in events_path.read_text().strip().splitlines()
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

        dt = datetime(2026, 6, 20, 12, 0, 0, tzinfo=timezone(timedelta(hours=9)))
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


def test_jsonl_logger_sets_0600_permissions_on_create_and_existing_files(tmp_path):
    import os
    import stat
    from unittest.mock import patch

    import pytest

    if os.name != "posix":
        pytest.skip("POSIX permission test")

    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"

    # 既存ファイルに緩い権限 (0644) がある場合も追記時に 0600 へ引き締める
    reboots_path.write_text('{"timestamp": "2026-06-20T10:00:00+09:00", "event": "reboot"}\n', encoding="utf-8")
    os.chmod(reboots_path, 0o644)
    assert stat.S_IMODE(reboots_path.stat().st_mode) == 0o644

    logger = JsonlLogger(str(events_path), str(reboots_path))
    logger.log_event("ping_cycle", router_ok=True)
    logger.log_reboot(attempt=1)

    assert stat.S_IMODE(events_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(reboots_path.stat().st_mode) == 0o600

    # chmod / fchmod が OSError で失敗してもログ記録自体は継続すること
    os.chmod(events_path, 0o644)
    with patch("router_monitor.logging_utils.os.fchmod", side_effect=OSError("not permitted")):
        logger.log_event("after_chmod_error", ok=True)

    lines = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert [entry["event"] for entry in lines] == ["ping_cycle", "after_chmod_error"]


def test_jsonl_logger_uses_flock_fsync_on_reboot_and_default_str(tmp_path):
    import fcntl
    import os
    from unittest.mock import patch

    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"
    logger = JsonlLogger(str(events_path), str(reboots_path))

    flock_ops = []
    real_flock = fcntl.flock

    def tracking_flock(fd, op):
        flock_ops.append(op)
        return real_flock(fd, op)

    fsync_calls = []
    real_fsync = os.fsync

    def tracking_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    with patch("router_monitor.logging_utils.fcntl.flock", side_effect=tracking_flock), \
         patch("router_monitor.logging_utils.os.fsync", side_effect=tracking_fsync):
        # 非 JSON 型 (Path, set) を含んでも default=str で記録できる
        logger.log_event("non_json_payload", path_obj=tmp_path / "x", extra_set={"a"})
        assert len(fsync_calls) == 0

        # log_reboot では fsync が実行される
        logger.log_reboot(attempt=1, reason_obj=Path("custom"))
        assert len(fsync_calls) == 1

    assert fcntl.LOCK_EX in flock_ops
    assert fcntl.LOCK_UN in flock_ops
    assert (tmp_path / ".events.jsonl.lock").exists()
    assert (tmp_path / ".reboots.jsonl.lock").exists()

    event_entry = json.loads(events_path.read_text(encoding="utf-8").strip())
    assert event_entry["path_obj"] == str(tmp_path / "x")
    assert event_entry["extra_set"] == "{'a'}"

    reboot_entry = json.loads(reboots_path.read_text(encoding="utf-8").strip())
    assert reboot_entry["event"] == "reboot"
    assert reboot_entry["reason_obj"] == "custom"


def test_rotate_prunes_excess_old_backups(tmp_path):
    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"

    # backup_count=2 を超える余剰旧世代ファイルを事前に配置
    (tmp_path / "events.jsonl.1").write_text('{"event": "old1"}\n', encoding="utf-8")
    (tmp_path / "events.jsonl.2").write_text('{"event": "old2"}\n', encoding="utf-8")
    (tmp_path / "events.jsonl.3").write_text('{"event": "old3"}\n', encoding="utf-8")
    (tmp_path / "events.jsonl.6").write_text('{"event": "old6"}\n', encoding="utf-8")
    events_path.write_text("x" * 300 + "\n", encoding="utf-8")

    logger = JsonlLogger(str(events_path), str(reboots_path), max_bytes=100, backup_count=2)
    logger.log_event("after_rotate")

    assert (tmp_path / "events.jsonl.1").exists()
    assert (tmp_path / "events.jsonl.2").exists()
    assert not (tmp_path / "events.jsonl.3").exists()
    assert not (tmp_path / "events.jsonl.6").exists()


def test_read_jsonl_reverse_dedupes_inodes_and_tolerates_backup_gaps(tmp_path):
    import os

    events_path = tmp_path / "events.jsonl"
    events_path.write_text('{"event": "cur", "seq": 3}\n', encoding="utf-8")
    # 同一 inode（ローテーション跨ぎで同一ファイルが .1 にも見えた状況を模擬）
    os.link(events_path, tmp_path / "events.jsonl.1")
    # .2 が欠番で .3 が存在する状況
    (tmp_path / "events.jsonl.3").write_text('{"event": "older", "seq": 1}\n', encoding="utf-8")
    # 数値以外のサフィックスは無視されること
    (tmp_path / "events.jsonl.bak").write_text('{"event": "ignored", "seq": 99}\n', encoding="utf-8")

    items = list(read_jsonl_reverse_iter(str(events_path)))
    assert [item["seq"] for item in items] == [3, 1]


def test_load_jsonl_reverse_zero_and_negative_bounds(tmp_path):
    p = tmp_path / "events.jsonl"
    p.write_text('{"event": "a"}\n{"event": "b"}\n', encoding="utf-8")

    assert load_jsonl_reverse(str(p), limit=0) == []
    assert load_jsonl_reverse(str(p), limit=-3) == []
    assert load_jsonl_reverse(str(p), max_scan=0) == []
    assert load_jsonl_reverse(str(p), max_scan=-1) == []


def test_stats_normalizes_timezones_and_handles_naive_timestamps(tmp_path):
    from datetime import timedelta, timezone

    jst = timezone(timedelta(hours=9))
    reboots_path = tmp_path / "reboots.jsonl"
    entries = [
        # UTC 2026-06-19 16:00 == JST 2026-06-20 01:00 (today in JST!)
        {"timestamp": "2026-06-19T16:00:00Z"},
        # UTC 2026-06-19 14:59 == JST 2026-06-19 23:59 (yesterday in JST, still this month)
        {"timestamp": "2026-06-19T14:59:00+00:00"},
        # naive timestamp treated in target TZ (today)
        {"timestamp": "2026-06-20T10:00:00"},
        # UTC 2026-05-31 15:30 == JST 2026-06-01 00:30 (this month in JST!)
        {"timestamp": "2026-05-31T15:30:00+00:00"},
        # UTC 2026-05-31 14:00 == JST 2026-05-31 23:00 (previous month in JST)
        {"timestamp": "2026-05-31T14:00:00+00:00"},
    ]
    reboots_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    now_jst = datetime(2026, 6, 20, 12, 0, 0, tzinfo=jst)
    stats = get_reboot_stats(str(reboots_path), now=now_jst)
    assert stats == {"today": 2, "month": 4, "total": 5}


def test_get_daily_ping_stats_survives_single_clock_rewind_and_normalizes_tz(tmp_path):
    from datetime import timedelta, timezone

    jst = timezone(timedelta(hours=9))
    events_path = tmp_path / "events.jsonl"
    entries = [
        # 過去日 6 件（連続 5 件超過で break が効くこと）
        {"timestamp": "2026-06-19T01:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        {"timestamp": "2026-06-19T02:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        {"timestamp": "2026-06-19T03:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        {"timestamp": "2026-06-19T04:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        {"timestamp": "2026-06-19T05:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        {"timestamp": "2026-06-19T23:59:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        # 対象日（UTC 表記だが JST では 2026-06-20 00:30）
        {"timestamp": "2026-06-19T15:30:00Z", "event": "ping_cycle", "router_ok": False, "external_ok": True},
        # 単発の時刻逆行行（NTP 同期前の 1970-01-01）— ここで誤って break しないこと！
        {"timestamp": "1970-01-01T00:00:15+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False},
        # 対象日（JST）
        {"timestamp": "2026-06-20T09:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": False},
        # 未来日
        {"timestamp": "2026-06-21T00:01:00+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False},
    ]
    events_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    dt_jst = datetime(2026, 6, 20, 12, 0, 0, tzinfo=jst)
    stats = get_daily_ping_stats(str(events_path), dt_jst)
    assert stats == {"total_cycles": 2, "router_false": 1, "external_false": 1}


def test_reverse_iter_long_line_and_raw_filter_and_truncated_meta(tmp_path):
    from unittest.mock import patch

    assert DEFAULT_REVERSE_BUF_SIZE == 65536
    p = tmp_path / "events.jsonl"
    big_payload = "Z" * 200
    lines = [
        json.dumps({"event": "keep", "id": 1, "blob": big_payload}),
        json.dumps({"event": "ping_cycle", "id": 2}),
        json.dumps({"event": "keep", "id": 3}),
        json.dumps({"event": "ping_cycle", "id": 4}),
    ]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 小さな buf_size でも長大行を正確に逆順読込し、raw_filter で json.loads 前に除外できる
    decoded_calls = []
    real_loads = json.loads

    def counting_loads(s, *args, **kwargs):
        decoded_calls.append(s)
        return real_loads(s, *args, **kwargs)

    with patch("router_monitor.logging_utils.json.loads", side_effect=counting_loads):
        items = list(
            read_jsonl_reverse_iter(
                p,
                buf_size=32,
                raw_filter=lambda b: b'"keep"' in b,
            )
        )

    assert [it["id"] for it in items] == [3, 1]
    assert items[1]["blob"] == big_payload
    assert len(decoded_calls) == 2

    # load_jsonl_reverse_with_meta の truncated 判定
    all_entries, truncated_all = load_jsonl_reverse_with_meta(p, max_scan=10)
    assert len(all_entries) == 4
    assert truncated_all is False

    capped_entries, truncated_capped = load_jsonl_reverse_with_meta(p, max_scan=2)
    assert len(capped_entries) == 2
    assert truncated_capped is True

    limited_entries, truncated_limited = load_jsonl_reverse_with_meta(p, limit=2, max_scan=2)
    assert len(limited_entries) == 2
    assert truncated_limited is False


def test_state_events_dual_write_and_loader_fallback(tmp_path):
    import os
    import stat

    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"
    state_path = tmp_path / "state_events.jsonl"

    logger = JsonlLogger(
        events_path,
        reboots_path,
        state_events_path=state_path,
    )
    logger.log_event("ping_cycle", router_ok=True, external_ok=True)
    logger.log_event("router_down_confirmed", fail_count=3)
    logger.log_event("ping_cycle", router_ok=False, external_ok=False)
    logger.log_event("failure_session_closed", total_retries=1)

    assert state_path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600

    # state_events.jsonl には ping_cycle が書かれていないこと
    state_lines = [json.loads(line) for line in state_path.read_text(encoding="utf-8").splitlines()]
    assert [e["event"] for e in state_lines] == ["router_down_confirmed", "failure_session_closed"]

    # state_events_path が存在する場合はそちらから高速読み込み
    loaded, truncated = load_state_events_reverse(events_path, state_events_path=state_path, limit=10)
    assert [e["event"] for e in loaded] == ["failure_session_closed", "router_down_confirmed"]
    assert truncated is False

    # state_events_path 未作成（または空）の場合は events_path へフォールバック
    missing_state = tmp_path / "missing_state.jsonl"
    fallback_loaded, fallback_truncated = load_state_events_reverse(
        events_path,
        state_events_path=missing_state,
        limit=10,
    )
    assert [e["event"] for e in fallback_loaded] == ["failure_session_closed", "router_down_confirmed"]
    assert fallback_truncated is False


def test_get_daily_ping_stats_skips_out_of_range_rotated_files(tmp_path):
    from datetime import timedelta, timezone
    from unittest.mock import patch

    from router_monitor import stats as stats_mod

    jst = timezone(timedelta(hours=9))
    events_path = tmp_path / "events.jsonl"
    # events.jsonl は 6/22 のみ（対象 6/20 より未来 → スキップ対象）
    events_path.write_text(
        json.dumps({"timestamp": "2026-06-22T01:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True}) + "\n",
        encoding="utf-8",
    )
    # events.jsonl.1 は 6/20（対象日 → 走査対象）+ 非 ping_cycle 行あり
    (tmp_path / "events.jsonl.1").write_text(
        "\n".join([
            json.dumps({"timestamp": "2026-06-20T01:00:00+09:00", "event": "arp_diagnostic", "result": True}),
            json.dumps({"timestamp": "2026-06-20T02:00:00+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": True}),
            json.dumps({"timestamp": "2026-06-20T03:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True}),
        ]) + "\n",
        encoding="utf-8",
    )
    # events.jsonl.2 は 6/18 のみ（対象 6/20 より過去 → スキップ対象）
    (tmp_path / "events.jsonl.2").write_text(
        json.dumps({"timestamp": "2026-06-18T12:00:00+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False}) + "\n",
        encoding="utf-8",
    )

    scanned_files = []
    real_iter = stats_mod._iter_single_jsonl_reverse

    def tracking_iter(path, *args, **kwargs):
        scanned_files.append(path.name)
        return real_iter(path, *args, **kwargs)

    with patch("router_monitor.stats._iter_single_jsonl_reverse", side_effect=tracking_iter):
        res = get_daily_ping_stats(events_path, datetime(2026, 6, 20, 12, 0, tzinfo=jst))

    assert res == {"total_cycles": 2, "router_false": 1, "external_false": 0}
    assert scanned_files == ["events.jsonl.1"]


def test_get_latest_ping_status_alive_stale_and_empty(tmp_path):
    from datetime import timedelta, timezone

    jst = timezone(timedelta(hours=9))
    events_path = tmp_path / "events.jsonl"

    # ファイル不在時
    empty = get_latest_ping_status(events_path, interval_seconds=30)
    assert empty["alive"] is False
    assert empty["last_ping_at"] is None
    assert empty["age_seconds"] is None

    # 正常な ping_cycle + 後続の非 ping_cycle イベント
    lines = [
        json.dumps({
            "timestamp": "2026-06-20T12:00:00+09:00",
            "event": "ping_cycle",
            "router_ok": True,
            "external_ok": True,
            "router_ping_ms": 1.25,
            "external_ping_ms": 14.5,
            "router_state": "normal",
            "upstream_state": "up",
        }),
        json.dumps({"timestamp": "2026-06-20T12:00:10+09:00", "event": "arp_diagnostic", "result": True}),
    ]
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    fresh = get_latest_ping_status(
        events_path,
        interval_seconds=30,
        now=datetime(2026, 6, 20, 12, 0, 45, tzinfo=jst),
    )
    assert fresh["alive"] is True
    assert fresh["last_ping_at"] == "2026-06-20T12:00:00+09:00"
    assert fresh["age_seconds"] == 45.0
    assert fresh["router_state"] == "normal"
    assert fresh["upstream_state"] == "up"
    assert fresh["router_rtt_ms"] == 1.25
    assert fresh["external_rtt_ms"] == 14.5
    assert fresh["router_ok"] is True
    assert fresh["external_ok"] is True

    # interval*3 (=90s) を超えたら alive=False
    stale = get_latest_ping_status(
        events_path,
        interval_seconds=30,
        now=datetime(2026, 6, 20, 12, 2, 0, tzinfo=jst),
    )
    assert stale["alive"] is False
    assert stale["age_seconds"] == 120.0




