"""
config.yaml (非機密設定) と .env (機密情報: トークン、Webhook URL) を
読み込み、単一の型付けされた Config オブジェクトを生成します。
2つのソースを分離しておくことで、リポジトリの構成（config.yaml はテンプレート経由でコミットされ、
.env は決してコミットされない）を反映しています。
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import yaml

from router_monitor.cli_utils import load_env_values as _load_env_values

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass
class PingTargets:
    router_lan_ip: str
    external: List[str]


@dataclass
class Thresholds:
    fail_threshold: int
    cooldown_seconds: int
    reboot_lock_seconds: int
    max_retry: int
    verify_success_required: int
    failed_resume_seconds: int = 300
    upstream_reboot_after_seconds: int = 0
    upstream_reboot_after_seconds_limited: int = 0
    session_reset_seconds: int = 1800


@dataclass
class PowerCycle:
    off_duration_seconds: int


@dataclass
class HomeAssistantConfig:
    base_url: str
    entity_id: str
    request_timeout_seconds: int
    retries: int
    retry_interval_seconds: int
    token: str = ""  # populated from .env


@dataclass
class NotifyConfig:
    discord_enabled: bool
    misskey_enabled: bool
    discord_webhook_url: str = ""       # from .env
    misskey_api_token: str = ""         # from .env
    misskey_instance_url: str = ""      # from .env
    misskey_visibility: str = "specified"
    quiet_hours_enabled: bool = False
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "07:00"


@dataclass
class LoggingConfig:
    events_path: str
    reboots_path: str
    events_max_bytes: int = 10 * 1024 * 1024
    events_backup_count: int = 5


@dataclass
class ArpConfig:
    enabled: bool = False
    interface: str = "eth0"


@dataclass
class Config:
    ping_targets: PingTargets
    thresholds: Thresholds
    interval_seconds: int
    power_cycle: PowerCycle
    home_assistant: HomeAssistantConfig
    notify: NotifyConfig
    logging: LoggingConfig
    arp: ArpConfig = field(default_factory=ArpConfig)


def _resolve_path(path_str: str, base_dir: Optional[Path] = None) -> Path:
    p = Path(path_str)
    if p.is_file():
        return p.resolve()
    if not p.is_absolute():
        if base_dir and (base_dir / p).is_file():
            return (base_dir / p).resolve()
        project_root = Path(__file__).resolve().parent.parent
        if (project_root / p).is_file():
            return (project_root / p).resolve()
    return p.resolve()


def _require_dict(obj, name: str) -> dict:
    if not isinstance(obj, dict):
        raise ValueError(f"設定セクション '{name}' はマッピングである必要があります")
    return obj


def _is_strict_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def load_config(config_path: str = "config.yaml", env_path: str = ".env") -> Config:
    project_root = Path(__file__).resolve().parent.parent

    resolved_env = _resolve_path(env_path, project_root)
    env_vals = _load_env_values(resolved_env)

    def _get_secret(key: str) -> str:
        val = env_vals.get(key)
        if val:
            return val
        return os.environ.get(key, "")

    resolved_config = _resolve_path(config_path, project_root)
    if not resolved_config.is_file():
        raise FileNotFoundError(f"設定ファイルが見つかりません: {config_path}")

    with open(resolved_config, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict):
        raise ValueError(f"{config_path} が空であるか、不正な形式です")

    base_dir = resolved_config.parent

    try:
        ping_raw = _require_dict(raw["ping_targets"], "ping_targets")
        external_raw = ping_raw["external"]
        if not isinstance(external_raw, list):
            raise ValueError("ping_targets.external はリストである必要があります")
        ping_targets = PingTargets(
            router_lan_ip=ping_raw["router_lan_ip"],
            external=list(external_raw),
        )

        thresholds_raw = _require_dict(raw["thresholds"], "thresholds")
        thresholds = Thresholds(
            fail_threshold=thresholds_raw["fail_threshold"],
            cooldown_seconds=thresholds_raw["cooldown_seconds"],
            reboot_lock_seconds=thresholds_raw["reboot_lock_seconds"],
            max_retry=thresholds_raw["max_retry"],
            verify_success_required=thresholds_raw["verify_success_required"],
            failed_resume_seconds=thresholds_raw.get("failed_resume_seconds", 300),
            upstream_reboot_after_seconds=thresholds_raw.get("upstream_reboot_after_seconds", 0),
            upstream_reboot_after_seconds_limited=thresholds_raw.get("upstream_reboot_after_seconds_limited", 0),
            session_reset_seconds=thresholds_raw.get("session_reset_seconds", 1800),
        )

        interval_seconds = raw["interval_seconds"]

        power_raw = _require_dict(raw["power_cycle"], "power_cycle")
        power_cycle = PowerCycle(
            off_duration_seconds=power_raw["off_duration_seconds"],
        )

        ha_raw = _require_dict(raw["home_assistant"], "home_assistant")
        home_assistant = HomeAssistantConfig(
            base_url=ha_raw["base_url"],
            entity_id=ha_raw["entity_id"],
            request_timeout_seconds=ha_raw["request_timeout_seconds"],
            retries=ha_raw["retries"],
            retry_interval_seconds=ha_raw["retry_interval_seconds"],
            token=_get_secret("HA_TOKEN"),
        )

        notify_raw = _require_dict(raw["notify"], "notify")
        notify = NotifyConfig(
            discord_enabled=bool(notify_raw.get("discord_enabled", False)),
            misskey_enabled=bool(notify_raw.get("misskey_enabled", False)),
            discord_webhook_url=_get_secret("DISCORD_WEBHOOK_URL"),
            misskey_api_token=_get_secret("MISSKEY_API_TOKEN"),
            misskey_instance_url=_get_secret("MISSKEY_INSTANCE_URL"),
            misskey_visibility=str(notify_raw.get("misskey_visibility", "specified")),
            quiet_hours_enabled=bool(notify_raw.get("quiet_hours_enabled", False)),
            quiet_hours_start=str(notify_raw.get("quiet_hours_start", "23:00")),
            quiet_hours_end=str(notify_raw.get("quiet_hours_end", "07:00")),
        )

        logging_raw = _require_dict(raw["logging"], "logging")
        events_p = Path(logging_raw["events_path"])
        if not events_p.is_absolute():
            events_p = base_dir / events_p
        reboots_p = Path(logging_raw["reboots_path"])
        if not reboots_p.is_absolute():
            reboots_p = base_dir / reboots_p

        logging_cfg = LoggingConfig(
            events_path=str(events_p),
            reboots_path=str(reboots_p),
            events_max_bytes=logging_raw.get("events_max_bytes", 10 * 1024 * 1024),
            events_backup_count=logging_raw.get("events_backup_count", 5),
        )

        arp_raw_obj = raw.get("arp")
        arp_raw = _require_dict({} if arp_raw_obj is None else arp_raw_obj, "arp")
        arp_cfg = ArpConfig(
            enabled=bool(arp_raw.get("enabled", False)),
            interface=str(arp_raw.get("interface", "eth0")),
        )

    except KeyError as exc:
        raise ValueError(f"必須の設定キーが不足しています: {exc}") from exc

    config = Config(
        ping_targets=ping_targets,
        thresholds=thresholds,
        interval_seconds=interval_seconds,
        power_cycle=power_cycle,
        home_assistant=home_assistant,
        notify=notify,
        logging=logging_cfg,
        arp=arp_cfg,
    )

    _validate(config)
    return config


def _validate(config: Config) -> None:
    problems = []

    # HA_TOKEN は必須（これがないと電源制御が一切できない）
    if not config.home_assistant.token:
        problems.append("HA_TOKEN が .env に設定されていません")

    # Home Assistant 接続設定
    base_url = config.home_assistant.base_url
    if not isinstance(base_url, str) or not (base_url.startswith("http://") or base_url.startswith("https://")):
        problems.append("home_assistant.base_url は http:// または https:// で始まる必要があります")
    if not isinstance(config.home_assistant.entity_id, str) or not config.home_assistant.entity_id.strip():
        problems.append("home_assistant.entity_id が設定されていません")
    if not _is_strict_int(config.home_assistant.request_timeout_seconds) or config.home_assistant.request_timeout_seconds <= 0:
        problems.append("home_assistant.request_timeout_seconds は 1 以上の整数である必要があります")
    if not _is_strict_int(config.home_assistant.retries) or config.home_assistant.retries <= 0:
        problems.append("home_assistant.retries は 1 以上の整数である必要があります")
    if not _is_strict_int(config.home_assistant.retry_interval_seconds) or config.home_assistant.retry_interval_seconds < 0:
        problems.append("home_assistant.retry_interval_seconds は 0 以上の整数である必要があります")

    # 数値・必須項目のバリデーション
    if not _is_strict_int(config.interval_seconds) or config.interval_seconds <= 0:
        problems.append("interval_seconds は 1 以上の整数である必要があります")
    if not _is_strict_int(config.thresholds.fail_threshold) or config.thresholds.fail_threshold <= 0:
        problems.append("fail_threshold は 1 以上の整数である必要があります")
    if not _is_strict_int(config.thresholds.verify_success_required) or config.thresholds.verify_success_required <= 0:
        problems.append("verify_success_required は 1 以上の整数である必要があります")
    if not _is_strict_int(config.thresholds.cooldown_seconds) or config.thresholds.cooldown_seconds < 0:
        problems.append("cooldown_seconds は 0 以上の整数である必要があります")
    if not _is_strict_int(config.thresholds.reboot_lock_seconds) or config.thresholds.reboot_lock_seconds < 0:
        problems.append("reboot_lock_seconds は 0 以上の整数である必要があります")
    if not _is_strict_int(config.thresholds.failed_resume_seconds) or config.thresholds.failed_resume_seconds < 0:
        problems.append("failed_resume_seconds は 0 以上の整数である必要があります")
    if not _is_strict_int(config.thresholds.upstream_reboot_after_seconds) or config.thresholds.upstream_reboot_after_seconds < 0:
        problems.append("upstream_reboot_after_seconds は 0 以上の整数である必要があります")
    if not _is_strict_int(config.thresholds.upstream_reboot_after_seconds_limited) or config.thresholds.upstream_reboot_after_seconds_limited < 0:
        problems.append("upstream_reboot_after_seconds_limited は 0 以上の整数である必要があります")
    if not _is_strict_int(config.thresholds.session_reset_seconds) or config.thresholds.session_reset_seconds < 0:
        problems.append("session_reset_seconds は 0 以上の整数である必要があります")
    if (
        _is_strict_int(config.thresholds.upstream_reboot_after_seconds)
        and _is_strict_int(config.thresholds.upstream_reboot_after_seconds_limited)
    ):
        if (
            config.thresholds.upstream_reboot_after_seconds == 0
            and config.thresholds.upstream_reboot_after_seconds_limited > 0
        ):
            problems.append("upstream_reboot_after_seconds が 0 のとき upstream_reboot_after_seconds_limited は 0 である必要があります")
        elif (
            config.thresholds.upstream_reboot_after_seconds > 0
            and config.thresholds.upstream_reboot_after_seconds_limited > config.thresholds.upstream_reboot_after_seconds
        ):
            problems.append("upstream_reboot_after_seconds_limited は upstream_reboot_after_seconds 以下である必要があります")
    if not _is_strict_int(config.thresholds.max_retry) or config.thresholds.max_retry <= 0:
        problems.append("max_retry は 1 以上の整数である必要があります")
    if not _is_strict_int(config.power_cycle.off_duration_seconds) or config.power_cycle.off_duration_seconds <= 0:
        problems.append("off_duration_seconds は 1 以上の整数である必要があります")
    if not isinstance(config.ping_targets.router_lan_ip, str) or not config.ping_targets.router_lan_ip:
        problems.append("ping_targets.router_lan_ip が設定されていません")
    if not config.ping_targets.external:
        problems.append("ping_targets.external には少なくとも1つの外部ホストが必要です")

    # 夜間抑制時刻・Misskey 公開範囲
    if config.notify.misskey_visibility not in {"public", "home", "followers", "specified"}:
        problems.append("notify.misskey_visibility は public / home / followers / specified のいずれかを指定してください")
    if not _HHMM_RE.match(config.notify.quiet_hours_start):
        problems.append("notify.quiet_hours_start は HH:MM (00:00〜23:59) 形式で指定してください")
    if not _HHMM_RE.match(config.notify.quiet_hours_end):
        problems.append("notify.quiet_hours_end は HH:MM (00:00〜23:59) 形式で指定してください")

    # ログローテーション設定
    if not _is_strict_int(config.logging.events_max_bytes) or config.logging.events_max_bytes < 0:
        problems.append("logging.events_max_bytes は 0 以上の整数である必要があります")
    if not _is_strict_int(config.logging.events_backup_count) or config.logging.events_backup_count < 0:
        problems.append("logging.events_backup_count は 0 以上の整数である必要があります")

    # Discord / Misskey の資格情報未設定はエラーではなく警告扱い。
    # 実際の無効化は Notifier.from_config() が行う（資格情報がなければチャンネルを追加しない）。

    if problems:
        raise ValueError("設定のバリデーションに失敗しました:\n  - " + "\n  - ".join(problems))