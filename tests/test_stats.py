from datetime import datetime, timedelta, timezone

from router_monitor.stats import (
    DEFAULT_MAX_EVENTS_SCAN,
    DEFAULT_MIN_DAILY_MAX_SCAN,
    STABILITY_GOOD_THRESHOLD,
    STABILITY_WARN_THRESHOLD,
    calc_daily_max_scan,
    calc_success_rate,
    evaluate_stability,
    format_daily_stability_message,
)


def test_stats_shared_constants():
    assert STABILITY_GOOD_THRESHOLD == 99.5
    assert STABILITY_WARN_THRESHOLD == 95.0
    assert DEFAULT_MAX_EVENTS_SCAN == 50000
    assert DEFAULT_MIN_DAILY_MAX_SCAN == 20000


def test_calc_success_rate_bounds_and_zero_cycles():
    assert calc_success_rate(0, 0) is None
    assert calc_success_rate(-5, 1) is None
    assert calc_success_rate(100, 0) == 100.0
    assert calc_success_rate(200, 1) == 99.5
    assert calc_success_rate(100, 5) == 95.0
    assert calc_success_rate(10, 20) == 0.0
    assert calc_success_rate(10, -2) == 100.0


def test_evaluate_stability_levels_and_reboot_count():
    # 記録なし
    assert evaluate_stability(None, 10) == ("none", "監視記録なし")
    assert evaluate_stability(100.0, 0) == ("none", "監視記録なし")

    # 安定 (>= 99.5 かつ再起動 0)
    assert evaluate_stability(100.0, 100) == ("good", "安定")
    assert evaluate_stability(STABILITY_GOOD_THRESHOLD, 200) == ("good", "安定")

    # 境界未満または再起動あり -> warn
    assert evaluate_stability(99.4, 200) == ("warn", "不安定あり")
    assert evaluate_stability(STABILITY_WARN_THRESHOLD, 100) == ("warn", "不安定あり")
    assert evaluate_stability(100.0, 100, reboot_count=1) == ("warn", "不安定あり")

    # 95.0% 未満 -> bad
    assert evaluate_stability(94.9, 100) == ("bad", "不安定")
    assert evaluate_stability(0.0, 10, reboot_count=2) == ("bad", "不安定")


def test_calc_daily_max_scan_scales_with_interval():
    assert calc_daily_max_scan(30) == 20000
    assert calc_daily_max_scan(60) == 20000
    assert calc_daily_max_scan(5) == int(86400 / 5) * 2 + 1000
    assert calc_daily_max_scan(1) == 86400 * 2 + 1000
    # 0 以下でも ZeroDivisionError を起こさず 1 秒相当へクランプ
    assert calc_daily_max_scan(0) == 86400 * 2 + 1000
    assert calc_daily_max_scan(-10) == 86400 * 2 + 1000


def test_format_daily_stability_message_remains_compatible():
    jst = timezone(timedelta(hours=9))
    dt = datetime(2026, 6, 20, 12, 0, tzinfo=jst)
    ok_msg = format_daily_stability_message(
        {"total_cycles": 10, "router_false": 0, "external_false": 0},
        dt,
        reboot_count=0,
    )
    assert "安定" in ok_msg
    warn_msg = format_daily_stability_message(
        {"total_cycles": 10, "router_false": 1, "external_false": 0},
        dt,
        reboot_count=1,
    )
    assert "不安定あり" in warn_msg
    assert "ルーター再起動: 1回" in warn_msg


def test_get_daily_ping_stats_fast_path_from_state_events_and_fallback(tmp_path):
    import json
    from datetime import date as ddate
    from unittest.mock import patch

    from router_monitor.stats import get_daily_ping_stats

    jst = timezone(timedelta(hours=9))
    events_path = tmp_path / "events.jsonl"
    state_path = tmp_path / "state_events.jsonl"

    # events.jsonl にはフォールバック検証用のレコードを配置
    events_path.write_text(
        "\n".join([
            json.dumps({
                "timestamp": "2026-06-18T10:00:00+09:00",
                "event": "ping_cycle",
                "router_ok": False,
                "external_ok": True,
            }),
            json.dumps({
                "timestamp": "2026-06-20T10:00:00+09:00",
                "event": "ping_cycle",
                "router_ok": True,
                "external_ok": False,
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    state_path.write_text(
        "\n".join([
            # 標準形式（main.py 出力: date / router_false / external_false）
            json.dumps({
                "timestamp": "2026-06-20T08:00:00+09:00",
                "event": "daily_stability_report",
                "date": "2026-06-19",
                "total_cycles": 2880,
                "router_false": 3,
                "external_false": 5,
            }),
            # 拡張レポート形式（report_date / router_ok / router_fail / external_ok / external_fail）
            json.dumps({
                "timestamp": "2026-06-18T08:00:00+09:00",
                "event": "daily_stability_report",
                "report_date": "2026-06-17",
                "total_cycles": 1000,
                "router_ok": 998,
                "router_fail": 2,
                "external_ok": 990,
                "external_fail": 10,
            }),
            # キー不足の不完全レコード（2026-06-18 → events.jsonl へフォールバックすべき）
            json.dumps({
                "timestamp": "2026-06-19T08:00:00+09:00",
                "event": "daily_stability_report",
                "report_date": "2026-06-18",
                "total_cycles": 100,
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    # 過去日 (2026-06-19): events.jsonl を一切走査せずに高速返却
    with patch("router_monitor.stats._iter_single_jsonl_reverse", side_effect=AssertionError("should not scan events")):
        res_19 = get_daily_ping_stats(
            events_path,
            datetime(2026, 6, 19, 12, 0, tzinfo=jst),
            today=ddate(2026, 6, 20),
        )
        assert res_19 == {"total_cycles": 2880, "router_false": 3, "external_false": 5}

        # 拡張キー形式 (2026-06-17) も events.jsonl を走査せず高速返却
        res_17 = get_daily_ping_stats(
            events_path,
            "2026-06-17",
            state_events_path=state_path,
            today=ddate(2026, 6, 20),
        )
        assert res_17 == {"total_cycles": 1000, "router_false": 2, "external_false": 10}

    # キー不足 (2026-06-18): events.jsonl の走査へ安全にフォールバック
    res_18 = get_daily_ping_stats(
        events_path,
        datetime(2026, 6, 18, 12, 0, tzinfo=jst),
        today=ddate(2026, 6, 20),
    )
    assert res_18 == {"total_cycles": 1, "router_false": 1, "external_false": 0}

    # 当日 (2026-06-20): daily_stability_report ではなく live の events.jsonl を集計
    res_today = get_daily_ping_stats(
        events_path,
        datetime(2026, 6, 20, 12, 0, tzinfo=jst),
        today=ddate(2026, 6, 20),
    )
    assert res_today == {"total_cycles": 1, "router_false": 0, "external_false": 1}


def test_get_daily_quality_stats_missing_db_returns_empty(tmp_path):
    from router_monitor.stats import get_daily_quality_stats

    assert get_daily_quality_stats(tmp_path / "nonexistent.db", "2026-06-20") == {}


def test_get_daily_quality_stats_and_format_message(tmp_path):
    from datetime import timezone

    from router_monitor.stats import format_daily_stability_message, get_daily_quality_stats
    from router_monitor.storage import SqliteStore

    jst = timezone(timedelta(hours=9))
    target_dt = datetime(2026, 6, 20, 12, 0, tzinfo=jst)
    ts_in_day = datetime(2026, 6, 20, 10, 0, tzinfo=jst).timestamp()
    ts_prev_day = datetime(2026, 6, 19, 23, 0, tzinfo=jst).timestamp()

    db_path = tmp_path / "monitor.db"
    with SqliteStore(db_path) as store:
        store.insert_probe_samples(
            [
                {"ts": ts_in_day, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": 1, "latency_ms": 10.0, "loss_pct": 0.0, "jitter_ms": 1.0},
                {"ts": ts_in_day + 1, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": 1, "latency_ms": 20.0, "loss_pct": 10.0, "jitter_ms": 3.0},
                {"ts": ts_in_day, "probe_type": "icmp_v6", "target": "2606:4700:4700::1111", "ok": 1, "latency_ms": 12.0, "loss_pct": 0.0, "jitter_ms": 0.5},
                {"ts": ts_in_day, "probe_type": "dns_router", "target": "192.168.0.1", "ok": 1, "latency_ms": 3.0},
                {"ts": ts_in_day, "probe_type": "dns_ext", "target": "1.1.1.1", "ok": 0, "latency_ms": None},
                {"ts": ts_in_day, "probe_type": "http", "target": "Cloudflare", "ok": 1, "latency_ms": 50.0, "status_code": 200},
                {"ts": ts_prev_day, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": 1, "latency_ms": 99.0},
            ]
        )
        store.open_incident("high_latency", "1.1.1.1", "warn", started_at=ts_in_day, peak_value=150.0, summary="slow")
        # Initial WAN IP (previous_ip=None) should NOT count as a change
        store.record_wan_ip(4, "203.0.113.1", ts=ts_in_day - 60)
        # Actual WAN IP change
        store.record_wan_ip(4, "203.0.113.2", ts=ts_in_day + 60)

    qstats = get_daily_quality_stats(db_path, target_dt)
    assert qstats["has_data"] is True
    assert qstats["icmp_v4"]["samples"] == 2
    assert qstats["icmp_v4"]["avg_rtt_ms"] == 15.0
    assert qstats["icmp_v4"]["p95_rtt_ms"] == 20.0
    assert qstats["icmp_v4"]["avg_loss_pct"] == 5.0
    assert qstats["icmp_v6"]["samples"] == 1
    assert qstats["dns_router"] == {"samples": 1, "fail_count": 0, "avg_ms": 3.0}
    assert qstats["dns_ext"] == {"samples": 1, "fail_count": 1, "avg_ms": None}
    assert qstats["http"] == {"samples": 1, "fail_count": 0, "avg_ms": 50.0}
    assert qstats["quality_incidents"] == 1
    assert len(qstats["wan_ip_changes"]) == 1
    assert qstats["wan_ip_changes"][0]["previous_ip"] == "203.0.113.1"
    assert qstats["wan_ip_changes"][0]["ip_address"] == "203.0.113.2"

    ping_stats = {"total_cycles": 100, "router_false": 0, "external_false": 0}
    base_msg = format_daily_stability_message(ping_stats, target_dt)
    assert format_daily_stability_message(ping_stats, target_dt, quality_stats={"has_data": False}) == base_msg

    full_msg = format_daily_stability_message(ping_stats, target_dt, quality_stats=qstats)
    assert full_msg.startswith(base_msg + "\n")
    assert "IPv4品質:" in full_msg
    assert "IPv6品質:" in full_msg
    assert "DNS:" in full_msg
    assert "HTTP:" in full_msg
    assert "品質インシデント: 1件" in full_msg
    assert "203.0.113.1→203.0.113.2" in full_msg

