from router_monitor.state_machines.router_sm import RouterState, RouterStateMachine


class FakeClock:
    """Manually-advanceable clock for deterministic tests."""

    def __init__(self, start: float = 0.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeRelay:
    def __init__(self, fail_n_times: int = 0):
        self.fail_n_times = fail_n_times
        self.calls = 0

    def power_cycle(self, off_duration: int) -> None:
        self.calls += 1
        if self.calls <= self.fail_n_times:
            raise RuntimeError("simulated relay failure")


def make_sm(relay=None, clock=None, **overrides):
    clock = clock or FakeClock()
    defaults = dict(
        fail_threshold=6,
        cooldown_seconds=90,
        reboot_lock_seconds=300,
        max_retry=3,
        verify_success_required=3,
        failed_resume_seconds=300,
        off_duration_seconds=30,
        relay=relay or FakeRelay(),
        clock=clock,
    )
    defaults.update(overrides)
    return RouterStateMachine(**defaults), clock


def run_failures(sm, n):
    for _ in range(n):
        sm.tick(router_ok=False, external_ok=False)


def test_stays_normal_under_threshold():
    sm, _ = make_sm()
    run_failures(sm, 5)  # threshold is 6
    assert sm.state == RouterState.NORMAL


def test_enters_down_at_threshold():
    sm, _ = make_sm()
    run_failures(sm, 6)
    assert sm.state == RouterState.DOWN


def test_single_success_resets_fail_count():
    sm, _ = make_sm()
    run_failures(sm, 5)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.fail_count == 0
    run_failures(sm, 5)
    assert sm.state == RouterState.NORMAL  # still under threshold


def test_full_recovery_cycle():
    sm, clock = make_sm()
    run_failures(sm, 6)
    assert sm.state == RouterState.DOWN

    sm.tick(router_ok=False, external_ok=False)  # triggers power cycle request
    assert sm.state == RouterState.POWER_CYCLE_REQUEST

    ok = sm.perform_power_cycle()
    assert ok is True
    assert sm.state == RouterState.POWER_CYCLE_WAIT
    assert sm.retry_count == 1

    # before cooldown elapses, stay in WAIT
    clock.advance(50)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.POWER_CYCLE_WAIT

    # after cooldown elapses, move to VERIFYING
    clock.advance(50)  # total 100s > 90s cooldown
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING

    # need 3 consecutive successes once inside VERIFYING
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL
    assert sm.retry_count == 0  # session closed, reset


def test_verifying_resets_on_failure_does_not_fall_back_to_down():
    sm, clock = make_sm()
    run_failures(sm, 6)
    sm.tick(router_ok=False, external_ok=False)
    sm.perform_power_cycle()
    clock.advance(100)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING

    sm.tick(router_ok=True, external_ok=True)  # 1/3
    sm.tick(router_ok=False, external_ok=False)  # single bad tick: reset count, but stay in VERIFYING
    assert sm.state == RouterState.VERIFYING
    assert sm.verify_success_count == 0

    sm.tick(router_ok=True, external_ok=True)
    sm.tick(router_ok=True, external_ok=True)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL


def test_verifying_returns_to_down_after_sustained_failure():
    """Regression test for the real-world bug: router cooled down,
    entered VERIFYING, but never actually came back. Without a timeout,
    the state machine would stay in VERIFYING forever and never attempt
    another power cycle."""
    sm, clock = make_sm(fail_threshold=6)
    run_failures(sm, 6)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST
    sm.perform_power_cycle()
    assert sm.retry_count == 1

    clock.advance(100)  # past cooldown
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.VERIFYING  # entered_verifying happens regardless of ping result

    # keep failing inside VERIFYING for fail_threshold consecutive ticks
    for _ in range(sm.fail_threshold - 1):
        sm.tick(router_ok=False, external_ok=False)
        assert sm.state == RouterState.VERIFYING  # not yet

    sm.tick(router_ok=False, external_ok=False)  # this is the 6th consecutive failure
    assert sm.state == RouterState.DOWN
    assert sm.verify_fail_count == 0  # reset on transition

    # and the normal DOWN handling machinery takes over from here:
    # reboot lock is still active (only 100s since last reboot, lock is 300s)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.DOWN  # waiting on lock, not stuck silently

    clock.advance(250)  # past the reboot lock now
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST
    ok = sm.perform_power_cycle()
    assert ok is True
    assert sm.retry_count == 2  # second power cycle attempt, same failure session


def test_verifying_single_failure_does_not_count_toward_timeout_after_success():
    """A single bad tick should not silently accumulate toward the
    sustained-failure timeout if successes are interleaved."""
    sm, clock = make_sm(fail_threshold=6, verify_success_required=3)
    run_failures(sm, 6)
    sm.tick(router_ok=False, external_ok=False)
    sm.perform_power_cycle()
    clock.advance(100)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING

    # alternate fail/success repeatedly - should never accumulate to
    # fail_threshold consecutive failures, so VERIFYING must not time out
    for _ in range(10):
        sm.tick(router_ok=False, external_ok=False)
        assert sm.state == RouterState.VERIFYING
        sm.tick(router_ok=True, external_ok=True)
        assert sm.verify_fail_count == 0


def test_reboot_lock_prevents_immediate_second_reboot():
    sm, clock = make_sm(reboot_lock_seconds=300)
    run_failures(sm, 6)
    sm.tick(router_ok=False, external_ok=False)
    sm.perform_power_cycle()
    assert sm.retry_count == 1

    clock.advance(100)  # cooldown passes
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING

    # verification fails repeatedly -> but VERIFYING never falls back to DOWN
    # so to test the lock we simulate going back to DOWN via a fresh failure
    # session (not realistic in isolation, but exercises _can_reboot directly)
    assert sm._can_reboot() is False  # only 100s since last reboot, lock is 300s

    clock.advance(250)  # total 350s since reboot
    assert sm._can_reboot() is True


def test_max_retry_then_failed_skips_further_power_cycles():
    sm, clock = make_sm(max_retry=3, reboot_lock_seconds=10, cooldown_seconds=10)
    relay = sm.relay

    for _attempt in range(3):
        run_failures(sm, 6)
        sm.tick(router_ok=False, external_ok=False)
        assert sm.state == RouterState.POWER_CYCLE_REQUEST
        sm.perform_power_cycle()
        assert sm.state == RouterState.POWER_CYCLE_WAIT
        clock.advance(20)  # past cooldown
        sm.tick(router_ok=False, external_ok=False)  # verification fails
        assert sm.state == RouterState.VERIFYING
        sm.fail_count = sm.fail_threshold  # force back into DOWN-eligible state
        sm.state = RouterState.DOWN  # simulate re-confirmed down for next loop
        clock.advance(20)  # past reboot lock

    assert sm.retry_count == 3
    assert relay.calls == 3

    # 4th time DOWN is confirmed, retry limit reached -> FAILED, no new relay call
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.FAILED
    assert relay.calls == 3  # unchanged


def test_failed_recovers_on_its_own_when_network_returns():
    sm, clock = make_sm()
    sm.state = RouterState.FAILED
    sm._failed_since = clock.now
    sm.retry_count = 3

    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL
    assert sm.retry_count == 0


def test_failed_resumes_monitoring_after_timeout_keeping_retry_count():
    sm, clock = make_sm(failed_resume_seconds=300)
    sm.state = RouterState.FAILED
    sm._failed_since = clock.now
    sm.retry_count = 3

    clock.advance(200)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.FAILED  # not yet

    clock.advance(150)  # total 350s > 300s
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.SUSPECT
    assert sm.retry_count == 3  # preserved, same failure session


def test_power_cycle_request_failure_goes_to_failed():
    relay = FakeRelay(fail_n_times=1)
    sm, clock = make_sm(relay=relay)
    run_failures(sm, 6)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST

    ok = sm.perform_power_cycle()
    assert ok is False
    assert sm.state == RouterState.FAILED
    # リレー操作自体の失敗ではルーター再起動枠(retry_count)を消費しない
    assert sm.retry_count == 0
    assert sm.relay_fail_count == 1



def test_upstream_issue_does_not_trigger_router_down():
    sm, _ = make_sm()
    for _ in range(20):
        sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL


# -- 新規テスト: バグ修正の検証 -------------------------------------------


def test_power_cycle_request_timeout_goes_to_failed():
    """#1: POWER_CYCLE_REQUEST で perform_power_cycle() が呼ばれないまま
    cooldown_seconds が経過した場合、FAILED へ遷移する。"""
    clock = FakeClock()
    sm, _ = make_sm(
        clock=clock,
        fail_threshold=2,
        cooldown_seconds=60,
        reboot_lock_seconds=300,
    )

    # DOWN → POWER_CYCLE_REQUEST へ
    run_failures(sm, 2)
    assert sm.state == RouterState.DOWN
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST

    # perform_power_cycle() を呼ばずに tick() し続ける
    clock.advance(30)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST  # 60秒未満、まだタイムアウトしていない

    clock.advance(31)  # 合計 61秒 >= cooldown_seconds(60)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.FAILED  # タイムアウトにより FAILED へ


def test_down_state_natural_recovery_skips_power_cycle():
    """#5: DOWN 状態でルーターが自然回復した場合、電源サイクルなしで NORMAL に戻る。"""
    relay = FakeRelay()
    sm, _ = make_sm(relay=relay, fail_threshold=2)

    # DOWN に入れる
    run_failures(sm, 2)
    assert sm.state == RouterState.DOWN

    # 自然回復
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL
    assert relay.calls == 0   # 電源サイクルは一切使っていない
    assert sm.retry_count == 0


def test_failed_notification_sent_only_once_per_session():
    """#4: FAILED → SUSPECT → DOWN → FAILED とループしても
    障害セッション中の通知は1回のみ送信される。"""
    notifications = []
    clock = FakeClock()
    relay = FakeRelay(fail_n_times=99)  # 常に失敗する relay
    sm, _ = make_sm(
        relay=relay,
        clock=clock,
        fail_threshold=2,
        cooldown_seconds=5,
        reboot_lock_seconds=10,
        failed_resume_seconds=20,
        max_retry=5,
        notifier=lambda msg: notifications.append(msg),
    )

    # 1回目: DOWN → PCR → FAILED
    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)  # DOWN → PCR
    assert sm.state == RouterState.POWER_CYCLE_REQUEST
    sm.perform_power_cycle()  # relay 失敗 → FAILED
    assert sm.state == RouterState.FAILED
    failed_notifs_after_1st = sum(1 for n in notifications if "復旧失敗" in n)
    assert failed_notifs_after_1st == 1

    # failed_resume 後に SUSPECT → DOWN → FAILED（2回目）
    clock.advance(21)
    sm.tick(router_ok=False, external_ok=False)  # FAILED → SUSPECT
    assert sm.state == RouterState.SUSPECT
    run_failures(sm, 2)  # SUSPECT → DOWN
    assert sm.state == RouterState.DOWN
    sm.tick(router_ok=False, external_ok=False)  # DOWN → PCR
    sm.perform_power_cycle()  # relay 失敗 → FAILED（2回目）
    # 2回目の FAILED でも通知は追加されていない（同じ障害セッション）
    failed_notifs_after_2nd = sum(1 for n in notifications if "復旧失敗" in n)
    assert failed_notifs_after_2nd == 1


def test_suspect_recovers_to_normal_and_resets_retry_count():
    """FAILED から SUSPECT に復帰後、正常通信が戻ったら NORMAL に遷移し
    retry_count や障害通知フラグが完全にリセットされること。"""
    clock = FakeClock()
    relay = FakeRelay(fail_n_times=99)
    sm, _ = make_sm(
        relay=relay,
        clock=clock,
        fail_threshold=2,
        failed_resume_seconds=20,
        max_retry=3,
    )

    # DOWN → PCR → FAILED (リレー操作失敗)
    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    sm.perform_power_cycle()
    assert sm.state == RouterState.FAILED
    assert sm.retry_count == 0
    assert sm.relay_fail_count == 1

    # failed_resume_seconds 経過で SUSPECT へ復帰
    clock.advance(21)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.SUSPECT
    assert sm.retry_count == 0
    assert sm.relay_fail_count == 1

    # 通信が正常に戻った場合、NORMAL に戻りリセットされる
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL
    assert sm.retry_count == 0
    assert sm.relay_fail_count == 0


def test_down_state_cancels_reboot_when_router_alive_but_external_fails():
    """DOWN 確定後にルーターは応答しているが外部が不通（上流障害）になった場合、
    ルーター再起動を要求せずに NORMAL へ復帰すること。"""
    relay = FakeRelay()
    sm, _ = make_sm(relay=relay, fail_threshold=2)

    run_failures(sm, 2)
    assert sm.state == RouterState.DOWN

    # ルーターは生きていて外部のみ落ちている場合
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL
    assert relay.calls == 0


def test_upstream_prolonged_outage_triggers_reboot():
    relay = FakeRelay()
    clock = FakeClock()
    sm, _ = make_sm(
        relay=relay,
        clock=clock,
        upstream_reboot_after_seconds=600,
    )

    # 外部のみ不通を開始
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL

    # 590秒経過（まだ閾値未満）
    clock.advance(590)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL

    # 600秒経過（閾値到達）
    clock.advance(10)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.DOWN
    assert sm.reboot_reason == "upstream_prolonged"

    # DOWN の次の tick で、ルーターが生きていても再起動要求へ移行すること
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST
    assert sm.awaiting_power_cycle is True

    ok = sm.perform_power_cycle()
    assert ok is True
    assert relay.calls == 1
    assert sm.state == RouterState.POWER_CYCLE_WAIT


def test_upstream_prolonged_outage_timer_resilient_to_router_flaps():
    """ルーターの ping が一時的に途切れても（自PCのWiFi切断など）、
    外部到達が回復しない限りタイマーがリセットされないこと。"""
    relay = FakeRelay()
    clock = FakeClock()
    sm, _ = make_sm(
        relay=relay,
        clock=clock,
        upstream_reboot_after_seconds=600,
        fail_threshold=6,
    )

    # 開始: 外部不通
    sm.tick(router_ok=True, external_ok=False)
    clock.advance(200)

    # 途中: ルーターへの ping も2回失敗（WiFi瞬断、fail_threshold未満）
    sm.tick(router_ok=False, external_ok=False)
    sm.tick(router_ok=False, external_ok=False)
    clock.advance(200)

    # 再びルーター応答あり、外部は依然不通
    sm.tick(router_ok=True, external_ok=False)
    clock.advance(200)  # 合計600秒経過

    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.DOWN
    assert sm.reboot_reason == "upstream_prolonged"


def test_upstream_prolonged_outage_resets_on_external_recovery():
    clock = FakeClock()
    sm, _ = make_sm(clock=clock, upstream_reboot_after_seconds=600)

    sm.tick(router_ok=True, external_ok=False)
    clock.advance(500)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL

    # 外部が1回回復
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL

    # 再び不通になってから200秒経過（合計では700秒だがリセットされたので未到達）
    sm.tick(router_ok=True, external_ok=False)
    clock.advance(200)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL


def test_upstream_prolonged_outage_limited_connectivity_shortens_wait():
    clock = FakeClock()
    current_conn = ["limited"]
    sm, _ = make_sm(
        clock=clock,
        upstream_reboot_after_seconds=600,
        upstream_reboot_after_seconds_limited=300,
        connectivity=lambda: current_conn[0],
    )

    sm.tick(router_ok=True, external_ok=False)
    clock.advance(300)
    sm.tick(router_ok=True, external_ok=False)
    # limited のため 300秒で DOWN になる
    assert sm.state == RouterState.DOWN
    assert sm.reboot_reason == "upstream_prolonged"


def test_upstream_prolonged_outage_skipped_when_host_link_down():
    clock = FakeClock()
    host_up = [False]
    sm, _ = make_sm(
        clock=clock,
        upstream_reboot_after_seconds=600,
        host_link_ok=lambda: host_up[0],
    )

    sm.tick(router_ok=True, external_ok=False)
    clock.advance(700)
    # 自PCのNICがdownなら再起動トリガーされない
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL

    # NICが復帰したら次のtickでトリガーされる
    host_up[0] = True
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.DOWN


def test_session_reset_after_sustained_outage():
    """長時間の障害（session_reset_seconds 経過）で retry_count がリセットされ、
    再度電源サイクルが試行可能になること。"""
    relay = FakeRelay()
    clock = FakeClock()
    sm, _ = make_sm(
        relay=relay,
        clock=clock,
        max_retry=1,
        reboot_lock_seconds=100,
        failed_resume_seconds=200,
        session_reset_seconds=1800,
    )

    # 1回目の再起動
    run_failures(sm, 6)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST
    sm.perform_power_cycle()
    assert sm.retry_count == 1
    assert relay.calls == 1

    # クールダウン後、復旧せず DOWN へ戻る
    clock.advance(95)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.VERIFYING
    for _ in range(6):
        sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.DOWN

    # retry_count >= max_retry (1) なので FAILED へ遷移し、再起動は行われない
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.FAILED
    assert relay.calls == 1

    # failed_resume_seconds(200s) 経過で SUSPECT へ。まだ 1800s 未満なので retry_count=1 は維持
    clock.advance(200)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.SUSPECT
    assert sm.retry_count == 1

    # 再び DOWN -> FAILED (再起動スキップ)
    run_failures(sm, 6)
    assert sm.state == RouterState.DOWN
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.FAILED
    assert relay.calls == 1

    # セッション開始から 1800s 経過後に FAILED から復帰
    clock.advance(1600)  # 合計 > 1800s
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.SUSPECT
    # retry_count が 0 にリセットされている！
    assert sm.retry_count == 0

    # 再度 DOWN になったとき、電源サイクルが実行可能になっている！
    run_failures(sm, 6)
    assert sm.state == RouterState.DOWN
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST
    sm.perform_power_cycle()
    assert relay.calls == 2
    assert sm.retry_count == 1


def test_down_cancel_to_normal_does_not_notify_stability_or_reset_external_timer():
    """再起動後に VERIFYING タイムアウト → DOWN → router_ok=True, external_ok=False で
    電源サイクルを中止した際、外部不通のまま『ネット安定を確認』と誤通知されず、
    _external_down_since と retry_count が維持されること。"""
    notifications = []
    clock = FakeClock()
    sm, _ = make_sm(
        clock=clock,
        fail_threshold=2,
        cooldown_seconds=10,
        reboot_lock_seconds=10,
        upstream_reboot_after_seconds=600,
        notifier=lambda msg: notifications.append(msg),
    )

    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)  # DOWN -> PCR
    sm.perform_power_cycle()
    assert sm.retry_count == 1

    clock.advance(15)
    sm.tick(router_ok=False, external_ok=False)  # WAIT -> VERIFYING
    sm.tick(router_ok=False, external_ok=False)  # verify fail 1
    sm.tick(router_ok=False, external_ok=False)  # verify fail 2 -> DOWN

    assert sm.state == RouterState.DOWN
    assert sm._external_down_since is not None
    saved_down_since = sm._external_down_since

    # ルーターだけ応答して外部は依然不通 -> 電源サイクル中止して NORMAL へ
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL
    assert sm._external_down_since == saved_down_since
    assert sm.retry_count == 1
    assert not any("ネット安定" in m for m in notifications)

    # 実際に外部も回復したタイミングで初めてセッション終了・通知される
    sm.tick(router_ok=True, external_ok=True)
    assert sm.retry_count == 0
    assert any("復旧を確認しました（1回目の再起動でネット安定）" in m for m in notifications)


def test_natural_recovery_after_relay_failure_only_does_not_say_zero_retries():
    notifications = []
    relay = FakeRelay(fail_n_times=1)
    sm, _ = make_sm(relay=relay, fail_threshold=2, notifier=lambda msg: notifications.append(msg))

    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.perform_power_cycle() is False
    assert sm.state == RouterState.FAILED
    assert sm.retry_count == 0
    assert sm.relay_fail_count == 1

    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL
    assert sm.relay_fail_count == 0
    assert not any("0回目" in m for m in notifications)
    assert any("自然回復" in m for m in notifications)


def test_connectivity_not_called_when_upstream_reboot_disabled_and_cached_per_tick():
    calls = []

    def fake_conn():
        calls.append(1)
        return "limited"

    sm_disabled, _ = make_sm(upstream_reboot_after_seconds=0, connectivity=fake_conn)
    sm_disabled.tick(router_ok=True, external_ok=False)
    assert calls == []

    clock = FakeClock()
    sm_enabled, _ = make_sm(
        clock=clock,
        upstream_reboot_after_seconds=600,
        upstream_reboot_after_seconds_limited=300,
        connectivity=fake_conn,
    )
    sm_enabled.tick(router_ok=True, external_ok=False)
    clock.advance(300)
    sm_enabled.tick(router_ok=True, external_ok=False)
    assert sm_enabled.state == RouterState.DOWN
    # 2回の tick で各1回ずつ（計2回）のみ呼ばれる
    assert len(calls) == 2

    # tick に connectivity を明示渡しした場合は connectivity() を呼ばない
    calls.clear()
    sm_enabled.state = RouterState.NORMAL
    sm_enabled._external_down_since = None
    sm_enabled.tick(router_ok=True, external_ok=False, connectivity="full")
    assert calls == []


def test_power_cycle_request_timeout_increments_relay_fail_not_retry_count():
    clock = FakeClock()
    sm, _ = make_sm(clock=clock, fail_threshold=2, cooldown_seconds=60)
    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST

    clock.advance(60)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.FAILED
    assert sm.retry_count == 0
    assert sm.relay_fail_count == 1


# -- C-2: relay_stuck_off 検出・緊急通知・最優先 ensure_on 復旧 -------------

class StuckOffFakeRelay:
    def __init__(self, ensure_on_fail_n_times: int = 0):
        self.ensure_on_fail_n_times = ensure_on_fail_n_times
        self.power_cycle_calls = 0
        self.ensure_on_calls = 0

    def power_cycle(self, off_duration: int) -> None:
        self.power_cycle_calls += 1
        err = RuntimeError("failed to turn back on")
        err.on_recovery_failed = True  # type: ignore[attr-defined]
        raise err

    def ensure_on(self) -> None:
        self.ensure_on_calls += 1
        if self.ensure_on_calls <= self.ensure_on_fail_n_times:
            raise RuntimeError("HA still unreachable")


def test_perform_power_cycle_on_recovery_failed_sets_relay_stuck_off_and_urgent_notify():
    events = []
    notifications = []
    relay = StuckOffFakeRelay()
    sm, _ = make_sm(
        relay=relay,
        fail_threshold=2,
        logger=lambda ev, **kw: events.append((ev, kw)),
        notifier=lambda msg: notifications.append(msg),
    )

    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST

    ok = sm.perform_power_cycle()
    assert ok is False
    assert sm.state == RouterState.FAILED
    assert sm.relay_stuck_off is True
    assert any(ev == "relay_stuck_off_detected" for ev, _ in events)
    assert len(notifications) == 1
    assert "緊急" in notifications[0]
    assert "電源OFF" in notifications[0]
    assert not any("ルーター復旧失敗" in m for m in notifications)


def test_try_recover_stuck_off_retries_and_recovers_without_failed_resume_wait():
    events = []
    notifications = []
    clock = FakeClock()
    relay = StuckOffFakeRelay(ensure_on_fail_n_times=1)
    sm, _ = make_sm(
        relay=relay,
        clock=clock,
        fail_threshold=2,
        cooldown_seconds=60,
        failed_resume_seconds=300,
        verify_success_required=2,
        logger=lambda ev, **kw: events.append((ev, kw)),
        notifier=lambda msg: notifications.append(msg),
    )

    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.perform_power_cycle() is False
    assert sm.relay_stuck_off is True
    assert sm.state == RouterState.FAILED

    # failed_resume_seconds(300s) を待たずに 10s 後すぐ再試行 -> 1回目は失敗
    clock.advance(10)
    assert sm.try_recover_stuck_off() is False
    assert sm.relay_stuck_off is True
    assert sm.state == RouterState.FAILED
    assert relay.ensure_on_calls == 1
    assert any(ev == "relay_stuck_off_recovery_failed" for ev, _ in events)

    # さらに 10s 後に再試行 -> 2回目で ON 復旧成功！
    clock.advance(10)
    assert sm.try_recover_stuck_off() is True
    assert sm.relay_stuck_off is False
    assert relay.ensure_on_calls == 2
    assert sm.state == RouterState.POWER_CYCLE_WAIT
    assert any(ev == "relay_stuck_off_recovered" for ev, _ in events)
    assert any("ON復旧に成功" in m for m in notifications)

    # クールダウン経過後に VERIFYING → NORMAL へ復帰できる
    clock.advance(60)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING
    sm.tick(router_ok=True, external_ok=True)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL


def test_relay_stuck_off_prevents_new_power_cycle_request():
    relay = StuckOffFakeRelay()
    sm, _ = make_sm(relay=relay, fail_threshold=2)
    sm.relay_stuck_off = True

    run_failures(sm, 2)
    assert sm.state == RouterState.DOWN

    # relay_stuck_off 中は DOWN から POWER_CYCLE_REQUEST へ進まず、再 turn_off を防ぐ
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.DOWN
    assert sm.awaiting_power_cycle is False
    assert relay.power_cycle_calls == 0


# -- Phase 3: H-5, H-6, H-7, M-2, L-2, H-4 ---------------------------------

def test_upstream_prolonged_requires_router_ok_and_resets_after_power_cycle():
    """H-5: upstream_prolonged は router_ok=True かつ external_ok=False のみで発火し、
    電源サイクル実行後に _external_down_since がリセットされること。"""
    relay = FakeRelay()
    clock = FakeClock()
    sm, _ = make_sm(
        relay=relay,
        clock=clock,
        fail_threshold=6,
        upstream_reboot_after_seconds=600,
    )

    sm.tick(router_ok=True, external_ok=False)
    clock.advance(600)

    # router_ok=False かつ external_ok=False のときは upstream_prolonged と誤認しない
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.NORMAL
    assert sm.fail_count == 1

    # router_ok=True かつ external_ok=False なら upstream_prolonged で DOWN になる
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.DOWN
    assert sm.reboot_reason == "upstream_prolonged"

    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST
    assert sm.perform_power_cycle() is True
    assert sm._external_down_since is None


def test_session_reset_clears_external_down_since():
    """H-5: session_reset_seconds 経過時のセッションリセットで _external_down_since も再起算されること。"""
    clock = FakeClock()
    sm, _ = make_sm(
        clock=clock,
        max_retry=1,
        failed_resume_seconds=100,
        session_reset_seconds=600,
    )
    sm.state = RouterState.FAILED
    sm._failed_since = clock.now
    sm._session_start_time = clock.now
    sm._external_down_since = clock.now
    sm.retry_count = 1

    clock.advance(600)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.SUSPECT
    assert sm.retry_count == 0
    assert sm._external_down_since is None


def test_normal_recovery_after_down_cancel_clears_session_start_time():
    """H-6: DOWN → キャンセルで NORMAL に戻ったあと自然回復した際に _session_start_time が残留しないこと。"""
    clock = FakeClock(start=100.0)
    sm, _ = make_sm(clock=clock, fail_threshold=2)

    run_failures(sm, 2)
    assert sm.state == RouterState.DOWN
    assert sm._session_start_time == 100.0

    # ルーター応答・外部不通でキャンセル → NORMAL (retry_count=0, relay_fail_count=0)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL
    assert sm._session_start_time == 100.0

    # 自然回復 (True, True) で _session_start_time がクリアされること
    clock.advance(30)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL
    assert sm._session_start_time is None


def test_down_contradictory_ping_skips_power_cycle():
    """H-7: DOWN 状態で矛盾結果 (router_ok=False, external_ok=True) のときは電源サイクルを実行しないこと。"""
    events = []
    relay = FakeRelay()
    sm, _ = make_sm(
        relay=relay,
        fail_threshold=2,
        logger=lambda ev, **kw: events.append((ev, kw)),
    )

    run_failures(sm, 2)
    assert sm.state == RouterState.DOWN

    sm.tick(router_ok=False, external_ok=True)
    assert sm.state == RouterState.DOWN
    assert sm.awaiting_power_cycle is False
    assert relay.calls == 0
    assert any(ev == "contradictory_ping_in_down_skipping_power_cycle" for ev, _ in events)

    # 次の tick で正常確認できたら電源サイクルなしで NORMAL へ復帰
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.NORMAL
    assert relay.calls == 0


def test_verifying_flapping_times_out_after_verify_timeout_seconds():
    """M-2: VERIFYING 中に成功/失敗がフラッピングし続けても verify_timeout_seconds で DOWN へ戻ること。"""
    events = []
    clock = FakeClock()
    sm, _ = make_sm(
        clock=clock,
        fail_threshold=6,
        cooldown_seconds=30,
        verify_success_required=3,
        verify_timeout_seconds=120,
        logger=lambda ev, **kw: events.append((ev, kw)),
    )

    run_failures(sm, 6)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.perform_power_cycle() is True

    clock.advance(30)
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING  # entered_verifying at t=30

    # 30s おきに成功/失敗を交互に繰り返し、連続失敗にも連続成功にも達しない状況を作る
    clock.advance(30)  # elapsed=30
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING

    clock.advance(30)  # elapsed=60
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.VERIFYING

    clock.advance(30)  # elapsed=90
    sm.tick(router_ok=True, external_ok=True)
    assert sm.state == RouterState.VERIFYING

    clock.advance(30)  # elapsed=120 >= verify_timeout_seconds(120)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.DOWN
    assert any(ev == "verifying_duration_exceeded_returning_to_down" for ev, _ in events)


def test_down_cancels_upstream_prolonged_when_host_link_drops():
    """L-2: upstream_prolonged で DOWN 後にホスト側 NIC がダウンした場合は電源サイクルを中止すること。"""
    events = []
    relay = FakeRelay()
    clock = FakeClock()
    host_up = [True]
    sm, _ = make_sm(
        relay=relay,
        clock=clock,
        upstream_reboot_after_seconds=600,
        host_link_ok=lambda: host_up[0],
        logger=lambda ev, **kw: events.append((ev, kw)),
    )

    sm.tick(router_ok=True, external_ok=False)
    clock.advance(600)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.DOWN
    assert sm.reboot_reason == "upstream_prolonged"
    saved_down_since = sm._external_down_since

    # 電源サイクル要求直前にホスト NIC がダウン
    host_up[0] = False
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL
    assert sm.awaiting_power_cycle is False
    assert relay.calls == 0
    assert sm._external_down_since == saved_down_since
    assert any(ev == "host_link_down_cancelling_upstream_power_cycle" for ev, _ in events)


def test_restore_last_reboot_elapsed_enforces_reboot_lock():
    """H-4: restore_last_reboot_elapsed で設定した経過秒数に基づき reboot_lock_seconds が有効になること。"""
    clock = FakeClock(start=0.0)
    sm, _ = make_sm(clock=clock, reboot_lock_seconds=300)

    # 負数や NaN/inf は無視される
    sm.restore_last_reboot_elapsed(-10.0)
    sm.restore_last_reboot_elapsed(float("nan"))
    sm.restore_last_reboot_elapsed(float("inf"))
    assert sm.last_reboot_time is None
    assert sm._can_reboot() is True

    # 100 秒前に再起動済みとして復元 -> 残り 200 秒はロックされる
    sm.restore_last_reboot_elapsed(100.0)
    assert sm._can_reboot() is False

    clock.advance(199.0)
    assert sm._can_reboot() is False

    clock.advance(1.0)
    assert sm._can_reboot() is True


# -- Phase 4B: H-15 / H-19 通知文面・失敗原因・urgent 送信互換 --------------

def test_failed_notifications_include_cause_resume_time_and_send_urgent():
    """H-15/H-19: FAILED 通知および relay_stuck_off 緊急通知が urgent=True で送られ、
    失敗原因（リトライ上限 / HA到達不可 / HA認証失敗 / プラグ操作失敗）と再開目安時間を含むこと。"""
    from router_monitor.relay.home_assistant import (
        HomeAssistantAuthError,
        HomeAssistantUnreachable,
        RelayOperationFailed,
    )

    class ErrorRelay:
        def __init__(self, exc):
            self.exc = exc

        def power_cycle(self, off_duration: int) -> None:
            raise self.exc

    for exc, expected_label in [
        (HomeAssistantUnreachable("conn refused"), "HA到達不可"),
        (HomeAssistantAuthError("401"), "HA認証失敗"),
        (RelayOperationFailed("still on"), "プラグ操作失敗"),
    ]:
        sent = []

        def recorder(msg, *, urgent=False, _sent=sent):
            _sent.append((msg, urgent))

        sm, _ = make_sm(
            relay=ErrorRelay(exc),
            fail_threshold=2,
            failed_resume_seconds=300,
            notifier=recorder,
        )
        run_failures(sm, 2)
        sm.tick(router_ok=False, external_ok=False)
        assert sm.perform_power_cycle() is False
        assert len(sent) == 1
        msg, is_urgent = sent[0]
        assert is_urgent is True
        assert expected_label in msg
        assert "約5分後" in msg

    # リトライ上限到達
    sent_retry = []
    sm_retry, _ = make_sm(
        fail_threshold=2,
        max_retry=1,
        failed_resume_seconds=120,
        notifier=lambda msg, **kw: sent_retry.append((msg, kw.get("urgent", False))),
    )
    sm_retry.retry_count = 1
    run_failures(sm_retry, 2)
    sm_retry.tick(router_ok=False, external_ok=False)
    assert sm_retry.state == RouterState.FAILED
    assert len(sent_retry) == 1
    assert sent_retry[0][1] is True
    assert "リトライ上限到達" in sent_retry[0][0]
    assert "約2分後" in sent_retry[0][0]

    # relay_stuck_off 緊急通知も urgent=True で送信される
    sent_stuck = []
    sm_stuck, _ = make_sm(
        relay=StuckOffFakeRelay(),
        fail_threshold=2,
        notifier=lambda msg, **kw: sent_stuck.append((msg, kw.get("urgent", False))),
    )
    run_failures(sm_stuck, 2)
    sm_stuck.tick(router_ok=False, external_ok=False)
    assert sm_stuck.perform_power_cycle() is False
    assert len(sent_stuck) == 1
    assert sent_stuck[0][1] is True
    assert "緊急" in sent_stuck[0][0]


def test_send_notify_falls_back_cleanly_for_one_arg_notifier():
    """1引数 lambda notifier に対して urgent=True 通知を送っても TypeError を起こさないこと。"""
    sent = []
    sm, _ = make_sm(
        relay=StuckOffFakeRelay(),
        fail_threshold=2,
        notifier=lambda msg: sent.append(msg),
    )
    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.perform_power_cycle() is False
    assert len(sent) == 1
    assert "緊急" in sent[0]


# -- Phase 5B: プレゼンタ・明示ディスパッチ・from_config・relay=None 防御 ---

def test_presenter_pure_formatting_functions():
    from router_monitor.relay.home_assistant import (
        HomeAssistantAuthError,
        HomeAssistantUnreachable,
        RelayOperationFailed,
    )
    from router_monitor.state_machines.presenter import (
        classify_relay_failure_reason,
        format_power_cycle_executed,
        format_relay_stuck_off_detected,
        format_relay_stuck_off_recovered,
        format_resume_interval,
        format_router_failed,
        format_router_recovered,
    )

    assert classify_relay_failure_reason(HomeAssistantUnreachable("x")) == "HA到達不可"
    assert classify_relay_failure_reason(HomeAssistantAuthError("x")) == "HA認証失敗"
    assert classify_relay_failure_reason(RelayOperationFailed("x")) == "プラグ操作失敗"

    assert format_resume_interval(0) == "次回サイクル"
    assert format_resume_interval(45) == "約45秒後"
    assert format_resume_interval(300) == "約5分後"

    assert "2回目の再起動でネット安定" in format_router_recovered(2)
    assert "自然回復" in format_router_recovered(0)
    assert "HA認証失敗" in format_router_failed("HA認証失敗", 1, 300)
    assert "約5分後" in format_router_failed("HA認証失敗", 1, 300)
    assert "緊急" in format_relay_stuck_off_detected()
    assert "ON復旧に成功" in format_relay_stuck_off_recovered()
    assert "🔁 ルーターを再起動しました（テスト）\n本日: 1回" == format_power_cycle_executed(
        "（テスト）", "本日: 1回"
    )


def test_explicit_dispatch_table_and_power_cycle_command():
    from router_monitor.state_machines.router_sm import PowerCycleCommand

    sm, _ = make_sm(fail_threshold=2, off_duration_seconds=40)
    assert set(sm._handlers.keys()) == set(RouterState)
    assert sm.pending_power_cycle_command() is None

    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    cmd = sm.pending_power_cycle_command()
    assert cmd == PowerCycleCommand(
        off_duration_seconds=40,
        reason="router_unresponsive",
        attempt=1,
    )
    assert sm.execute_power_cycle() is True
    assert sm.state == RouterState.POWER_CYCLE_WAIT


def test_router_sm_from_config(tmp_path):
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

    cfg = Config(
        ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1"]),
        thresholds=Thresholds(
            fail_threshold=5,
            cooldown_seconds=80,
            reboot_lock_seconds=240,
            max_retry=4,
            verify_success_required=3,
            failed_resume_seconds=180,
            upstream_reboot_after_seconds=600,
            upstream_reboot_after_seconds_limited=180,
            session_reset_seconds=1200,
        ),
        interval_seconds=30,
        power_cycle=PowerCycle(off_duration_seconds=25),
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

    sm = RouterStateMachine.from_config(cfg, relay=FakeRelay())
    assert sm.fail_threshold == 5
    assert sm.cooldown_seconds == 80
    assert sm.reboot_lock_seconds == 240
    assert sm.max_retry == 4
    assert sm.verify_success_required == 3
    assert sm.failed_resume_seconds == 180
    assert sm.off_duration_seconds == 25
    assert sm.upstream_reboot_after_seconds == 600
    assert sm.upstream_reboot_after_seconds_limited == 180
    assert sm.session_reset_seconds == 1200
    assert sm.verify_timeout_seconds == 360.0  # max(300, 3 * 30 * 4)


def test_perform_power_cycle_raises_when_relay_is_none():
    """relay=None のまま perform_power_cycle() を呼んだ場合、リレー障害へ偽装せず RuntimeError を送出すること。"""
    import pytest

    sm = RouterStateMachine(fail_threshold=2, relay=None)
    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST

    with pytest.raises(RuntimeError, match="relay is not configured"):
        sm.perform_power_cycle()

    assert sm.relay_fail_count == 0
    assert sm.state == RouterState.POWER_CYCLE_REQUEST


# -- PARTIAL 解消: H-4 永続化・H-20 execute_power_cycle(cmd) ----------------

def test_export_and_restore_persisted_state_round_trip():
    """H-4: retry_count / relay_fail_count / _session_start_time / relay_stuck_off / last_reboot_time を
    クラッシュ跨ぎでエクスポート＆復元できること。"""
    clock1 = FakeClock(start=500.0)
    sm1, _ = make_sm(
        clock=clock1,
        reboot_lock_seconds=300,
        session_reset_seconds=1800,
    )
    sm1.state = RouterState.FAILED
    sm1.retry_count = 2
    sm1.relay_fail_count = 1
    sm1.relay_stuck_off = True
    sm1.last_reboot_time = 420.0        # 80 秒前に再起動
    sm1._session_start_time = 200.0     # 300 秒前にセッション開始

    exported = sm1.export_persisted_state(now_epoch=1_700_000_500.0)
    assert exported["state"] == RouterState.FAILED.value
    assert exported["retry_count"] == 2
    assert exported["relay_fail_count"] == 1
    assert exported["relay_stuck_off"] is True
    assert exported["last_reboot_epoch"] == 1_700_000_420.0
    assert exported["session_start_epoch"] == 1_700_000_200.0

    # 20 秒後に別プロセスとして起動（monotonic は 10.0 から再スタート）
    clock2 = FakeClock(start=10.0)
    sm2, _ = make_sm(
        clock=clock2,
        reboot_lock_seconds=300,
        session_reset_seconds=1800,
    )
    assert sm2.restore_persisted_state(exported, now_epoch=1_700_000_520.0) is True
    assert sm2.state == RouterState.FAILED
    assert sm2.retry_count == 2
    assert sm2.relay_fail_count == 1
    assert sm2.relay_stuck_off is True
    # 合計 100 秒経過なので残り 200 秒はロックされる
    assert sm2._can_reboot() is False
    clock2.advance(199.0)
    assert sm2._can_reboot() is False
    clock2.advance(1.0)
    assert sm2._can_reboot() is True
    # セッション開始は 320 秒前として復元されている
    assert sm2._session_start_time == -310.0

    # FAILED でも active なカウンタ/フラグが無い場合はスキップ理由をログに記録すること
    logged_events = []
    sm3 = RouterStateMachine(
        clock=FakeClock(start=10.0),
        logger=lambda ev, **kw: logged_events.append((ev, kw)),
    )
    assert sm3.restore_persisted_state({"state": RouterState.FAILED.value, "retry_count": 0}) is True
    assert sm3.state == RouterState.NORMAL
    assert any(ev == "persisted_failed_state_skipped" for ev, _ in logged_events)


def test_router_down_does_not_power_cycle_when_host_link_down():
    sm, _ = make_sm(fail_threshold=2, host_link_ok=lambda: False)
    for _ in range(5):
        sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.NORMAL
    assert sm.awaiting_power_cycle is False

    # すでに DOWN にいる状態でリンクダウンになっても電源サイクルを中止する
    link_up = [True]
    sm2, _ = make_sm(fail_threshold=2, host_link_ok=lambda: link_up[0])
    sm2.tick(router_ok=False, external_ok=False)
    sm2.tick(router_ok=False, external_ok=False)
    assert sm2.state == RouterState.DOWN
    link_up[0] = False
    sm2.tick(router_ok=False, external_ok=False)
    assert sm2.state == RouterState.NORMAL
    assert sm2.awaiting_power_cycle is False


def test_restore_normal_state_does_not_send_false_recovery_notification():
    notifications = []
    sm, _ = make_sm(notifier=lambda msg, **kw: notifications.append(msg))
    assert sm.restore_persisted_state({"state": RouterState.NORMAL.value, "retry_count": 2}) is True
    assert sm.state == RouterState.NORMAL
    assert sm.retry_count == 2

    sm.tick(router_ok=True, external_ok=True)
    assert sm.retry_count == 0
    assert notifications == []


def test_restore_persisted_state_guards_future_ntp_timestamps_and_corrupt_values():
    """H-4: NTP 逆行による未来時刻・破損値・期限切れセッションでも安全に無視・クランプすること。"""
    clock = FakeClock(start=100.0)
    sm, _ = make_sm(clock=clock, reboot_lock_seconds=300, session_reset_seconds=1800)

    # 非辞書は False
    assert sm.restore_persisted_state("corrupt") is False  # type: ignore[arg-type]

    # 未来時刻・不正型・負数は安全に無視される
    bad_payload = {
        "last_reboot_epoch": 1_700_001_000.0,     # 未来時刻 (now=1_700_000_000)
        "session_start_epoch": 1_700_002_000.0,   # 未来時刻
        "retry_count": -5,
        "relay_fail_count": "invalid",
        "relay_stuck_off": "yes",
        "state": "POWER_CYCLE_REQUEST",
    }
    assert sm.restore_persisted_state(bad_payload, now_epoch=1_700_000_000.0) is False
    assert sm.last_reboot_time is None
    assert sm._session_start_time is None
    assert sm.retry_count == 0
    assert sm.relay_fail_count == 0
    assert sm.relay_stuck_off is False
    assert sm.state == RouterState.NORMAL

    # セッション期限超過 (2000s >= 1800s) の古い retry_count は引き継がない
    expired_payload = {
        "session_start_epoch": 1_700_000_000.0 - 2000.0,
        "retry_count": 3,
        "relay_fail_count": 2,
        "relay_stuck_off": False,
        "state": RouterState.FAILED.value,
    }
    sm2, _ = make_sm(clock=clock, reboot_lock_seconds=300, session_reset_seconds=1800)
    sm2.restore_persisted_state(expired_payload, now_epoch=1_700_000_000.0)
    assert sm2.retry_count == 0
    assert sm2.relay_fail_count == 0
    assert sm2.state == RouterState.NORMAL


def test_execute_power_cycle_with_explicit_command():
    """H-20: pending_power_cycle_command() で得た PowerCycleCommand を execute_power_cycle(cmd) へ渡して実行できること。"""
    class RecordingRelay:
        def __init__(self):
            self.durations = []

        def power_cycle(self, off_duration: int) -> None:
            self.durations.append(off_duration)

    relay = RecordingRelay()
    sm, _ = make_sm(relay=relay, fail_threshold=2, off_duration_seconds=35)
    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)

    cmd = sm.pending_power_cycle_command()
    assert cmd is not None
    assert sm.execute_power_cycle(cmd) is True
    assert relay.durations == [35]
    assert sm.state == RouterState.POWER_CYCLE_WAIT


def test_upstream_prolonged_reboots_at_most_once_per_outage_and_respects_partial_v6():
    """ISP 障害中の連続再起動を 1 回に制限し、IPv6 正常（partial_upstream_ok=True）時は抑止すること。"""
    from unittest.mock import MagicMock

    clock = FakeClock()
    relay = MagicMock()
    sm, _ = make_sm(
        clock=clock,
        relay=relay,
        fail_threshold=2,
        cooldown_seconds=60,
        reboot_lock_seconds=120,
        upstream_reboot_after_seconds=300,
        failed_resume_seconds=60,
        session_reset_seconds=600,
    )

    # IPv4 不通でも partial_upstream_ok=True（IPv6 正常）なら 300s 経過しても再起動しない
    sm.tick(router_ok=True, external_ok=False, partial_upstream_ok=True)
    clock.advance(400)
    sm.tick(router_ok=True, external_ok=False, partial_upstream_ok=True)
    assert sm.state == RouterState.NORMAL

    # 完全な外部不通が 300s 継続すると 1 回目の upstream_prolonged 再起動
    sm.tick(router_ok=True, external_ok=False)
    clock.advance(300)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.DOWN
    assert sm.reboot_reason == "upstream_prolonged"
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.POWER_CYCLE_REQUEST
    assert sm.execute_power_cycle() is True
    assert sm.state == RouterState.POWER_CYCLE_WAIT

    # クールダウン後 VERIFYING で依然としてルーターOK・外部NG -> DOWN で連打せず NORMAL へ戻り再発火もしない
    clock.advance(60)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.VERIFYING
    sm.tick(router_ok=True, external_ok=False)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL

    # さらに長時間外部不通が続いても 2 回目の upstream_prolonged 再起動は発動しない
    clock.advance(1000)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.NORMAL

    # 一度外部疎通が回復すれば再びトリガー可能に戻る
    sm.tick(router_ok=True, external_ok=True)
    sm.tick(router_ok=True, external_ok=False)
    clock.advance(300)
    sm.tick(router_ok=True, external_ok=False)
    assert sm.state == RouterState.DOWN


def test_relay_fail_backoff_and_down_contradictory_escape():
    """relay_fail_count に応じて failed_resume_seconds が指数バックオフすること、および
    DOWN での矛盾応答が fail_threshold 回連続したら NORMAL へ脱出すること。"""
    from unittest.mock import MagicMock

    clock = FakeClock()
    relay = MagicMock()
    relay.power_cycle.side_effect = RuntimeError("HA unreachable")
    sm, _ = make_sm(
        clock=clock,
        relay=relay,
        fail_threshold=2,
        failed_resume_seconds=100,
    )

    # 1回目のリレー失敗 (relay_fail_count=1 -> 待機 100s)
    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.execute_power_cycle() is False
    assert sm.state == RouterState.FAILED
    assert sm.relay_fail_count == 1
    clock.advance(100)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.SUSPECT

    # 2回目のリレー失敗 (relay_fail_count=2 -> 指数バックオフで 200s 待機)
    run_failures(sm, 2)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.execute_power_cycle() is False
    assert sm.relay_fail_count == 2
    clock.advance(150)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.FAILED
    clock.advance(50)
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.SUSPECT

    # DOWN で矛盾応答が fail_threshold(2) 回連続したら NORMAL へ戻る
    run_failures(sm, 2)
    assert sm.state == RouterState.DOWN
    sm.tick(router_ok=False, external_ok=True)
    assert sm.state == RouterState.DOWN
    sm.tick(router_ok=False, external_ok=True)
    assert sm.state == RouterState.NORMAL






def test_stuck_off_recovery_accounts_retry_count_and_respects_max_retry():
    """P0-2: power_cycle の ON 確認失敗 (on_recovery_failed=True) → 次サイクル ensure_on() 復帰経路でも
    retry_count と upstream_prolonged 1回制限が計上され、max_retry を貫通しないこと。"""
    from unittest.mock import MagicMock

    from router_monitor.relay.home_assistant import RelayOperationFailed

    clock = FakeClock()
    relay = MagicMock()
    err = RelayOperationFailed("on confirm timed out")
    err.on_recovery_failed = True
    relay.power_cycle.side_effect = err
    relay.ensure_on.return_value = True

    sm, _ = make_sm(
        clock=clock,
        relay=relay,
        fail_threshold=2,
        cooldown_seconds=30,
        reboot_lock_seconds=60,
        max_retry=2,
        session_reset_seconds=0,
    )

    for expected_retry in (1, 2):
        run_failures(sm, 2)
        sm.tick(router_ok=False, external_ok=False)
        assert sm.state == RouterState.POWER_CYCLE_REQUEST
        assert sm.execute_power_cycle() is False
        assert sm.relay_stuck_off is True
        # 次サイクルで ensure_on() 成功 -> retry_count が計上され POWER_CYCLE_WAIT へ
        assert sm.try_recover_stuck_off() is True
        assert sm.retry_count == expected_retry
        assert sm.last_recovered_reboot_reason == "router_unresponsive"
        assert sm.state == RouterState.POWER_CYCLE_WAIT
        # クールダウン経過 + VERIFYING 失敗 -> DOWN へ戻る
        clock.advance(60)
        sm.tick(router_ok=False, external_ok=False)  # -> VERIFYING
        sm.tick(router_ok=False, external_ok=False)
        sm.tick(router_ok=False, external_ok=False)  # -> DOWN
        assert sm.state == RouterState.DOWN

    # max_retry=2 に到達しているため、3 回目の電源サイクルは発行されず FAILED に停止
    sm.tick(router_ok=False, external_ok=False)
    assert sm.state == RouterState.FAILED
    assert relay.power_cycle.call_count == 2
