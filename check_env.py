"""
router-monitor 起動前チェックツール

python3 main.py を実行する前に設定ファイル・環境・外部コマンド・HA 疎通を検証し、
わかりやすいメッセージで案内します。

使い方:
  python3 check_env.py              # 基本チェック
  python3 check_env.py --check-ha   # HA への HTTP 疎通・エンティティ存在も確認
  python3 check_env.py --quiet      # エラー・警告のみ表示（OK を省略）

終了コード:
  0 = 全 OK
  1 = 警告あり（起動は可能だが推奨しない設定がある）
  2 = エラーあり（このままでは起動に失敗する）
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

from dotenv import dotenv_values

from router_monitor.cli_utils import (
    add_config_args,
    bold,
    gray,
    green,
    red,
    supports_color,
    yellow,
)
from router_monitor.config import (
    Config,
    ConfigDiagnostic,
    diagnose_config,
    estimate_power_cycle_worst_case_seconds,
)

_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b")
_DEFAULT_SYSTEMD_TIMEOUT_STOP_SEC = 600
_DASHBOARD_PLACEHOLDER_PASSWORDS = frozenset(
    {
        "change-me-to-a-long-random-password",
        "change-me",
        "changeme",
        "your-password",
        "your_password",
        "password",
    }
)
_DASHBOARD_PLACEHOLDER_TOKENS = frozenset(
    {
        "your-secret",
        "your-secret-token",
        "change-me",
        "changeme",
        "change-me-to-a-long-random-token",
    }
)
_DASHBOARD_PLACEHOLDER_HOSTS = frozenset(
    {
        "your-host.your-tailnet.ts.net",
    }
)


_PUBLIC_STATUS_PLACEHOLDER_HOSTS = frozenset(
    {
        "status.example.com",
    }
)

_SYSTEMD_INTERVAL_RE = re.compile(
    r"^(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?$",
    re.IGNORECASE,
)


def parse_systemd_interval_seconds(raw: str) -> Optional[int]:
    """systemd の時間指定（例: 180s / 3min / 2h）を秒に変換する。解釈不能なら None。"""
    match = _SYSTEMD_INTERVAL_RE.match(raw.strip())
    if match is None:
        return None
    value = int(match.group(1))
    unit = (match.group(2) or "s").lower()
    if unit in ("s", "sec", "secs", "second", "seconds"):
        return value
    if unit in ("m", "min", "mins", "minute", "minutes"):
        return value * 60
    return value * 3600


_TIMEOUT_STOP_SEC_RE = re.compile(r"^\s*TimeoutStopSec\s*=\s*(\d+)\s*$")


def _detect_systemd_timeout_stop_sec(base_dir: Path) -> int:
    """systemd/router-monitor.service が存在すれば TimeoutStopSec を読み取り、無ければ既定値 600 を返す。"""
    unit_path = base_dir / "systemd" / "router-monitor.service"
    if unit_path.is_file():
        try:
            for line in unit_path.read_text(encoding="utf-8").splitlines():
                m = _TIMEOUT_STOP_SEC_RE.match(line)
                if m:
                    return int(m.group(1))
        except (OSError, ValueError):
            pass
    return _DEFAULT_SYSTEMD_TIMEOUT_STOP_SEC


@dataclass
class CheckResult:
    level: str  # "ok" | "warn" | "error"
    msg: str
    hint: str = ""


def compute_exit_code(results: Sequence[CheckResult]) -> int:
    """診断結果一覧から終了コード (0=OK / 1=警告 / 2=エラー) を算出する。"""
    if any(r.level == "error" for r in results):
        return 2
    if any(r.level == "warn" for r in results):
        return 1
    return 0


def format_check_results(
    results: Sequence[CheckResult],
    *,
    quiet: bool = False,
    use_color: Optional[bool] = None,
) -> str:
    """診断結果一覧を人間向けの文字列にフォーマットする純粋関数。"""
    uc = supports_color() if use_color is None else use_color
    lines: List[str] = ["", bold("━━━ router-monitor 設定チェック ━━━", use_color=uc), ""]

    for r in results:
        if r.level == "ok":
            if not quiet:
                lines.append(f"  {green('✅', use_color=uc)} {r.msg}")
        elif r.level == "warn":
            lines.append(f"  {yellow('⚠️ ', use_color=uc)} {yellow(r.msg, use_color=uc)}")
            if r.hint:
                for line in r.hint.splitlines():
                    lines.append(f"       {gray(line, use_color=uc)}")
        elif r.level == "error":
            lines.append(f"  {red('❌', use_color=uc)} {red(r.msg, use_color=uc)}")
            if r.hint:
                for line in r.hint.splitlines():
                    lines.append(f"       {gray(line, use_color=uc)}")

    lines.append("")
    code = compute_exit_code(results)
    if code == 2:
        lines.append(
            red(
                bold(
                    "  ✗ エラーがあります。上記の内容を修正してから python3 main.py を実行してください。",
                    use_color=uc,
                ),
                use_color=uc,
            )
        )
    elif code == 1:
        lines.append(
            yellow(
                bold(
                    "  ⚠ 警告があります。確認してから python3 main.py を実行することをお勧めします。",
                    use_color=uc,
                ),
                use_color=uc,
            )
        )
    else:
        lines.append(
            green(
                bold("  ✓ すべてのチェックが通りました。python3 main.py を実行できます！", use_color=uc),
                use_color=uc,
            )
        )
    lines.append("")
    return "\n".join(lines)


def _extract_http_status(exc: BaseException) -> Optional[int]:
    """例外オブジェクトまたは原因例外から HTTP ステータスコードを正確に抽出する。"""
    for candidate in (exc, exc.__cause__):
        if candidate is None:
            continue
        status = getattr(candidate, "status_code", None)
        if isinstance(status, int):
            return status
        resp = getattr(candidate, "response", None)
        if resp is not None and isinstance(getattr(resp, "status_code", None), int):
            return resp.status_code
    # RelayController.check_connectivity() が送出する定型 "(HTTP 404)" のみ厳密一致（ポート :4040 誤判定を防ぐ）
    if exc.__cause__ is None:
        m = _HTTP_STATUS_RE.search(str(exc))
        if m:
            return int(m.group(1))
    return None


class EnvChecker:
    """起動前設定・環境チェックを実行し結果を保持するチェッカー。"""

    def __init__(self) -> None:
        self.results: List[CheckResult] = []

    def ok(self, msg: str) -> None:
        self.results.append(CheckResult(level="ok", msg=msg))

    def warn(self, msg: str, hint: str = "") -> None:
        self.results.append(CheckResult(level="warn", msg=msg, hint=hint))

    def error(self, msg: str, hint: str = "") -> None:
        self.results.append(CheckResult(level="error", msg=msg, hint=hint))

    def add_diagnostics(self, diagnostics: List[ConfigDiagnostic]) -> None:
        for d in diagnostics:
            self.results.append(CheckResult(level=d.level, msg=d.message, hint=d.hint))

    def exit_code(self) -> int:
        return compute_exit_code(self.results)

    def check_python_version(self) -> None:
        """Python バージョンが 3.10 以上か確認する。"""
        v = sys.version_info
        if v >= (3, 10):
            self.ok(f"Python {v.major}.{v.minor}.{v.micro} が使用されています")
        else:
            self.error(
                f"Python {v.major}.{v.minor}.{v.micro} は非対応です（3.10 以上が必要）",
                hint="https://www.python.org/downloads/ から最新版をインストールしてください",
            )

    def check_power_cycle_timeout_margin(
        self,
        cfg: Config,
        *,
        timeout_stop_sec: int = _DEFAULT_SYSTEMD_TIMEOUT_STOP_SEC,
    ) -> None:
        """電源サイクル最悪所要時間が systemd の TimeoutStopSec を超えないか確認する。"""
        worst_sec = estimate_power_cycle_worst_case_seconds(cfg)
        if worst_sec > timeout_stop_sec:
            recommended = worst_sec + 30
            self.error(
                f"電源サイクルの最悪所要時間見積もり ({worst_sec}秒) が "
                f"systemd 既定の TimeoutStopSec ({timeout_stop_sec}秒) を超えています",
                hint=(
                    f"systemd/router-monitor.service の TimeoutStopSec を {recommended} 以上に引き上げるか、"
                    "home_assistant.request_timeout_seconds / retries を見直してください"
                ),
            )
        else:
            self.ok(
                f"電源サイクル最悪所要時間見積もり: {worst_sec}秒 "
                f"(TimeoutStopSec={timeout_stop_sec}秒 以内)"
            )

    def check_dashboard_env(self, env_path: str) -> None:
        """同一ディレクトリに .dashboard.env が存在する場合、プレースホルダ値とパーミッションを検査する。"""
        dashboard_env = Path(env_path).parent / ".dashboard.env"
        if not dashboard_env.is_file():
            return

        if os.name == "posix":
            try:
                mode = stat.S_IMODE(dashboard_env.stat().st_mode)
                if mode & 0o077:
                    self.warn(
                        f"{dashboard_env} のパーミッションが緩すぎます (現在: {oct(mode)})",
                        hint=f"chmod 600 {dashboard_env} を実行してください",
                    )
            except OSError:
                pass

        try:
            values = dotenv_values(dashboard_env)
        except OSError as exc:
            self.warn(f"{dashboard_env} を読み込めませんでした: {exc}")
            return

        has_issue = False
        raw_basic = (values.get("DASHBOARD_BASIC_AUTH") or "").strip()
        raw_token = (values.get("DASHBOARD_AUTH_TOKEN") or "").strip()
        if raw_basic or raw_token:
            try:
                from dashboard import resolve_auth_config

                resolve_auth_config(
                    "127.0.0.1",
                    basic_auth=raw_basic,
                    auth_token=raw_token,
                    require_auth=True,
                )
            except ValueError as exc:
                self.error(
                    f"{dashboard_env} の認証設定に問題があります: {exc}",
                    hint="openssl rand -base64 24 などで生成した 8 文字以上のランダムな資格情報へ変更してください",
                )
                has_issue = True

        raw_hosts = (values.get("DASHBOARD_ALLOWED_HOSTS") or "").strip()
        if raw_hosts:
            hosts = [h.strip().lower() for h in raw_hosts.split(",") if h.strip()]
            placeholder_hosts = [h for h in hosts if h in _DASHBOARD_PLACEHOLDER_HOSTS]
            if placeholder_hosts:
                self.warn(
                    f"{dashboard_env} の DASHBOARD_ALLOWED_HOSTS にテンプレート値が含まれています: "
                    f"{', '.join(placeholder_hosts)}",
                    hint="実際のホスト名へ書き換えてください",
                )
                has_issue = True

        if not has_issue:
            self.ok(f"{dashboard_env.name} の認証・ホスト設定を確認しました")

    def check_public_status_env(self, env_path: str) -> None:
        """同一ディレクトリに .public-status.env が存在する場合、実行本体と同一ロジックで検査する。"""
        pub_env = Path(env_path).parent / ".public-status.env"
        if not pub_env.is_file():
            return

        has_issue = False
        if os.name == "posix":
            try:
                mode = stat.S_IMODE(pub_env.stat().st_mode)
                if mode & 0o077:
                    self.warn(
                        f"{pub_env} のパーミッションが緩すぎます (現在: {oct(mode)})",
                        hint=f"chmod 600 {pub_env} を実行してください",
                    )
                    has_issue = True
            except OSError:
                pass

        try:
            values = dotenv_values(pub_env)
        except OSError as exc:
            self.warn(f"{pub_env} を読み込めませんでした: {exc}")
            return

        env_map = {k: (v or "") for k, v in values.items()}
        try:
            from urllib.parse import urlparse

            from publish_public_status import load_push_settings

            push_url, _token, push_interval = load_push_settings(
                env_map,
                require_push_credentials=True,
            )
            parsed_host = (urlparse(push_url).hostname or "").lower()
            if parsed_host in _PUBLIC_STATUS_PLACEHOLDER_HOSTS:
                self.warn(
                    f"{pub_env} の PUBLIC_STATUS_PUSH_URL がテンプレート値 ({parsed_host}) のままです",
                    hint="実際の Cloudflare Worker URL へ書き換えてください",
                )
                has_issue = True
            self._check_public_push_timer_interval(Path(env_path).parent, push_interval)
        except ValueError as exc:
            self.error(
                f"{pub_env} の公開ステータス送信設定に問題があります: {exc}",
                hint="PUBLIC_STATUS_PUSH_URL / PUBLIC_STATUS_PUSH_TOKEN / PUBLIC_STATUS_PUSH_INTERVAL_SECONDS を確認してください",
            )
            has_issue = True

        if not has_issue:
            self.ok(f"{pub_env.name} のパーミッション・送信設定を確認しました")

    def _check_public_push_timer_interval(self, base_dir: Path, push_interval: int) -> None:
        """ローカル生成済みの timer ユニットがあれば、送信間隔の不一致を警告する。"""
        timer_path = base_dir / "systemd" / "router-monitor-public-push.timer"
        if not timer_path.is_file():
            return
        try:
            text = timer_path.read_text(encoding="utf-8")
        except OSError as exc:
            self.warn(f"{timer_path} を読み込めませんでした: {exc}")
            return

        raw_interval: Optional[str] = None
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            if stripped.startswith("OnUnitActiveSec="):
                raw_interval = stripped.split("=", 1)[1].strip()
                break
        if not raw_interval:
            return

        timer_seconds = parse_systemd_interval_seconds(raw_interval)
        if timer_seconds is None:
            self.warn(
                f"{timer_path.name} の OnUnitActiveSec を解釈できません: {raw_interval!r}",
                hint="例: OnUnitActiveSec=180s",
            )
            return
        if timer_seconds != push_interval:
            self.warn(
                "公開ステータスの送信間隔が不一致です "
                f"(PUBLIC_STATUS_PUSH_INTERVAL_SECONDS={push_interval}s, "
                f"timer OnUnitActiveSec={timer_seconds}s)",
                hint=(
                    "systemd/router-monitor-public-push.timer の OnUnitActiveSec と "
                    ".public-status.env の PUBLIC_STATUS_PUSH_INTERVAL_SECONDS を同じ値にしてください"
                ),
            )

    def check_external_commands(self, *, arp_enabled: bool = False) -> None:
        """監視で使用する外部コマンド（ping / arping / nmcli / bluetoothctl）の有無と実行可否を確認する。"""
        if shutil.which("ping"):
            try:
                probe = subprocess.run(
                    ["ping", "-c", "1", "-W", "1", "--", "127.0.0.1"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=3,
                )
                if probe.returncode >= 2:
                    err_detail = (probe.stderr or "").strip() or f"exit={probe.returncode}"
                    self.error(
                        f"ping コマンドの実行テスト (127.0.0.1) に失敗しました: {err_detail}",
                        hint="ping の権限・file capability (cap_net_raw) または sysctl net.ipv4.ping_group_range を確認してください",
                    )
                else:
                    self.ok("ping コマンドが利用可能です")
            except OSError as exc:
                self.error(
                    f"ping コマンドの実行テストに失敗しました: {exc}",
                    hint="iputils-ping のインストール状態と実行権限を確認してください",
                )
            except subprocess.TimeoutExpired:
                self.ok("ping コマンドが利用可能です")
        else:
            self.error(
                "ping コマンドが見つかりません",
                hint="iputils-ping をインストールしてください（例: sudo apt install iputils-ping）",
            )

        if arp_enabled:
            if shutil.which("arping"):
                self.ok("arping コマンドが利用可能です")
            else:
                self.warn(
                    "arp.enabled=true ですが arping コマンドが見つかりません",
                    hint="sudo apt install iputils-arping を実行してください",
                )

        for opt_cmd in ("nmcli", "bluetoothctl"):
            if shutil.which(opt_cmd):
                self.ok(f"{opt_cmd} コマンドが利用可能です（任意診断）")

    def check_ha_connectivity(self, cfg: Config, timeout: int = 5) -> None:
        """Home Assistant への実際の HTTP 疎通・認証・エンティティ存在を確認する（--check-ha 指定時）。"""
        try:
            import requests

            from router_monitor.relay.home_assistant import (
                HomeAssistantAuthError,
                HomeAssistantUnreachable,
                RelayController,
            )
        except ImportError:
            self.warn("requests がインストールされていないため HA 疎通チェックをスキップします")
            return

        base_url = cfg.home_assistant.base_url
        entity_id = cfg.home_assistant.entity_id
        relay = RelayController.from_config(cfg, timeout=timeout)
        try:
            relay.check_connectivity()
            self.ok(f"Home Assistant ({base_url}) とエンティティ ({entity_id}) に正常に接続できました")
        except HomeAssistantAuthError as exc:
            self.error(
                f"Home Assistant への認証に失敗しました: {exc}",
                hint="HA_TOKEN が正しいか確認してください。トークンの有効期限が切れている可能性もあります。",
            )
        except (HomeAssistantUnreachable, requests.HTTPError) as exc:
            status = _extract_http_status(exc)
            if status in (401, 403):
                self.error(
                    f"Home Assistant への認証に失敗しました (HTTP {status}): {exc}",
                    hint="HA_TOKEN が正しいか確認してください。トークンの有効期限が切れている可能性もあります。",
                )
            elif status == 404:
                self.error(
                    f"エンティティ '{entity_id}' が Home Assistant 上で見つかりません (HTTP 404)",
                    hint="config.yaml の `home_assistant.entity_id` を Home Assistant → 開発者ツール → 状態 で確認してください",
                )
            else:
                self.error(
                    f"Home Assistant ({base_url}) に接続できませんでした",
                    hint=(
                        f"エラー詳細: {exc}\n"
                        "  確認事項:\n"
                        "  - Home Assistant が起動しているか\n"
                        "  - config.yaml の base_url が正しいか（IP アドレス・ポート番号）\n"
                        "  - このマシンから HA へネットワーク的に到達できるか"
                    ),
                )
        finally:
            relay.close()

    def run(self, config_path: str, env_path: str, check_ha: bool = False) -> int:
        """一連のチェックを実行して終了コード (0 / 1 / 2) を返す。"""
        self.check_python_version()

        cfg, diagnostics = diagnose_config(config_path=config_path, env_path=env_path)
        self.add_diagnostics(diagnostics)

        self.check_external_commands(arp_enabled=bool(cfg is not None and cfg.arp.enabled))

        if cfg is not None:
            timeout_stop = _detect_systemd_timeout_stop_sec(Path(config_path).resolve().parent)
            self.check_power_cycle_timeout_margin(cfg, timeout_stop_sec=timeout_stop)

        self.check_dashboard_env(env_path)
        self.check_public_status_env(env_path)

        ha_token_error = any(d.category == "ha_token" and d.level == "error" for d in diagnostics)
        if check_ha and cfg is not None and not ha_token_error:
            self.check_ha_connectivity(cfg, timeout=5)

        return self.exit_code()

    def run_service_env_only(self, env_path: str, service: str) -> int:
        """特定サービス（dashboard / public-push）の環境ファイルのみを検証する。"""
        if service == "dashboard":
            self.check_dashboard_env(env_path)
        elif service == "public-push":
            self.check_public_status_env(env_path)
        return self.exit_code()

    def format_results(self, quiet: bool = False, use_color: Optional[bool] = None) -> str:
        """結果を人間向けの文字列にフォーマットする（`format_check_results` への委譲）。"""
        return format_check_results(self.results, quiet=quiet, use_color=use_color)

    def print_results(self, quiet: bool = False) -> int:
        print(self.format_results(quiet=quiet))
        return self.exit_code()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="router-monitor 起動前チェックツール",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "使用例:\n"
            "  python3 check_env.py              # 基本チェック\n"
            "  python3 check_env.py --check-ha   # HA への HTTP 疎通も確認\n"
            "  python3 check_env.py --quiet      # エラー・警告のみ表示\n"
        ),
    )
    add_config_args(parser)
    parser.add_argument("--check-ha", action="store_true", help="Home Assistant への実際の HTTP 疎通も確認する")
    parser.add_argument("--quiet", action="store_true", help="OK 項目を非表示にしてエラー・警告のみ表示する")
    parser.add_argument(
        "--only-service-env",
        choices=("dashboard", "public-push"),
        default=None,
        help="対象サービス（dashboard / public-push）の環境ファイルのみ検証する",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    checker = EnvChecker()
    if args.only_service_env:
        checker.run_service_env_only(args.env, args.only_service_env)
    else:
        checker.run(args.config, args.env, check_ha=args.check_ha)
    return checker.print_results(quiet=args.quiet)


if __name__ == "__main__":
    sys.exit(main())
