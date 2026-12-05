"""
CLI スクリプト共通の引数定義・ANSI カラー・表示幅整形ユーティリティ。
"""

import argparse
import re
import sys
import unicodedata
from pathlib import Path
from typing import Dict, Optional

from router_monitor import env as _env
from router_monitor.env import (
    PROJECT_ROOT,
    dotenv_values,
)
from router_monitor.env import (
    load_env_values as _env_load_env_values,
)

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def load_env_values(env_path: Path) -> Dict[str, str]:
    """`.env` ファイルを辞書として読み込む（`router_monitor.env.load_env_values` の互換ラッパー）。"""
    if dotenv_values is not _env.dotenv_values:
        return _env.load_env_values(env_path, _dotenv_values_fn=dotenv_values)
    return _env_load_env_values(env_path)


DEFAULT_CONFIG_HELP = "config.yaml のパス（デフォルト: プロジェクトルートの config.yaml）"
DEFAULT_ENV_HELP = ".env のパス（デフォルト: プロジェクトルートの .env）"


def add_config_args(
    parser: argparse.ArgumentParser,
    *,
    config_help: Optional[str] = None,
    env_help: Optional[str] = None,
) -> None:
    """標準の `--config` と `--env` 引数を ArgumentParser に追加する。"""
    default_config = str(PROJECT_ROOT / "config.yaml")
    default_env = str(PROJECT_ROOT / ".env")
    parser.add_argument(
        "--config",
        default=default_config,
        help=DEFAULT_CONFIG_HELP if config_help is None else config_help,
    )
    parser.add_argument(
        "--env",
        default=default_env,
        help=DEFAULT_ENV_HELP if env_help is None else env_help,
    )


class C:
    RESET   = "\033[0m"
    BOLD    = "\033[1m"
    DIM     = "\033[2m"
    WHITE   = "\033[97m"
    GRAY    = "\033[90m"
    RED     = "\033[91m"
    GREEN   = "\033[92m"
    YELLOW  = "\033[93m"
    BLUE    = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN    = "\033[96m"


_STYLE_PREFIXES = {
    "bold":       C.BOLD,
    "dim":        C.DIM,
    "white":      C.WHITE,
    "gray":       C.GRAY,
    "red":        C.RED,
    "green":      C.GREEN,
    "yellow":     C.YELLOW,
    "blue":       C.BLUE,
    "magenta":    C.MAGENTA,
    "cyan":       C.CYAN,
    "bold_red":   f"{C.BOLD}{C.RED}",
    "bold_green": f"{C.BOLD}{C.GREEN}",
}


def supports_color(stream=None) -> bool:
    """ストリームが TTY のときのみカラー出力を有効化する。"""
    target = sys.stdout if stream is None else stream
    return hasattr(target, "isatty") and target.isatty()


def colorize(code: str, text: str, use_color: Optional[bool] = None) -> str:
    """ANSI コードでテキストを装飾する。"""
    enabled = supports_color() if use_color is None else use_color
    if not enabled or not code:
        return text
    return f"{code}{text}{C.RESET}"


def style_text(style: str, text: str, use_color: Optional[bool] = None) -> str:
    """スタイル名（'bold_red' 等）でテキストを装飾する。"""
    prefix = _STYLE_PREFIXES.get(style, "")
    return colorize(prefix, text, use_color=use_color)


def bold(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.BOLD, text, use_color=use_color)


def dim(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.DIM, text, use_color=use_color)


def red(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.RED, text, use_color=use_color)


def green(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.GREEN, text, use_color=use_color)


def yellow(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.YELLOW, text, use_color=use_color)


def blue(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.BLUE, text, use_color=use_color)


def magenta(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.MAGENTA, text, use_color=use_color)


def cyan(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.CYAN, text, use_color=use_color)


def gray(text: str, use_color: Optional[bool] = None) -> str:
    return colorize(C.GRAY, text, use_color=use_color)


def display_width(text: str) -> int:
    """ANSI エスケープを除いた端末上の表示幅（全角2・半角1）を返す。"""
    visible = _ANSI_RE.sub("", text)
    w = 0
    for ch in visible:
        if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        eaw = unicodedata.east_asian_width(ch)
        w += 2 if eaw in ("W", "F") else 1
    return w


def pad_display(text: str, width: int, align: str = "<") -> str:
    """ANSI コードや全角文字を考慮して指定表示幅にパディングする。"""
    pad = max(0, width - display_width(text))
    if align == "^":
        left = pad // 2
        right = pad - left
        return f"{' ' * left}{text}{' ' * right}"
    if align == ">":
        return f"{' ' * pad}{text}"
    return f"{text}{' ' * pad}"
