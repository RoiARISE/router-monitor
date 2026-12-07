"""
pytest 共通フィクスチャと設定ファクトリ。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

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

_ISOLATED_ENV_KEYS = (
    "HA_TOKEN",
    "DISCORD_WEBHOOK_URL",
    "MISSKEY_API_TOKEN",
    "MISSKEY_INSTANCE_URL",
    "DASHBOARD_AUTH_USER",
    "DASHBOARD_AUTH_PASS",
    "DASHBOARD_BASIC_AUTH",
    "DASHBOARD_AUTH_TOKEN",
    "DASHBOARD_REQUIRE_AUTH",
    "DASHBOARD_ALLOWED_HOSTS",
    "PUBLIC_STATUS_PUSH_URL",
    "PUBLIC_STATUS_PUSH_TOKEN",
    "PUBLIC_STATUS_PUSH_INTERVAL_SECONDS",
    "NO_COLOR",
)


@pytest.fixture(autouse=True)
def isolate_router_monitor_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """テスト間で機密・動作設定用の環境変数が漏れないよう隔離する。"""
    for key in _ISOLATED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key in list(os.environ):
        if key.startswith("ROUTER_MONITOR_"):
            monkeypatch.delenv(key, raising=False)


def make_config(tmp_dir: Path, **overrides: Any) -> Config:
    """テスト用の標準 Config オブジェクトを生成する共通ファクトリ。"""
    defaults = dict(
        ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1"]),
        thresholds=Thresholds(
            fail_threshold=6,
            cooldown_seconds=90,
            reboot_lock_seconds=300,
            max_retry=3,
            verify_success_required=3,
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
            events_path=str(tmp_dir / "events.jsonl"),
            reboots_path=str(tmp_dir / "reboots.jsonl"),
        ),
        arp=ArpConfig(enabled=False),
    )
    defaults.update(overrides)
    return Config(**defaults)


@pytest.fixture
def sample_config(tmp_path: Path) -> Config:
    """tmp_path 配下にログ先を持つ標準 Config フィクスチャ。"""
    return make_config(tmp_path)
