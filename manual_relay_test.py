"""
RelayController の実機テストスクリプト。

.env と config.yaml を読み込み、実際の Home Assistant / SwitchBot に対して
電源サイクルを実行する。ステートマシンは一切介在しない。

使い方:
  python3 manual_relay_test.py --dry-run
  python3 manual_relay_test.py [--off-duration 10] [--yes]
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Any, List, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from router_monitor.cli_utils import add_config_args
from router_monitor.config import load_config
from router_monitor.relay.home_assistant import (
    HomeAssistantAuthError,
    HomeAssistantUnreachable,
    RelayController,
    RelayOperationFailed,
)

MIN_OFF_DURATION_SECONDS = 1
MAX_OFF_DURATION_SECONDS = 600


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="RelayController 実機テスト")
    add_config_args(parser)
    parser.add_argument(
        "--off-duration",
        type=int,
        default=10,
        metavar="秒",
        help=(
            f"電源を OFF にしておく秒数（{MIN_OFF_DURATION_SECONDS}〜{MAX_OFF_DURATION_SECONDS}秒、"
            "デフォルト: 10秒）"
        ),
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="実行前の確認プロンプトをスキップする",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="疎通確認と現在状態取得のみを行い、電源 OFF は実行しない",
    )
    args = parser.parse_args(argv)

    if not (MIN_OFF_DURATION_SECONDS <= args.off_duration <= MAX_OFF_DURATION_SECONDS):
        print(
            f"エラー: --off-duration は {MIN_OFF_DURATION_SECONDS}〜{MAX_OFF_DURATION_SECONDS} の範囲で指定してください"
            f"（指定値: {args.off_duration}）。",
            file=sys.stderr,
        )
        return 1

    try:
        cfg = load_config(args.config, args.env)
    except Exception as exc:
        print(f"エラー: 設定の読み込みに失敗しました: {exc}", file=sys.stderr)
        return 1

    print(f"対象エンティティ: {cfg.home_assistant.entity_id}")
    if args.dry_run:
        print("モード: ドライラン（電源 OFF は実行しません）")
    else:
        print(f"OFF 維持時間: {args.off_duration} 秒")
    print()

    lock_fp: Any = None
    logging_cfg = getattr(cfg, "logging", None)
    events_path = getattr(logging_cfg, "events_path", None)
    if not args.dry_run and isinstance(events_path, (str, Path)) and str(events_path).strip():
        lock_path = Path(events_path).parent / ".router-monitor.lock"
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            if fcntl is not None:
                fd = os.open(
                    str(lock_path),
                    os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                lock_fp = os.fdopen(fd, "r+", encoding="utf-8")
                try:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_fp.close()
                    lock_fp = None
                    print(
                        f"エラー: 監視サービス (router-monitor) が稼働中のため実行できません ({lock_path})。\n"
                        "       先に `sudo systemctl stop router-monitor.service` 等で停止してから実行してください。",
                        file=sys.stderr,
                    )
                    return 1
        except OSError as exc:
            if lock_fp is not None:
                lock_fp.close()
                lock_fp = None
            print(f"エラー: インスタンスロックの取得に失敗しました ({lock_path}): {exc}", file=sys.stderr)
            return 1

    if not args.dry_run and not args.yes:
        print(
            f"警告: {cfg.home_assistant.entity_id} の電源を {args.off_duration} 秒間 OFF にして再投入します。"
        )
        print("      router-monitor サービスが稼働中の場合は事前に停止してください。")
        try:
            answer = input("実行しますか？ [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            if lock_fp is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_fp.close()
            print("\n中止しました。", file=sys.stderr)
            return 1
        if answer not in ("y", "yes"):
            if lock_fp is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_fp.close()
            print("中止しました。")
            return 1
        print()

    relay = RelayController.from_config(cfg)
    try:
        total_steps = 2 if args.dry_run else 4

        # --- 疎通・認証チェック ---
        print(f"[1/{total_steps}] 疎通・認証確認...")
        try:
            relay.check_connectivity()
            print("      OK")
        except HomeAssistantUnreachable as exc:
            print(f"      NG: Home Assistant に到達できません: {exc}", file=sys.stderr)
            return 1
        except HomeAssistantAuthError as exc:
            print(f"      NG: 認証エラー: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"      NG: 疎通確認中に予期しないエラーが発生しました: {exc}", file=sys.stderr)
            return 1

        # --- 現在の状態確認 ---
        print(f"[2/{total_steps}] 現在の状態取得...")
        try:
            state_before = relay.get_state()
            print(f"      現在: {state_before}")
        except HomeAssistantUnreachable as exc:
            print(f"      NG: HA 到達不可: {exc}", file=sys.stderr)
            return 1
        except HomeAssistantAuthError as exc:
            print(f"      NG: 認証エラー: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"      NG: 現在状態の取得に失敗しました: {exc}", file=sys.stderr)
            return 1

        if args.dry_run:
            print()
            print("✅ ドライラン完了: 疎通確認と現在状態の取得に成功しました（電源 OFF は未実行）。")
            return 0

        # --- 電源サイクル実行 ---
        print(f"[3/{total_steps}] 電源サイクル開始 (OFF → {args.off_duration}秒待機 → ON)...")
        print("      ルーターの電源が一瞬切れます。目視で確認してください。")
        try:
            relay.power_cycle(off_duration=args.off_duration)
            print("      電源サイクル完了")
        except HomeAssistantUnreachable as exc:
            print(f"      NG: HA 到達不可: {exc}", file=sys.stderr)
            return 1
        except HomeAssistantAuthError as exc:
            print(f"      NG: 認証エラー: {exc}", file=sys.stderr)
            return 1
        except RelayOperationFailed as exc:
            print(f"      NG: スイッチ操作失敗: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"      NG: 電源サイクル中に予期しないエラーが発生しました: {exc}", file=sys.stderr)
            return 1

        # --- 最終状態確認 ---
        print(f"[4/{total_steps}] 最終状態確認...")
        try:
            state_after = relay.get_state()
            print(f"      最終: {state_after}")
        except HomeAssistantUnreachable as exc:
            print(f"      NG: HA 到達不可: {exc}", file=sys.stderr)
            return 1
        except HomeAssistantAuthError as exc:
            print(f"      NG: 認証エラー: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"      NG: 最終状態の取得に失敗しました: {exc}", file=sys.stderr)
            return 1

        if state_after == "on":
            print()
            print("✅ テスト成功: 電源サイクルが正常に完了しました。")
            return 0

        print()
        print(
            f"⚠️  最終状態が 'on' ではなく '{state_after}' です。手動で確認してください。",
            file=sys.stderr,
        )
        return 1
    finally:
        relay.close()
        if lock_fp is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                lock_fp.close()


if __name__ == "__main__":
    sys.exit(main())
