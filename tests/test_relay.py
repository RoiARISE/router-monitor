"""Relay Protocol・RelayOperationFailed 正式属性・RelayController.from_config / Session 注入のテスト。"""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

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
from router_monitor.relay import (
    HomeAssistantAuthError,
    HomeAssistantUnreachable,
    Relay,
    RelayController,
    RelayOperationFailed,
)


def _make_config(tmp_path: Path) -> Config:
    return Config(
        ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1"]),
        thresholds=Thresholds(
            fail_threshold=6,
            cooldown_seconds=90,
            reboot_lock_seconds=300,
            max_retry=3,
            verify_success_required=3,
        ),
        interval_seconds=30,
        power_cycle=PowerCycle(off_duration_seconds=45),
        home_assistant=HomeAssistantConfig(
            base_url="http://ha.local:8123/",
            entity_id="switch.router_plug",
            request_timeout_seconds=12,
            retries=4,
            retry_interval_seconds=2,
            token="secret-token",
        ),
        notify=NotifyConfig(discord_enabled=False, misskey_enabled=False),
        logging=LoggingConfig(
            events_path=str(tmp_path / "events.jsonl"),
            reboots_path=str(tmp_path / "reboots.jsonl"),
        ),
        arp=ArpConfig(enabled=False),
    )


def _resp(status_code: int = 200, json_body=None) -> MagicMock:
    r = MagicMock(spec=requests.Response)
    r.status_code = status_code
    r.ok = 200 <= status_code < 300
    r.json.return_value = {} if json_body is None else json_body
    if not r.ok:
        r.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    else:
        r.raise_for_status.side_effect = None
    return r


def test_relay_controller_satisfies_relay_protocol():
    rc = RelayController(
        base_url="http://localhost:8123",
        token="tok",
        entity_id="switch.router",
    )
    assert isinstance(rc, Relay)
    rc.close()


def test_custom_class_satisfies_relay_protocol():
    class DummyRelay:
        def get_state(self) -> str:
            return "on"

        def turn_on(self) -> None:
            pass

        def turn_off(self) -> None:
            pass

        def ensure_on(self) -> bool:
            return True

        def power_cycle(self, off_duration: int | None = None) -> None:
            pass

        def close(self) -> None:
            pass

    assert isinstance(DummyRelay(), Relay)


def test_relay_operation_failed_formal_attributes_and_backward_compat():
    # 従来の位置引数 1 つのみの呼び出しと完全互換
    err_default = RelayOperationFailed("simple error")
    assert str(err_default) == "simple error"
    assert err_default.last_state is None
    assert err_default.service_called is False
    assert err_default.on_recovery_failed is False

    # キーワード引数で正式属性を指定可能
    err_full = RelayOperationFailed(
        "detailed error",
        last_state="off",
        service_called=True,
        on_recovery_failed=True,
    )
    assert str(err_full) == "detailed error"
    assert err_full.last_state == "off"
    assert err_full.service_called is True
    assert err_full.on_recovery_failed is True


def test_relay_controller_from_config_defaults_and_timeout_override(tmp_path):
    cfg = _make_config(tmp_path)
    events = []
    sleeps = []

    rc = RelayController.from_config(
        cfg,
        logger=lambda ev, **kw: events.append((ev, kw)),
        sleep_fn=lambda s: sleeps.append(s),
    )
    try:
        assert isinstance(rc, Relay)
        assert rc.base_url == "http://ha.local:8123"
        assert rc.entity_id == "switch.router_plug"
        assert rc.timeout == 12
        assert rc.retries == 4
        assert rc.retry_interval == 2
        assert rc.default_off_duration == 45
        assert rc.headers["Authorization"] == "Bearer secret-token"
    finally:
        rc.close()

    # timeout 上書き (例: check_env.py の短縮タイムアウト)
    rc_short = RelayController.from_config(cfg, timeout=3)
    try:
        assert rc_short.timeout == 3
        assert rc_short._request_timeout() == (3, 3)
    finally:
        rc_short.close()


def test_relay_controller_from_config_session_ownership(tmp_path):
    cfg = _make_config(tmp_path)

    # 外部 Session 注入時は close() で閉じない
    injected = MagicMock(spec=requests.Session)
    injected.get.return_value = _resp(200, {"state": "on"})
    injected.post.return_value = _resp(200)

    rc_ext = RelayController.from_config(cfg, session=injected, sleep_fn=lambda _: None)
    assert rc_ext.ensure_on() is True
    rc_ext.turn_on()
    assert injected.get.call_count == 2
    assert injected.post.call_count == 1
    rc_ext.close()
    injected.close.assert_not_called()

    # 自社生成 Session は close() で閉じる
    rc_own = RelayController.from_config(cfg)
    with patch.object(rc_own._session, "close") as mock_close:
        rc_own.close()
    mock_close.assert_called_once()


def test_relay_controller_turn_on_turn_off_and_default_off_duration(tmp_path):
    cfg = _make_config(tmp_path)
    sleeps = []
    injected = MagicMock(spec=requests.Session)
    injected.post.return_value = _resp(200)
    injected.get.side_effect = [
        _resp(200, {"state": "off"}),  # turn_off check
        _resp(200, {"state": "on"}),   # turn_on check
        _resp(200),                    # power_cycle check_connectivity
        _resp(200, {"state": "off"}),  # power_cycle off
        _resp(200, {"state": "on"}),   # power_cycle on
    ]

    rc = RelayController.from_config(
        cfg,
        session=injected,
        sleep_fn=lambda s: sleeps.append(s),
    )
    rc.turn_off()
    rc.turn_on()
    rc.power_cycle()  # off_duration=None -> default_off_duration (45)

    assert 45 in sleeps
    assert HomeAssistantUnreachable is not None
    assert HomeAssistantAuthError is not None
