import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

import check_env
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


def _prepare(
    tmp_path: Path,
    yaml_text: str = VALID_YAML,
    env_text: str = VALID_ENV,
    env_mode: int = 0o600,
):
    (tmp_path / "data").mkdir(exist_ok=True)
    cfg_p = tmp_path / "config.yaml"
    env_p = tmp_path / ".env"
    cfg_p.write_text(yaml_text, encoding="utf-8")
    env_p.write_text(env_text, encoding="utf-8")
    if os.name == "posix":
        os.chmod(env_p, env_mode)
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
    if os.name == "posix":
        os.chmod(env_p, 0o600)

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


def test_check_env_catches_config_errors_even_without_ha_token(tmp_path):
    bad_yaml = VALID_YAML.replace("interval_seconds: 30", "interval_seconds: 0")
    cfg_p, env_p = _prepare(tmp_path, yaml_text=bad_yaml, env_text="")
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 2
    errors = [r.msg for r in checker.results if r.level == "error"]
    assert any("HA_TOKEN" in m for m in errors)
    assert any("interval_seconds" in m for m in errors)


def test_check_env_env_only_mode_without_dotenv_file(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    cfg_p = tmp_path / "config.yaml"
    cfg_p.write_text(VALID_YAML, encoding="utf-8")
    missing_env = str(tmp_path / "missing.env")

    monkeypatch.setenv("HA_TOKEN", "env_var_only_token")
    checker = EnvChecker()
    code = checker.run(str(cfg_p), missing_env)
    assert code == 0


def test_check_env_unwritable_log_dir_is_error(tmp_path):
    cfg_p, env_p = _prepare(tmp_path)
    checker = EnvChecker()
    with patch("router_monitor.config.os.access", return_value=False):
        code = checker.run(cfg_p, env_p)
    assert code == 2
    assert any("書き込み権限" in r.msg for r in checker.results if r.level == "error")


def test_check_env_ha_connectivity_and_port_4040_not_misclassified(tmp_path):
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
        assert any("認証に失敗" in r.msg for r in c_auth.results if r.level == "error")

    # HTTP 404 from check_connectivity -> entity not found
    with patch(
        "router_monitor.relay.home_assistant.RelayController.check_connectivity",
        side_effect=HomeAssistantUnreachable("entity switch.my_plug not found (HTTP 404)"),
    ):
        c_404 = EnvChecker()
        assert c_404.run(cfg_p, env_p, check_ha=True) == 2
        assert any("見つかりません" in r.msg for r in c_404.results if r.level == "error")

    # requests.HTTPError with response.status_code == 404 -> entity not found
    resp_404 = MagicMock()
    resp_404.status_code = 404
    with patch(
        "router_monitor.relay.home_assistant.RelayController.check_connectivity",
        side_effect=requests.HTTPError("404 Not Found", response=resp_404),
    ):
        c_http404 = EnvChecker()
        assert c_http404.run(cfg_p, env_p, check_ha=True) == 2
        assert any("見つかりません" in r.msg for r in c_http404.results if r.level == "error")

    # Connection error on port :4040 must NOT be misclassified as HTTP 404 entity not found
    conn_err = requests.ConnectionError("HTTPConnectionPool(host='192.168.0.10', port=4040): Max retries exceeded")
    unreach_4040 = HomeAssistantUnreachable(str(conn_err))
    unreach_4040.__cause__ = conn_err
    with patch(
        "router_monitor.relay.home_assistant.RelayController.check_connectivity",
        side_effect=unreach_4040,
    ):
        c_4040 = EnvChecker()
        assert c_4040.run(cfg_p, env_p, check_ha=True) == 2
        err_msgs = [r.msg for r in c_4040.results if r.level == "error"]
        assert any("接続できませんでした" in m for m in err_msgs)
        assert not any("見つかりません" in m for m in err_msgs)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_check_env_warns_on_loose_env_permissions(tmp_path, mode):
    cfg_p, env_p = _prepare(tmp_path, env_mode=mode)
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 1
    warns = [r for r in checker.results if r.level == "warn"]
    assert any("パーミッション" in r.msg for r in warns)
    assert any("chmod 600 .env" in r.hint for r in warns)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_check_env_accepts_600_env_permissions(tmp_path):
    cfg_p, env_p = _prepare(tmp_path, env_mode=0o600)
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 0
    assert any("パーミッションが適切" in r.msg for r in checker.results if r.level == "ok")


def test_check_env_main_cli_contract(tmp_path, capsys):
    cfg_p, env_p = _prepare(tmp_path)
    rc = check_env.main(["--config", cfg_p, "--env", env_p, "--quiet"])
    assert rc == 0
    assert "すべてのチェックが通りました" in capsys.readouterr().out


def test_format_check_results_standalone_pure_function():
    from check_env import CheckResult, compute_exit_code, format_check_results

    ok_items = [CheckResult("ok", "すべて正常")]
    assert compute_exit_code(ok_items) == 0
    out_ok = format_check_results(ok_items, use_color=False)
    assert "すべて正常" in out_ok
    assert "すべてのチェックが通りました" in out_ok

    warn_items = [
        CheckResult("ok", "OK項目"),
        CheckResult("warn", "警告項目", hint="対処ヒント1\n対処ヒント2"),
    ]
    assert compute_exit_code(warn_items) == 1
    out_quiet = format_check_results(warn_items, quiet=True, use_color=False)
    assert "OK項目" not in out_quiet
    assert "警告項目" in out_quiet
    assert "対処ヒント1" in out_quiet
    assert "対処ヒント2" in out_quiet
    assert "警告があります" in out_quiet

    err_items = [*warn_items, CheckResult("error", "致命エラー", hint="修正方法")]
    assert compute_exit_code(err_items) == 2
    out_err = format_check_results(err_items, use_color=False)
    assert "致命エラー" in out_err
    assert "修正方法" in out_err
    assert "エラーがあります" in out_err



def test_check_env_reports_sqlite_storage_and_icmp_quality(tmp_path):
    cfg_p, env_p = _prepare(tmp_path)
    checker = EnvChecker()
    assert checker.run(cfg_p, env_p) == 0
    out = checker.format_results(use_color=False)
    assert "SQLite ストレージ有効" in out
    assert "ICMP 品質監視: count=1" in out


def test_check_env_storage_disabled_and_bad_path(tmp_path):
    cfg_p, env_p = _prepare(tmp_path, VALID_YAML + "\nstorage:\n  enabled: false\n")
    checker = EnvChecker()
    assert checker.run(cfg_p, env_p) == 0
    assert "SQLite ストレージは無効" in checker.format_results(use_color=False)

    cfg_p, env_p = _prepare(
        tmp_path, VALID_YAML + "\nstorage:\n  sqlite_path: \"data/events.jsonl\"\n"
    )
    assert EnvChecker().run(cfg_p, env_p) != 0


def test_check_env_reports_phase2_quality_probes(tmp_path):
    cfg_p, env_p = _prepare(
        tmp_path,
        VALID_YAML
        + """
quality_monitor:
  dns:
    enabled: true
  http:
    enabled: true
    targets:
      - name: "CF"
        url: "https://1.1.1.1/cdn-cgi/trace"
  wan_ip:
    enabled: true
""",
    )
    checker = EnvChecker()
    assert checker.run(cfg_p, env_p) == 0
    out = checker.format_results(use_color=False)
    assert "DNS 品質監視: 有効" in out
    assert "HTTP 品質監視: 有効" in out
    assert "WAN IP 監視: 有効" in out


def test_check_env_detects_dashboard_env_placeholders_and_permissions(tmp_path):
    cfg_p, env_p = _prepare(tmp_path)
    dash_env = tmp_path / ".dashboard.env"
    dash_env.write_text(
        "DASHBOARD_ALLOWED_HOSTS=your-host.your-tailnet.ts.net\n"
        "DASHBOARD_BASIC_AUTH=admin:change-me-to-a-long-random-password\n",
        encoding="utf-8",
    )
    if os.name == "posix":
        os.chmod(dash_env, 0o644)

    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 2
    err_msgs = [r.msg for r in checker.results if r.level == "error"]
    warn_msgs = [r.msg for r in checker.results if r.level == "warn"]
    assert any("DASHBOARD_BASIC_AUTH" in m and "テンプレート" in m for m in err_msgs)
    assert any("DASHBOARD_ALLOWED_HOSTS" in m for m in warn_msgs)
    if os.name == "posix":
        assert any(".dashboard.env" in m and "パーミッション" in m for m in warn_msgs)


def test_check_env_errors_when_power_cycle_worst_case_exceeds_timeout_stop(tmp_path):
    slow_yaml = VALID_YAML.replace("request_timeout_seconds: 10", "request_timeout_seconds: 60")
    cfg_p, env_p = _prepare(tmp_path, yaml_text=slow_yaml)
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 2
    assert any("TimeoutStopSec" in r.msg for r in checker.results if r.level == "error")


def test_check_env_rejects_excessive_off_duration_and_plaintext_wan_ip_url(tmp_path):
    bad_yaml = (
        VALID_YAML.replace("off_duration_seconds: 30", "off_duration_seconds: 1000")
        + "\nquality_monitor:\n  wan_ip:\n    enabled: true\n    v4_url: \"http://api.ipify.org\"\n"
    )
    cfg_p, env_p = _prepare(tmp_path, yaml_text=bad_yaml)
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 2
    err_msgs = [r.msg for r in checker.results if r.level == "error"]
    assert any("off_duration_seconds" in m for m in err_msgs)
    assert any("wan_ip.v4_url" in m and "https://" in m for m in err_msgs)


def test_check_env_warns_on_zero_log_rotation_settings(tmp_path):
    no_rotate_yaml = VALID_YAML + "  events_max_bytes: 0\n"
    cfg_p, env_p = _prepare(tmp_path, yaml_text=no_rotate_yaml)
    c1 = EnvChecker()
    assert c1.run(cfg_p, env_p) == 1
    assert any("events_max_bytes" in r.msg for r in c1.results if r.level == "warn")

    zero_backup_yaml = VALID_YAML + "  events_max_bytes: 1048576\n  events_backup_count: 0\n"
    cfg_p2, env_p2 = _prepare(tmp_path, yaml_text=zero_backup_yaml)
    c2 = EnvChecker()
    assert c2.run(cfg_p2, env_p2) == 1
    assert any("events_backup_count" in r.msg for r in c2.results if r.level == "warn")




def test_parse_systemd_interval_seconds():
    assert check_env.parse_systemd_interval_seconds("180s") == 180
    assert check_env.parse_systemd_interval_seconds("3min") == 180
    assert check_env.parse_systemd_interval_seconds("2h") == 7200
    assert check_env.parse_systemd_interval_seconds("90") == 90
    assert check_env.parse_systemd_interval_seconds("1min 30s") is None


def test_check_env_warns_on_public_push_timer_interval_mismatch(tmp_path):
    cfg_p, env_p = _prepare(tmp_path)
    pub_env = tmp_path / ".public-status.env"
    pub_env.write_text(
        "PUBLIC_STATUS_PUSH_URL=https://push.example.net/api/internal/snapshot\n"
        "PUBLIC_STATUS_PUSH_TOKEN=secret-token-123\n"
        "PUBLIC_STATUS_PUSH_INTERVAL_SECONDS=180\n",
        encoding="utf-8",
    )
    if os.name == "posix":
        os.chmod(pub_env, 0o600)

    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir()
    (systemd_dir / "router-monitor-public-push.timer").write_text(
        "[Timer]\nOnUnitActiveSec=90s\n",
        encoding="utf-8",
    )

    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 1
    warn_msgs = [r.msg for r in checker.results if r.level == "warn"]
    assert any("送信間隔が不一致" in m for m in warn_msgs)


def test_check_env_detects_public_status_env_placeholder_and_permissions(tmp_path):
    cfg_p, env_p = _prepare(tmp_path)
    pub_env = tmp_path / ".public-status.env"
    pub_env.write_text(
        "PUBLIC_STATUS_PUSH_URL=https://status.example.com/api/internal/snapshot\n"
        "PUBLIC_STATUS_PUSH_TOKEN=change-me-to-a-long-random-token\n",
        encoding="utf-8",
    )
    if os.name == "posix":
        os.chmod(pub_env, 0o644)

    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 2
    err_msgs = [r.msg for r in checker.results if r.level == "error"]
    warn_msgs = [r.msg for r in checker.results if r.level == "warn"]
    assert any("PUBLIC_STATUS_PUSH_TOKEN" in m or "公開ステータス送信設定" in m for m in err_msgs)
    if os.name == "posix":
        assert any(".public-status.env" in m and "パーミッション" in m for m in warn_msgs)


def test_check_env_rejects_unedited_example_env_templates(tmp_path):
    """実際の .public-status.env.example / .dashboard.env.example を無編集コピーした際に必ず error になること。"""
    repo_root = Path(__file__).resolve().parent.parent
    cfg_p, env_p = _prepare(tmp_path)
    (tmp_path / ".public-status.env").write_text(
        (repo_root / ".public-status.env.example").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / ".dashboard.env").write_text(
        (repo_root / ".dashboard.env.example").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    checker = EnvChecker()
    code = checker.run(cfg_p, env_p)
    assert code == 2
    err_msgs = [r.msg for r in checker.results if r.level == "error"]
    assert any(".public-status.env" in m for m in err_msgs)
    assert any(".dashboard.env" in m for m in err_msgs)
