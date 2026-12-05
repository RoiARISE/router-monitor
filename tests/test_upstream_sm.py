from router_monitor.state_machines.upstream_sm import UpstreamState, UpstreamStateMachine


def test_stays_normal_when_everything_ok():
    sm = UpstreamStateMachine(fail_threshold=6)
    for _ in range(10):
        sm.tick(router_ok=True, external_ok=True)
    assert sm.state == UpstreamState.NORMAL


def test_stays_normal_under_threshold():
    sm = UpstreamStateMachine(fail_threshold=6)
    for _ in range(5):
        sm.tick(router_ok=True, external_ok=False)
    assert sm.state == UpstreamState.NORMAL


def test_enters_down_at_threshold():
    sm = UpstreamStateMachine(fail_threshold=6)
    for _ in range(6):
        sm.tick(router_ok=True, external_ok=False)
    assert sm.state == UpstreamState.DOWN


def test_recovers_to_normal():
    sm = UpstreamStateMachine(fail_threshold=6)
    for _ in range(6):
        sm.tick(router_ok=True, external_ok=False)
    assert sm.state == UpstreamState.DOWN

    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == UpstreamState.NORMAL
    assert sm.fail_count == 0


def test_notification_fires_only_once_while_down():
    notified = []
    sm = UpstreamStateMachine(fail_threshold=3, notifier=lambda msg: notified.append(msg))
    for _ in range(3):
        sm.tick(router_ok=True, external_ok=False)
    assert len(notified) == 1

    for _ in range(5):
        sm.tick(router_ok=True, external_ok=False)
    assert len(notified) == 1  # still just one, no spam


def test_router_down_case_is_ignored_by_upstream_sm():
    # not router_ok, regardless of external -> upstream machine treats as
    # "not our problem", since this is purely router-side fail count,
    # and resets its own counter (it's not tracking router failures)
    sm = UpstreamStateMachine(fail_threshold=3)
    for _ in range(10):
        sm.tick(router_ok=False, external_ok=False)
    assert sm.state == UpstreamState.NORMAL


def test_total_blackout_does_not_send_recovery_notification():
    """上流障害（UPSTREAM_DOWN）発生中にルーターも落ちて全断になった場合、
    『復旧しました』と誤通知されないこと。"""
    notified = []
    sm = UpstreamStateMachine(fail_threshold=2, notifier=lambda msg: notified.append(msg))
    sm.tick(router_ok=True, external_ok=False)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == UpstreamState.DOWN
    assert len(notified) == 1
    assert "不通" in notified[0]

    # 全断（ルーターも落ちた）
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == UpstreamState.NORMAL
    # 「復旧」通知は送られていないこと
    assert not any("復旧" in msg for msg in notified)


def test_notification_mentions_reboot_when_configured():
    notified = []
    sm = UpstreamStateMachine(
        fail_threshold=2,
        upstream_reboot_after_seconds=600,
        notifier=lambda msg: notified.append(msg),
    )
    sm.tick(router_ok=True, external_ok=False)
    sm.tick(router_ok=True, external_ok=False)
    assert len(notified) == 1
    assert "再起動を試行します" in notified[0]
    assert "10分後" in notified[0]


def test_notification_uses_limited_wait_when_nm_connectivity_is_limited():
    """H-19: nm_connectivity='limited' かつ upstream_reboot_after_seconds_limited 設定時は
    短縮待機時間（分）を正確に表示すること。"""
    notified = []
    sm = UpstreamStateMachine(
        fail_threshold=2,
        upstream_reboot_after_seconds=600,
        upstream_reboot_after_seconds_limited=180,
        notifier=lambda msg: notified.append(msg),
    )
    sm.tick(router_ok=True, external_ok=False, nm_connectivity="limited")
    sm.tick(router_ok=True, external_ok=False, nm_connectivity="limited")
    assert len(notified) == 1
    assert "約3分後" in notified[0]


def test_notification_uses_normal_wait_when_nm_connectivity_not_limited():
    notified = []
    sm = UpstreamStateMachine(
        fail_threshold=2,
        upstream_reboot_after_seconds=600,
        upstream_reboot_after_seconds_limited=180,
        notifier=lambda msg: notified.append(msg),
    )
    sm.tick(router_ok=True, external_ok=False, nm_connectivity="none")
    sm.tick(router_ok=True, external_ok=False, nm_connectivity="none")
    assert len(notified) == 1
    assert "約10分後" in notified[0]


# -- Phase 5B: 閾値一元化・プレゼンタ・from_config ---------------------------

def test_effective_upstream_reboot_after_single_source_of_truth():
    from router_monitor.state_machines.upstream_sm import effective_upstream_reboot_after

    assert effective_upstream_reboot_after(0, 180, True) == 0
    assert effective_upstream_reboot_after(-10, 180, True) == 0
    assert effective_upstream_reboot_after(600, 180, False) == 600
    assert effective_upstream_reboot_after(600, 180, True) == 180
    assert effective_upstream_reboot_after(600, 0, True) == 600
    assert effective_upstream_reboot_after(600, None, True) == 600


def test_upstream_presenter_and_from_config(tmp_path):
    from router_monitor.config import (
        ArpConfig,
        Config,
        HomeAssistantConfig,
        LoggingConfig,
        NotifyConfig,
        PingTargets,
        PowerCycle,
        Thresholds,
    )
    from router_monitor.state_machines.presenter import (
        format_upstream_down,
        format_upstream_recovered,
    )

    assert "約3分後" in format_upstream_down(180)
    assert "再起動は行いません" in format_upstream_down(0)
    assert "上流回線が復旧" in format_upstream_recovered()

    cfg = Config(
        ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1"]),
        thresholds=Thresholds(
            fail_threshold=4,
            cooldown_seconds=60,
            reboot_lock_seconds=300,
            max_retry=3,
            verify_success_required=3,
            upstream_reboot_after_seconds=600,
            upstream_reboot_after_seconds_limited=180,
        ),
        interval_seconds=30,
        power_cycle=PowerCycle(off_duration_seconds=30),
        home_assistant=HomeAssistantConfig(
            base_url="http://localhost:8123",
            entity_id="switch.test",
            request_timeout_seconds=10,
            retries=1,
            retry_interval_seconds=1,
            token="dummy",
        ),
        notify=NotifyConfig(discord_enabled=False, misskey_enabled=False),
        logging=LoggingConfig(
            events_path=str(tmp_path / "events.jsonl"),
            reboots_path=str(tmp_path / "reboots.jsonl"),
        ),
        arp=ArpConfig(enabled=False),
    )

    sm = UpstreamStateMachine.from_config(cfg)
    assert sm.fail_threshold == 4
    assert sm.upstream_reboot_after_seconds == 600
    assert sm.upstream_reboot_after_seconds_limited == 180




