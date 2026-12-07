from unittest.mock import MagicMock, patch

import pytest
import requests

from router_monitor.relay.home_assistant import (
    HomeAssistantAuthError,
    HomeAssistantUnreachable,
    RelayController,
    RelayOperationFailed,
)


def make_controller(**overrides):
    defaults = dict(
        base_url="http://localhost:8123",
        token="test-token",
        entity_id="switch.switchbot_plug_router",
        timeout_seconds=5,
        retries=3,
        retry_interval_seconds=0,  # no real waiting in tests
    )
    defaults.update(overrides)
    return RelayController(**defaults)


def _resp(status_code=200, json_body=None):
    r = MagicMock(spec=requests.Response)
    r.status_code = status_code
    r.ok = 200 <= status_code < 300
    r.json.return_value = json_body or {}
    if not r.ok:
        r.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    else:
        r.raise_for_status.side_effect = None
    return r


# -- check_connectivity ---------------------------------------------------

def test_check_connectivity_ok():
    rc = make_controller()
    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=_resp(200)):
        rc.check_connectivity()  # should not raise


def test_check_connectivity_auth_error():
    rc = make_controller()
    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=_resp(401)):
        with pytest.raises(HomeAssistantAuthError):
            rc.check_connectivity()


def test_check_connectivity_404_is_unreachable():
    rc = make_controller()
    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=_resp(404)):
        with pytest.raises(HomeAssistantUnreachable):
            rc.check_connectivity()


def test_check_connectivity_network_error():
    rc = make_controller()
    with patch(
        "router_monitor.relay.home_assistant.requests.Session.get",
        side_effect=requests.ConnectionError("refused"),
    ):
        with pytest.raises(HomeAssistantUnreachable):
            rc.check_connectivity()


# -- power_cycle happy path ----------------------------------------------

def test_power_cycle_success():
    rc = make_controller()
    sleeps = []

    get_responses = [
        _resp(200),                              # check_connectivity
        _resp(200, {"state": "off"}),             # after turn_off
        _resp(200, {"state": "on"}),              # after turn_on
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(200)):
        rc.power_cycle(off_duration=30, sleep_fn=lambda s: sleeps.append(s))

    assert 30 in sleeps  # the off_duration wait actually happened


# -- power_cycle failure modes --------------------------------------------

def test_power_cycle_fails_when_ha_unreachable():
    rc = make_controller()
    with patch(
        "router_monitor.relay.home_assistant.requests.Session.get",
        side_effect=requests.ConnectionError("refused"),
    ):
        with pytest.raises(HomeAssistantUnreachable):
            rc.power_cycle(off_duration=30, sleep_fn=lambda s: None)


def test_power_cycle_fails_when_state_never_matches():
    rc = make_controller(retries=2)

    get_responses = [
        _resp(200),                          # check_connectivity
        _resp(200, {"state": "on"}),         # after turn_off attempt 1 - wrong state
        _resp(200, {"state": "on"}),         # after turn_off attempt 2 - still wrong
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(200)):
        with pytest.raises(RelayOperationFailed):
            rc.power_cycle(off_duration=30, sleep_fn=lambda s: None)


def test_power_cycle_retries_then_succeeds():
    rc = make_controller(retries=3)

    get_responses = [
        _resp(200),                          # check_connectivity
        _resp(200, {"state": "on"}),         # turn_off attempt 1 fails
        _resp(200, {"state": "off"}),        # turn_off attempt 2 succeeds
        _resp(200, {"state": "on"}),         # turn_on attempt 1 succeeds
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(200)):
        rc.power_cycle(off_duration=30, sleep_fn=lambda s: None)  # should not raise


def test_get_state_returns_string():
    rc = make_controller()
    with patch(
        "router_monitor.relay.home_assistant.requests.Session.get",
        return_value=_resp(200, {"state": "off"}),
    ):
        assert rc.get_state() == "off"


def test_ensure_on_turns_on_when_off():
    rc = make_controller()
    calls = []

    def mock_post(url, **kwargs):
        calls.append(url)
        return _resp(200)

    # get_state returns "off", then after turn_on returns "on"
    get_responses = [_resp(200, {"state": "off"}), _resp(200, {"state": "on"})]
    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", side_effect=mock_post):
        rc.ensure_on(sleep_fn=lambda s: None)

    assert any("turn_on" in c for c in calls)


def test_ensure_on_noop_when_already_on():
    rc = make_controller()
    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=_resp(200, {"state": "on"})), \
         patch("router_monitor.relay.home_assistant.requests.Session.post") as mock_post:
        rc.ensure_on(sleep_fn=lambda s: None)
        mock_post.assert_not_called()


def test_power_cycle_ensures_on_even_if_sleep_raises():
    rc = make_controller(retries=1)

    get_responses = [
        _resp(200),                          # check_connectivity
        _resp(200, {"state": "off"}),        # after turn_off attempt 1 -> succeeds!
        _resp(200, {"state": "on"}),         # after turn_on attempt 1 in finally -> succeeds!
    ]

    calls = []
    def mock_post(url, **kwargs):
        calls.append(url)
        return _resp(200)

    def sleep_raising(dur):
        if dur == 30:  # off_duration
            raise RuntimeError("unexpected error during sleep")

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", side_effect=mock_post):
        with pytest.raises(RuntimeError, match="unexpected error during sleep"):
            rc.power_cycle(off_duration=30, sleep_fn=sleep_raising)

    assert any("turn_off" in c for c in calls)
    assert any("turn_on" in c for c in calls)


def test_power_cycle_recovers_on_when_get_state_fails_after_turn_off():
    """turn_off 送信後の get_state がタイムアウトした場合でも finally で turn_on 復旧を試行すること。"""
    rc = make_controller(retries=1)
    calls = []

    def mock_post(url, **kwargs):
        calls.append(url)
        return _resp(200)

    get_responses = [
        _resp(200),                               # check_connectivity
        requests.ReadTimeout("timed out"),        # get_state after turn_off
        _resp(200, {"state": "on"}),              # get_state after turn_on recovery
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", side_effect=mock_post):
        with pytest.raises(RelayOperationFailed):
            rc.power_cycle(off_duration=30, sleep_fn=lambda s: None)

    assert any("turn_off" in c for c in calls)
    assert any("turn_on" in c for c in calls)


def test_set_state_auth_error_raises_immediately_without_retry():
    rc = make_controller(retries=3)
    with patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(401)) as mock_post:
        with pytest.raises(HomeAssistantAuthError):
            rc._set_state("on", sleep_fn=lambda s: None)
    assert mock_post.call_count == 1


def test_set_state_retries_on_malformed_json():
    rc = make_controller(retries=2)
    bad_resp = _resp(200, {})  # missing "state" key -> ValueError
    good_resp = _resp(200, {"state": "on"})
    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=[bad_resp, good_resp]), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(200)):
        rc._set_state("on", sleep_fn=lambda s: None)


# -- C-1: turn_off timeout ON recovery & on_recovery_failed ----------------

def test_power_cycle_recovers_on_when_turn_off_times_out():
    """turn_off の POST 自体が ReadTimeout した場合でも finally で turn_on 復旧が実行されること。"""
    rc = make_controller(retries=1)
    calls = []

    def mock_post(url, **kwargs):
        calls.append(url)
        if "turn_off" in url:
            raise requests.ReadTimeout("turn_off response timed out")
        return _resp(200)

    get_responses = [
        _resp(200),                     # check_connectivity
        _resp(200, {"state": "on"}),    # get_state after turn_on recovery
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", side_effect=mock_post):
        with pytest.raises(RelayOperationFailed) as exc_info:
            rc.power_cycle(off_duration=30, sleep_fn=lambda s: None)

    assert any("turn_off" in c for c in calls)
    assert any("turn_on" in c for c in calls)
    assert getattr(exc_info.value, "on_recovery_failed", False) is False


def test_power_cycle_marks_on_recovery_failed_when_turn_on_fails_after_off():
    """OFF 成功後の ON 復旧が失敗した場合、送出例外に on_recovery_failed=True が付与されること。"""
    events = []
    rc = make_controller(retries=1, logger=lambda ev, **kw: events.append((ev, kw)))

    get_responses = [
        _resp(200),                      # check_connectivity
        _resp(200, {"state": "off"}),    # after turn_off -> OFF succeeded
        _resp(200, {"state": "off"}),    # after turn_on -> still OFF (failed)
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(200)):
        with pytest.raises(RelayOperationFailed) as exc_info:
            rc.power_cycle(off_duration=30, sleep_fn=lambda s: None)

    assert getattr(exc_info.value, "on_recovery_failed", False) is True
    assert any(ev == "relay_power_cycle_on_recovery_failed" for ev, _ in events)


def test_power_cycle_marks_on_recovery_failed_when_turn_off_timeout_and_on_recovery_fails():
    """turn_off タイムアウト後に finally の turn_on 復旧も失敗した場合、on_recovery_failed=True が付くこと。"""
    rc = make_controller(retries=1)
    calls = []

    def mock_post(url, **kwargs):
        calls.append(url)
        raise requests.ReadTimeout(f"timeout on {url}")

    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=_resp(200)), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", side_effect=mock_post):
        with pytest.raises(RelayOperationFailed) as exc_info:
            rc.power_cycle(off_duration=30, sleep_fn=lambda s: None)

    assert any("turn_off" in c for c in calls)
    assert any("turn_on" in c for c in calls)
    assert getattr(exc_info.value, "on_recovery_failed", False) is True


def test_power_cycle_no_on_recovery_when_state_confirmed_on():
    """turn_off 後に状態が確実に 'on' のままだった場合は余計な turn_on 復旧を行わず on_recovery_failed も False。"""
    rc = make_controller(retries=1)
    calls = []

    def mock_post(url, **kwargs):
        calls.append(url)
        return _resp(200)

    get_responses = [
        _resp(200),                     # check_connectivity
        _resp(200, {"state": "on"}),    # confirmed still on
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", side_effect=mock_post):
        with pytest.raises(RelayOperationFailed) as exc_info:
            rc.power_cycle(off_duration=30, sleep_fn=lambda s: None)

    assert any("turn_off" in c for c in calls)
    assert not any("turn_on" in c for c in calls)
    assert getattr(exc_info.value, "on_recovery_failed", False) is False


# -- H-8: non-dict / invalid JSON defense in get_state ---------------------

@pytest.mark.parametrize(
    "payload",
    [
        ["on"],
        None,
        "on",
        123,
        {"state": 123},
        {"state": None},
        {},
    ],
)
def test_get_state_rejects_non_dict_and_non_str_state_payloads(payload):
    rc = make_controller()
    resp = _resp(200)
    resp.json.return_value = payload
    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=resp):
        with pytest.raises(ValueError, match="unexpected HA state payload"):
            rc.get_state()


def test_set_state_retries_on_non_dict_json_payload():
    """get_state() が非辞書 JSON（配列等）を返しても TypeError で落ちずリトライして成功すること。"""
    rc = make_controller(retries=2)
    bad_resp = _resp(200)
    bad_resp.json.return_value = ["unexpected", "list"]
    good_resp = _resp(200, {"state": "on"})
    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=[bad_resp, good_resp]), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(200)):
        rc._set_state("on", sleep_fn=lambda s: None)


# -- M-6: allow_redirects=False and tuple timeout --------------------------

def test_http_requests_disable_redirects_and_use_tuple_timeout():
    rc10 = make_controller(timeout_seconds=10)
    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=_resp(200, {"state": "on"})) as mock_get, \
         patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(200)) as mock_post:
        rc10.check_connectivity()
        rc10.get_state()
        rc10._call_service("turn_on")

    assert mock_get.call_count == 2
    for call in mock_get.call_args_list:
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["timeout"] == (5, 10)
    assert mock_post.call_count == 1
    assert mock_post.call_args.kwargs["allow_redirects"] is False
    assert mock_post.call_args.kwargs["timeout"] == (5, 10)

    rc3 = make_controller(timeout_seconds=3)
    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=_resp(200, {"state": "on"})) as mock_get3, \
         patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=_resp(200)) as mock_post3:
        rc3.check_connectivity()
        rc3._call_service("turn_off")

    assert mock_get3.call_args.kwargs["timeout"] == (3, 3)
    assert mock_get3.call_args.kwargs["allow_redirects"] is False
    assert mock_post3.call_args.kwargs["timeout"] == (3, 3)
    assert mock_post3.call_args.kwargs["allow_redirects"] is False


def test_check_connectivity_rejects_3xx_redirect():
    rc = make_controller()
    resp = _resp(302)
    resp.ok = True  # requests.Response.ok is True for 3xx
    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=resp):
        with pytest.raises(HomeAssistantUnreachable):
            rc.check_connectivity()


@pytest.mark.parametrize("status_code", [301, 302, 307, 308])
def test_get_state_and_call_service_reject_3xx_redirect(status_code):
    """get_state() と _call_service() は 3xx リダイレクトを HTTPError として拒否し、
    _set_state() のリトライ／失敗経路に乗ること。"""
    rc = make_controller(retries=2)
    redir_resp = _resp(status_code, {"state": "on"})
    redir_resp.ok = True
    redir_resp.raise_for_status.side_effect = None  # requests.raise_for_status does not raise on 3xx

    with patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=redir_resp):
        with pytest.raises(requests.HTTPError, match=f"HTTP {status_code}"):
            rc.get_state()

    with patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=redir_resp):
        with pytest.raises(requests.HTTPError, match=f"HTTP {status_code}"):
            rc._call_service("turn_on")

    # _set_state でも 3xx は成功扱いされずリトライの上で RelayOperationFailed になる
    with patch("router_monitor.relay.home_assistant.requests.Session.post", return_value=redir_resp) as mock_post, \
         patch("router_monitor.relay.home_assistant.requests.Session.get", return_value=_resp(200, {"state": "on"})):
        with pytest.raises(RelayOperationFailed):
            rc._set_state("on", sleep_fn=lambda s: None)
    assert mock_post.call_count == 2


@pytest.mark.parametrize("initial_state", ["unavailable", "unknown"])
def test_ensure_on_attempts_recovery_and_fails_if_state_stays_non_on(initial_state):
    """get_state() が unavailable / unknown を返した場合、ensure_on() は成功扱いにせず
    turn_on 復旧を試行し、'on' を確認できなければ RelayOperationFailed を送出すること。"""
    events = []
    rc = make_controller(retries=1, logger=lambda ev, **kw: events.append((ev, kw)))
    calls = []

    def mock_post(url, **kwargs):
        calls.append(url)
        return _resp(200)

    get_responses = [
        _resp(200, {"state": initial_state}),  # initial get_state()
        _resp(200, {"state": initial_state}),  # get_state() after turn_on -> still not "on"
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", side_effect=mock_post):
        with pytest.raises(RelayOperationFailed):
            rc.ensure_on(sleep_fn=lambda s: None)

    assert any("turn_on" in c for c in calls)
    assert any(
        ev == "relay_unexpected_off_detected_recovering" and kw.get("state") == initial_state
        for ev, kw in events
    )
    assert any(ev == "relay_ensure_on_failed" for ev, _ in events)


@pytest.mark.parametrize("initial_state", ["unavailable", "unknown"])
def test_ensure_on_recovers_when_unavailable_or_unknown_becomes_on(initial_state):
    """unavailable / unknown 状態から turn_on 試行後に 'on' が確認できれば成功終了すること。"""
    rc = make_controller(retries=1)
    calls = []

    def mock_post(url, **kwargs):
        calls.append(url)
        return _resp(200)

    get_responses = [
        _resp(200, {"state": initial_state}),
        _resp(200, {"state": "on"}),
    ]

    with patch("router_monitor.relay.home_assistant.requests.Session.get", side_effect=get_responses), \
         patch("router_monitor.relay.home_assistant.requests.Session.post", side_effect=mock_post):
        rc.ensure_on(sleep_fn=lambda s: None)

    assert any("turn_on" in c for c in calls)


# -- M-9: requests.Session reuse & close() ---------------------------------

def test_relay_controller_uses_injected_session_and_does_not_close_it():
    fake_session = MagicMock(spec=requests.Session)
    fake_session.get.return_value = _resp(200, {"state": "on"})
    fake_session.post.return_value = _resp(200)

    rc = make_controller(session=fake_session)
    rc.check_connectivity()
    assert rc.get_state() == "on"
    rc._call_service("turn_on")

    assert fake_session.get.call_count == 2
    assert fake_session.post.call_count == 1

    # 外部注入した Session は close() で勝手に閉じない
    rc.close()
    fake_session.close.assert_not_called()


def test_relay_controller_closes_owned_session():
    rc = make_controller()
    with patch.object(rc._session, "close") as mock_close:
        rc.close()
    mock_close.assert_called_once()


def test_power_cycle_turn_off_then_auth_error_still_attempts_turn_on():
    import pytest

    rc = make_controller(retries=1)
    post_calls = []

    def fake_post(url, **kwargs):
        post_calls.append(url)
        if "turn_off" in url:
            return _resp(200)
        # ON 復旧も 401 で失敗する最悪ケース
        return _resp(401)

    get_calls = 0

    def fake_get(url, **kwargs):
        nonlocal get_calls
        get_calls += 1
        if get_calls == 1:
            return _resp(200, {"state": "on"})  # check_connectivity
        return _resp(401)  # turn_off 後の get_state が 401

    with (
        patch.object(rc._session, "post", side_effect=fake_post),
        patch.object(rc._session, "get", side_effect=fake_get),
    ):
        with pytest.raises(HomeAssistantAuthError) as exc_info:
            rc.power_cycle(off_duration=1, sleep_fn=lambda _s: None)

    assert any("turn_off" in u for u in post_calls)
    assert any("turn_on" in u for u in post_calls)
    assert exc_info.value.on_recovery_failed is True


def test_power_cycle_off_wait_interruptible_by_stop_event():
    import threading
    import time

    rc = make_controller(retries=1, sleep_fn=lambda _s: None)
    post_calls = []
    stop_event = threading.Event()

    def fake_post(url, **kwargs):
        post_calls.append(url)
        return _resp(200)

    states = iter(["on", "off", "on"])

    def fake_get(url, **kwargs):
        st = next(states)
        if st == "off":
            # OFF 確認完了時点で停止シグナルが入る状況を模擬
            stop_event.set()
        return _resp(200, {"state": st})

    t0 = time.monotonic()
    with (
        patch.object(rc._session, "post", side_effect=fake_post),
        patch.object(rc._session, "get", side_effect=fake_get),
    ):
        rc.power_cycle(off_duration=60, stop_event=stop_event)
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert any("turn_off" in u for u in post_calls)
    assert any("turn_on" in u for u in post_calls)


def test_power_cycle_aborts_turn_off_retries_when_stop_event_set():
    import threading

    import pytest

    rc = make_controller(retries=3, retry_interval_seconds=10, sleep_fn=lambda _s: None)
    stop_event = threading.Event()
    post_calls = []

    def fake_post(url, **kwargs):
        post_calls.append(url)
        if "turn_off" in url:
            stop_event.set()
            return _resp(500)
        return _resp(200)

    def fake_get(url, **kwargs):
        return _resp(200, {"state": "on"})

    with (
        patch.object(rc._session, "post", side_effect=fake_post),
        patch.object(rc._session, "get", side_effect=fake_get),
    ):
        with pytest.raises(RelayOperationFailed):
            rc.power_cycle(off_duration=30, stop_event=stop_event)

    # 1回目の turn_off で stop_event が立ったため、2回目・3回目の turn_off は実行されず即中断される
    assert sum(1 for u in post_calls if "turn_off" in u) == 1





