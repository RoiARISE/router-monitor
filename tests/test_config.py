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

        with pytest.raises(ValueError, match="必須の設定キーが不足しています"):
            load_config(config_path, env_path)


def test_missing_ha_token_raises():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "config.yaml", VALID_YAML)
        env_path = _write(tmp, ".env", "")  # no HA_TOKEN

        with pytest.raises(ValueError, match="HA_TOKEN"):
            load_config(config_path, env_path)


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

        with pytest.raises(ValueError, match="空|empty"):
            load_config(config_path, env_path)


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
        assert cfg.notify.misskey_visibility == "home"

        bad_combo = (
            VALID_YAML.replace("request_timeout_seconds: 10", "request_timeout_seconds: 120")
            .replace("retries: 3", "retries: 10")
            .replace("off_duration_seconds: 30", "off_duration_seconds: 600")
        )
        with pytest.raises(ValueError, match="安全上限"):
            load_config(_write(tmp, "bad_combo.yaml", bad_combo), env_path)

        bad_vis = VALID_YAML.replace("misskey_enabled: false", "misskey_enabled: false\n  misskey_visibility: 'friends'")
        with pytest.raises(ValueError, match="misskey_visibility"):
            load_config(_write(tmp, "bad_vis.yaml", bad_vis), env_path)


def test_invalid_yaml_syntax_raises_value_error():
    with tempfile.TemporaryDirectory() as tmp:
        config_path = _write(tmp, "broken.yaml", "ping_targets: [unterminated\n")
        env_path = _write(tmp, ".env", VALID_ENV)
        with pytest.raises(ValueError, match="config.yaml の構文が不正です"):
            load_config(config_path, env_path)


@pytest.mark.parametrize(
    "bad_ip",
    ['""', '"   "', '"-c"', '"192.168.0.1 192.168.0.2"', '" 192.168.0.1 "', '"192.168.0.1\\nfoo"', "null", "123"],
)
def test_validation_rejects_invalid_router_lan_ip(bad_ip):
    with tempfile.TemporaryDirectory() as tmp:
        env_path = _write(tmp, ".env", VALID_ENV)
        bad_yaml = VALID_YAML.replace('"192.168.0.1"', bad_ip)
        with pytest.raises(ValueError, match="router_lan_ip"):
            load_config(_write(tmp, "c.yaml", bad_yaml), env_path)


@pytest.mark.parametrize(
    "bad_ext",
    [
        "    - null\n",
        "    - 123\n",
        '    - ""\n',
        '    - "-W"\n',
        '    - "1.1.1.1 8.8.8.8"\n',
        '    - "1.1.1.1\\tfoo"\n',
    ],
)
def test_validation_rejects_invalid_external_targets(bad_ext):
    with tempfile.TemporaryDirectory() as tmp:
        env_path = _write(tmp, ".env", VALID_ENV)
        bad_yaml = VALID_YAML.replace('    - "1.1.1.1"\n    - "8.8.8.8"\n', bad_ext)
        with pytest.raises(ValueError, match="ping_targets.external"):
            load_config(_write(tmp, "c.yaml", bad_yaml), env_path)


def test_arp_interface_null_normalizes_to_empty_and_invalid_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        env_path = _write(tmp, ".env", VALID_ENV)

        null_iface_yaml = VALID_YAML.replace('interface: "wlan0"', "interface: null")
        cfg = load_config(_write(tmp, "null_iface.yaml", null_iface_yaml), env_path)
        assert cfg.arp.interface == ""

        for bad_iface in ['"../etc/passwd"', '".."', '"-f"', '"eth0;id"', '"eth 0"']:
            bad_yaml = VALID_YAML.replace('"wlan0"', bad_iface)
            with pytest.raises(ValueError, match="arp.interface"):
                load_config(_write(tmp, "bad_iface.yaml", bad_yaml), env_path)


@pytest.mark.parametrize(
    "bad_entity",
    [
        '"../services/switch"',
        '"switch.plug?foo=1"',
        '"switch.plug#frag"',
        '"SWITCH.PLUG"',
        '"switchonly"',
        '"switch.a.b"',
        '"switch.plug/extra"',
    ],
)
def test_validation_rejects_invalid_entity_id(bad_entity):
    with tempfile.TemporaryDirectory() as tmp:
        env_path = _write(tmp, ".env", VALID_ENV)
        bad_yaml = VALID_YAML.replace('"switch.switchbot_plug_router"', bad_entity)
        with pytest.raises(ValueError, match="entity_id"):
            load_config(_write(tmp, "c.yaml", bad_yaml), env_path)


@pytest.mark.parametrize("bad_url", ['"http://"', '"https:///path"', '"http://:8123"', '"http://[::1"', '"http://host/a b"'])
def test_validation_rejects_malformed_base_url(bad_url):
    with tempfile.TemporaryDirectory() as tmp:
        env_path = _write(tmp, ".env", VALID_ENV)
        bad_yaml = VALID_YAML.replace('"http://localhost:8123"', bad_url)
        with pytest.raises(ValueError, match="base_url"):
            load_config(_write(tmp, "c.yaml", bad_yaml), env_path)


def test_validation_rejects_invalid_notify_urls_and_control_char_tokens():
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = _write(tmp, "config.yaml", VALID_YAML)

        # DISCORD_WEBHOOK_URL without hostname when discord_enabled=true
        env_bad_discord = _write(tmp, "d.env", "HA_TOKEN=tok\nDISCORD_WEBHOOK_URL=http://\n")
        with pytest.raises(ValueError, match="DISCORD_WEBHOOK_URL"):
            load_config(cfg_path, env_bad_discord)

        # MISSKEY_INSTANCE_URL invalid scheme when misskey_enabled=true
        mk_yaml = VALID_YAML.replace("misskey_enabled: false", "misskey_enabled: true")
        mk_cfg = _write(tmp, "mk.yaml", mk_yaml)
        env_bad_mk = _write(tmp, "m.env", "HA_TOKEN=tok\nMISSKEY_INSTANCE_URL=ftp://misskey.io\n")
        with pytest.raises(ValueError, match="MISSKEY_INSTANCE_URL"):
            load_config(mk_cfg, env_bad_mk)

        # Control characters in HA_TOKEN / MISSKEY_API_TOKEN
        env_empty = _write(tmp, "empty.env", "")
        os.environ["HA_TOKEN"] = "tok\r\ninjected"
        with pytest.raises(ValueError, match="HA_TOKEN"):
            load_config(cfg_path, env_empty)

        os.environ["HA_TOKEN"] = "clean_token"
        os.environ["MISSKEY_API_TOKEN"] = "mk\ntok"
        with pytest.raises(ValueError, match="MISSKEY_API_TOKEN"):
            load_config(cfg_path, env_empty)

        # Also verify NUL byte (\x00) rejected via env loader
        os.environ.pop("MISSKEY_API_TOKEN", None)
        from unittest.mock import patch

        with patch(
            "router_monitor.config._load_env_values",
            return_value={"HA_TOKEN": "clean_token", "MISSKEY_API_TOKEN": "mk\x00tok"},
        ):
            with pytest.raises(ValueError, match="MISSKEY_API_TOKEN"):
                load_config(cfg_path, env_empty)


@pytest.mark.parametrize(
    "old,new,match",
    [
        ("discord_enabled: true", 'discord_enabled: "false"', "notify.discord_enabled"),
        ("misskey_enabled: false", 'misskey_enabled: "true"', "notify.misskey_enabled"),
        ("discord_enabled: true", 'discord_enabled: true\n  quiet_hours_enabled: "false"', "notify.quiet_hours_enabled"),
        ("arp:\n  enabled: true", 'arp:\n  enabled: "false"', "arp.enabled"),
    ],
)
def test_validation_rejects_non_bool_booleans(old, new, match):
    with tempfile.TemporaryDirectory() as tmp:
        env_path = _write(tmp, ".env", VALID_ENV)
        bad_yaml = VALID_YAML.replace(old, new, 1)
        with pytest.raises(ValueError, match=match):
            load_config(_write(tmp, "c.yaml", bad_yaml), env_path)


def test_validation_rejects_invalid_or_duplicate_log_paths():
    with tempfile.TemporaryDirectory() as tmp:
        env_path = _write(tmp, ".env", VALID_ENV)

        for bad_val in ["null", "123", '""', '"   "']:
            bad_ev = VALID_YAML.replace('"data/events.jsonl"', bad_val)
            with pytest.raises(ValueError, match="logging.events_path"):
                load_config(_write(tmp, "bad_ev.yaml", bad_ev), env_path)

            bad_rb = VALID_YAML.replace('"data/reboots.jsonl"', bad_val)
            with pytest.raises(ValueError, match="logging.reboots_path"):
                load_config(_write(tmp, "bad_rb.yaml", bad_rb), env_path)

        dup_yaml = VALID_YAML.replace('"data/reboots.jsonl"', '"./data/events.jsonl"')
        with pytest.raises(ValueError, match="同じパス"):
            load_config(_write(tmp, "dup.yaml", dup_yaml), env_path)


def test_resolve_path_does_not_silently_fallback_on_explicit_missing_env(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = _write(tmp, "config.yaml", VALID_YAML)
        monkeypatch.chdir(tmp)

        # Explicit relative ".env" does not exist in tmp -> must NOT fallback to project_root/.env
        with pytest.raises(ValueError, match="HA_TOKEN"):
            load_config(cfg_path, ".env")

        # Explicit missing custom env path -> must NOT fallback to project_root
        with pytest.raises(ValueError, match="HA_TOKEN"):
            load_config(cfg_path, "nonexistent.env")

        # Explicit missing config path in empty subdir -> raises FileNotFoundError (no fallback to project_root/config.yaml)
        empty_sub = Path(tmp) / "empty_sub"
        empty_sub.mkdir()
        monkeypatch.chdir(empty_sub)
        with pytest.raises(FileNotFoundError):
            load_config("config.yaml", ".env")


def test_default_load_config_still_resolves_project_root_when_omitted(monkeypatch, tmp_path):
    from router_monitor.config import _resolve_path

    fake_root = tmp_path / "proj"
    fake_root.mkdir()
    (fake_root / ".env").write_text("HA_TOKEN=root_tok\n", encoding="utf-8")

    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)

    assert _resolve_path(".env", base_dir=fake_root, allow_fallback=True) == (fake_root / ".env").resolve()
    assert _resolve_path(".env", base_dir=fake_root, allow_fallback=False) == (other_dir / ".env").resolve()


def test_load_config_require_secrets_false_allows_missing_env_and_tokens(tmp_path):
    cfg_path = _write(tmp_path, "config.yaml", VALID_YAML)
    missing_env = str(tmp_path / "does_not_exist.env")

    # require_secrets=True (default) rejects missing HA_TOKEN
    with pytest.raises(ValueError, match="HA_TOKEN"):
        load_config(cfg_path, missing_env)

    # require_secrets=False succeeds without .env or HA_TOKEN
    cfg = load_config(cfg_path, missing_env, require_secrets=False)
    assert cfg.home_assistant.token == ""
    assert cfg.ping_targets.router_lan_ip == "192.168.0.1"
    assert cfg.thresholds.fail_threshold == 6
    assert cfg.notify.discord_enabled is True
    assert cfg.notify.discord_webhook_url == ""

    # Still validates config.yaml structure even with require_secrets=False
    bad_yaml = VALID_YAML.replace("interval_seconds: 30", "interval_seconds: 0")
    bad_cfg = _write(tmp_path, "bad.yaml", bad_yaml)
    with pytest.raises(ValueError, match="interval_seconds"):
        load_config(bad_cfg, missing_env, require_secrets=False)


def test_daily_report_time_default_custom_and_validation(tmp_path):
    env_path = _write(tmp_path, ".env", VALID_ENV)

    # Default is "08:00"
    cfg_default = load_config(_write(tmp_path, "default.yaml", VALID_YAML), env_path)
    assert cfg_default.notify.daily_report_time == "08:00"

    # Custom valid HH:MM
    custom_yaml = VALID_YAML.replace(
        "misskey_enabled: false",
        'misskey_enabled: false\n  daily_report_time: "09:30"',
    )
    cfg_custom = load_config(_write(tmp_path, "custom.yaml", custom_yaml), env_path)
    assert cfg_custom.notify.daily_report_time == "09:30"

    # Invalid values rejected
    for bad_val in ['"25:00"', '"8:00"', '"invalid"', "null", "480"]:
        bad_yaml = VALID_YAML.replace(
            "misskey_enabled: false",
            f"misskey_enabled: false\n  daily_report_time: {bad_val}",
        )
        with pytest.raises(ValueError, match="daily_report_time"):
            load_config(_write(tmp_path, "bad_time.yaml", bad_yaml), env_path)


def test_state_events_path_default_custom_and_validation(tmp_path):
    from router_monitor.config import LoggingConfig

    env_path = _write(tmp_path, ".env", VALID_ENV)

    # Omitted -> auto-derived Path next to events_path
    cfg_default = load_config(_write(tmp_path, "default.yaml", VALID_YAML), env_path)
    assert isinstance(cfg_default.logging.state_events_path, Path)
    assert cfg_default.logging.state_events_path == Path(cfg_default.logging.events_path).with_name(
        "state_events.jsonl"
    )

    # Direct LoggingConfig construction auto-derives state_events_path as Path
    direct_lc = LoggingConfig(events_path=str(tmp_path / "ev.jsonl"), reboots_path=str(tmp_path / "rb.jsonl"))
    assert direct_lc.state_events_path == tmp_path / "state_events.jsonl"

    # Explicit custom state_events_path
    custom_yaml = VALID_YAML.replace(
        'reboots_path: "data/reboots.jsonl"',
        'reboots_path: "data/reboots.jsonl"\n  state_events_path: "data/important.jsonl"',
    )
    cfg_custom = load_config(_write(tmp_path, "custom.yaml", custom_yaml), env_path)
    assert isinstance(cfg_custom.logging.state_events_path, Path)
    assert cfg_custom.logging.state_events_path == tmp_path / "data" / "important.jsonl"

    # Invalid values rejected
    for bad_val in ["null", "123", '""', '"   "']:
        bad_yaml = VALID_YAML.replace(
            'reboots_path: "data/reboots.jsonl"',
            f'reboots_path: "data/reboots.jsonl"\n  state_events_path: {bad_val}',
        )
        with pytest.raises(ValueError, match="state_events_path"):
            load_config(_write(tmp_path, "bad_se.yaml", bad_yaml), env_path)

    # Duplicate with events_path or reboots_path rejected
    dup_ev_yaml = VALID_YAML.replace(
        'reboots_path: "data/reboots.jsonl"',
        'reboots_path: "data/reboots.jsonl"\n  state_events_path: "./data/events.jsonl"',
    )
    with pytest.raises(ValueError, match="state_events_path"):
        load_config(_write(tmp_path, "dup_ev.yaml", dup_ev_yaml), env_path)

    dup_rb_yaml = VALID_YAML.replace(
        'reboots_path: "data/reboots.jsonl"',
        'reboots_path: "data/reboots.jsonl"\n  state_events_path: "./data/reboots.jsonl"',
    )
    with pytest.raises(ValueError, match="state_events_path"):
        load_config(_write(tmp_path, "dup_rb.yaml", dup_rb_yaml), env_path)


def test_config_yaml_example_loads_in_readonly_mode(tmp_path):
    example_path = Path(__file__).resolve().parent.parent / "config.yaml.example"
    cfg = load_config(str(example_path), str(tmp_path / "none.env"), require_secrets=False)
    assert cfg.notify.daily_report_time == "08:00"
    assert isinstance(cfg.logging.state_events_path, Path)
    assert cfg.logging.state_events_path.name == "state_events.jsonl"


def test_config_does_not_import_cli_utils():
    import ast

    cfg_src = Path(__file__).resolve().parent.parent / "router_monitor" / "config.py"
    tree = ast.parse(cfg_src.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert "router_monitor.cli_utils" not in imported
    assert "router_monitor.env" in imported


def test_diagnose_config_env_only_without_dotenv_file(tmp_path, monkeypatch):
    from router_monitor.config import ConfigDiagnostic, diagnose_config

    (tmp_path / "data").mkdir()
    cfg_yaml = VALID_YAML.replace("switch.switchbot_plug_router", "switch.my_plug").replace(
        "discord_enabled: true", "discord_enabled: false"
    )
    cfg_path = _write(tmp_path, "config.yaml", cfg_yaml)
    missing_env = str(tmp_path / "no_such.env")

    monkeypatch.setenv("HA_TOKEN", "env_only_token")
    cfg, diags = diagnose_config(cfg_path, missing_env)
    assert cfg is not None
    assert all(isinstance(d, ConfigDiagnostic) for d in diags)
    assert not any(d.level == "error" for d in diags)
    assert any(d.category == "env_file" and d.level == "ok" for d in diags)
    assert any(d.category == "ha_token" and d.level == "ok" for d in diags)


def test_diagnose_config_validates_yaml_even_when_ha_token_missing(tmp_path):
    from router_monitor.config import diagnose_config

    bad_yaml = VALID_YAML.replace("interval_seconds: 30", "interval_seconds: 0")
    cfg_path = _write(tmp_path, "config.yaml", bad_yaml)
    env_path = _write(tmp_path, ".env", "")
    if os.name == "posix":
        os.chmod(env_path, 0o600)

    cfg, diags = diagnose_config(cfg_path, env_path)
    assert cfg is None
    assert any(d.category == "ha_token" and d.level == "error" for d in diags)
    assert any(d.category == "config_validation" and d.level == "error" and "interval_seconds" in d.message for d in diags)


def test_diagnose_config_rejects_directories_for_config_and_env(tmp_path):
    from router_monitor.config import diagnose_config

    cfg_dir = tmp_path / "cfg_dir"
    env_dir = tmp_path / "env_dir"
    cfg_dir.mkdir()
    env_dir.mkdir()

    cfg, diags = diagnose_config(str(cfg_dir), str(env_dir))
    assert cfg is None
    assert any(d.category == "env_file" and d.level == "error" and "ディレクトリ" in d.message for d in diags)
    assert any(d.category == "config_file" and d.level == "error" and "ディレクトリ" in d.message for d in diags)


def test_diagnose_config_warns_on_non_loopback_plaintext_http_urls(tmp_path):
    from router_monitor.config import diagnose_config

    (tmp_path / "data").mkdir()
    yaml_http = (
        VALID_YAML.replace("http://localhost:8123", "http://192.168.0.10:8123")
        .replace("misskey_enabled: false", "misskey_enabled: true")
    )
    env_http = (
        "HA_TOKEN=real_tok\n"
        "DISCORD_WEBHOOK_URL=http://discord.example.com/api/webhooks/1/2\n"
        "MISSKEY_API_TOKEN=mk_tok\n"
        "MISSKEY_INSTANCE_URL=http://misskey.example.com\n"
    )
    cfg_path = _write(tmp_path, "config.yaml", yaml_http)
    env_path = _write(tmp_path, ".env", env_http)
    if os.name == "posix":
        os.chmod(env_path, 0o600)

    cfg, diags = diagnose_config(cfg_path, env_path)
    assert cfg is not None
    sec_warns = [d.message for d in diags if d.category == "transport_security" and d.level == "warn"]
    assert any("home_assistant.base_url" in m for m in sec_warns)
    assert any("DISCORD_WEBHOOK_URL" in m for m in sec_warns)
    assert any("MISSKEY_INSTANCE_URL" in m for m in sec_warns)

    # Loopback http://localhost:8123 should NOT trigger transport_security warning
    yaml_local = VALID_YAML.replace("discord_enabled: true", "discord_enabled: false")
    cfg_local = _write(tmp_path, "local.yaml", yaml_local)
    _, diags_local = diagnose_config(cfg_local, env_path)
    assert not any(d.category == "transport_security" for d in diags_local)


def test_diagnose_config_checks_log_directory_writability(tmp_path):
    from unittest.mock import patch

    from router_monitor.config import diagnose_config

    log_dir = tmp_path / "data"
    log_dir.mkdir()
    cfg_path = _write(tmp_path, "config.yaml", VALID_YAML)
    env_path = _write(tmp_path, ".env", VALID_ENV)
    if os.name == "posix":
        os.chmod(env_path, 0o600)

    with patch("router_monitor.config.os.access", return_value=False):
        cfg, diags = diagnose_config(cfg_path, env_path)
    assert cfg is not None
    assert any(d.category == "logging_dir" and d.level == "error" and "書き込み権限" in d.message for d in diags)







def _load_with(tmp, extra_yaml=""):
    config_path = _write(tmp, "config.yaml", VALID_YAML + extra_yaml)
    env_path = _write(tmp, ".env", VALID_ENV)
    return load_config(config_path, env_path)


def test_storage_and_quality_defaults_when_omitted(tmp_path):
    cfg = _load_with(tmp_path)
    assert cfg.storage.enabled is True
    assert cfg.storage.sqlite_path == str(tmp_path / "data" / "monitor.db")
    assert cfg.storage.raw_retention_days == 30
    assert cfg.storage.keep_jsonl_mirror is True
    assert cfg.quality_monitor.icmp.count == 1
    assert cfg.quality_monitor.icmp.interval_ms == 200
    assert cfg.quality_monitor.icmp.external_v6 == []


def test_direct_config_defaults_do_not_set_sqlite_path():
    from router_monitor.config import QualityMonitorConfig, StorageConfig

    assert StorageConfig().sqlite_path is None
    assert QualityMonitorConfig().icmp.count == 1


def test_storage_and_quality_custom_values(tmp_path):
    cfg = _load_with(tmp_path, """
storage:
  sqlite_path: "db/x.db"
  raw_retention_days: 7
  keep_jsonl_mirror: false
quality_monitor:
  icmp:
    count: 5
    interval_ms: 500
    external_v6: ["2606:4700:4700::1111", "ipv6.google.com"]
""")
    assert cfg.storage.sqlite_path == str(tmp_path / "db" / "x.db")
    assert cfg.storage.raw_retention_days == 7
    assert cfg.storage.keep_jsonl_mirror is False
    assert cfg.quality_monitor.icmp.count == 5
    assert cfg.quality_monitor.icmp.external_v6[0] == "2606:4700:4700::1111"


def test_storage_disabled_leaves_sqlite_path_none(tmp_path):
    cfg = _load_with(tmp_path, "\nstorage:\n  enabled: false\n")
    assert cfg.storage.enabled is False and cfg.storage.sqlite_path is None


@pytest.mark.parametrize("snippet,match", [
    ("storage:\n  raw_retention_days: 0\n", "raw_retention_days"),
    ("storage:\n  raw_retention_days: true\n", "raw_retention_days"),
    ("storage:\n  raw_retention_days: 1.5\n", "raw_retention_days"),
    ("storage:\n  keep_jsonl_mirror: 1\n", "keep_jsonl_mirror"),
    ("storage:\n  enabled: \"yes\"\n", "storage.enabled"),
    ("storage:\n  sqlite_path: \"\"\n", "sqlite_path"),
    ("storage:\n  sqlite_path: 5\n", "sqlite_path"),
    ("storage:\n  sqlite_path: \"a\\x01b.db\"\n", "制御文字"),
    ("storage:\n  sqlite_path: \"data/events.jsonl\"\n", "logging.events_path"),
    ("storage:\n  sqlite_path: \"data/reboots.jsonl\"\n", "logging.reboots_path"),
    ("storage:\n  sqlite_path: \"data/state_events.jsonl\"\n", "state_events_path"),
    ("storage: [1]\n", "storage"),
    ("quality_monitor:\n  icmp:\n    count: 0\n", "icmp.count"),
    ("quality_monitor:\n  icmp:\n    count: 21\n", "icmp.count"),
    ("quality_monitor:\n  icmp:\n    count: true\n", "icmp.count"),
    ("quality_monitor:\n  icmp:\n    interval_ms: 199\n", "interval_ms"),
    ("quality_monitor:\n  icmp:\n    interval_ms: 5001\n", "interval_ms"),
    ("quality_monitor:\n  icmp:\n    external_v6: [\"-bad\"]\n", "external_v6"),
    ("quality_monitor:\n  icmp:\n    external_v6: [\"a\\nb\"]\n", "external_v6"),
    ("quality_monitor:\n  icmp:\n    external_v6: \"::1\"\n", "external_v6"),
])
def test_storage_and_quality_validation(tmp_path, snippet, match):
    with pytest.raises(ValueError, match=match):
        _load_with(tmp_path, "\n" + snippet)


def test_validate_rejects_bad_direct_config_values():
    from router_monitor.config import Config, StorageConfig, _validate

    with tempfile.TemporaryDirectory() as tmp:
        base = _load_with(tmp)
    base.storage = StorageConfig(raw_retention_days=0)
    with pytest.raises(ValueError, match="raw_retention_days"):
        _validate(base)
    assert isinstance(base, Config)


def test_phase2_quality_defaults_when_omitted(tmp_path):
    cfg = _load_with(tmp_path)
    qm = cfg.quality_monitor
    assert qm.dns.enabled is False
    assert qm.dns.interval_seconds == 60
    assert qm.dns.query_domain == "example.com"
    assert qm.dns.check_router_dns is True
    assert qm.dns.external_servers == ["1.1.1.1", "8.8.8.8"]
    assert qm.dns.timeout_seconds == 2
    assert qm.http.enabled is False
    assert qm.http.interval_seconds == 60
    assert qm.http.targets == []
    assert qm.http.timeout_seconds == 5
    assert qm.wan_ip.enabled is False
    assert qm.wan_ip.interval_seconds == 600
    assert qm.wan_ip.v4_url == "https://api.ipify.org"
    assert qm.wan_ip.v6_url == ""
    assert qm.wan_ip.timeout_seconds == 5
    assert qm.thresholds.consecutive_alert == 3
    assert qm.thresholds.consecutive_recover == 3
    assert qm.thresholds.router_rtt_warn_ms == 30.0
    assert qm.thresholds.external_rtt_warn_ms == 100.0
    assert qm.thresholds.jitter_warn_ms == 30.0
    assert qm.thresholds.packet_loss_warn_pct == 20.0
    assert qm.thresholds.dns_warn_ms == 200.0
    assert qm.thresholds.http_warn_ms == 2000.0


def test_phase2_quality_custom_values(tmp_path):
    cfg = _load_with(
        tmp_path,
        """
quality_monitor:
  dns:
    enabled: true
    interval_seconds: 120
    query_domain: "cloudflare.com"
    check_router_dns: false
    external_servers: ["9.9.9.9"]
    timeout_seconds: 3
  http:
    enabled: true
    interval_seconds: 45
    timeout_seconds: 4
    targets:
      - name: "Cloudflare"
        url: "https://1.1.1.1/cdn-cgi/trace"
      - name: "Google 204"
        url: "https://clients3.google.com/generate_204"
        expected_status: [204]
  wan_ip:
    enabled: true
    interval_seconds: 300
    v4_url: "https://api.ipify.org"
    v6_url: "https://api6.ipify.org"
    timeout_seconds: 6
  thresholds:
    consecutive_alert: 5
    consecutive_recover: 2
    router_rtt_warn_ms: 25
    external_rtt_warn_ms: 80.5
    jitter_warn_ms: 15
    packet_loss_warn_pct: 100
    dns_warn_ms: 150
    http_warn_ms: 1500
""",
    )
    qm = cfg.quality_monitor
    assert qm.dns.enabled is True
    assert qm.dns.external_servers == ["9.9.9.9"]
    assert qm.http.enabled is True
    assert len(qm.http.targets) == 2
    assert qm.http.targets[0].expected_status == [200, 204]
    assert qm.http.targets[1].expected_status == [204]
    assert qm.wan_ip.enabled is True
    assert qm.wan_ip.v6_url == "https://api6.ipify.org"
    assert qm.thresholds.consecutive_alert == 5
    assert qm.thresholds.packet_loss_warn_pct == 100


@pytest.mark.parametrize(
    "snippet,match",
    [
        ("quality_monitor:\n  dns:\n    enabled: \"yes\"\n", "dns.enabled"),
        ("quality_monitor:\n  dns:\n    interval_seconds: 4\n", "dns.interval_seconds"),
        ("quality_monitor:\n  dns:\n    interval_seconds: true\n", "dns.interval_seconds"),
        ("quality_monitor:\n  dns:\n    timeout_seconds: 0\n", "dns.timeout_seconds"),
        ("quality_monitor:\n  dns:\n    query_domain: \"-bad.com\"\n", "query_domain"),
        ("quality_monitor:\n  dns:\n    query_domain: \"\"\n", "query_domain"),
        ("quality_monitor:\n  dns:\n    external_servers: [\"-x\"]\n", "external_servers"),
        ("quality_monitor:\n  dns:\n    external_servers: \"1.1.1.1\"\n", "external_servers"),
        (
            "quality_monitor:\n  dns:\n    enabled: true\n    check_router_dns: false\n    external_servers: []\n",
            "check_router_dns",
        ),
        ("quality_monitor:\n  http:\n    enabled: 1\n", "http.enabled"),
        ("quality_monitor:\n  http:\n    interval_seconds: 4\n", "http.interval_seconds"),
        ("quality_monitor:\n  http:\n    timeout_seconds: 0\n", "http.timeout_seconds"),
        ("quality_monitor:\n  http:\n    enabled: true\n    targets: []\n", "targets"),
        ("quality_monitor:\n  http:\n    targets: \"bad\"\n", "targets"),
        (
            "quality_monitor:\n  http:\n    targets:\n      - name: \"\"\n        url: \"https://example.com\"\n",
            "targets\\[0\\]\\.name",
        ),
        (
            "quality_monitor:\n  http:\n    targets:\n      - name: \"ok\"\n        url: \"ftp://example.com\"\n",
            "targets\\[0\\]\\.url",
        ),
        (
            "quality_monitor:\n  http:\n    targets:\n      - name: \"ok\"\n        url: \"https://example.com\"\n        expected_status: []\n",
            "expected_status",
        ),
        (
            "quality_monitor:\n  http:\n    targets:\n      - name: \"ok\"\n        url: \"https://example.com\"\n        expected_status: [99]\n",
            "expected_status",
        ),
        (
            "quality_monitor:\n  http:\n    targets:\n      - name: \"ok\"\n        url: \"https://example.com\"\n        expected_status: [true]\n",
            "expected_status",
        ),
        ("quality_monitor:\n  wan_ip:\n    interval_seconds: 4\n", "wan_ip.interval_seconds"),
        ("quality_monitor:\n  wan_ip:\n    timeout_seconds: 0\n", "wan_ip.timeout_seconds"),
        ("quality_monitor:\n  wan_ip:\n    v4_url: \"ftp://x\"\n", "v4_url"),
        ("quality_monitor:\n  wan_ip:\n    v6_url: \"http://a\\nb\"\n", "v6_url"),
        (
            "quality_monitor:\n  wan_ip:\n    enabled: true\n    v4_url: \"\"\n    v6_url: \"\"\n",
            "v4_url または v6_url",
        ),
        ("quality_monitor:\n  thresholds:\n    consecutive_alert: 0\n", "consecutive_alert"),
        ("quality_monitor:\n  thresholds:\n    consecutive_recover: true\n", "consecutive_recover"),
        ("quality_monitor:\n  thresholds:\n    router_rtt_warn_ms: 0\n", "router_rtt_warn_ms"),
        ("quality_monitor:\n  thresholds:\n    external_rtt_warn_ms: -1\n", "external_rtt_warn_ms"),
        ("quality_monitor:\n  thresholds:\n    packet_loss_warn_pct: 0\n", "packet_loss_warn_pct"),
        ("quality_monitor:\n  thresholds:\n    packet_loss_warn_pct: 100.1\n", "packet_loss_warn_pct"),
        ("quality_monitor:\n  thresholds:\n    dns_warn_ms: false\n", "dns_warn_ms"),
        ("quality_monitor:\n  thresholds:\n    http_warn_ms: -5\n", "http_warn_ms"),
    ],
)
def test_phase2_quality_validation(tmp_path, snippet, match):
    with pytest.raises(ValueError, match=match):
        _load_with(tmp_path, "\n" + snippet)


def test_estimate_power_cycle_worst_case_includes_off_retries_and_off_duration():
    """Gemini P3-2: OFF 最終リトライ成功→OFF 保持→ON 全滅経路 (582s) を正確に算出すること。"""
    from router_monitor.config import estimate_power_cycle_worst_case_seconds

    with tempfile.TemporaryDirectory() as tmp:
        yaml_35 = VALID_YAML.replace("request_timeout_seconds: 10", "request_timeout_seconds: 35")
        cfg = load_config(_write(tmp, "c.yaml", yaml_35), _write(tmp, ".env", VALID_ENV))
        # req_worst=40, per_attempt=82, set_state_worst=3*82+2*5=256, total=40+2*256+30=582
        assert estimate_power_cycle_worst_case_seconds(cfg) == 582
