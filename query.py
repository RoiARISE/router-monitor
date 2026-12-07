"""
router-monitor CLI ログ照会ツール（カラー対応）

使い方:
  python3 query.py                         # 全体サマリー
  python3 query.py --today                 # 今日の安定レポート
  python3 query.py --date 2026-07-01       # 指定日のレポート
  python3 query.py --events [N]            # 直近 N 件のイベント（デフォルト30）
  python3 query.py --events N --all        # ping_cycle も含む全イベント
  python3 query.py --important             # 重要イベント（ping_cycle 除外）のみ表示
  python3 query.py --event <EVENT_NAME>    # 特定イベント名で絞り込み
  python3 query.py --reboots [--limit N]   # 再起動履歴
  python3 query.py --json                  # JSON 形式で出力
  python3 query.py --no-color              # カラー出力無効（環境変数 NO_COLOR でも無効化）
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime
from typing import Any, List, Optional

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
    supports_color,
    yellow,
)
from router_monitor.config import load_config
from router_monitor.events import (
    EVENT_META,
    get_reboot_reason_meta,
    is_notable_event,
)
from router_monitor.logging_utils import (
    load_jsonl_reverse_with_meta,
    load_state_events_reverse,
)
from router_monitor.stats import (
    DEFAULT_MAX_EVENTS_SCAN,
    calc_success_rate,
    evaluate_stability,
    format_daily_stability_message,
    get_daily_ping_stats,
    get_daily_quality_stats,
    get_reboot_stats,
)

WIDTH = 66
MAX_EVENTS_SCAN = DEFAULT_MAX_EVENTS_SCAN
DEFAULT_EVENTS_LIMIT = 30
MAX_EVENTS_LIMIT = 10000
MIN_COL_EVENT = 24
MAX_COL_EVENT = 64

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)
_CTRL_SPACE_RE = re.compile(r"[\r\n\t]+")
_CTRL_DROP_RE = re.compile(r"[\x00-\x1f\x7f]")


def resolve_use_color(no_color: bool = False) -> bool:
    """`--no-color` および環境変数 `NO_COLOR` を考慮してカラー出力有無を返す。"""
    if no_color:
        return False
    if os.environ.get("NO_COLOR", "") != "":
        return False
    return supports_color()


def sanitize_terminal_text(value: Any) -> str:
    """端末出力向けに非文字列を正規化し、ANSI エスケープと制御文字を除去する。"""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = _CTRL_SPACE_RE.sub(" ", text)
    text = _CTRL_DROP_RE.sub("", text)
    return text


def _safe_timestamp(value: Any) -> str:
    return sanitize_terminal_text(value)[:19].replace("T", " ")


def colorize_event(name: str, *, use_color: Optional[bool] = None) -> str:
    safe_name = sanitize_terminal_text(name)
    style = EVENT_META.get(safe_name, {}).get("cli_style", "")
    return style_text(style, safe_name, use_color=use_color)


def box_top(title: str = "", *, width: int = WIDTH, use_color: Optional[bool] = None) -> str:
    if title:
        inner = f" {title} "
        dashes = max(0, width - display_width(inner) - 1)
        return f"┌─{bold(inner, use_color=use_color)}{'─' * dashes}┐"
    return "┌" + "─" * width + "┐"


def box_row(text: str, *, width: int = WIDTH) -> str:
    pad = max(0, width - 1 - display_width(text))
    return f"│ {text}{' ' * pad}│"


def box_bottom(*, width: int = WIDTH) -> str:
    return "└" + "─" * width + "┘"


def header(title: str, *, width: int = WIDTH, use_color: Optional[bool] = None) -> None:
    now = datetime.now().astimezone().strftime("%Y/%m/%d %H:%M")
    title_line = bold(f"🔁  {title}", use_color=use_color)
    now_line = gray(now, use_color=use_color)
    w = max(width, display_width(title_line) + 2, display_width(now_line) + 2)
    print()
    print("┌" + "─" * w + "┐")
    print(box_row(title_line, width=w))
    print(box_row(now_line, width=w))
    print(box_bottom(width=w))


def _print_error(msg: str, *, use_color: Optional[bool] = None) -> None:
    safe = sanitize_terminal_text(msg)
    uc = supports_color(sys.stderr) if use_color is None else use_color
    print(red(safe, use_color=uc), file=sys.stderr)


# ---------------------------------------------------------------------------
# サブコマンド実装
# ---------------------------------------------------------------------------
def cmd_summary(
    config,
    *,
    now: Optional[datetime] = None,
    use_color: Optional[bool] = None,
    as_json: bool = False,
) -> int:
    uc = resolve_use_color() if use_color is None else use_color
    ref_now = datetime.now().astimezone() if now is None else now
    reboot = get_reboot_stats(config.logging.reboots_path, ref_now)
    ping = get_daily_ping_stats(
        config.logging.events_path,
        ref_now,
        state_events_path=config.logging.state_events_path,
    )

    if as_json:
        payload = {
            "date": ref_now.strftime("%Y-%m-%d"),
            "reboots": reboot,
            "ping": ping,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    # 再起動回数（今日・今月・累計それぞれ個別に色分け）
    today_c = green if reboot["today"] == 0 else yellow
    month_c = green if reboot["month"] == 0 else yellow
    total_c = green if reboot["total"] == 0 else yellow

    today_lbl = today_c(f"{reboot['today']}回", use_color=uc)
    month_lbl = month_c(f"{reboot['month']}回", use_color=uc)
    total_lbl = total_c(f"{reboot['total']}回", use_color=uc)
    reboot_row = (
        f"今日   {pad_display(today_lbl, max(8, display_width(today_lbl)))}  "
        f"今月   {pad_display(month_lbl, max(8, display_width(month_lbl)))}  "
        f"累計   {total_lbl}"
    )

    # 通信安定性（stats.py の共通ロジックを使用）
    total = ping["total_cycles"]
    rf, ef = ping["router_false"], ping["external_false"]
    success_rate = calc_success_rate(total, max(rf, ef))
    stab_level, stab_label = evaluate_stability(
        success_rate, total, reboot_count=reboot["today"]
    )

    ping_rows: List[str] = []
    if stab_level == "none":
        ping_rows.append(gray(stab_label, use_color=uc))
    else:
        if stab_level == "good":
            status = green(f"✅ {stab_label}", use_color=uc)
        elif stab_level == "bad":
            status = red(f"❌ {stab_label}", use_color=uc)
        else:
            status = yellow(f"⚠️  {stab_label}", use_color=uc)
        r_str = (green if rf == 0 else red)(f"{rf}回 ({rf / total * 100:.1f}%)", use_color=uc)
        e_str = (green if ef == 0 else red)(f"{ef}回 ({ef / total * 100:.1f}%)", use_color=uc)
        ping_rows.append(
            f"監視: {cyan(f'{total}回', use_color=uc)}  "
            f"ルーター失敗: {r_str}  "
            f"外部失敗: {e_str}"
        )
        ping_rows.append(status)

    box_width = max(
        WIDTH,
        display_width(reboot_row) + 2,
        *(display_width(row) + 2 for row in ping_rows),
    )

    header("Router Monitor  ─  統計サマリー", width=box_width, use_color=uc)
    print()

    print(box_top("再起動回数", width=box_width, use_color=uc))
    print(box_row(reboot_row, width=box_width))
    print(box_bottom(width=box_width))
    print()

    print(box_top("今日の通信安定性", width=box_width, use_color=uc))
    for row in ping_rows:
        print(box_row(row, width=box_width))
    print(box_bottom(width=box_width))
    print()
    return 0


def cmd_date_report(
    config,
    date_str: str,
    *,
    use_color: Optional[bool] = None,
    as_json: bool = False,
) -> int:
    uc = resolve_use_color() if use_color is None else use_color
    if not isinstance(date_str, str) or not _DATE_RE.match(date_str):
        _print_error(
            "エラー: 日付は YYYY-MM-DD 形式で指定してください（例: 2026-07-01）",
            use_color=uc,
        )
        return 2
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").astimezone()
    except ValueError:
        _print_error(
            "エラー: 日付は YYYY-MM-DD 形式で指定してください（例: 2026-07-01）",
            use_color=uc,
        )
        return 2

    ping = get_daily_ping_stats(
        config.logging.events_path,
        dt,
        state_events_path=config.logging.state_events_path,
    )
    reboot = get_reboot_stats(config.logging.reboots_path, dt)
    quality_stats = None
    storage_cfg = getattr(config, "storage", None)
    if storage_cfg is not None and getattr(storage_cfg, "enabled", False):
        try:
            quality_stats = get_daily_quality_stats(storage_cfg.sqlite_path, dt)
        except Exception:
            quality_stats = None

    if as_json:
        payload: dict[str, Any] = {
            "date": date_str,
            "reboot_count": reboot["today"],
            "ping": ping,
        }
        if quality_stats is not None:
            payload["quality"] = quality_stats
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    msg = format_daily_stability_message(
        ping,
        dt,
        reboot_count=reboot["today"],
        quality_stats=quality_stats,
    )
    header(f"安定レポート  ─  {dt.strftime('%Y/%m/%d')}", use_color=uc)
    print()
    for line in msg.splitlines():
        print(f"  {sanitize_terminal_text(line)}")
    print()
    return 0


def _fmt_event_val(k: str, v: Any) -> str:
    if k.endswith("_ping_ms"):
        return "-" if v is None else f"{sanitize_terminal_text(v)}ms"
    return sanitize_terminal_text(v)


def cmd_events(
    config,
    limit: int,
    show_all: bool = False,
    *,
    important: bool = False,
    event_filter: Optional[str] = None,
    use_color: Optional[bool] = None,
    as_json: bool = False,
) -> int:
    uc = resolve_use_color() if use_color is None else use_color
    if limit <= 0 or limit > MAX_EVENTS_LIMIT:
        _print_error(
            f"エラー: イベント件数は 1〜{MAX_EVENTS_LIMIT} の範囲で指定してください",
            use_color=uc,
        )
        return 2
    if show_all and important:
        _print_error("エラー: --all と --important は同時に指定できません", use_color=uc)
        return 2
    if event_filter is not None and not event_filter.strip():
        _print_error("エラー: --event には空でないイベント名を指定してください", use_color=uc)
        return 2

    event_pred = None
    if event_filter is not None:
        target_name = event_filter.strip()
        event_pred = lambda entry: entry.get("event") == target_name  # noqa: E731

    if important:
        mode = "important"
        events, truncated = load_state_events_reverse(
            config.logging.events_path,
            state_events_path=getattr(config.logging, "state_events_path", None),
            limit=limit,
            predicate=event_pred,
            max_scan=MAX_EVENTS_SCAN,
        )
    elif show_all or event_pred is not None:
        mode = "all" if show_all else "filtered"
        events, truncated = load_jsonl_reverse_with_meta(
            config.logging.events_path,
            limit=limit,
            predicate=event_pred,
            max_scan=MAX_EVENTS_SCAN if event_pred is not None else None,
        )
    else:
        mode = "notable"
        # 失敗 ping も含めて表示、正常 ping は除く
        events, truncated = load_jsonl_reverse_with_meta(
            config.logging.events_path,
            limit=limit,
            predicate=is_notable_event,
            max_scan=MAX_EVENTS_SCAN,
        )

    if as_json:
        payload = {
            "mode": mode,
            "event_filter": event_filter.strip() if event_filter is not None else None,
            "count": len(events),
            "truncated": truncated,
            "events": events,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    title_suffix = "（重要イベント）" if important else ""
    header(f"直近のイベント{title_suffix}  ─  {len(events)} 件", use_color=uc)
    print()

    if truncated:
        print(
            f"  {yellow(f'⚠️  走査上限 ({MAX_EVENTS_SCAN} 行) に達したため、一部の古いイベントは表示されていません。', use_color=uc)}"
        )
        print()

    skip_keys = {"timestamp", "event"}
    col_ts = 19
    sanitized_names = [sanitize_terminal_text(e.get("event")) for e in events]
    max_name_width = max((display_width(n) for n in sanitized_names), default=MIN_COL_EVENT)
    col_event = min(MAX_COL_EVENT, max(MIN_COL_EVENT, max_name_width))

    print(
        f"  {pad_display(bold('日時', use_color=uc), col_ts)}  "
        f"{pad_display(bold('イベント', use_color=uc), col_event)}  "
        f"{bold('詳細', use_color=uc)}"
    )
    print(
        f"  {gray('─' * col_ts, use_color=uc)}  "
        f"{gray('─' * col_event, use_color=uc)}  "
        f"{gray('─' * 20, use_color=uc)}"
    )

    for e, safe_name in zip(events, sanitized_names, strict=True):
        ts = _safe_timestamp(e.get("timestamp"))
        kv = "  ".join(
            f"{gray(sanitize_terminal_text(k), use_color=uc)}={_fmt_event_val(str(k), v)}"
            for k, v in e.items()
            if k not in skip_keys and (v is not None or str(k).endswith("_ping_ms"))
        )
        print(
            f"  {pad_display(gray(ts, use_color=uc), col_ts)}  "
            f"{pad_display(colorize_event(safe_name, use_color=uc), col_event)}  "
            f"{kv}"
        )

    print()
    return 0


def cmd_reboots(
    config,
    *,
    limit: Optional[int] = None,
    use_color: Optional[bool] = None,
    as_json: bool = False,
) -> int:
    uc = resolve_use_color() if use_color is None else use_color
    if limit is not None and (limit <= 0 or limit > MAX_EVENTS_LIMIT):
        _print_error(
            f"エラー: --limit は 1〜{MAX_EVENTS_LIMIT} の範囲で指定してください",
            use_color=uc,
        )
        return 2

    effective_limit = MAX_EVENTS_LIMIT if limit is None else limit
    reboots, truncated = load_jsonl_reverse_with_meta(
        config.logging.reboots_path,
        limit=effective_limit,
        max_scan=MAX_EVENTS_SCAN if limit is None else None,
    )

    if as_json:
        payload = {
            "count": len(reboots),
            "truncated": truncated,
            "reboots": reboots,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    header(f"再起動履歴  ─  累計 {len(reboots)} 件", use_color=uc)
    print()

    if not reboots:
        print(f"  {gray('再起動記録がありません。', use_color=uc)}\n")
        return 0

    if truncated:
        print(
            f"  {yellow(f'⚠️  表示上限 ({effective_limit} 件) に達したため、古い履歴は省略されています。', use_color=uc)}"
        )
        print()

    print(
        f"  {pad_display(bold('日時', use_color=uc), 21)}  "
        f"{pad_display(bold('試行', use_color=uc), 6, '^')}  "
        f"{pad_display(bold('OFF時間', use_color=uc), 8)}  "
        f"{bold('理由', use_color=uc)}"
    )
    print(
        f"  {gray('─' * 21, use_color=uc)}  "
        f"{gray('─' * 6, use_color=uc)}  "
        f"{gray('─' * 8, use_color=uc)}  "
        f"{gray('─' * 18, use_color=uc)}"
    )
    for r in reboots:
        ts = _safe_timestamp(r.get("timestamp"))
        att_raw = r.get("attempt")
        att = "-" if att_raw is None else sanitize_terminal_text(att_raw)
        off_raw = r.get("off_duration_seconds")
        off = ("-" if off_raw is None else sanitize_terminal_text(off_raw)) + " 秒"
        reason_str = sanitize_terminal_text(r.get("reason"))
        meta = get_reboot_reason_meta(reason_str)
        reason_lbl = style_text(meta["cli_style"], meta["short"], use_color=uc)
        print(
            f"  {pad_display(gray(ts, use_color=uc), 21)}  "
            f"{pad_display(yellow(att, use_color=uc), 6, '^')}  "
            f"{pad_display(off, 8)}  "
            f"{reason_lbl}"
        )
    print()
    return 0


# ---------------------------------------------------------------------------
# エントリーポイント
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="router-monitor ログ照会ツール",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "使用例:\n"
            "  python3 query.py                         # サマリー\n"
            "  python3 query.py --today                 # 今日のレポート\n"
            "  python3 query.py --date 2026-07-01       # 指定日レポート\n"
            "  python3 query.py --events 20             # 直近20件\n"
            "  python3 query.py --events 50 --all       # ping_cycle 含む全件\n"
            "  python3 query.py --important             # 重要イベントのみ\n"
            "  python3 query.py --event monitor_started # 特定イベント絞り込み\n"
            "  python3 query.py --reboots               # 再起動履歴\n"
            "  python3 query.py --json                  # JSON 出力\n"
        ),
    )
    add_config_args(parser)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--today", action="store_true", help="今日の安定レポートを表示")
    mode_group.add_argument("--date", metavar="YYYY-MM-DD", default=None, help="指定日のレポートを表示")
    mode_group.add_argument(
        "--events",
        metavar="N",
        nargs="?",
        const=DEFAULT_EVENTS_LIMIT,
        type=int,
        help=f"直近 N 件のイベント（デフォルト{DEFAULT_EVENTS_LIMIT}、最大{MAX_EVENTS_LIMIT}）",
    )
    mode_group.add_argument("--reboots", action="store_true", help="再起動履歴を表示")

    parser.add_argument("--all", action="store_true", help="--events に ping_cycle も含める")
    parser.add_argument(
        "--important",
        action="store_true",
        help="重要イベント（ping_cycle 除外）を表示（--events との併用または単独指定可）",
    )
    parser.add_argument(
        "--event",
        metavar="EVENT_NAME",
        default=None,
        help="指定したイベント名のみで絞り込む",
    )
    parser.add_argument(
        "--limit",
        metavar="N",
        type=int,
        default=None,
        help=f"表示件数の上限（--reboots / --important / --event 向け、最大{MAX_EVENTS_LIMIT}）",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="JSON 形式で出力する")
    parser.add_argument("--no-color", action="store_true", help="カラー出力を無効化する")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    uc = resolve_use_color(no_color=args.no_color)

    # 事前引数バリデーション（設定読込前に不正値を弾く）
    if args.all and args.important:
        _print_error("エラー: --all と --important は同時に指定できません", use_color=uc)
        return 2
    if args.events is not None and (args.events <= 0 or args.events > MAX_EVENTS_LIMIT):
        _print_error(
            f"エラー: --events の件数は 1〜{MAX_EVENTS_LIMIT} の範囲で指定してください",
            use_color=uc,
        )
        return 2
    if args.limit is not None and (args.limit <= 0 or args.limit > MAX_EVENTS_LIMIT):
        _print_error(
            f"エラー: --limit の件数は 1〜{MAX_EVENTS_LIMIT} の範囲で指定してください",
            use_color=uc,
        )
        return 2
    if args.date is not None:
        if not _DATE_RE.match(args.date):
            _print_error(
                "エラー: 日付は YYYY-MM-DD 形式で指定してください（例: 2026-07-01）",
                use_color=uc,
            )
            return 2
        try:
            datetime.strptime(args.date, "%Y-%m-%d")
        except ValueError:
            _print_error(
                "エラー: 日付は YYYY-MM-DD 形式で指定してください（例: 2026-07-01）",
                use_color=uc,
            )
            return 2
    if args.event is not None and not args.event.strip():
        _print_error("エラー: --event には空でないイベント名を指定してください", use_color=uc)
        return 2

    try:
        config = load_config(args.config, args.env, require_secrets=False)
    except (ValueError, FileNotFoundError) as exc:
        _print_error(f"設定読み込みエラー: {exc}", use_color=uc)
        return 1

    try:
        if args.today:
            return cmd_date_report(
                config,
                datetime.now().astimezone().strftime("%Y-%m-%d"),
                use_color=uc,
                as_json=args.as_json,
            )
        if args.date is not None:
            return cmd_date_report(config, args.date, use_color=uc, as_json=args.as_json)
        if args.reboots:
            return cmd_reboots(config, limit=args.limit, use_color=uc, as_json=args.as_json)
        if (
            args.events is not None
            or args.important
            or args.event is not None
            or args.all
            or args.limit is not None
        ):
            ev_limit = args.events if args.events is not None else (
                args.limit if args.limit is not None else DEFAULT_EVENTS_LIMIT
            )
            return cmd_events(
                config,
                ev_limit,
                show_all=args.all,
                important=args.important,
                event_filter=args.event,
                use_color=uc,
                as_json=args.as_json,
            )
        return cmd_summary(config, use_color=uc, as_json=args.as_json)
    except PermissionError as exc:
        _print_error(f"ログファイルへのアクセス権限がありません: {exc}", use_color=uc)
        return 1
    except OSError as exc:
        _print_error(f"ログファイルの読み込みに失敗しました: {exc}", use_color=uc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
