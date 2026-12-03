"""
config.yaml (非機密設定) と .env (機密情報: トークン、Webhook URL) を
読み込み、単一の型付けされた Config オブジェクトを生成します。
2つのソースを分離しておくことで、リポジトリの構成（config.yaml はテンプレート経由でコミットされ、
.env は決してコミットされない）を反映しています。
"""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Literal, Optional, Sequence, Tuple
from urllib.parse import urlparse

import yaml

from router_monitor.env import PROJECT_ROOT, load_env_values as _load_env_values

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?$"
)
_DEFAULT_CONFIG_PATH = "config.yaml"
_DEFAULT_ENV_PATH = ".env"
_PLACEHOLDER_HA_TOKEN = "your_home_assistant_long_lived_token_here"
_PLACEHOLDER_DISCORD_WEBHOOK = "https://discord.com/api/webhooks/xxxx"
_SAMPLE_ENTITY_ID = "switch.switchbot_plug_router"

DiagnosticLevel = Literal["ok", "warn", "error"]


@dataclass(frozen=True)
class ConfigDiagnostic:
    """設定・環境診断の 1 項目を表す構造化結果。"""

    level: DiagnosticLevel
    category: str
    message: str
    hint: str = ""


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
    daily_report_time: str = "08:00"


@dataclass
class LoggingConfig:
    events_path: str
    reboots_path: str
    events_max_bytes: int = 10 * 1024 * 1024
    events_backup_count: int = 5
    state_events_path: Optional[Path] = None

    def __post_init__(self) -> None:
        if (
            self.state_events_path is None
            and isinstance(self.events_path, (str, Path))
            and str(self.events_path).strip()
        ):
            self.state_events_path = Path(self.events_path).with_name("state_events.jsonl")
        elif isinstance(self.state_events_path, str) and self.state_events_path.strip():
            self.state_events_path = Path(self.state_events_path)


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


AppConfig = Config


def _resolve_path(
    path_str: str,
    base_dir: Optional[Path] = None,
    *,
    allow_fallback: bool = False,
) -> Path:
    p = Path(path_str)
    if p.is_file():
        return p.resolve()
    if allow_fallback and not p.is_absolute():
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


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _is_valid_host(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value != value.strip() or value.startswith("-"):
        return False
    if any(ch.isspace() for ch in value) or _has_control_chars(value):
        return False
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        pass
    return len(value) <= 253 and bool(_HOSTNAME_RE.match(value))


def _is_valid_interface(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value.startswith("-") or value in (".", "..") or ".." in value:
        return False
    return bool(_IFACE_RE.match(value))


def _is_valid_http_url(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if any(ch.isspace() for ch in value) or _has_control_chars(value):
        return False
    try:
        parsed = urlparse(value)
        scheme = parsed.scheme
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    return scheme in ("http", "https") and bool(hostname)


def _require_bool(mapping: dict, key: str, default: bool, full_name: str) -> bool:
    val = mapping.get(key, default)
    if not isinstance(val, bool):
        raise ValueError(f"{full_name} は真偽値 (true/false) である必要があります")
    return val


def _require_non_empty_path_str(mapping: dict, key: str, full_name: str) -> str:
    val = mapping[key]
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{full_name} は空でない文字列である必要があります")
    if _has_control_chars(val):
        raise ValueError(f"{full_name} に制御文字を含めることはできません")
    return val


def _is_loopback_host(hostname: Optional[str]) -> bool:
    if not hostname:
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _validate_int_rules(
    rules: Sequence[Tuple[Any, int, str]],
    problems: List[str],
) -> None:
    """宣言的ルール `(value, min_value, label)` で整数範囲を検証する。"""
    for value, min_value, label in rules:
        if not _is_strict_int(value) or value < min_value:
            problems.append(f"{label} は {min_value} 以上の整数である必要があります")


def _resolve_config_and_env_paths(
    config_path: Optional[str],
    env_path: Optional[str],
) -> Tuple[Path, Path, str, str]:
    config_explicit = config_path is not None
    env_explicit = env_path is not None
    cfg_arg = _DEFAULT_CONFIG_PATH if not config_explicit else config_path
    env_arg = _DEFAULT_ENV_PATH if not env_explicit else env_path

    resolved_config = _resolve_path(
        cfg_arg,
        PROJECT_ROOT if not config_explicit else None,
        allow_fallback=not config_explicit,
    )
    if env_explicit:
        resolved_env = _resolve_path(env_arg, allow_fallback=False)
    elif config_explicit:
        resolved_env = (resolved_config.parent / env_arg).resolve()
    else:
        resolved_env = _resolve_path(env_arg, PROJECT_ROOT, allow_fallback=True)
    return resolved_config, resolved_env, cfg_arg, env_arg


def load_config(
    config_path: Optional[str] = None,
    env_path: Optional[str] = None,
    require_secrets: bool = True,
) -> Config:
    resolved_config, resolved_env, cfg_arg, _ = _resolve_config_and_env_paths(
        config_path, env_path
    )
    if not resolved_config.is_file():
        raise FileNotFoundError(f"設定ファイルが見つかりません: {cfg_arg}")

    env_vals = _load_env_values(resolved_env)

    def _get_secret(key: str) -> str:
        val = env_vals.get(key)
        if val:
            return val
        return os.environ.get(key, "")

    try:
        with open(resolved_config, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise ValueError(f"config.yaml の構文が不正です: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"{cfg_arg} が空であるか、不正な形式です")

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
        daily_report_time_raw = notify_raw.get("daily_report_time", "08:00")
        if not isinstance(daily_report_time_raw, str):
            raise ValueError("notify.daily_report_time は HH:MM (00:00〜23:59) 形式で指定してください")
        notify = NotifyConfig(
            discord_enabled=_require_bool(notify_raw, "discord_enabled", False, "notify.discord_enabled"),
            misskey_enabled=_require_bool(notify_raw, "misskey_enabled", False, "notify.misskey_enabled"),
            discord_webhook_url=_get_secret("DISCORD_WEBHOOK_URL"),
            misskey_api_token=_get_secret("MISSKEY_API_TOKEN"),
            misskey_instance_url=_get_secret("MISSKEY_INSTANCE_URL"),
            misskey_visibility=str(notify_raw.get("misskey_visibility", "specified")),
            quiet_hours_enabled=_require_bool(notify_raw, "quiet_hours_enabled", False, "notify.quiet_hours_enabled"),
            quiet_hours_start=str(notify_raw.get("quiet_hours_start", "23:00")),
            quiet_hours_end=str(notify_raw.get("quiet_hours_end", "07:00")),
            daily_report_time=daily_report_time_raw,
        )

        logging_raw = _require_dict(raw["logging"], "logging")
        events_raw_str = _require_non_empty_path_str(logging_raw, "events_path", "logging.events_path")
        reboots_raw_str = _require_non_empty_path_str(logging_raw, "reboots_path", "logging.reboots_path")
        events_p = Path(events_raw_str)
        if not events_p.is_absolute():
            events_p = base_dir / events_p
        reboots_p = Path(reboots_raw_str)
        if not reboots_p.is_absolute():
            reboots_p = base_dir / reboots_p

        if "state_events_path" in logging_raw:
            state_events_raw_str = _require_non_empty_path_str(
                logging_raw, "state_events_path", "logging.state_events_path"
            )
            state_events_p = Path(state_events_raw_str)
            if not state_events_p.is_absolute():
                state_events_p = base_dir / state_events_p
        else:
            state_events_p = events_p.with_name("state_events.jsonl")

        logging_cfg = LoggingConfig(
            events_path=str(events_p),
            reboots_path=str(reboots_p),
            events_max_bytes=logging_raw.get("events_max_bytes", 10 * 1024 * 1024),
            events_backup_count=logging_raw.get("events_backup_count", 5),
            state_events_path=state_events_p,
        )

        arp_raw_obj = raw.get("arp")
        arp_raw = _require_dict({} if arp_raw_obj is None else arp_raw_obj, "arp")
        arp_iface_raw = arp_raw.get("interface", "eth0")
        if arp_iface_raw is None:
            arp_iface = ""
        elif isinstance(arp_iface_raw, str):
            arp_iface = arp_iface_raw
        else:
            raise ValueError("arp.interface は文字列である必要があります")

        arp_cfg = ArpConfig(
            enabled=_require_bool(arp_raw, "enabled", False, "arp.enabled"),
            interface=arp_iface,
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

    _validate(config, require_secrets=require_secrets)
    return config


def _validate(config: Config, *, require_secrets: bool = True) -> None:
    problems = []

    # HA_TOKEN は通常実行時に必須（閲覧モード require_secrets=False 時は未設定を許容）
    if require_secrets:
        if not config.home_assistant.token:
            problems.append("HA_TOKEN が .env に設定されていません")
        elif not isinstance(config.home_assistant.token, str) or _has_control_chars(config.home_assistant.token):
            problems.append("HA_TOKEN に制御文字を含めることはできません")

    # Home Assistant 接続設定
    base_url = config.home_assistant.base_url
    if not _is_valid_http_url(base_url):
        problems.append("home_assistant.base_url は有効な http:// または https:// URL（ホスト名必須）である必要があります")

    entity_id = config.home_assistant.entity_id
    if not isinstance(entity_id, str) or not entity_id.strip():
        problems.append("home_assistant.entity_id が設定されていません")
    elif not _ENTITY_ID_RE.match(entity_id):
        problems.append(
            "home_assistant.entity_id は 'domain.object_id' 形式（半角小文字英数字とアンダースコアのみ）で指定してください"
        )

    # 数値範囲の宣言的バリデーション
    _validate_int_rules(
        [
            (config.home_assistant.request_timeout_seconds, 1, "home_assistant.request_timeout_seconds"),
            (config.home_assistant.retries, 1, "home_assistant.retries"),
            (config.home_assistant.retry_interval_seconds, 0, "home_assistant.retry_interval_seconds"),
            (config.interval_seconds, 1, "interval_seconds"),
            (config.thresholds.fail_threshold, 1, "fail_threshold"),
            (config.thresholds.verify_success_required, 1, "verify_success_required"),
            (config.thresholds.cooldown_seconds, 0, "cooldown_seconds"),
            (config.thresholds.reboot_lock_seconds, 0, "reboot_lock_seconds"),
            (config.thresholds.failed_resume_seconds, 0, "failed_resume_seconds"),
            (config.thresholds.upstream_reboot_after_seconds, 0, "upstream_reboot_after_seconds"),
            (config.thresholds.upstream_reboot_after_seconds_limited, 0, "upstream_reboot_after_seconds_limited"),
            (config.thresholds.session_reset_seconds, 0, "session_reset_seconds"),
            (config.thresholds.max_retry, 1, "max_retry"),
            (config.power_cycle.off_duration_seconds, 1, "off_duration_seconds"),
            (config.logging.events_max_bytes, 0, "logging.events_max_bytes"),
            (config.logging.events_backup_count, 0, "logging.events_backup_count"),
        ],
        problems,
    )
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

    # ping ターゲットの検証
    if not _is_valid_host(config.ping_targets.router_lan_ip):
        problems.append("ping_targets.router_lan_ip は有効な IP アドレスまたはホスト名である必要があります")
    if not config.ping_targets.external:
        problems.append("ping_targets.external には少なくとも1つの外部ホストが必要です")
    else:
        for idx, host in enumerate(config.ping_targets.external):
            if not _is_valid_host(host):
                problems.append(f"ping_targets.external[{idx}] は有効な IP アドレスまたはホスト名である必要があります")

    # 真偽値フィールドの厳格チェック（Config 直接構築時も含め保護）
    if not isinstance(config.notify.discord_enabled, bool):
        problems.append("notify.discord_enabled は真偽値 (true/false) である必要があります")
    if not isinstance(config.notify.misskey_enabled, bool):
        problems.append("notify.misskey_enabled は真偽値 (true/false) である必要があります")
    if not isinstance(config.notify.quiet_hours_enabled, bool):
        problems.append("notify.quiet_hours_enabled は真偽値 (true/false) である必要があります")
    if not isinstance(config.arp.enabled, bool):
        problems.append("arp.enabled は真偽値 (true/false) である必要があります")

    # 通知 URL・トークン・夜間抑制時刻・日次レポート時刻・Misskey 公開範囲
    if require_secrets:
        if config.notify.discord_webhook_url:
            if _has_control_chars(config.notify.discord_webhook_url):
                problems.append("DISCORD_WEBHOOK_URL に制御文字を含めることはできません")
            elif config.notify.discord_enabled and not _is_valid_http_url(config.notify.discord_webhook_url):
                problems.append("DISCORD_WEBHOOK_URL は有効な http:// または https:// URL（ホスト名必須）である必要があります")
        if config.notify.misskey_api_token and _has_control_chars(config.notify.misskey_api_token):
            problems.append("MISSKEY_API_TOKEN に制御文字を含めることはできません")
        if config.notify.misskey_instance_url:
            if _has_control_chars(config.notify.misskey_instance_url):
                problems.append("MISSKEY_INSTANCE_URL に制御文字を含めることはできません")
            elif config.notify.misskey_enabled and not _is_valid_http_url(config.notify.misskey_instance_url):
                problems.append("MISSKEY_INSTANCE_URL は有効な http:// または https:// URL（ホスト名必須）である必要があります")

    if config.notify.misskey_visibility not in {"public", "home", "followers", "specified"}:
        problems.append("notify.misskey_visibility は public / home / followers / specified のいずれかを指定してください")
    if not _HHMM_RE.match(config.notify.quiet_hours_start):
        problems.append("notify.quiet_hours_start は HH:MM (00:00〜23:59) 形式で指定してください")
    if not _HHMM_RE.match(config.notify.quiet_hours_end):
        problems.append("notify.quiet_hours_end は HH:MM (00:00〜23:59) 形式で指定してください")
    if not isinstance(config.notify.daily_report_time, str) or not _HHMM_RE.match(config.notify.daily_report_time):
        problems.append("notify.daily_report_time は HH:MM (00:00〜23:59) 形式で指定してください")

    # ログパス・ローテーション設定
    ev_valid = isinstance(config.logging.events_path, str) and bool(config.logging.events_path.strip())
    rb_valid = isinstance(config.logging.reboots_path, str) and bool(config.logging.reboots_path.strip())
    se_valid = isinstance(config.logging.state_events_path, (Path, str)) and bool(
        str(config.logging.state_events_path).strip()
    )
    if not ev_valid:
        problems.append("logging.events_path は空でない文字列である必要があります")
    if not rb_valid:
        problems.append("logging.reboots_path は空でない文字列である必要があります")
    if not se_valid:
        problems.append("logging.state_events_path は空でないパスである必要があります")

    if ev_valid and rb_valid:
        ev_resolved = Path(config.logging.events_path).resolve()
        rb_resolved = Path(config.logging.reboots_path).resolve()
        if ev_resolved == rb_resolved:
            problems.append("logging.events_path と logging.reboots_path に同じパスは指定できません")
        if se_valid:
            se_resolved = Path(config.logging.state_events_path).resolve()
            if se_resolved == ev_resolved:
                problems.append("logging.state_events_path と logging.events_path に同じパスは指定できません")
            if se_resolved == rb_resolved:
                problems.append("logging.state_events_path と logging.reboots_path に同じパスは指定できません")

    # ARP 設定
    if config.arp.interface:
        if not _is_valid_interface(config.arp.interface):
            problems.append("arp.interface の形式が不正です")

    # Discord / Misskey の資格情報未設定はエラーではなく警告扱い。
    # 実際の無効化は Notifier.from_config() が行う（資格情報がなければチャンネルを追加しない）。

    if problems:
        raise ValueError("設定のバリデーションに失敗しました:\n  - " + "\n  - ".join(problems))


def diagnose_config(
    config_path: Optional[str] = None,
    env_path: Optional[str] = None,
) -> Tuple[Optional[Config], List[ConfigDiagnostic]]:
    """
    `config.yaml` と `.env`（または環境変数）を一元診断し、
    `(ロードされた Config または None, 構造化診断リスト)` を返す。
    """
    diagnostics: List[ConfigDiagnostic] = []
    resolved_config, resolved_env, cfg_arg, env_arg = _resolve_config_and_env_paths(
        config_path, env_path
    )

    # 1. .env ファイル存在・ディレクトリ拒否・権限・環境変数のみ運用
    env_vals: dict[str, str] = {}
    if resolved_env.is_dir():
        diagnostics.append(
            ConfigDiagnostic(
                level="error",
                category="env_file",
                message=f".env にディレクトリが指定されています ({env_arg})",
                hint="ファイルパスを指定してください",
            )
        )
    elif resolved_env.is_file():
        diagnostics.append(
            ConfigDiagnostic(
                level="ok",
                category="env_file",
                message=".env が見つかりました",
            )
        )
        if os.name == "posix":
            try:
                mode = resolved_env.stat().st_mode & 0o777
            except OSError as exc:
                diagnostics.append(
                    ConfigDiagnostic(
                        level="warn",
                        category="env_permissions",
                        message=f".env のパーミッションを確認できませんでした: {exc}",
                    )
                )
            else:
                if mode & 0o077 != 0:
                    diagnostics.append(
                        ConfigDiagnostic(
                            level="warn",
                            category="env_permissions",
                            message=f".env のパーミッションが緩すぎます (現在: {mode:03o})",
                            hint=f"`chmod 600 .env` を実行して所有者のみ読み書き可能にしてください（対象: {resolved_env}）",
                        )
                    )
                else:
                    diagnostics.append(
                        ConfigDiagnostic(
                            level="ok",
                            category="env_permissions",
                            message=f".env のパーミッションが適切です ({mode:03o})",
                        )
                    )
        env_vals = _load_env_values(resolved_env)
    else:
        if os.environ.get("HA_TOKEN"):
            diagnostics.append(
                ConfigDiagnostic(
                    level="ok",
                    category="env_file",
                    message=".env は存在しませんが、環境変数 HA_TOKEN を使用します",
                )
            )
        else:
            diagnostics.append(
                ConfigDiagnostic(
                    level="error",
                    category="env_file",
                    message=f".env が見つかりません ({env_arg})",
                    hint=f"`cp .env.example {env_arg}` を実行してテンプレートからコピーしてください",
                )
            )

    # 2. HA_TOKEN 診断
    ha_token = env_vals.get("HA_TOKEN") or os.environ.get("HA_TOKEN", "")
    if ha_token == _PLACEHOLDER_HA_TOKEN:
        diagnostics.append(
            ConfigDiagnostic(
                level="error",
                category="ha_token",
                message="HA_TOKEN がテンプレートのままです",
                hint=(
                    ".env を開き、`HA_TOKEN=` の右側に実際のトークンを貼り付けてください\n"
                    "  取得方法: Home Assistant → プロフィール → 長期アクセストークン → トークンを作成"
                ),
            )
        )
    elif not ha_token:
        diagnostics.append(
            ConfigDiagnostic(
                level="error",
                category="ha_token",
                message="HA_TOKEN が .env または環境変数に設定されていません",
                hint=(
                    ".env を開き、`HA_TOKEN=` に長期アクセストークンを設定するか、環境変数 HA_TOKEN を指定してください"
                ),
            )
        )
    elif _has_control_chars(ha_token):
        diagnostics.append(
            ConfigDiagnostic(
                level="error",
                category="ha_token",
                message="HA_TOKEN に制御文字を含めることはできません",
            )
        )
    else:
        diagnostics.append(
            ConfigDiagnostic(
                level="ok",
                category="ha_token",
                message="HA_TOKEN が設定されています",
            )
        )

    # 3. config.yaml 存在・ディレクトリ拒否・本体バリデーション（HA_TOKEN 未設定時でも実行）
    if resolved_config.is_dir():
        diagnostics.append(
            ConfigDiagnostic(
                level="error",
                category="config_file",
                message=f"config.yaml にディレクトリが指定されています ({cfg_arg})",
                hint="ファイルパスを指定してください",
            )
        )
        return None, diagnostics

    if not resolved_config.is_file():
        diagnostics.append(
            ConfigDiagnostic(
                level="error",
                category="config_file",
                message=f"config.yaml が見つかりません ({cfg_arg})",
                hint=f"`cp config.yaml.example {cfg_arg}` を実行してテンプレートからコピーしてください",
            )
        )
        return None, diagnostics

    diagnostics.append(
        ConfigDiagnostic(
            level="ok",
            category="config_file",
            message="config.yaml が見つかりました",
        )
    )

    try:
        cfg = load_config(config_path, env_path, require_secrets=False)
    except ValueError as exc:
        diagnostics.append(
            ConfigDiagnostic(
                level="error",
                category="config_validation",
                message=str(exc),
                hint="config.yaml.example と見比べて修正してください",
            )
        )
        return None, diagnostics

    diagnostics.append(
        ConfigDiagnostic(
            level="ok",
            category="config_validation",
            message="config.yaml の全バリデーションを通過しました",
        )
    )

    # サンプル entity_id 警告
    if cfg.home_assistant.entity_id == _SAMPLE_ENTITY_ID:
        diagnostics.append(
            ConfigDiagnostic(
                level="warn",
                category="ha_entity_id",
                message="home_assistant.entity_id がサンプル値のままです",
                hint="自分のスマートプラグの entity_id に書き換えてください",
            )
        )
    else:
        diagnostics.append(
            ConfigDiagnostic(
                level="ok",
                category="ha_entity_id",
                message=f"home_assistant.entity_id が設定されています ({cfg.home_assistant.entity_id})",
            )
        )

    # 4. 平文 http:// の警告（非ループバック HA URL）
    parsed_ha = urlparse(cfg.home_assistant.base_url)
    if parsed_ha.scheme == "http" and not _is_loopback_host(parsed_ha.hostname):
        diagnostics.append(
            ConfigDiagnostic(
                level="warn",
                category="transport_security",
                message=f"home_assistant.base_url に平文 http:// が使用されています ({cfg.home_assistant.base_url})",
                hint="LAN 外や共有ネットワーク経由の場合は https:// の利用を検討してください",
            )
        )

    # 5. 通知設定と通知 URL の平文 http:// / 制御文字チェック
    if cfg.notify.discord_enabled:
        webhook_url = cfg.notify.discord_webhook_url
        if not webhook_url or webhook_url == _PLACEHOLDER_DISCORD_WEBHOOK:
            diagnostics.append(
                ConfigDiagnostic(
                    level="warn",
                    category="notify",
                    message="discord_enabled=true ですが DISCORD_WEBHOOK_URL が未設定です",
                    hint=".env の `DISCORD_WEBHOOK_URL=` に Discord の Webhook URL を設定してください",
                )
            )
        elif _has_control_chars(webhook_url):
            diagnostics.append(
                ConfigDiagnostic(
                    level="error",
                    category="notify",
                    message="DISCORD_WEBHOOK_URL に制御文字を含めることはできません",
                )
            )
        elif not _is_valid_http_url(webhook_url):
            diagnostics.append(
                ConfigDiagnostic(
                    level="error",
                    category="notify",
                    message="DISCORD_WEBHOOK_URL は有効な http:// または https:// URL（ホスト名必須）である必要があります",
                )
            )
        elif urlparse(webhook_url).scheme == "http":
            diagnostics.append(
                ConfigDiagnostic(
                    level="warn",
                    category="transport_security",
                    message="DISCORD_WEBHOOK_URL に平文 http:// が使用されています",
                    hint="https:// の Webhook URL を使用してください",
                )
            )
        else:
            diagnostics.append(
                ConfigDiagnostic(
                    level="ok",
                    category="notify",
                    message="Discord 通知の設定が確認できました",
                )
            )

    if cfg.notify.misskey_enabled:
        mk_token = cfg.notify.misskey_api_token
        mk_url = cfg.notify.misskey_instance_url
        if not mk_token or not mk_url:
            diagnostics.append(
                ConfigDiagnostic(
                    level="warn",
                    category="notify",
                    message="misskey_enabled=true ですが MISSKEY_API_TOKEN / MISSKEY_INSTANCE_URL が未設定です",
                    hint=".env に `MISSKEY_API_TOKEN=` と `MISSKEY_INSTANCE_URL=` を設定してください（未設定のままでも監視自体は動作します）",
                )
            )
        elif _has_control_chars(mk_token) or _has_control_chars(mk_url):
            diagnostics.append(
                ConfigDiagnostic(
                    level="error",
                    category="notify",
                    message="MISSKEY_API_TOKEN または MISSKEY_INSTANCE_URL に制御文字を含めることはできません",
                )
            )
        elif not _is_valid_http_url(mk_url):
            diagnostics.append(
                ConfigDiagnostic(
                    level="error",
                    category="notify",
                    message="MISSKEY_INSTANCE_URL は有効な http:// または https:// URL（ホスト名必須）である必要があります",
                )
            )
        elif urlparse(mk_url).scheme == "http":
            diagnostics.append(
                ConfigDiagnostic(
                    level="warn",
                    category="transport_security",
                    message=f"MISSKEY_INSTANCE_URL に平文 http:// が使用されています ({mk_url})",
                    hint="https:// のインスタンス URL を使用してください",
                )
            )
        else:
            diagnostics.append(
                ConfigDiagnostic(
                    level="ok",
                    category="notify",
                    message="Misskey 通知の設定が確認できました",
                )
            )

    # 6. ログ出力先（events_path / state_events_path / reboots_path）の親ディレクトリ存在・書込権限確認
    log_targets = [
        ("logging.events_path", Path(cfg.logging.events_path)),
        ("logging.state_events_path", Path(cfg.logging.state_events_path)),
        ("logging.reboots_path", Path(cfg.logging.reboots_path)),
    ]
    checked_dirs: set[Path] = set()
    for label, target in log_targets:
        if target.is_dir():
            diagnostics.append(
                ConfigDiagnostic(
                    level="error",
                    category="logging_dir",
                    message=f"{label} にディレクトリが指定されています ({target})",
                    hint="ファイルパスを指定してください",
                )
            )
            continue
        parent = target.parent.resolve()
        if parent in checked_dirs:
            continue
        checked_dirs.add(parent)
        if parent.exists() and not parent.is_dir():
            diagnostics.append(
                ConfigDiagnostic(
                    level="error",
                    category="logging_dir",
                    message=f"ログ出力先の親パスがディレクトリではありません ({parent})",
                )
            )
        elif not parent.exists():
            diagnostics.append(
                ConfigDiagnostic(
                    level="warn",
                    category="logging_dir",
                    message=f"ログ出力先ディレクトリが存在しません ({parent})",
                    hint=f"`mkdir -p {parent}` を実行してください（起動時に自動作成される場合もあります）",
                )
            )
        elif not os.access(parent, os.W_OK | os.X_OK):
            diagnostics.append(
                ConfigDiagnostic(
                    level="error",
                    category="logging_dir",
                    message=f"ログ出力先ディレクトリへの書き込み権限がありません ({parent})",
                    hint="ディレクトリの所有者・パーミッションを確認してください",
                )
            )
        else:
            diagnostics.append(
                ConfigDiagnostic(
                    level="ok",
                    category="logging_dir",
                    message=f"ログ出力先ディレクトリ ({parent}) に書き込み可能です",
                )
            )

    return cfg, diagnostics