"""
router-monitor 起動前チェックツール

python3 main.py を実行する前に設定ファイルの問題を事前に検出して、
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

import argparse
import ipaddress
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from router_monitor.cli_utils import (
    PROJECT_ROOT,
    add_config_args,
    bold,
    gray,
    green,
    load_env_values,
    red,
    supports_color,
    yellow,
)


@dataclass
class CheckResult:
    level: str  # "ok" | "warn" | "error"
    msg: str
    hint: str = ""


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

    def exit_code(self) -> int:
        if any(r.level == "error" for r in self.results):
            return 2
        if any(r.level == "warn" for r in self.results):
            return 1
        return 0

    def check_python_version(self) -> None:
        """Python バージョンが 3.9 以上か確認する。"""
        v = sys.version_info
        if v >= (3, 9):
            self.ok(f"Python {v.major}.{v.minor}.{v.micro} が使用されています")
        else:
            self.error(
                f"Python {v.major}.{v.minor}.{v.micro} は非対応です（3.9 以上が必要）",
                hint="https://www.python.org/downloads/ から最新版をインストールしてください",
            )

    def check_file_exists(self, path: str, label: str, copy_from: str = "") -> bool:
        """指定ファイルが存在するか確認する。存在すれば True を返す。"""
        if Path(path).exists():
            self.ok(f"{label} が見つかりました")
            return True
        hint = f"`cp {copy_from} {path}` を実行してテンプレートからコピーしてください" if copy_from else ""
        self.error(f"{label} が見つかりません ({path})", hint=hint)
        return False

    def check_data_dir(self, base_dir: Optional[Path] = None) -> None:
        """data/ ディレクトリの存在を確認する。"""
        target = (base_dir / "data") if base_dir else (PROJECT_ROOT / "data")
        if target.is_dir() or Path("data").is_dir():
            self.ok("data/ ディレクトリが存在します")
        else:
            self.warn(
                "data/ ディレクトリが存在しません",
                hint=f"`mkdir -p {target}` を実行してください（起動時に自動作成される場合もあります）",
            )

    def check_ha_token(self, env_vals: Dict[str, str]) -> Tuple[bool, str]:
        """HA_TOKEN が .env または環境変数に設定されているか確認する。"""
        token = env_vals.get("HA_TOKEN") or os.environ.get("HA_TOKEN", "")
        if token and token != "your_home_assistant_long_lived_token_here":
            self.ok("HA_TOKEN が設定されています")
            return True, token
        if token == "your_home_assistant_long_lived_token_here":
            self.error(
                "HA_TOKEN がテンプレートのままです",
                hint=(
                    ".env を開き、`HA_TOKEN=` の右側に実際のトークンを貼り付けてください\n"
                    "  取得方法: Home Assistant → プロフィール → 長期アクセストークン → トークンを作成"
                ),
            )
            return False, ""
        self.error(
            "HA_TOKEN が .env に設定されていません",
            hint=(
                ".env を開き、以下のように設定してください:\n"
                "  HA_TOKEN=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...（長い文字列）\n"
                "  取得方法: Home Assistant → プロフィール → 長期アクセストークン → トークンを作成"
            ),
        )
        return False, ""

    def check_config_yaml(self, config_path: str) -> Optional[Dict]:
        """config.yaml を読み込み、YAML 構文と基本構造を検証する。"""
        try:
            import yaml  # type: ignore
        except ImportError:
            self.warn(
                "PyYAML がインストールされていません（config.yaml の内容チェックをスキップ）",
                hint="`pip install -r requirements.txt` を実行してください",
            )
            return None

        try:
            with open(config_path, encoding="utf-8") as f:
                raw = yaml.safe_load(f)
        except yaml.YAMLError as exc:
            self.error(
                f"config.yaml の書式が正しくありません: {exc}",
                hint="config.yaml.example と見比べて修正してください",
            )
            return None

        if raw is None:
            self.error(
                "config.yaml が空です",
                hint="`cp config.yaml.example config.yaml` でテンプレートからコピーしてください",
            )
            return None
        if not isinstance(raw, dict):
            self.error("config.yaml のトップレベルはマッピング形式である必要があります")
            return None

        self.ok("config.yaml の YAML 構文が正しいです")
        return raw

    def check_router_lan_ip(self, raw: dict) -> None:
        """router_lan_ip が有効な IP アドレス形式か確認する。"""
        try:
            ip = raw["ping_targets"]["router_lan_ip"]
            ipaddress.ip_address(ip)
            self.ok(f"router_lan_ip が設定されています ({ip})")
        except (KeyError, TypeError):
            self.error(
                "ping_targets.router_lan_ip が設定されていません",
                hint="config.yaml の `router_lan_ip:` にルーターの LAN IP（例: 192.168.0.1）を設定してください",
            )
        except ValueError:
            ip = (raw.get("ping_targets") or {}).get("router_lan_ip", "")
            self.error(
                f"router_lan_ip の値 '{ip}' が有効な IP アドレスではありません",
                hint="例: `router_lan_ip: \"192.168.0.1\"`",
            )

    def check_ha_base_url(self, raw: dict) -> str:
        """home_assistant.base_url の形式を確認する。URL を返す（確認できない場合は空文字）。"""
        try:
            url = raw["home_assistant"]["base_url"]
        except (KeyError, TypeError):
            self.error(
                "home_assistant.base_url が設定されていません",
                hint="config.yaml の `base_url:` に Home Assistant の URL（例: http://192.168.0.10:8123）を設定してください",
            )
            return ""

        if isinstance(url, str) and (url.startswith("http://") or url.startswith("https://")):
            self.ok(f"home_assistant.base_url が設定されています ({url})")
            return url
        self.error(
            f"home_assistant.base_url の値 '{url}' が正しくありません",
            hint="http:// または https:// で始まる URL を指定してください（例: http://192.168.0.10:8123）",
        )
        return ""

    def check_ha_entity_id(self, raw: dict) -> str:
        """home_assistant.entity_id が設定されているか確認する。"""
        try:
            entity_id = raw["home_assistant"]["entity_id"]
        except (KeyError, TypeError):
            self.error(
                "home_assistant.entity_id が設定されていません",
                hint="config.yaml の `entity_id:` にスマートプラグの ID を設定してください",
            )
            return ""

        if isinstance(entity_id, str) and entity_id.strip():
            if entity_id == "switch.switchbot_plug_router":
                self.warn(
                    "home_assistant.entity_id がサンプル値のままです",
                    hint=(
                        "自分のスマートプラグの entity_id に書き換えてください\n"
                        "  調べ方: Home Assistant → 開発者ツール → 状態 → スマートプラグで検索"
                    ),
                )
            else:
                self.ok(f"home_assistant.entity_id が設定されています ({entity_id})")
            return entity_id

        self.error(
            "home_assistant.entity_id が空です",
            hint="Home Assistant → 開発者ツール → 状態 でスマートプラグの entity_id を調べて設定してください",
        )
        return ""

    def check_notify_config(self, raw: dict, env_vals: Dict[str, str]) -> None:
        """通知設定の整合性を確認する（Discord / Misskey の資格情報チェック）。"""
        notify = raw.get("notify") or {}
        if not isinstance(notify, dict):
            return

        if notify.get("discord_enabled", False):
            webhook_url = env_vals.get("DISCORD_WEBHOOK_URL") or os.environ.get("DISCORD_WEBHOOK_URL", "")
            if not webhook_url or webhook_url == "https://discord.com/api/webhooks/xxxx":
                self.warn(
                    "discord_enabled=true ですが DISCORD_WEBHOOK_URL が未設定です",
                    hint=".env の `DISCORD_WEBHOOK_URL=` に Discord の Webhook URL を設定してください",
                )
            else:
                self.ok("Discord 通知の設定が確認できました")

        if notify.get("misskey_enabled", False):
            token = env_vals.get("MISSKEY_API_TOKEN") or os.environ.get("MISSKEY_API_TOKEN", "")
            instance = env_vals.get("MISSKEY_INSTANCE_URL") or os.environ.get("MISSKEY_INSTANCE_URL", "")
            if not token or not instance:
                self.warn(
                    "misskey_enabled=true ですが MISSKEY_API_TOKEN / MISSKEY_INSTANCE_URL が未設定です",
                    hint=".env に `MISSKEY_API_TOKEN=` と `MISSKEY_INSTANCE_URL=` を設定してください（未設定のままでも監視自体は動作します）",
                )
            else:
                self.ok("Misskey 通知の設定が確認できました")

    def check_full_config_validation(self, config_path: str, env_path: str) -> None:
        """main.py と同一の load_config() による詳細バリデーションを実行する。"""
        try:
            from router_monitor.config import load_config
        except ImportError:
            return

        try:
            load_config(config_path, env_path)
            self.ok("config.yaml の全バリデーションを通過しました")
        except (ValueError, FileNotFoundError) as exc:
            self.error(str(exc))

    def check_ha_connectivity(
        self,
        base_url: str,
        entity_id: str,
        token: str,
        timeout: int = 5,
    ) -> None:
        """Home Assistant への実際の HTTP 疎通・認証・エンティティ存在を確認する（--check-ha 指定時）。"""
        try:
            from router_monitor.relay.home_assistant import (
                HomeAssistantAuthError,
                HomeAssistantUnreachable,
                RelayController,
            )
        except ImportError:
            self.warn("requests がインストールされていないため HA 疎通チェックをスキップします")
            return

        relay = RelayController(
            base_url=base_url,
            token=token,
            entity_id=entity_id,
            timeout_seconds=timeout,
        )
        try:
            relay.check_connectivity()
            self.ok(f"Home Assistant ({base_url}) とエンティティ ({entity_id}) に正常に接続できました")
        except HomeAssistantAuthError as exc:
            self.error(
                f"Home Assistant への認証に失敗しました: {exc}",
                hint="HA_TOKEN が正しいか確認してください。トークンの有効期限が切れている可能性もあります。",
            )
        except HomeAssistantUnreachable as exc:
            msg = str(exc)
            if "404" in msg:
                self.error(
                    f"エンティティ '{entity_id}' が Home Assistant 上で見つかりません",
                    hint="config.yaml の `home_assistant.entity_id` を Home Assistant → 開発者ツール → 状態 で確認してください",
                )
            else:
                self.error(
                    f"Home Assistant ({base_url}) に接続できませんでした",
                    hint=(
                        f"エラー詳細: {msg}\n"
                        "  確認事項:\n"
                        "  - Home Assistant が起動しているか\n"
                        "  - config.yaml の base_url が正しいか（IP アドレス・ポート番号）\n"
                        "  - このマシンから HA へネットワーク的に到達できるか"
                    ),
                )

    def run(self, config_path: str, env_path: str, check_ha: bool = False) -> int:
        """一連のチェックを実行して終了コード (0 / 1 / 2) を返す。"""
        self.check_python_version()

        config_exists = self.check_file_exists(config_path, "config.yaml", copy_from="config.yaml.example")
        self.check_file_exists(env_path, ".env", copy_from=".env.example")

        cfg_base_dir = Path(config_path).resolve().parent if config_exists else PROJECT_ROOT
        self.check_data_dir(cfg_base_dir)

        env_vals = load_env_values(Path(env_path))
        ha_token_ok, ha_token = self.check_ha_token(env_vals)

        raw = self.check_config_yaml(config_path) if config_exists else None

        if raw is not None:
            self.check_router_lan_ip(raw)
            base_url = self.check_ha_base_url(raw)
            entity_id = self.check_ha_entity_id(raw)
            self.check_notify_config(raw, env_vals)

            if ha_token_ok:
                self.check_full_config_validation(config_path, env_path)

            if check_ha and base_url and entity_id and ha_token_ok:
                self.check_ha_connectivity(base_url, entity_id, ha_token)

        return self.exit_code()

    def format_results(self, quiet: bool = False, use_color: Optional[bool] = None) -> str:
        """結果を人間向けの文字列にフォーマットする。"""
        uc = supports_color() if use_color is None else use_color
        lines: List[str] = ["", bold("━━━ router-monitor 設定チェック ━━━", use_color=uc), ""]

        for r in self.results:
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
        code = self.exit_code()
        if code == 2:
            lines.append(red(bold("  ✗ エラーがあります。上記の内容を修正してから python3 main.py を実行してください。", use_color=uc), use_color=uc))
        elif code == 1:
            lines.append(yellow(bold("  ⚠ 警告があります。確認してから python3 main.py を実行することをお勧めします。", use_color=uc), use_color=uc))
        else:
            lines.append(green(bold("  ✓ すべてのチェックが通りました。python3 main.py を実行できます！", use_color=uc), use_color=uc))
        lines.append("")
        return "\n".join(lines)

    def print_results(self, quiet: bool = False) -> int:
        print(self.format_results(quiet=quiet))
        return self.exit_code()


def main() -> int:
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
    add_config_args(
        parser,
        config_help="config.yaml のパス（デフォルト: プロジェクトルートの config.yaml）",
        env_help=".env のパス（デフォルト: プロジェクトルートの .env）",
    )
    parser.add_argument("--check-ha", action="store_true", help="Home Assistant への実際の HTTP 疎通も確認する")
    parser.add_argument("--quiet", action="store_true", help="OK 項目を非表示にしてエラー・警告のみ表示する")
    args = parser.parse_args()

    checker = EnvChecker()
    checker.run(args.config, args.env, check_ha=args.check_ha)
    return checker.print_results(quiet=args.quiet)


if __name__ == "__main__":
    sys.exit(main())
