"""
config.yaml (非機密設定) と .env (機密情報: トークン、Webhook URL) を
読み込み、単一の型付けされた Config オブジェクトを生成します。
2つのソースを分離しておくことで、リポジトリの構成（config.yaml はテンプレート経由でコミットされ、
.env は決してコミットされない）を反映しています。
"""

from __future__ import annotations

import ipaddress
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Literal, Optional, Sequence, Tuple
from urllib.parse import urlparse

import yaml

from router_monitor.env import PROJECT_ROOT
from router_monitor.env import load_env_values as _load_env_values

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
MAX_POWER_CYCLE_WORST_CASE_SECONDS = 1200


def estimate_power_cycle_worst_case_seconds(cfg: "Config") -> int:
    """HA タイムアウト・リトライ設定から電源サイクル 1 回の最悪所要時間（秒）を見積もる。

    connect タイムアウト (min(5, timeout)) + read タイムアウト (timeout) および
    check_connectivity()・OFF 失敗→ON 復旧経路・OFF 成功→OFF 保持→ON 復旧経路を含めて算出する。
    """
    req_timeout = int(cfg.home_assistant.request_timeout_seconds)
    req_worst = req_timeout + min(5, req_timeout)
    retries = max(1, int(cfg.home_assistant.retries))
    retry_interval = max(0, int(cfg.home_assistant.retry_interval_seconds))
    off_duration = max(0, int(cfg.power_cycle.off_duration_seconds))

    # _set_state 1 回あたりの最悪時間: (POST + 2秒待機 + GET検証) * retries + リトライ間隔
    per_attempt = req_worst + 2 + req_worst
    set_state_worst = retries * per_attempt + max(0, retries - 1) * retry_interval

    # OFF 失敗→ON 復旧経路 vs OFF 成功→OFF 保持→ON 復旧最悪経路 の大きい方
    off_fail_path = req_worst + 2 * set_state_worst
    off_ok_on_fail_path = req_worst + per_attempt + off_duration + set_state_worst
    return max(off_fail_path, off_ok_on_fail_path)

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
    misskey_visibility: str = "home"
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
class StorageConfig:
    enabled: bool = True
    sqlite_path: Optional[str] = None
    raw_retention_days: int = 30
    keep_jsonl_mirror: bool = True


@dataclass
class IcmpQualityConfig:
    count: int = 1
    interval_ms: int = 200
    external_v6: List[str] = field(default_factory=list)


@dataclass
class DnsQualityConfig:
    enabled: bool = False
    interval_seconds: int = 60
    query_domain: str = "example.com"
    check_router_dns: bool = True
    external_servers: List[str] = field(default_factory=lambda: ["1.1.1.1", "8.8.8.8"])
    timeout_seconds: int = 2


@dataclass
class HttpTargetConfig:
    name: str
    url: str
    expected_status: List[int] = field(default_factory=lambda: [200, 204])


@dataclass
class HttpQualityConfig:
    enabled: bool = False
    interval_seconds: int = 60
    targets: List[HttpTargetConfig] = field(default_factory=list)
    timeout_seconds: int = 5


@dataclass
class WanIpQualityConfig:
    enabled: bool = False
    interval_seconds: int = 600
    v4_url: str = "https://api.ipify.org"
    v6_url: str = ""
    timeout_seconds: int = 5


@dataclass
class QualityThresholdsConfig:
    consecutive_alert: int = 3
    consecutive_recover: int = 3
    router_rtt_warn_ms: float = 30.0
    external_rtt_warn_ms: float = 100.0
    jitter_warn_ms: float = 30.0
    packet_loss_warn_pct: float = 20.0
    dns_warn_ms: float = 200.0
    http_warn_ms: float = 2000.0


@dataclass
class QualityMonitorConfig:
    icmp: IcmpQualityConfig = field(default_factory=IcmpQualityConfig)
    dns: DnsQualityConfig = field(default_factory=DnsQualityConfig)
    http: HttpQualityConfig = field(default_factory=HttpQualityConfig)
    wan_ip: WanIpQualityConfig = field(default_factory=WanIpQualityConfig)
    thresholds: QualityThresholdsConfig = field(default_factory=QualityThresholdsConfig)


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
    storage: StorageConfig = field(default_factory=StorageConfig)
    quality_monitor: QualityMonitorConfig = field(default_factory=QualityMonitorConfig)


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


def _is_strict_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_valid_domain(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value != value.strip() or value.startswith("-"):
        return False
    if any(ch.isspace() for ch in value) or _has_control_chars(value):
        return False
    return len(value) <= 253 and bool(_HOSTNAME_RE.match(value))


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
    cfg_arg = config_path if config_path is not None else _DEFAULT_CONFIG_PATH
    env_arg = env_path if env_path is not None else _DEFAULT_ENV_PATH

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
            misskey_visibility=str(notify_raw.get("misskey_visibility", "home")),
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

        storage_raw_obj = raw.get("storage")
        storage_raw = _require_dict({} if storage_raw_obj is None else storage_raw_obj, "storage")
        sqlite_raw = storage_raw.get("sqlite_path")
        if sqlite_raw is None:
            sqlite_path: Optional[str] = None
            if storage_raw.get("enabled", True) is True:
                sqlite_path = str(events_p.with_name("monitor.db"))
        elif isinstance(sqlite_raw, str) and sqlite_raw.strip() and not _has_control_chars(sqlite_raw):
            sqlite_p = Path(sqlite_raw)
            if not sqlite_p.is_absolute():
                sqlite_p = base_dir / sqlite_p
            sqlite_path = str(sqlite_p)
        else:
            sqlite_path = sqlite_raw  # _validate() が不正値として報告する
        storage_cfg = StorageConfig(
            enabled=_require_bool(storage_raw, "enabled", True, "storage.enabled"),
            sqlite_path=sqlite_path,
            raw_retention_days=storage_raw.get("raw_retention_days", 30),
            keep_jsonl_mirror=_require_bool(
                storage_raw, "keep_jsonl_mirror", True, "storage.keep_jsonl_mirror"
            ),
        )

        qm_raw_obj = raw.get("quality_monitor")
        qm_raw = _require_dict({} if qm_raw_obj is None else qm_raw_obj, "quality_monitor")
        icmp_raw_obj = qm_raw.get("icmp")
        icmp_raw = _require_dict({} if icmp_raw_obj is None else icmp_raw_obj, "quality_monitor.icmp")
        v6_raw = icmp_raw.get("external_v6")
        if v6_raw is None:
            v6_raw = []
        if not isinstance(v6_raw, list):
            raise ValueError("quality_monitor.icmp.external_v6 はリストである必要があります")

        dns_raw_obj = qm_raw.get("dns")
        dns_raw = _require_dict({} if dns_raw_obj is None else dns_raw_obj, "quality_monitor.dns")
        if "external_servers" not in dns_raw:
            dns_ext_servers: List[str] = ["1.1.1.1", "8.8.8.8"]
        else:
            dns_ext_raw = dns_raw.get("external_servers")
            if dns_ext_raw is None:
                dns_ext_servers = []
            elif isinstance(dns_ext_raw, list):
                dns_ext_servers = list(dns_ext_raw)
            else:
                raise ValueError("quality_monitor.dns.external_servers はリストである必要があります")

        http_raw_obj = qm_raw.get("http")
        http_raw = _require_dict({} if http_raw_obj is None else http_raw_obj, "quality_monitor.http")
        http_targets_raw = http_raw.get("targets")
        if http_targets_raw is None:
            http_targets: List[HttpTargetConfig] = []
        elif isinstance(http_targets_raw, list):
            http_targets = []
            for idx, item in enumerate(http_targets_raw):
                t_dict = _require_dict(item, f"quality_monitor.http.targets[{idx}]")
                exp_raw = t_dict.get("expected_status", [200, 204])
                if not isinstance(exp_raw, list):
                    raise ValueError(
                        f"quality_monitor.http.targets[{idx}].expected_status はリストである必要があります"
                    )
                http_targets.append(
                    HttpTargetConfig(
                        name=t_dict["name"],
                        url=t_dict["url"],
                        expected_status=list(exp_raw),
                    )
                )
        else:
            raise ValueError("quality_monitor.http.targets はリストである必要があります")

        wan_raw_obj = qm_raw.get("wan_ip")
        wan_raw = _require_dict({} if wan_raw_obj is None else wan_raw_obj, "quality_monitor.wan_ip")
        v4_url_raw = wan_raw.get("v4_url", "https://api.ipify.org")
        v6_url_raw = wan_raw.get("v6_url", "")

        thr_raw_obj = qm_raw.get("thresholds")
        thr_raw = _require_dict(
            {} if thr_raw_obj is None else thr_raw_obj, "quality_monitor.thresholds"
        )

        quality_cfg = QualityMonitorConfig(
            icmp=IcmpQualityConfig(
                count=icmp_raw.get("count", 1),
                interval_ms=icmp_raw.get("interval_ms", 200),
                external_v6=list(v6_raw),
            ),
            dns=DnsQualityConfig(
                enabled=_require_bool(dns_raw, "enabled", False, "quality_monitor.dns.enabled"),
                interval_seconds=dns_raw.get("interval_seconds", 60),
                query_domain=dns_raw.get("query_domain", "example.com"),
                check_router_dns=_require_bool(
                    dns_raw, "check_router_dns", True, "quality_monitor.dns.check_router_dns"
                ),
                external_servers=dns_ext_servers,
                timeout_seconds=dns_raw.get("timeout_seconds", 2),
            ),
            http=HttpQualityConfig(
                enabled=_require_bool(http_raw, "enabled", False, "quality_monitor.http.enabled"),
                interval_seconds=http_raw.get("interval_seconds", 60),
                targets=http_targets,
                timeout_seconds=http_raw.get("timeout_seconds", 5),
            ),
            wan_ip=WanIpQualityConfig(
                enabled=_require_bool(wan_raw, "enabled", False, "quality_monitor.wan_ip.enabled"),
                interval_seconds=wan_raw.get("interval_seconds", 600),
                v4_url="" if v4_url_raw is None else v4_url_raw,
                v6_url="" if v6_url_raw is None else v6_url_raw,
                timeout_seconds=wan_raw.get("timeout_seconds", 5),
            ),
            thresholds=QualityThresholdsConfig(
                consecutive_alert=thr_raw.get("consecutive_alert", 3),
                consecutive_recover=thr_raw.get("consecutive_recover", 3),
                router_rtt_warn_ms=thr_raw.get("router_rtt_warn_ms", 30.0),
                external_rtt_warn_ms=thr_raw.get("external_rtt_warn_ms", 100.0),
                jitter_warn_ms=thr_raw.get("jitter_warn_ms", 30.0),
                packet_loss_warn_pct=thr_raw.get("packet_loss_warn_pct", 20.0),
                dns_warn_ms=thr_raw.get("dns_warn_ms", 200.0),
                http_warn_ms=thr_raw.get("http_warn_ms", 2000.0),
            ),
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
        storage=storage_cfg,
        quality_monitor=quality_cfg,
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
    # 安全停止（TimeoutStopSec）や物理プラグ放置を防ぐための上限チェック
    for val, max_val, label in (
        (config.power_cycle.off_duration_seconds, 600, "power_cycle.off_duration_seconds"),
        (config.home_assistant.request_timeout_seconds, 120, "home_assistant.request_timeout_seconds"),
        (config.home_assistant.retries, 10, "home_assistant.retries"),
        (config.home_assistant.retry_interval_seconds, 60, "home_assistant.retry_interval_seconds"),
    ):
        if _is_strict_int(val) and val > max_val:
            problems.append(f"{label} は {max_val} 以下である必要があります (現在: {val})")
    if (
        _is_strict_int(config.power_cycle.off_duration_seconds)
        and _is_strict_int(config.home_assistant.request_timeout_seconds)
        and _is_strict_int(config.home_assistant.retries)
        and _is_strict_int(config.home_assistant.retry_interval_seconds)
        and config.power_cycle.off_duration_seconds >= 1
        and config.home_assistant.request_timeout_seconds >= 1
        and config.home_assistant.retries >= 1
        and config.home_assistant.retry_interval_seconds >= 0
    ):
        worst_case_sec = estimate_power_cycle_worst_case_seconds(config)
        if worst_case_sec > MAX_POWER_CYCLE_WORST_CASE_SECONDS:
            problems.append(
                f"電源サイクル最悪所要時間の見積もり ({worst_case_sec}秒) が安全上限 "
                f"({MAX_POWER_CYCLE_WORST_CASE_SECONDS}秒) を超えています。"
                "home_assistant.request_timeout_seconds / retries / retry_interval_seconds / "
                "power_cycle.off_duration_seconds の組み合わせを見直してください"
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
        if se_valid and config.logging.state_events_path is not None:
            se_resolved = Path(config.logging.state_events_path).resolve()
            if se_resolved == ev_resolved:
                problems.append("logging.state_events_path と logging.events_path に同じパスは指定できません")
            if se_resolved == rb_resolved:
                problems.append("logging.state_events_path と logging.reboots_path に同じパスは指定できません")

    # ストレージ (SQLite) 設定
    st = config.storage
    if not isinstance(st.enabled, bool):
        problems.append("storage.enabled は真偽値 (true/false) である必要があります")
    if not isinstance(st.keep_jsonl_mirror, bool):
        problems.append("storage.keep_jsonl_mirror は真偽値 (true/false) である必要があります")
    if not _is_strict_int(st.raw_retention_days) or st.raw_retention_days < 1:
        problems.append("storage.raw_retention_days は 1 以上の整数である必要があります")
    if st.sqlite_path is not None:
        if not isinstance(st.sqlite_path, str) or not st.sqlite_path.strip():
            problems.append("storage.sqlite_path は空でない文字列である必要があります")
        elif _has_control_chars(st.sqlite_path):
            problems.append("storage.sqlite_path に制御文字を含めることはできません")
        else:
            db_resolved = Path(st.sqlite_path).resolve()
            for label, other in (
                ("logging.events_path", config.logging.events_path),
                ("logging.reboots_path", config.logging.reboots_path),
                ("logging.state_events_path", config.logging.state_events_path),
            ):
                if isinstance(other, (str, Path)) and str(other).strip():
                    if Path(other).resolve() == db_resolved:
                        problems.append(f"storage.sqlite_path と {label} に同じパスは指定できません")

    # 品質監視 (ICMP) 設定
    ic = config.quality_monitor.icmp
    if not _is_strict_int(ic.count) or not 1 <= ic.count <= 20:
        problems.append("quality_monitor.icmp.count は 1〜20 の整数である必要があります")
    if not _is_strict_int(ic.interval_ms) or not 200 <= ic.interval_ms <= 5000:
        problems.append("quality_monitor.icmp.interval_ms は 200〜5000 の整数である必要があります")
    if not isinstance(ic.external_v6, list):
        problems.append("quality_monitor.icmp.external_v6 はリストである必要があります")
    else:
        for h in ic.external_v6:
            if not _is_valid_host(h):
                problems.append(f"quality_monitor.icmp.external_v6 に不正なホスト指定があります: {h!r}")

    # 品質監視 (DNS) 設定
    dns = config.quality_monitor.dns
    if not isinstance(dns.enabled, bool):
        problems.append("quality_monitor.dns.enabled は真偽値 (true/false) である必要があります")
    if not isinstance(dns.check_router_dns, bool):
        problems.append("quality_monitor.dns.check_router_dns は真偽値 (true/false) である必要があります")
    if not _is_strict_int(dns.interval_seconds) or dns.interval_seconds < 5:
        problems.append("quality_monitor.dns.interval_seconds は 5 以上の整数である必要があります")
    if not _is_strict_int(dns.timeout_seconds) or dns.timeout_seconds < 1:
        problems.append("quality_monitor.dns.timeout_seconds は 1 以上の整数である必要があります")
    if not _is_valid_domain(dns.query_domain):
        problems.append(f"quality_monitor.dns.query_domain の形式が不正です: {dns.query_domain!r}")
    if not isinstance(dns.external_servers, list):
        problems.append("quality_monitor.dns.external_servers はリストである必要があります")
    else:
        for srv in dns.external_servers:
            if not _is_valid_host(srv):
                problems.append(f"quality_monitor.dns.external_servers に不正なホスト指定があります: {srv!r}")
    if dns.enabled is True and not dns.check_router_dns and not dns.external_servers:
        problems.append(
            "quality_monitor.dns.enabled=true の場合、check_router_dns=true または external_servers を 1 件以上指定してください"
        )

    # 品質監視 (HTTP) 設定
    http = config.quality_monitor.http
    if not isinstance(http.enabled, bool):
        problems.append("quality_monitor.http.enabled は真偽値 (true/false) である必要があります")
    if not _is_strict_int(http.interval_seconds) or http.interval_seconds < 5:
        problems.append("quality_monitor.http.interval_seconds は 5 以上の整数である必要があります")
    if not _is_strict_int(http.timeout_seconds) or http.timeout_seconds < 1:
        problems.append("quality_monitor.http.timeout_seconds は 1 以上の整数である必要があります")
    if not isinstance(http.targets, list):
        problems.append("quality_monitor.http.targets はリストである必要があります")
    else:
        for idx, tgt in enumerate(http.targets):
            if not isinstance(tgt, HttpTargetConfig):
                problems.append(f"quality_monitor.http.targets[{idx}] が HttpTargetConfig ではありません")
                continue
            if not isinstance(tgt.name, str) or not tgt.name.strip() or _has_control_chars(tgt.name):
                problems.append(f"quality_monitor.http.targets[{idx}].name は制御文字を含まない空でない文字列である必要があります")
            if not isinstance(tgt.url, str) or _has_control_chars(tgt.url) or not _is_valid_http_url(tgt.url):
                problems.append(f"quality_monitor.http.targets[{idx}].url は有効な http:// または https:// URL である必要があります")
            if not isinstance(tgt.expected_status, list) or not tgt.expected_status:
                problems.append(f"quality_monitor.http.targets[{idx}].expected_status は空でないリストである必要があります")
            else:
                for code in tgt.expected_status:
                    if not _is_strict_int(code) or not 100 <= code <= 599:
                        problems.append(
                            f"quality_monitor.http.targets[{idx}].expected_status に不正なステータスコードがあります: {code!r}"
                        )
    if http.enabled is True and not http.targets:
        problems.append("quality_monitor.http.enabled=true の場合、targets を 1 件以上指定してください")

    # 品質監視 (WAN IP) 設定
    wan = config.quality_monitor.wan_ip
    if not isinstance(wan.enabled, bool):
        problems.append("quality_monitor.wan_ip.enabled は真偽値 (true/false) である必要があります")
    if not _is_strict_int(wan.interval_seconds) or wan.interval_seconds < 5:
        problems.append("quality_monitor.wan_ip.interval_seconds は 5 以上の整数である必要があります")
    if not _is_strict_int(wan.timeout_seconds) or wan.timeout_seconds < 1:
        problems.append("quality_monitor.wan_ip.timeout_seconds は 1 以上の整数である必要があります")
    for url_field, url_val in (("v4_url", wan.v4_url), ("v6_url", wan.v6_url)):
        if not isinstance(url_val, str):
            problems.append(f"quality_monitor.wan_ip.{url_field} は文字列である必要があります")
        elif url_val:
            parsed_wan = urlparse(url_val)
            if (
                _has_control_chars(url_val)
                or parsed_wan.scheme != "https"
                or not parsed_wan.netloc
            ):
                problems.append(
                    f"quality_monitor.wan_ip.{url_field} は有効な https:// URL である必要があります"
                )
    if wan.enabled is True and not (
        (isinstance(wan.v4_url, str) and bool(wan.v4_url.strip()))
        or (isinstance(wan.v6_url, str) and bool(wan.v6_url.strip()))
    ):
        problems.append("quality_monitor.wan_ip.enabled=true の場合、v4_url または v6_url のいずれかを指定してください")

    # 品質監視 (しきい値) 設定
    thr = config.quality_monitor.thresholds
    if not _is_strict_int(thr.consecutive_alert) or thr.consecutive_alert < 1:
        problems.append("quality_monitor.thresholds.consecutive_alert は 1 以上の整数である必要があります")
    if not _is_strict_int(thr.consecutive_recover) or thr.consecutive_recover < 1:
        problems.append("quality_monitor.thresholds.consecutive_recover は 1 以上の整数である必要があります")
    for thr_field, thr_val in (
        ("router_rtt_warn_ms", thr.router_rtt_warn_ms),
        ("external_rtt_warn_ms", thr.external_rtt_warn_ms),
        ("jitter_warn_ms", thr.jitter_warn_ms),
        ("dns_warn_ms", thr.dns_warn_ms),
        ("http_warn_ms", thr.http_warn_ms),
    ):
        if not _is_strict_number(thr_val) or float(thr_val) <= 0:
            problems.append(f"quality_monitor.thresholds.{thr_field} は 0 より大きい数値である必要があります")
    if not _is_strict_number(thr.packet_loss_warn_pct) or not 0 < float(thr.packet_loss_warn_pct) <= 100:
        problems.append("quality_monitor.thresholds.packet_loss_warn_pct は 0 より大きく 100 以下の数値である必要があります")

    # ARP 設定
    if config.arp.interface:
        if not _is_valid_interface(config.arp.interface):
            problems.append("arp.interface の形式が不正です")

    # Discord / Misskey の資格情報未設定はエラーではなく警告扱い。
    # 実際の無効化は Notifier.from_config() が行う（資格情報がなければチャンネルを追加しない）。

    if problems:
        raise ValueError("設定のバリデーションに失敗しました:\n  - " + "\n  - ".join(problems))


def _diagnose_storage_and_quality(cfg: Config) -> List[ConfigDiagnostic]:
    out: List[ConfigDiagnostic] = []
    st = cfg.storage
    if not st.enabled or not st.sqlite_path:
        out.append(ConfigDiagnostic(level="ok", category="storage", message="SQLite ストレージは無効です (JSONL のみ使用)"))
    else:
        db = Path(st.sqlite_path)
        parent = db.parent.resolve()
        if db.is_dir():
            out.append(ConfigDiagnostic(
                level="error", category="storage",
                message=f"storage.sqlite_path にディレクトリが指定されています ({db})",
                hint="ファイルパスを指定してください"))
        elif not parent.exists():
            out.append(ConfigDiagnostic(
                level="warn", category="storage",
                message=f"SQLite 保存先ディレクトリが存在しません ({parent})",
                hint=f"`mkdir -p {parent}` を実行してください（起動時に自動作成される場合もあります）"))
        elif not os.access(parent, os.W_OK | os.X_OK):
            out.append(ConfigDiagnostic(
                level="error", category="storage",
                message=f"SQLite 保存先ディレクトリへの書き込み権限がありません ({parent})",
                hint="ディレクトリの所有者・パーミッションを確認してください"))
        else:
            out.append(ConfigDiagnostic(
                level="ok", category="storage",
                message=f"SQLite ストレージ有効: {db} (生データ保持 {st.raw_retention_days} 日)"))
    ic = cfg.quality_monitor.icmp
    msg = f"ICMP 品質監視: count={ic.count}, interval_ms={ic.interval_ms}, IPv6 ターゲット {len(ic.external_v6)} 件"
    out.append(ConfigDiagnostic(level="ok", category="quality_monitor", message=msg))
    dns = cfg.quality_monitor.dns
    if dns.enabled:
        dns_msg = (
            f"DNS 品質監視: 有効 (interval={dns.interval_seconds}s, domain={dns.query_domain}, "
            f"router_dns={dns.check_router_dns}, external={len(dns.external_servers)} 件)"
        )
    else:
        dns_msg = "DNS 品質監視: 無効"
    out.append(ConfigDiagnostic(level="ok", category="quality_monitor", message=dns_msg))
    http = cfg.quality_monitor.http
    if http.enabled:
        http_msg = f"HTTP 品質監視: 有効 (interval={http.interval_seconds}s, ターゲット {len(http.targets)} 件)"
    else:
        http_msg = "HTTP 品質監視: 無効"
    out.append(ConfigDiagnostic(level="ok", category="quality_monitor", message=http_msg))
    wan = cfg.quality_monitor.wan_ip
    if wan.enabled:
        wan_msg = (
            f"WAN IP 監視: 有効 (interval={wan.interval_seconds}s, "
            f"v4={'あり' if wan.v4_url else 'なし'}, v6={'あり' if wan.v6_url else 'なし'})"
        )
    else:
        wan_msg = "WAN IP 監視: 無効"
    out.append(ConfigDiagnostic(level="ok", category="quality_monitor", message=wan_msg))
    return out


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
            if cfg.notify.misskey_visibility == "specified":
                diagnostics.append(
                    ConfigDiagnostic(
                        level="warn",
                        category="notify",
                        message="notify.misskey_visibility が 'specified' ですが visibleUserIds は指定されません",
                        hint="一部の Misskey サーバーではエラーまたは誰にも見えない投稿になるため、'home' や 'followers' 等の利用を推奨します",
                    )
                )

    # 6. ログ出力先（events_path / state_events_path / reboots_path）の親ディレクトリ存在・書込権限確認
    log_targets = [
        ("logging.events_path", Path(cfg.logging.events_path)),
        ("logging.reboots_path", Path(cfg.logging.reboots_path)),
    ]
    if cfg.logging.state_events_path is not None:
        log_targets.insert(
            1, ("logging.state_events_path", Path(cfg.logging.state_events_path))
        )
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

    if cfg.logging.events_max_bytes == 0:
        diagnostics.append(
            ConfigDiagnostic(
                level="warn",
                category="logging_rotation",
                message="logging.events_max_bytes が 0 のためログローテーションが無効です（ディスク枯渇に注意）",
                hint="通常運用では正の値（例: 10485760 = 10MB）を設定してください",
            )
        )
    elif cfg.logging.events_backup_count == 0:
        diagnostics.append(
            ConfigDiagnostic(
                level="warn",
                category="logging_rotation",
                message="logging.events_backup_count が 0 のため、上限到達時にバックアップなしでログが削除されます",
                hint="履歴を保持する場合は 1 以上（例: 5）を設定してください",
            )
        )

    diagnostics.extend(_diagnose_storage_and_quality(cfg))
    return cfg, diagnostics
