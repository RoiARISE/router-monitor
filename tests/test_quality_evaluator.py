from router_monitor.config import QualityThresholdsConfig
from router_monitor.probes.types import ProbeResult
from router_monitor.quality import QualityEvaluator, QualitySignals
from router_monitor.storage import SqliteStore


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _icmp(ptype: str, target: str, ok: bool = True, lat: float = 10.0, loss: float = 0.0, jit: float = 1.0):
    return ProbeResult(
        probe_type=ptype,
        target=target,
        ok=ok,
        latency_ms=lat if ok else None,
        loss_pct=loss if ok else 100.0,
        jitter_ms=jit if ok else None,
    )


def test_hysteresis_and_sqlite_incident_lifecycle(tmp_path):
    clk = FakeClock(1000.0)
    store = SqliteStore(tmp_path / "m.db")
    events = []
    notes = []
    thr = QualityThresholdsConfig(consecutive_alert=3, consecutive_recover=2, external_rtt_warn_ms=100.0)
    ev = QualityEvaluator(
        thr,
        store=store,
        logger=lambda e, **kw: events.append((e, kw)),
        notifier=lambda msg: notes.append(msg),
        clock=clk,
    )

    bad_v4 = [_icmp("icmp_v4", "1.1.1.1", ok=True, lat=120.0)]
    good_v4 = [_icmp("icmp_v4", "1.1.1.1", ok=True, lat=12.0)]

    # N-1 bad -> no alert yet
    s1 = ev.evaluate(bad_v4)
    clk.advance(30)
    s2 = ev.evaluate(bad_v4)
    assert isinstance(s1, QualitySignals)
    assert s2.ext_v4_ok is True and s2.any_active is False
    assert s2.rules["external_v4_quality"].consecutive_bad == 2
    assert store.get_open_incidents() == []
    assert notes == []

    # Nth bad -> opens incident, logs quality_degraded, sends alert
    clk.advance(30)
    s3 = ev.evaluate(bad_v4)
    assert s3.ext_v4_ok is False and s3.any_active is True
    assert s3.rules["external_v4_quality"].peak_value == 120.0
    open_inc = store.get_open_incidents()
    assert len(open_inc) == 1
    assert open_inc[0]["kind"] == "external_v4_quality"
    assert open_inc[0]["peak_value"] == 120.0
    assert events[-1][0] == "quality_degraded"
    assert len(notes) == 1

    # Peak worsens while active
    clk.advance(30)
    ev.evaluate([_icmp("icmp_v4", "1.1.1.1", ok=True, lat=250.0)])
    assert store.get_open_incidents()[0]["peak_value"] == 250.0

    # M-1 good -> still active
    clk.advance(30)
    s4 = ev.evaluate(good_v4)
    assert s4.ext_v4_ok is False and len(store.get_open_incidents()) == 1

    # Mth good -> resolves incident, logs quality_recovered, sends recovery
    clk.advance(30)
    s5 = ev.evaluate(good_v4)
    assert s5.ext_v4_ok is True and s5.any_active is False
    assert store.get_open_incidents() == []
    inc = store.get_incidents()[0]
    assert inc["resolved_at"] is not None
    assert inc["peak_value"] == 250.0
    assert events[-1][0] == "quality_recovered"
    assert events[-1][1]["duration_seconds"] == 90.0
    assert len(notes) == 2
    store.close()


def test_suppression_resets_pending_streaks_and_keeps_active_quiet(tmp_path):
    clk = FakeClock(500.0)
    store = SqliteStore(tmp_path / "m.db")
    notes = []
    thr = QualityThresholdsConfig(consecutive_alert=2, consecutive_recover=2, dns_warn_ms=200.0)
    ev = QualityEvaluator(thr, store=store, notifier=notes.append, clock=clk)

    # 1 bad dns_router (streak=1), then suppressed -> streak resets to 0
    ev.evaluate([ProbeResult(probe_type="dns_router", target="192.168.0.1", ok=False, error="timeout")])
    s_sup = ev.evaluate(
        [ProbeResult(probe_type="dns_router", target="192.168.0.1", ok=False, error="timeout")],
        suppress=True,
    )
    assert s_sup.suppressed is True
    assert s_sup.rules["dns_router_fail"].consecutive_bad == 0
    assert notes == []

    # After suppression ends, needs full consecutive_alert=2 again
    s1 = ev.evaluate([ProbeResult(probe_type="dns_router", target="192.168.0.1", ok=False)])
    assert s1.router_dns_ok is True
    s2 = ev.evaluate([ProbeResult(probe_type="dns_router", target="192.168.0.1", ok=False)])
    assert s2.router_dns_ok is False
    assert len(notes) == 1

    # Active incident stays quiet while suppressed
    s3 = ev.evaluate(
        [ProbeResult(probe_type="dns_router", target="192.168.0.1", ok=True, latency_ms=10.0)],
        suppress=True,
    )
    assert s3.router_dns_ok is False
    assert len(notes) == 1
    assert len(store.get_open_incidents()) == 1
    store.close()


def test_ipv4_and_ipv6_only_split_and_partial_batch_isolation():
    thr = QualityThresholdsConfig(consecutive_alert=1, consecutive_recover=1)
    ev = QualityEvaluator(thr)

    # IPv4 down, IPv6 ok -> ipv4_only_down active, ipv6_only_down inactive
    s1 = ev.evaluate([
        _icmp("icmp_v4", "1.1.1.1", ok=False),
        _icmp("icmp_v6", "2606:4700:4700::1111", ok=True, lat=15.0),
    ])
    assert s1.rules["ipv4_only_down"].active is True
    assert s1.rules["ipv6_only_down"].active is False
    assert s1.ext_v4_ok is False
    assert s1.ext_v6_ok is True

    # DNS-only tick must NOT clear ipv4_only_down
    s2 = ev.evaluate([
        ProbeResult(probe_type="dns_router", target="192.168.0.1", ok=True, latency_ms=5.0),
        ProbeResult(probe_type="dns_ext", target="1.1.1.1", ok=True, latency_ms=15.0),
    ])
    assert s2.rules["ipv4_only_down"].active is True
    assert s2.router_dns_ok is True

    # Now IPv4 recovers, IPv6 goes down -> ipv6_only_down active
    s3 = ev.evaluate([
        _icmp("icmp_v4", "1.1.1.1", ok=True, lat=15.0),
        _icmp("icmp_v6", "2606:4700:4700::1111", ok=False),
    ])
    assert s3.rules["ipv4_only_down"].active is False
    assert s3.rules["ipv6_only_down"].active is True
    assert s3.ext_v4_ok is True
    assert s3.ext_v6_ok is False


def test_dns_router_vs_ext_and_http_rules():
    thr = QualityThresholdsConfig(consecutive_alert=1, consecutive_recover=1, dns_warn_ms=200.0, http_warn_ms=500.0)
    ev = QualityEvaluator(thr)

    # Router DNS fails, one ext DNS succeeds -> only dns_router_fail active
    s1 = ev.evaluate([
        ProbeResult(probe_type="dns_router", target="192.168.0.1", ok=False, error="timeout"),
        ProbeResult(probe_type="dns_ext", target="1.1.1.1", ok=False, error="timeout"),
        ProbeResult(probe_type="dns_ext", target="8.8.8.8", ok=True, latency_ms=20.0),
        ProbeResult(probe_type="http", target="CF", ok=True, latency_ms=600.0),
    ])
    assert s1.router_dns_ok is False
    assert s1.rules["dns_ext_fail"].active is False
    assert s1.http_ok is False  # latency >= http_warn_ms (500)


def test_fail_safe_callbacks_and_from_config(tmp_path):
    from router_monitor.config import load_config

    cfg_p = tmp_path / "config.yaml"
    env_p = tmp_path / ".env"
    cfg_p.write_text(
        """
ping_targets:
  router_lan_ip: "192.168.0.1"
  external: ["1.1.1.1"]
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
  entity_id: "switch.plug"
  request_timeout_seconds: 10
  retries: 3
  retry_interval_seconds: 5
notify:
  discord_enabled: false
  misskey_enabled: false
logging:
  events_path: "data/events.jsonl"
  reboots_path: "data/reboots.jsonl"
quality_monitor:
  thresholds:
    consecutive_alert: 1
""",
        encoding="utf-8",
    )
    env_p.write_text("HA_TOKEN=tok\n", encoding="utf-8")
    cfg = load_config(str(cfg_p), str(env_p))

    class BrokenStore:
        def open_incident(self, **kw):
            raise RuntimeError("db down")

        def update_incident_peak(self, *a, **kw):
            raise RuntimeError("db down")

        def resolve_incident(self, *a, **kw):
            raise RuntimeError("db down")

    def bad_logger(*a, **kw):
        raise RuntimeError("log down")

    def bad_notifier(*a, **kw):
        raise RuntimeError("notify down")

    ev = QualityEvaluator.from_config(
        cfg,
        store=BrokenStore(),  # type: ignore[arg-type]
        logger=bad_logger,
        notifier=bad_notifier,
    )
    sig = ev.evaluate([_icmp("icmp_router", "192.168.0.1", ok=True, lat=50.0)])
    assert sig.rules["router_lan_quality"].active is True


def test_resolved_incident_preserves_degraded_summary_and_avoids_loss_peak_pollution(tmp_path):
    clk = FakeClock(1000.0)
    store = SqliteStore(tmp_path / "m.db")
    thr = QualityThresholdsConfig(consecutive_alert=1, consecutive_recover=1, external_rtt_warn_ms=100.0)
    ev = QualityEvaluator(thr, store=store, clock=clk)

    # All-down ICMP has no latency_ms -> peak_value must remain None (not 100.0% loss)
    ev.evaluate([_icmp("icmp_v4", "1.1.1.1", ok=False)])
    inc_open = store.get_open_incidents()[0]
    assert inc_open["peak_value"] is None
    assert "不通" in inc_open["summary"]

    clk.advance(60.0)
    ev.evaluate([_icmp("icmp_v4", "1.1.1.1", ok=True, lat=12.0)])
    inc_closed = store.get_incidents()[0]
    assert inc_closed["peak_value"] is None
    assert "1.1.1.1: 不通" in inc_closed["summary"]
    assert "復旧 (継続 60秒)" in inc_closed["summary"]
    store.close()


def test_ipv4_only_down_suppresses_duplicate_external_v4_on_degrade_and_recover():
    clk = FakeClock(2000.0)
    notes = []
    thr = QualityThresholdsConfig(consecutive_alert=1, consecutive_recover=1)
    ev = QualityEvaluator(thr, notifier=notes.append, clock=clk)

    ev.evaluate([
        _icmp("icmp_v4", "1.1.1.1", ok=False),
        _icmp("icmp_v6", "2606:4700:4700::1111", ok=True, lat=10.0),
    ])
    assert len(notes) == 1
    assert "IPv4 のみ通信不能" in notes[0]

    clk.advance(90.0)
    ev.evaluate([
        _icmp("icmp_v4", "1.1.1.1", ok=True, lat=10.0),
        _icmp("icmp_v6", "2606:4700:4700::1111", ok=True, lat=10.0),
    ])
    assert len(notes) == 2
    assert "IPv4 のみ通信不能" in notes[1]


def test_quality_evaluator_ignores_probe_error_results():
    """Muse P2-1: probe_error=True のローカル実行失敗は品質悪化カウントに含めないこと。"""
    from router_monitor.config import QualityThresholdsConfig
    from router_monitor.probes import ProbeResult
    from router_monitor.quality import QualityEvaluator

    notified = []
    ev = QualityEvaluator(
        QualityThresholdsConfig(consecutive_alert=2, consecutive_recover=2),
        notifier=notified.append,
    )
    err_sample = ProbeResult(
        probe_type="icmp_v4",
        target="1.1.1.1",
        ok=False,
        loss_pct=100.0,
        error="ping not found",
        probe_error=True,
    )
    for _ in range(5):
        ev.evaluate([err_sample])
    assert notified == []
