"""
CLI スクリプト共通の引数定義・ANSI カラー・表示幅整形ユーティリティ。
"""

import argparse
import re
import sys
import unicodedata
from pathlib import Path
from typing import Dict, Optional

try:
    from dotenv import dotenv_values
except ImportError:
    dotenv_values = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def load_env_values(env_path: Path) -> Dict[str, str]:
    """`.env` ファイルを辞書として読み込む（`os.environ` は書き換えない）。"""
    if not env_path.is_file():
        return {}
    if dotenv_values is not None:
        raw = dotenv_values(dotenv_path=env_path)
        return {k: v for k, v in raw.items() if v is not None}

    values: Dict[str, str] = {}
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            values[k] = v
    return values


def add_config_args(
    parser: argparse.ArgumentParser,
    *,
    config_help: Optional[str] = None,
    env_help: Optional[str] = None,
) -> None:
    """標準の `--config` と `--env` 引数を ArgumentParser に追加する。"""
    default_config = str(PROJECT_ROOT / "config.yaml")
    default_env = str(PROJECT_ROOT / ".env")
    config_kwargs = {"default": default_config}
    if config_help is not None:
        config_kwargs["help"] = config_help
    env_kwargs = {"default": default_env}
    if env_help is not None:
        env_kwargs["help"] = env_help
    parser.add_argument("--config", **config_kwargs)
    parser.add_argument("--env", **env_kwargs)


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
