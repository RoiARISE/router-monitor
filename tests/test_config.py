import os
import tempfile
from pathlib import Path

import pytest

from router_monitor.config import load_config


ENV_KEYS = ["HA_TOKEN", "DISCORD_WEBHOOK_URL", "MISSKEY_API_TOKEN", "MISSKEY_INSTANCE_URL"]


@pytest.fixture(autouse=True)
def clean_env():
    """load_dotenv mutates the process environment, so each test must
    start from a clean slate regardless of execution order."""
    saved = {k: os.environ.pop(k, None) for k in ENV_KEYS}
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v



VALID_YAML = """
ping_targets:
  router_lan_ip: "192.168.0.1"
  external:
    - "1.1.1.1"
    - "8.8.8.8"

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
  entity_id: "switch.switchbot_plug_router"
  request_timeout_seconds: 10
  retries: 3
  retry_interval_seconds: 5

notify:
  discord_enabled: true
  misskey_enabled: false

logging:
  events_path: "data/events.jsonl"
  reboots_path: "data/reboots.jsonl"

arp:
  enabled: true
  interface: "wlan0"
"""

VALID_ENV = """
HA_TOKEN=test_token_123
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/test
"""


def _write(tmp, name, content):
    path = Path(tmp) / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_load_valid_config():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", VALID_YAML)
        env_path = _write(tmp, ".env", VALID_ENV)

        config = load_config(config_path, env_path)

        assert config.ping_targets.router_lan_ip == "192.168.0.1"
        assert config.ping_targets.external == ["1.1.1.1", "8.8.8.8"]
        assert config.thresholds.fail_threshold == 6
        assert config.thresholds.failed_resume_seconds == 300  # default applied
        assert config.interval_seconds == 30
        assert config.home_assistant.entity_id == "switch.switchbot_plug_router"
        assert config.home_assistant.token == "test_token_123"
        assert config.notify.discord_enabled is True
        assert config.notify.discord_webhook_url == "https://discord.com/api/webhooks/test"
        assert config.arp.enabled is True
        assert config.arp.interface == "wlan0"


def test_missing_required_key_raises():
    broken_yaml = VALID_YAML.replace("fail_threshold: 6", "wrong_key: 6")
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", broken_yaml)
        env_path = _write(tmp, ".env", VALID_ENV)

        try:
            load_config(config_path, env_path)
            assert False, "expected ValueError"
        except ValueError as e:
            assert "必須の設定キーが不足しています" in str(e)


def test_missing_ha_token_raises():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", VALID_YAML)
        env_path = _write(tmp, ".env", "")  # no HA_TOKEN

        try:
            load_config(config_path, env_path)
            assert False, "expected ValueError"
        except ValueError as e:
            assert "HA_TOKEN" in str(e)


def test_discord_enabled_without_webhook_does_not_raise():
    """discord_enabled=true でも DISCORD_WEBHOOK_URL 未設定はエラーにならない。
    Notifier.from_config() がスキップするため config 読み込み自体は成功する。"""
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", VALID_YAML)
        env_path = _write(tmp, ".env", "HA_TOKEN=abc\n")  # no webhook url

        config = load_config(config_path, env_path)
        # 読み込みは成功し、webhook_url が空文字のまま
        assert config.notify.discord_enabled is True
        assert config.notify.discord_webhook_url == ""


def test_arp_defaults_when_section_missing():
    yaml_without_arp = VALID_YAML.replace(
        """
arp:
  enabled: true
  interface: "wlan0"
""",
        "",
    )
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", yaml_without_arp)
        env_path = _write(tmp, ".env", VALID_ENV)

        config = load_config(config_path, env_path)
        assert config.arp.enabled is False
        assert config.arp.interface == "eth0"


def test_empty_config_file_raises():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", "")
        env_path = _write(tmp, ".env", VALID_ENV)

        try:
            load_config(config_path, env_path)
            assert False, "expected ValueError"
        except ValueError as e:
            assert "空" in str(e) or "empty" in str(e)


def test_validation_rejects_non_positive_numbers():
    invalid_yaml = VALID_YAML.replace("interval_seconds: 30", "interval_seconds: 0")
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", invalid_yaml)
        env_path = _write(tmp, ".env", VALID_ENV)
        with pytest.raises(ValueError, match="interval_seconds"):
            load_config(config_path, env_path)


def test_upstream_reboot_thresholds_defaults_and_validation():
    # デフォルトは 0, 0
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", VALID_YAML)
        env_path = _write(tmp, ".env", VALID_ENV)
        config = load_config(config_path, env_path)
        assert config.thresholds.upstream_reboot_after_seconds == 0
        assert config.thresholds.upstream_reboot_after_seconds_limited == 0

    # 正常な設定値
    custom_yaml = VALID_YAML.replace(
        "verify_success_required: 3",
        "verify_success_required: 3\n  upstream_reboot_after_seconds: 600\n  upstream_reboot_after_seconds_limited: 300",
    )
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", custom_yaml)
        env_path = _write(tmp, ".env", VALID_ENV)
        config = load_config(config_path, env_path)
        assert config.thresholds.upstream_reboot_after_seconds == 600
        assert config.thresholds.upstream_reboot_after_seconds_limited == 300

    # 負の数値はエラー
    neg_yaml = VALID_YAML.replace(
        "verify_success_required: 3",
        "verify_success_required: 3\n  upstream_reboot_after_seconds: -1",
    )
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", neg_yaml)
        env_path = _write(tmp, ".env", VALID_ENV)
        with pytest.raises(ValueError, match="upstream_reboot_after_seconds"):
            load_config(config_path, env_path)

    # limited > normal はエラー
    inv_yaml = VALID_YAML.replace(
        "verify_success_required: 3",
        "verify_success_required: 3\n  upstream_reboot_after_seconds: 300\n  upstream_reboot_after_seconds_limited: 600",
    )
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", inv_yaml)
        env_path = _write(tmp, ".env", VALID_ENV)
        with pytest.raises(ValueError, match="upstream_reboot_after_seconds_limited は upstream_reboot_after_seconds 以下"):
            load_config(config_path, env_path)


def test_session_reset_and_quiet_hours_config():
    # デフォルト値の確認
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", VALID_YAML)
        env_path = _write(tmp, ".env", VALID_ENV)
        config = load_config(config_path, env_path)
        assert config.thresholds.session_reset_seconds == 1800
        assert config.notify.quiet_hours_enabled is False
        assert config.notify.quiet_hours_start == "23:00"
        assert config.notify.quiet_hours_end == "07:00"

    # カスタム設定
    custom_yaml = VALID_YAML.replace(
        "verify_success_required: 3",
        "verify_success_required: 3\n  session_reset_seconds: 3600",
    ).replace(
        "discord_enabled: true",
        "discord_enabled: true\n  quiet_hours_enabled: true\n  quiet_hours_start: '00:00'\n  quiet_hours_end: '06:00'",
    )
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", custom_yaml)
        env_path = _write(tmp, ".env", VALID_ENV)
        config = load_config(config_path, env_path)
        assert config.thresholds.session_reset_seconds == 3600
        assert config.notify.quiet_hours_enabled is True
        assert config.notify.quiet_hours_start == "00:00"
        assert config.notify.quiet_hours_end == "06:00"


def test_missing_interval_seconds_raises_value_error():
    broken = VALID_YAML.replace("interval_seconds: 30", "")
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", broken)
        env_path = _write(tmp, ".env", VALID_ENV)
        with pytest.raises(ValueError, match="必須の設定キーが不足しています"):
            load_config(config_path, env_path)


def test_load_config_does_not_mutate_os_environ():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", VALID_YAML)
        env_path = _write(tmp, ".env", VALID_ENV)
        assert "HA_TOKEN" not in os.environ
        load_config(config_path, env_path)
        assert "HA_TOKEN" not in os.environ


def test_validation_rejects_invalid_ha_quiet_hours_and_upstream_combo():
    with tempfile.TemporaryDirectory() as tmp:
        env_path = _write(tmp, ".env", VALID_ENV)

        bad_url = VALID_YAML.replace("http://localhost:8123", "ftp://localhost:8123")
        with pytest.raises(ValueError, match="base_url"):
            load_config(_write(tmp, "bad_url.yaml", bad_url), env_path)

        bad_retries = VALID_YAML.replace("retries: 3", "retries: 0")
        with pytest.raises(ValueError, match="retries"):
            load_config(_write(tmp, "bad_retries.yaml", bad_retries), env_path)

        bad_qh = VALID_YAML.replace("discord_enabled: true", "discord_enabled: true\n  quiet_hours_start: '99:99'")
        with pytest.raises(ValueError, match="quiet_hours_start"):
            load_config(_write(tmp, "bad_qh.yaml", bad_qh), env_path)

        bad_limited = VALID_YAML.replace(
            "verify_success_required: 3",
            "verify_success_required: 3\n  upstream_reboot_after_seconds: 0\n  upstream_reboot_after_seconds_limited: 300",
        )
        with pytest.raises(ValueError, match="upstream_reboot_after_seconds が 0"):
            load_config(_write(tmp, "bad_limited.yaml", bad_limited), env_path)

        null_arp = VALID_YAML.replace("arp:\n  enabled: true\n  interface: \"wlan0\"", "arp:")
        cfg = load_config(_write(tmp, "null_arp.yaml", null_arp), env_path)
        assert cfg.arp.enabled is False
        assert cfg.logging.events_max_bytes == 10 * 1024 * 1024
        assert cfg.logging.events_backup_count == 5
        assert cfg.notify.misskey_visibility == "specified"

        bad_vis = VALID_YAML.replace("misskey_enabled: false", "misskey_enabled: false\n  misskey_visibility: 'friends'")
        with pytest.raises(ValueError, match="misskey_visibility"):
            load_config(_write(tmp, "bad_vis.yaml", bad_vis), env_path)


