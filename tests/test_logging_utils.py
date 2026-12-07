import json
import logging
from pathlib import Path
from unittest.mock import patch

from router_monitor.logging_utils import (
    DEFAULT_REVERSE_BUF_SIZE,
    JsonlLogger,
    load_jsonl_reverse_with_meta,
    load_reboots,
    load_state_events_reverse,
    noop_event_logger,
    read_jsonl_reverse_iter,
)


def test_noop_event_logger_accepts_arbitrary_kwargs_and_returns_none():
    assert noop_event_logger("ping_cycle") is None
    assert noop_event_logger("router_down_confirmed", fail_count=3, extra={"k": "v"}) is None


def test_jsonl_logger_as_logger_fn_and_state_events_mirroring(tmp_path):
    assert DEFAULT_REVERSE_BUF_SIZE == 65536
    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"
    state_path = tmp_path / "state_events.jsonl"

    jlog = JsonlLogger(events_path, reboots_path, state_events_path=state_path)
    fn = jlog.as_logger_fn()
    fn("ping_cycle", router_ok=True, external_ok=True)
    fn("monitor_started")

    all_entries, truncated = load_jsonl_reverse_with_meta(events_path, limit=10)
    assert [e["event"] for e in all_entries] == ["monitor_started", "ping_cycle"]
    assert truncated is False

    state_entries, state_truncated = load_state_events_reverse(
        events_path,
        state_events_path=state_path,
        limit=10,
    )
    assert [e["event"] for e in state_entries] == ["monitor_started"]
    assert state_truncated is False

    # JSONL 形式が破損していないこと
    lines = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2


def test_corrupt_jsonl_lines_log_aggregated_warning_and_mkdir_warning(tmp_path, caplog):
    p = tmp_path / "events.jsonl"
    p.write_text(
        '{"event": "ok1"}\n{broken1\n{broken2\n{"event": "ok2"}\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="router_monitor.logging_utils"):
        items = list(read_jsonl_reverse_iter(p))

    assert [e["event"] for e in items] == ["ok2", "ok1"]
    corrupt_warnings = [r for r in caplog.records if "破損した JSONL 行" in r.message]
    assert len(corrupt_warnings) == 1
    assert "2 件" in corrupt_warnings[0].message

    # parent.mkdir 失敗時もサイレント無視せず警告ログを出す
    caplog.clear()
    with patch.object(Path, "mkdir", side_effect=PermissionError("denied")):
        with caplog.at_level(logging.WARNING, logger="router_monitor.logging_utils"):
            JsonlLogger(tmp_path / "e.jsonl", tmp_path / "r.jsonl")
    assert any("ログディレクトリの作成に失敗" in r.message for r in caplog.records)


def test_reboots_rotation_and_load_reboots_transparent_reading(tmp_path):
    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"

    jlog = JsonlLogger(
        events_path,
        reboots_path,
        reboots_max_bytes=180,
        reboots_backup_count=2,
    )
    for i in range(12):
        jlog.log_reboot(seq=i)

    assert reboots_path.exists()
    assert (tmp_path / "reboots.jsonl.1").exists()
    assert (tmp_path / "reboots.jsonl.2").exists()
    assert not (tmp_path / "reboots.jsonl.3").exists()

    loaded = load_reboots(reboots_path)
    seqs = [e["seq"] for e in loaded]
    assert seqs[0] == 11
    assert seqs == sorted(seqs, reverse=True)
    assert len(seqs) >= 4


def test_in_memory_size_tracking_reduces_stat_calls_and_handles_external_replace(tmp_path):
    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"

    jlog = JsonlLogger(events_path, reboots_path, max_bytes=10000, backup_count=2)
    stat_calls = []
    real_stat = Path.stat

    def counting_stat(self, *args, **kwargs):
        if self == events_path:
            stat_calls.append(self)
        return real_stat(self, *args, **kwargs)

    with patch.object(Path, "stat", autospec=True, side_effect=counting_stat):
        # 1 回目は未追跡なので 1 回だけ stat()、2〜6 回目はメモリ追跡で stat() ゼロ
        for i in range(6):
            jlog.log_event("ping_cycle", seq=i)

    assert len(stat_calls) == 1
    assert jlog._tracked_sizes[events_path] == events_path.stat().st_size

    # 外部からファイルを小さく置換（切り詰め）された場合でも不要なローテーションをしないこと
    jlog_small = JsonlLogger(events_path, reboots_path, max_bytes=200, backup_count=2)
    jlog_small._tracked_sizes[events_path] = 500
    events_path.write_text('{"event": "tiny"}\n', encoding="utf-8")
    jlog_small.log_event("after_truncate")
    assert not (tmp_path / "events.jsonl.1").exists()
    assert jlog_small._tracked_sizes[events_path] == events_path.stat().st_size


def test_file_lock_uses_nofollow_and_logs_warning_on_oserror(tmp_path, caplog):
    import os

    events_path = tmp_path / "events.jsonl"
    reboots_path = tmp_path / "reboots.jsonl"
    jlog = JsonlLogger(events_path, reboots_path)

    captured_flags = []
    real_open = os.open

    def spy_open(path, flags, *args, **kwargs):
        if str(path).endswith(".lock"):
            captured_flags.append(flags)
        return real_open(path, flags, *args, **kwargs)

    with patch("router_monitor.logging_utils.os.open", side_effect=spy_open):
        jlog.log_event("ping_cycle")

    if os.name == "posix" and hasattr(os, "O_NOFOLLOW"):
        assert captured_flags
        assert all(f & os.O_NOFOLLOW for f in captured_flags)

    caplog.clear()
    with (
        patch("router_monitor.logging_utils.os.open", side_effect=PermissionError("lock denied")),
        caplog.at_level(logging.WARNING, logger="router_monitor.logging_utils"),
    ):
        with jlog._file_lock(events_path):
            pass

    if os.name == "posix":
        assert any("ファイルロックの取得に失敗" in r.message for r in caplog.records)


