"""
router-monitor Web ダッシュボード

ブラウザから http://localhost:8088 でアクセスできます。
stdlib のみで動作します（追加パッケージ不要）。

使い方:
  python3 dashboard.py                  # ポート 8088 で起動
  python3 dashboard.py --port 9000      # ポート変更
  python3 dashboard.py --config path/to/config.yaml
"""

import argparse
import json
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from router_monitor.cli_utils import add_config_args
from router_monitor.config import Config, load_config
from router_monitor.events import (
    DEFAULT_REBOOT_REASON_META,
    EVENT_BADGES,
    REBOOT_REASON_META,
    is_notable_event,
)
from router_monitor.logging_utils import load_jsonl_reverse
from router_monitor.stats import get_daily_ping_stats, get_reboot_stats

MAX_EVENTS_LIMIT = 1000
MAX_EVENTS_SCAN = 50000
TEMPLATE_PATH = Path(__file__).resolve().parent / "router_monitor" / "web" / "index.html"


def render_html() -> str:
    """HTML テンプレートを読み込み、Python 側のイベント/再起動理由メタデータを埋め込む。"""
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    reboot_reasons_payload = {
        "reasons": REBOOT_REASON_META,
        "default": DEFAULT_REBOOT_REASON_META,
    }
    return (
        template
        .replace("__EVENT_BADGES__", json.dumps(EVENT_BADGES, ensure_ascii=False))
        .replace("__REBOOT_REASONS__", json.dumps(reboot_reasons_payload, ensure_ascii=False))
    )


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, server_address, RequestHandlerClass, config: Config):
        self.config = config
        self.html_bytes = render_html().encode("utf-8")
        super().__init__(server_address, RequestHandlerClass)


class DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        cfg: Config = self.server.config  # type: ignore[attr-defined]

        if parsed.path == "/":
            self._html()
        elif parsed.path == "/api/summary":
            self._json(self._summary(cfg))
        elif parsed.path == "/api/events":
            raw_limit = qs.get("limit", ["200"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                self._json({"error": "invalid limit"}, status=400)
                return
            if limit <= 0:
                self._json({"error": "limit must be positive"}, status=400)
                return
            limit = min(limit, MAX_EVENTS_LIMIT)
            include_ping = qs.get("include_ping", ["0"])[0].lower() in ("1", "true", "yes")
            if include_ping:
                events = load_jsonl_reverse(cfg.logging.events_path, limit=limit)
            else:
                events = load_jsonl_reverse(
                    cfg.logging.events_path,
                    limit=limit,
                    predicate=is_notable_event,
                    max_scan=MAX_EVENTS_SCAN,
                )
            self._json(events)
        elif parsed.path == "/api/reboots":
            self._json(load_jsonl_reverse(cfg.logging.reboots_path))
        else:
            self.send_error(404)

    def _summary(self, cfg: Config) -> dict:
        now = datetime.now().astimezone()
        reboot = get_reboot_stats(cfg.logging.reboots_path, now)
        ping = get_daily_ping_stats(cfg.logging.events_path, now)
        return {
            "reboot":           reboot,
            "ping_today":       ping,
            "interval_seconds": cfg.interval_seconds,
            "last_updated":     now.isoformat(),
        }

    def _html(self):
        data: bytes = self.server.html_bytes  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, status: int = 200):
        data = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass  # アクセスログを抑制


def create_server(host: str, port: int, config: Config) -> DashboardServer:
    return DashboardServer((host, port), DashboardHandler, config)


def main():
    parser = argparse.ArgumentParser(description="router-monitor Web ダッシュボード")
    parser.add_argument("--host", default="127.0.0.1", help="バインドするホスト名/IP (デフォルト: 127.0.0.1、LAN公開時は 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8088)
    add_config_args(parser)
    args = parser.parse_args()

    try:
        config = load_config(args.config, args.env)
    except (ValueError, FileNotFoundError) as e:
        print(f"設定読み込みエラー: {e}")
        sys.exit(1)

    server = create_server(args.host, args.port, config)
    host_display = "localhost" if args.host == "127.0.0.1" else args.host
    print(f"Dashboard: http://{host_display}:{args.port}")
    print("終了: Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n停止しました。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
