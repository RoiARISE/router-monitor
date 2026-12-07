from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import manual_relay_test
from router_monitor.relay.home_assistant import (
    HomeAssistantAuthError,
    HomeAssistantUnreachable,
    RelayOperationFailed,
)


def _dummy_config():
    return SimpleNamespace(
        home_assistant=SimpleNamespace(
            base_url="http://localhost:8123",
            token="dummy_token",
            entity_id="switch.router_plug",
            request_timeout_seconds=10,
            retries=3,
            retry_interval_seconds=1,
        ),
        power_cycle=SimpleNamespace(off_duration_seconds=30),
    )


@pytest.mark.parametrize("bad_duration", ["0", "-5", "601", "9999"])
def test_off_duration_out_of_range_exits_1(bad_duration, capsys):
    with patch("manual_relay_test.load_config") as mock_load:
        rc = manual_relay_test.main(["--off-duration", bad_duration, "--yes"])
    assert rc == 1
    mock_load.assert_not_called()
    captured = capsys.readouterr()
    assert "--off-duration" in captured.err


def test_load_config_error_outputs_stderr_and_exits_1(capsys):
    with patch("manual_relay_test.load_config", side_effect=FileNotFoundError("config.yaml not found")):
        rc = manual_relay_test.main(["--yes"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "設定の読み込みに失敗しました" in captured.err
    assert "config.yaml not found" in captured.err


@pytest.mark.parametrize("user_input", ["", "n", "no", "N"])
def test_confirmation_prompt_reject_aborts_without_relay_call(user_input, capsys):
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config") as mock_from_cfg, \
         patch("builtins.input", return_value=user_input):
        rc = manual_relay_test.main(["--off-duration", "10"])
    assert rc == 1
    mock_from_cfg.assert_not_called()
    captured = capsys.readouterr()
    assert "中止" in captured.out


def test_confirmation_prompt_eof_aborts_cleanly(capsys):
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config") as mock_from_cfg, \
         patch("builtins.input", side_effect=EOFError):
        rc = manual_relay_test.main(["--off-duration", "10"])
    assert rc == 1
    mock_from_cfg.assert_not_called()
    captured = capsys.readouterr()
    assert "中止" in captured.err


@pytest.mark.parametrize("user_input", ["y", "Y", "yes", "YES"])
def test_confirmation_prompt_approve_runs_power_cycle_and_closes_relay(user_input, capsys):
    cfg = _dummy_config()
    mock_relay = MagicMock()
    mock_relay.get_state.side_effect = ["on", "on"]
    with patch("manual_relay_test.load_config", return_value=cfg), \
         patch("manual_relay_test.RelayController.from_config", return_value=mock_relay) as mock_from_cfg, \
         patch("builtins.input", return_value=user_input):
        rc = manual_relay_test.main(["--off-duration", "15"])
    assert rc == 0
    mock_from_cfg.assert_called_once_with(cfg)
    mock_relay.check_connectivity.assert_called_once()
    mock_relay.power_cycle.assert_called_once_with(off_duration=15)
    assert mock_relay.get_state.call_count == 2
    mock_relay.close.assert_called_once()
    assert "テスト成功" in capsys.readouterr().out


def test_yes_flag_skips_prompt_and_runs_power_cycle():
    mock_relay = MagicMock()
    mock_relay.get_state.side_effect = ["on", "on"]
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config", return_value=mock_relay), \
         patch("builtins.input") as mock_input:
        rc = manual_relay_test.main(["--off-duration", "1", "--yes"])
    assert rc == 0
    mock_input.assert_not_called()
    mock_relay.power_cycle.assert_called_once_with(off_duration=1)
    mock_relay.close.assert_called_once()


def test_dry_run_checks_only_without_prompt_or_power_cycle(capsys):
    mock_relay = MagicMock()
    mock_relay.get_state.return_value = "on"
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config", return_value=mock_relay), \
         patch("builtins.input") as mock_input:
        rc = manual_relay_test.main(["--dry-run"])
    assert rc == 0
    mock_input.assert_not_called()
    mock_relay.check_connectivity.assert_called_once()
    mock_relay.get_state.assert_called_once()
    mock_relay.power_cycle.assert_not_called()
    mock_relay.close.assert_called_once()
    assert "ドライラン完了" in capsys.readouterr().out


@pytest.mark.parametrize(
    "exc",
    [
        HomeAssistantUnreachable("connection refused"),
        HomeAssistantAuthError("HTTP 401"),
        RuntimeError("unexpected"),
    ],
)
def test_check_connectivity_errors_handled_without_traceback(exc, capsys):
    mock_relay = MagicMock()
    mock_relay.check_connectivity.side_effect = exc
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config", return_value=mock_relay):
        rc = manual_relay_test.main(["--yes"])
    assert rc == 1
    captured = capsys.readouterr()
    assert str(exc) in captured.err
    mock_relay.power_cycle.assert_not_called()
    mock_relay.close.assert_called_once()


def test_get_state_before_error_handled_without_traceback(capsys):
    mock_relay = MagicMock()
    mock_relay.get_state.side_effect = RuntimeError("timeout on get_state")
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config", return_value=mock_relay):
        rc = manual_relay_test.main(["--yes"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "timeout on get_state" in captured.err
    mock_relay.power_cycle.assert_not_called()
    mock_relay.close.assert_called_once()


@pytest.mark.parametrize(
    "exc",
    [
        HomeAssistantUnreachable("unreachable"),
        HomeAssistantAuthError("bad token"),
        RelayOperationFailed("switch stayed off"),
        RuntimeError("unexpected power_cycle error"),
    ],
)
def test_power_cycle_errors_handled_without_traceback(exc, capsys):
    mock_relay = MagicMock()
    mock_relay.get_state.return_value = "on"
    mock_relay.power_cycle.side_effect = exc
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config", return_value=mock_relay):
        rc = manual_relay_test.main(["--yes"])
    assert rc == 1
    captured = capsys.readouterr()
    assert str(exc) in captured.err
    mock_relay.close.assert_called_once()


def test_get_state_after_error_handled_without_traceback(capsys):
    mock_relay = MagicMock()
    mock_relay.get_state.side_effect = ["on", HomeAssistantUnreachable("lost connection")]
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config", return_value=mock_relay):
        rc = manual_relay_test.main(["--yes"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "lost connection" in captured.err
    mock_relay.close.assert_called_once()


def test_final_state_not_on_returns_1(capsys):
    mock_relay = MagicMock()
    mock_relay.get_state.side_effect = ["on", "off"]
    with patch("manual_relay_test.load_config", return_value=_dummy_config()), \
         patch("manual_relay_test.RelayController.from_config", return_value=mock_relay):
        rc = manual_relay_test.main(["--yes"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "'off'" in captured.err
    mock_relay.close.assert_called_once()


def test_manual_relay_test_refuses_when_monitor_lock_held(tmp_path, capsys):
    import fcntl
    import os

    cfg = _dummy_config()
    cfg.logging = SimpleNamespace(events_path=str(tmp_path / "events.jsonl"))
    lock_path = tmp_path / ".router-monitor.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    fp = os.fdopen(fd, "r+", encoding="utf-8")
    fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with (
            patch("manual_relay_test.load_config", return_value=cfg),
            patch("manual_relay_test.RelayController.from_config") as mock_from_cfg,
        ):
            rc = manual_relay_test.main(["--off-duration", "10", "--yes"])
        assert rc == 1
        mock_from_cfg.assert_not_called()
        assert "稼働中" in capsys.readouterr().err
    finally:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        fp.close()
