from pathlib import Path
from unittest.mock import patch

from check_env import EnvChecker
from router_monitor.relay.home_assistant import (
    HomeAssistantAuthError,
    HomeAssistantUnreachable,
)

VALID_YAML = """
ping_targets:
  router_lan_ip: "192.168.0.1"
  external:
    - "1.1.1.1"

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
  entity_id: "switch.my_plug"
  request_timeout_seconds: 10
  retries: 3
  retry_interval_seconds: 5

notify:
  discord_enabled: false
  misskey_enabled: false

logging:
  events_path: "data/events.jsonl"
  reboots_path: "data/reboots.jsonl"
"""

VALID_ENV = "HA_TOKEN=real_token_value\n"


def _prepare(tmp_path: Path, yaml_text: str = VALID_YAML, env_text: str = VALID_ENV):
    (tmp_path / "data").mkdir(exist_ok=True)
    cfg_p = tmp_path / "config.yaml"
    env_p = tmp_path / ".env"
    cfg_p.write_text(yaml_text, encoding="utf-8")
    env_p.write_text(env_text, encoding="utf-8")
    return str(cfg_p), str(env_p)


def test_check_env_all_ok(tmp_path):
    cfg_p, env_p = _prepare(tmp_path)
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 0
    out = checker.format_results(use_color=False)
    assert "すべてのチェックが通りました" in out


def test_check_env_missing_config_and_template_token(tmp_path):
    env_p = tmp_path / ".env"
    env_p.write_text("HA_TOKEN=your_home_assistant_long_lived_token_here\n", encoding="utf-8")

    checker = EnvChecker()
    code = checker.run(str(tmp_path / "missing.yaml"), str(env_p))
    assert code == 2
    msgs = [r.msg for r in checker.results if r.level == "error"]
    assert any("config.yaml が見つかりません" in m for m in msgs)
    assert any("テンプレートのまま" in m for m in msgs)


def test_check_env_warns_on_missing_discord_and_misskey_credentials(tmp_path):
    yaml_text = VALID_YAML.replace("discord_enabled: false", "discord_enabled: true").replace(
        "misskey_enabled: false", "misskey_enabled: true"
    )
    cfg_p, env_p = _prepare(tmp_path, yaml_text=yaml_text)
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 1
    warns = [r.msg for r in checker.results if r.level == "warn"]
    assert any("DISCORD_WEBHOOK_URL" in m for m in warns)
    assert any("MISSKEY_API_TOKEN" in m for m in warns)


def test_check_env_catches_full_config_validation_errors(tmp_path):
    bad_yaml = VALID_YAML.replace("interval_seconds: 30", "interval_seconds: 0")
    cfg_p, env_p = _prepare(tmp_path, yaml_text=bad_yaml)
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 2
    assert any("interval_seconds" in r.msg for r in checker.results if r.level == "error")


def test_check_env_ha_connectivity_checks_entity(tmp_path):
    cfg_p, env_p = _prepare(tmp_path)

    with patch("router_monitor.relay.home_assistant.RelayController.check_connectivity", return_value=None):
        c_ok = EnvChecker()
        assert c_ok.run(cfg_p, env_p, check_ha=True) == 0
        assert any("switch.my_plug" in r.msg for r in c_ok.results if r.level == "ok")

    with patch(
        "router_monitor.relay.home_assistant.RelayController.check_connectivity",
        side_effect=HomeAssistantAuthError("HTTP 401"),
    ):
        c_auth = EnvChecker()
        assert c_auth.run(cfg_p, env_p, check_ha=True) == 2

    with patch(
        "router_monitor.relay.home_assistant.RelayController.check_connectivity",
        side_effect=HomeAssistantUnreachable("entity switch.my_plug not found (HTTP 404)"),
    ):
        c_404 = EnvChecker()
        assert c_404.run(cfg_p, env_p, check_ha=True) == 2
        assert any("見つかりません" in r.msg for r in c_404.results if r.level == "error")

    with patch(
        "router_monitor.relay.home_assistant.RelayController.check_connectivity",
        side_effect=HomeAssistantUnreachable("connection refused"),
    ):
        c_net = EnvChecker()
        assert c_net.run(cfg_p, env_p, check_ha=True) == 2


def test_check_env_graceful_without_pyyaml(tmp_path):
    import builtins

    checker = EnvChecker()

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "yaml" or name.startswith("router_monitor.config"):
            raise ImportError("No module named 'yaml'")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=fake_import):
        checker.check_full_config_validation(str(tmp_path / "c.yaml"), str(tmp_path / ".env"))
    assert checker.exit_code() == 0
