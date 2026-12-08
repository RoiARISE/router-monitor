"""systemd テンプレートの安全 hardening とメモリ設定のドリフト防止テスト。"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
SYSTEMD_DIR = REPO_ROOT / "systemd"

SERVICE_EXAMPLES = (
    "router-monitor.service.example",
    "router-monitor-dashboard.service.example",
    "router-monitor-dashboard-local.service.example",
    "router-monitor-public-push.service.example",
)


def _read(name: str) -> str:
    return (SYSTEMD_DIR / name).read_text(encoding="utf-8")


def _section_lines(text: str, section: str) -> List[str]:
    current: Optional[str] = None
    lines: List[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1]
            continue
        if current == section:
            lines.append(stripped)
    return lines


def _value(lines: List[str], key: str) -> Optional[str]:
    prefix = f"{key}="
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return None


def test_all_service_examples_limit_glibc_arenas_and_keep_hardening():
    for name in SERVICE_EXAMPLES:
        text = _read(name)
        service = _section_lines(text, "Service")
        assert "Environment=MALLOC_ARENA_MAX=2" in text, name
        assert _value(service, "ProtectSystem") == "strict", name
        assert _value(service, "NoNewPrivileges") == "true", name
        assert _value(service, "UMask") == "0077", name
        if name == "router-monitor.service.example":
            assert _value(service, "ReadWritePaths") is not None, name
        else:
            assert _value(service, "InaccessiblePaths") is not None, name


def test_dashboard_and_monitor_services_remain_long_running():
    for name in (
        "router-monitor.service.example",
        "router-monitor-dashboard.service.example",
        "router-monitor-dashboard-local.service.example",
    ):
        service = _section_lines(_read(name), "Service")
        assert _value(service, "Type") == "simple", name
        assert _value(service, "Restart") == "always", name

    monitor = _section_lines(_read("router-monitor.service.example"), "Service")
    assert _value(monitor, "TimeoutStopSec") == "600"


def test_public_push_is_oneshot_and_keeps_secret_isolation():
    text = _read("router-monitor-public-push.service.example")
    service = _section_lines(text, "Service")

    assert _value(service, "Type") == "oneshot"
    assert _value(service, "Restart") in (None, "no")
    assert _value(service, "TimeoutStartSec") == "120"
    assert "--once" in text
    assert "--loop" not in text
    assert "WantedBy=multi-user.target" not in text

    inaccessible = _value(service, "InaccessiblePaths")
    assert inaccessible is not None
    assert ".env" in inaccessible
    assert ".dashboard.env" in inaccessible


def test_public_push_timer_is_configured():
    text = _read("router-monitor-public-push.timer.example")
    timer = _section_lines(text, "Timer")
    install = _section_lines(text, "Install")

    assert _value(timer, "OnBootSec") == "2min"
    assert _value(timer, "OnUnitActiveSec") == "180s"
    assert _value(timer, "Unit") == "router-monitor-public-push.service"
    assert _value(install, "WantedBy") == "timers.target"
