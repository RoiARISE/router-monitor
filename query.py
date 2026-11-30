"""
router-monitor CLI ログ照会ツール（カラー対応）

使い方:
  python3 query.py                    # 全体サマリー
  python3 query.py --today            # 今日の安定レポート
  python3 query.py --date 2026-07-01  # 指定日のレポート
  python3 query.py --events [N]       # 直近 N 件のイベント（デフォルト30）
  python3 query.py --events N --all   # ping_cycle も含む全イベント
  python3 query.py --reboots          # 全再起動履歴
"""

import argparse
import sys
from datetime import datetime

from router_monitor.cli_utils import (
    add_config_args,
    bold,
    cyan,
    display_width,
    gray,
    green,
    pad_display,
    red,
    style_text,
    yellow,
)
from router_monitor.config import load_config
from router_monitor.events import EVENT_META, get_reboot_reason_meta, is_notable_event
from router_monitor.logging_utils import load_jsonl_reverse
from router_monitor.stats import (
    format_daily_stability_message,
    get_daily_ping_stats,
    get_reboot_stats,
)

WIDTH = 66
MAX_EVENTS_SCAN = 50000


def colorize_event(name: str) -> str:
    style = EVENT_META.get(name, {}).get("cli_style", "")
    return style_text(style, name)


def box_top(title: str = "") -> str:
    if title:
        inner = f" {title} "
        dashes = max(0, WIDTH - display_width(inner) - 1)
        return f"┌─{bold(inner)}{'─' * dashes}┐"
    return "┌" + "─" * WIDTH + "┐"


def box_row(text: str) -> str:
    pad = max(0, WIDTH - 1 - display_width(text))
    return f"│ {text}{' ' * pad}│"


def header(title: str) -> None:
    now = datetime.now().astimezone().strftime("%Y/%m/%d %H:%M")
    print()
    print("┌" + "─" * WIDTH + "┐")
    print(box_row(bold(f"🔁  {title}")))
    print(box_row(gray(now)))
    print("└" + "─" * WIDTH + "┘")


# ---------------------------------------------------------------------------
# サブコマンド実装
# ---------------------------------------------------------------------------
def cmd_summary(config) -> None:
    now = datetime.now().astimezone()
    reboot = get_reboot_stats(config.logging.reboots_path, now)
    ping = get_daily_ping_stats(config.logging.events_path, now)

    header("Router Monitor  ─  統計サマリー")
    print()

    # 再起動
    rt_color = green if reboot["total"] == 0 else yellow
    print(box_top("再起動回数"))
    print(box_row(
        f"今日   {pad_display(rt_color(str(reboot['today']) + '回'), 8)}  "
        f"今月   {pad_display(rt_color(str(reboot['month']) + '回'), 8)}  "
        f"累計   {rt_color(str(reboot['total']) + '回')}"
    ))
    print("└" + "─" * WIDTH + "┘")
    print()

    # 通信安定性
    total = ping["total_cycles"]
    rf, ef = ping["router_false"], ping["external_false"]
    stable = rf == 0 and ef == 0 and reboot["today"] == 0

    print(box_top("今日の通信安定性"))
    if total == 0:
        print(box_row(gray("監視記録なし")))
    else:
        status = green("✅ 安定") if stable else yellow("⚠️  不安定あり")
        r_str = (green if rf == 0 else red)(f"{rf}回 ({rf / total * 100:.1f}%)")
        e_str = (green if ef == 0 else red)(f"{ef}回 ({ef / total * 100:.1f}%)")
        print(box_row(
            f"監視: {cyan(str(total) + '回')}  "
            f"ルーター失敗: {r_str}  "
            f"外部失敗: {e_str}"
        ))
        print(box_row(status))
    print("└" + "─" * WIDTH + "┘")
    print()


def cmd_date_report(config, date_str: str) -> None:
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").astimezone()
    except ValueError:
        print(red("エラー: 日付は YYYY-MM-DD 形式で指定してください（例: 2026-07-01）"))
        return

    ping = get_daily_ping_stats(config.logging.events_path, dt)
    reboot = get_reboot_stats(config.logging.reboots_path, dt)
    msg = format_daily_stability_message(ping, dt, reboot_count=reboot["today"])

    header(f"安定レポート  ─  {dt.strftime('%Y/%m/%d')}")
    print()
    for line in msg.splitlines():
        print(f"  {line}")
    print()


def _fmt_event_val(k: str, v) -> str:
    if k.endswith("_ping_ms"):
        return "-" if v is None else f"{v}ms"
    return str(v)


def cmd_events(config, limit: int, show_all: bool) -> None:
    if limit <= 0:
        print(red("エラー: --events の件数は 1 以上を指定してください"))
        return

    if show_all:
        events = load_jsonl_reverse(config.logging.events_path, limit=limit)
    else:
        # 失敗 ping も含めて表示、正常 ping は除く
        events = load_jsonl_reverse(
            config.logging.events_path,
            limit=limit,
            predicate=is_notable_event,
            max_scan=MAX_EVENTS_SCAN,
        )

    header(f"直近のイベント  ─  {len(events)} 件")
    print()

    SKIP = {"timestamp", "event"}
    COL_TS = 19
    COL_EVENT = 44

    print(f"  {pad_display(bold('日時'), COL_TS)}  {pad_display(bold('イベント'), COL_EVENT)}  {bold('詳細')}")
    print(f"  {gray('─' * COL_TS)}  {gray('─' * COL_EVENT)}  {gray('─' * 20)}")

    for e in events:
        ts = (e.get("timestamp") or "")[:19].replace("T", " ")
        name = e.get("event", "")
        kv = "  ".join(
            f"{gray(k)}={_fmt_event_val(k, v)}" for k, v in e.items() if k not in SKIP
        )
        print(f"  {pad_display(gray(ts), COL_TS)}  {pad_display(colorize_event(name), COL_EVENT)}  {kv}")

    print()


def cmd_reboots(config) -> None:
    reboots = load_jsonl_reverse(config.logging.reboots_path)

    header(f"再起動履歴  ─  累計 {len(reboots)} 件")
    print()

    if not reboots:
        print(f"  {gray('再起動記録がありません。')}\n")
        return

    print(f"  {pad_display(bold('日時'), 21)}  {pad_display(bold('試行'), 6, '^')}  {pad_display(bold('OFF時間'), 8)}  {bold('理由')}")
    print(f"  {gray('─' * 21)}  {gray('─' * 6)}  {gray('─' * 8)}  {gray('─' * 18)}")
    for r in reboots:
        ts = (r.get("timestamp") or "")[:19].replace("T", " ")
        att = str(r.get("attempt", "-"))
        off = str(r.get("off_duration_seconds", "-")) + " 秒"
        meta = get_reboot_reason_meta(r.get("reason", ""))
        reason_lbl = style_text(meta["cli_style"], meta["short"])
        print(f"  {pad_display(gray(ts), 21)}  {pad_display(yellow(att), 6, '^')}  {pad_display(off, 8)}  {reason_lbl}")
    print()


# ---------------------------------------------------------------------------
# エントリーポイント
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(
        description="router-monitor ログ照会ツール",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "使用例:\n"
            "  python3 query.py                    # サマリー\n"
            "  python3 query.py --today            # 今日のレポート\n"
            "  python3 query.py --date 2026-07-01  # 指定日レポート\n"
            "  python3 query.py --events 20        # 直近20件\n"
            "  python3 query.py --events 50 --all  # ping_cycle 含む全件\n"
            "  python3 query.py --reboots          # 再起動履歴\n"
        ),
    )
    add_config_args(parser)
    parser.add_argument("--today", action="store_true", help="今日の安定レポートを表示")
    parser.add_argument("--date", metavar="YYYY-MM-DD", help="指定日のレポートを表示")
    parser.add_argument("--events", metavar="N", nargs="?", const=30, type=int,
                        help="直近 N 件のイベント（デフォルト30）")
    parser.add_argument("--all", action="store_true", help="--events に ping_cycle も含める")
    parser.add_argument("--reboots", action="store_true", help="全再起動履歴を表示")
    args = parser.parse_args()

    try:
        config = load_config(args.config, args.env)
    except (ValueError, FileNotFoundError) as e:
        print(red(f"設定読み込みエラー: {e}"))
        sys.exit(1)

    if args.today:
        cmd_date_report(config, datetime.now().astimezone().strftime("%Y-%m-%d"))
    elif args.date:
        cmd_date_report(config, args.date)
    elif args.events is not None:
        cmd_events(config, args.events, args.all)
    elif args.reboots:
        cmd_reboots(config)
    else:
        cmd_summary(config)


if __name__ == "__main__":
    main()
