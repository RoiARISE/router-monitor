#!/usr/bin/env bash
# =============================================================================
# router-monitor セットアップスクリプト
#
# 使い方:
#   bash setup.sh               # 通常のセットアップ
#   bash setup.sh --skip-systemd  # systemd の設定をスキップ
#
# 実行内容:
#   1. Python バージョン確認
#   2. 仮想環境（.venv）の作成
#   3. 依存パッケージのインストール
#   4. 設定ファイルのコピー（config.yaml / .env）
#   5. data/ ディレクトリの作成
#   6. systemd サービスファイルのパス自動置換（スキップ可）
#   7. 起動前チェック（check_env.py）の実行
#
# このスクリプトは冪等です（何度実行しても安全）。
# すでに完了している手順はスキップされます。
# =============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# カラー出力
# ---------------------------------------------------------------------------
if [ -t 1 ]; then
    C_RESET='\033[0m'
    C_GREEN='\033[92m'
    C_YELLOW='\033[93m'
    C_RED='\033[91m'
    C_BOLD='\033[1m'
    C_GRAY='\033[90m'
else
    C_RESET='' C_GREEN='' C_YELLOW='' C_RED='' C_BOLD='' C_GRAY=''
fi

ok()   { echo -e "  ${C_GREEN}[OK]${C_RESET}   $*"; }
skip() { echo -e "  ${C_GRAY}[SKIP]${C_RESET} $*"; }
warn() { echo -e "  ${C_YELLOW}[WARN]${C_RESET} $*"; }
err()  { echo -e "  ${C_RED}[ERROR]${C_RESET} $*"; }
info() { echo -e "  ${C_GRAY}       $*${C_RESET}"; }
header() {
    echo ""
    echo -e "${C_BOLD}━━━ $* ━━━${C_RESET}"
    echo ""
}

# ---------------------------------------------------------------------------
# オプション解析
# ---------------------------------------------------------------------------
SKIP_SYSTEMD=false
for arg in "$@"; do
    case "$arg" in
        --skip-systemd) SKIP_SYSTEMD=true ;;
        -h|--help)
            echo "使い方: bash setup.sh [--skip-systemd]"
            echo "  --skip-systemd  systemd サービスファイルの設定をスキップする"
            exit 0
            ;;
        *)
            err "不明なオプション: $arg"
            echo "使い方: bash setup.sh [--skip-systemd]"
            exit 1
            ;;
    esac
done

# ---------------------------------------------------------------------------
# スクリプト自身のディレクトリへ移動（どこから呼び出しても動くように）
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo ""
echo -e "${C_BOLD}router-monitor セットアップを開始します${C_RESET}"
echo -e "${C_GRAY}作業ディレクトリ: $SCRIPT_DIR${C_RESET}"

# ---------------------------------------------------------------------------
# ステップ 1: Python バージョン確認
# ---------------------------------------------------------------------------
header "ステップ 1: Python バージョン確認"

PYTHON_CMD=""
for cmd in python3 python; do
    if command -v "$cmd" &>/dev/null; then
        py_ver_info=$("$cmd" -c 'import sys; print(f"{sys.version_info.major} {sys.version_info.minor} {sys.version_info.micro}")' 2>/dev/null || true)
        if [ -n "$py_ver_info" ]; then
            read -r major minor micro <<< "$py_ver_info"
            if [[ "$major" =~ ^[0-9]+$ ]] && [[ "$minor" =~ ^[0-9]+$ ]]; then
                if [ "$major" -gt 3 ] || { [ "$major" -eq 3 ] && [ "$minor" -ge 10 ]; }; then
                    PYTHON_CMD="$cmd"
                    ok "Python ${major}.${minor}.${micro} (${cmd}) が使用されます"
                    break
                fi
            fi
        fi
    fi
done

if [ -z "$PYTHON_CMD" ]; then
    err "Python 3.10 以上が見つかりませんでした"
    info "インストール方法:"
    info "  Ubuntu/Debian: sudo apt install python3 python3-pip python3-venv"
    info "  macOS:         brew install python3"
    info "  その他:        https://www.python.org/downloads/"
    exit 1
fi

# ---------------------------------------------------------------------------
# ステップ 2 & 3: 仮想環境（.venv）の作成と依存パッケージのインストール
# ---------------------------------------------------------------------------
header "ステップ 2 & 3: 仮想環境（.venv）の作成・依存パッケージのインストール"

if command -v uv &>/dev/null && [ -f "uv.lock" ]; then
    uv sync --frozen --no-dev
    ok "uv.lock から依存パッケージを厳密同期しました（uv sync --frozen --no-dev）"
    # shellcheck disable=SC1091
    source .venv/bin/activate
    ok "仮想環境を有効化しました"
else
    if [ -f ".venv/bin/activate" ]; then
        skip ".venv がすでに存在します（スキップ）"
    else
        if [ -d ".venv" ]; then
            warn "不完全な .venv を検出しました。再作成します..."
            rm -rf .venv
        fi
        "$PYTHON_CMD" -m venv .venv
        ok ".venv を作成しました"
    fi

    # 仮想環境を有効化
    # shellcheck disable=SC1091
    source .venv/bin/activate
    ok "仮想環境を有効化しました"

    warn "uv が見つからないため requirements.txt からインストールします（ロックファイル検証には uv の利用を推奨）"
    pip install --quiet --upgrade pip
    pip install --quiet -r requirements.txt
    ok "依存パッケージをインストールしました（requirements.txt）"
fi

# ---------------------------------------------------------------------------
# ステップ 4: 設定ファイルのコピー
# ---------------------------------------------------------------------------
header "ステップ 4: 設定ファイルの準備"

if [ -f "config.yaml" ]; then
    skip "config.yaml がすでに存在します（スキップ）"
else
    cp config.yaml.example config.yaml
    ok "config.yaml.example から config.yaml を作成しました"
    warn "config.yaml を開いて、あなたの環境に合わせて編集してください"
    info "  特に以下の項目を確認してください:"
    info "    - ping_targets.router_lan_ip  : ルーターの LAN IP（例: 192.168.0.1）"
    info "    - home_assistant.base_url     : Home Assistant の URL（例: http://192.168.0.10:8123）"
    info "    - home_assistant.entity_id    : スマートプラグのエンティティ ID"
fi

if [ -f ".env" ]; then
    skip ".env がすでに存在します（スキップ）"
    ENV_PERM=$(python3 -c 'import os; mode = os.stat(".env").st_mode & 0o777; print(f"{mode:03o}" if (mode & 0o077) else "")' 2>/dev/null || true)
    if [ -n "$ENV_PERM" ]; then
        warn ".env のパーミッションが緩くなっています（現在: ${ENV_PERM}）"
        info "  所有者のみ読み書き可能にするため、以下を実行してください:"
        info "    chmod 600 .env"
    fi
else
    install -m 600 .env.example .env
    ok ".env.example から .env を作成しました（パーミッション 600）"
    warn ".env を開いて HA_TOKEN に Home Assistant のトークンを設定してください"
    info "  取得方法: Home Assistant → プロフィール → 長期アクセストークン → トークンを作成"
fi

# ---------------------------------------------------------------------------
# ステップ 5: data/ ディレクトリの作成
# ---------------------------------------------------------------------------
header "ステップ 5: data/ ディレクトリの作成"

if [ -d "data" ]; then
    skip "data/ がすでに存在します（スキップ）"
else
    mkdir -p data
    ok "data/ ディレクトリを作成しました"
fi

# ---------------------------------------------------------------------------
# ステップ 6: systemd サービスファイルのパス置換（オプション）
# ---------------------------------------------------------------------------
header "ステップ 6: systemd サービスファイルの準備"

if [ "$SKIP_SYSTEMD" = true ]; then
    skip "--skip-systemd が指定されたため systemd の設定をスキップします"
elif [ "$(uname -s)" != "Linux" ]; then
    skip "Linux 環境ではないため systemd の設定をスキップします（OS: $(uname -s)）"
else
    SERVICE_FILE="systemd/router-monitor.service"
    SERVICE_TEMPLATE="systemd/router-monitor.service.example"
    CURRENT_USER="$(whoami)"
    CURRENT_GROUP="$(id -gn)"
    CURRENT_DIR="$SCRIPT_DIR"
    VENV_PYTHON="${SCRIPT_DIR}/.venv/bin/python3"
    if [ ! -x "$VENV_PYTHON" ]; then
        VENV_PYTHON="$PYTHON_CMD"
    fi

    if [ ! -f "$SERVICE_FILE" ] && [ ! -f "$SERVICE_TEMPLATE" ]; then
        warn "systemd/router-monitor.service およびテンプレートが見つかりませんでした（スキップ）"
    else
        SYSTEMD_STATUS=$("$VENV_PYTHON" - "$SERVICE_FILE" "$SERVICE_TEMPLATE" "$CURRENT_DIR" "$CURRENT_USER" "$CURRENT_GROUP" "$VENV_PYTHON" <<'PYEOF'
import shutil
import sys
from pathlib import Path

service_path = Path(sys.argv[1])
template_path = Path(sys.argv[2])
current_dir = sys.argv[3]
current_user = sys.argv[4]
current_group = sys.argv[5]
python_exec = sys.argv[6]


def escape_percent(val: str) -> str:
    return val.replace("%", "%%")


def quote_systemd_arg(val: str) -> str:
    escaped = escape_percent(val)
    if not escaped or any(c.isspace() or c in '"\\\'$;|&' for c in escaped):
        escaped = escaped.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return escaped


created = False
if service_path.is_file():
    original_text = service_path.read_text(encoding="utf-8")
else:
    original_text = template_path.read_text(encoding="utf-8")
    created = True

expected_exec = " ".join([
    quote_systemd_arg(python_exec),
    quote_systemd_arg(f"{current_dir}/main.py"),
    "--config",
    quote_systemd_arg(f"{current_dir}/config.yaml"),
    "--env",
    quote_systemd_arg(f"{current_dir}/.env"),
])

replacements = {
    "WorkingDirectory=": f"WorkingDirectory={escape_percent(current_dir)}",
    "ExecStart=": f"ExecStart={expected_exec}",
    "User=": f"User={current_user}",
    "Group=": f"Group={current_group}",
    "ReadWritePaths=": f"ReadWritePaths={quote_systemd_arg(f'{current_dir}/data')}",
}

new_lines = []
for line in original_text.splitlines(keepends=True):
    line_ending = "\n" if line.endswith("\n") else ""
    body = line[:-1] if line_ending else line
    for prefix, new_body in replacements.items():
        if body.startswith(prefix):
            body = new_body
            break
    new_lines.append(body + line_ending)

new_text = "".join(new_lines)

if created:
    service_path.parent.mkdir(parents=True, exist_ok=True)
    service_path.write_text(new_text, encoding="utf-8")
    print("CREATED")
elif new_text == original_text:
    print("UNCHANGED")
else:
    shutil.copy2(service_path, f"{service_path}.bak")
    service_path.write_text(new_text, encoding="utf-8")
    print("UPDATED")
PYEOF
)
        case "$SYSTEMD_STATUS" in
            CREATED)
                ok "${SERVICE_TEMPLATE} から ${SERVICE_FILE} を生成しました"
                ;;
            UNCHANGED)
                skip "systemd サービスファイルはすでに現在の環境に合わせて設定されています"
                ;;
            UPDATED)
                ok "systemd/router-monitor.service のパスを現在の環境に合わせて更新しました"
                info "  バックアップ: ${SERVICE_FILE}.bak"
                ;;
        esac

        echo ""
        echo -e "  ${C_YELLOW}systemd サービスとして登録するには、以下のコマンドを実行してください:${C_RESET}"
        echo ""
        echo -e "    ${C_BOLD}sudo cp systemd/router-monitor.service /etc/systemd/system/${C_RESET}"
        echo -e "    ${C_BOLD}sudo systemctl daemon-reload${C_RESET}"
        echo -e "    ${C_BOLD}sudo systemctl enable router-monitor${C_RESET}"
        echo -e "    ${C_BOLD}sudo systemctl start router-monitor${C_RESET}"
        echo ""
        info "ログの確認: journalctl -u router-monitor -f"
    fi
fi

# ---------------------------------------------------------------------------
# ステップ 7: 起動前チェック
# ---------------------------------------------------------------------------
header "ステップ 7: 起動前チェック（check_env.py）"

echo -e "  ${C_GRAY}設定に問題がないか確認します...${C_RESET}"
info "（初回は .env 編集前のためエラーが出ますが想定通りです）"
echo ""

# check_env.py を実行（終了コードは保存するが、このスクリプト自体は継続）
python3 check_env.py || true

# ---------------------------------------------------------------------------
# 完了メッセージ
# ---------------------------------------------------------------------------
echo ""
echo -e "${C_BOLD}━━━ セットアップ完了 ━━━${C_RESET}"
echo ""
echo -e "  次のステップ:"
echo ""
echo -e "  1. ${C_YELLOW}config.yaml${C_RESET} と ${C_YELLOW}.env${C_RESET} を編集して設定を完了させてください"
echo -e "     ${C_GRAY}（まだ編集していない場合）${C_RESET}"
echo ""
echo -e "  2. 仮想環境を有効化して設定を確認:"
echo -e "     ${C_BOLD}source .venv/bin/activate${C_RESET}"
echo -e "     ${C_BOLD}python3 check_env.py${C_RESET}"
echo ""
echo -e "  3. 動作テスト:"
echo -e "     ${C_BOLD}python3 main.py${C_RESET}"
echo -e "     ${C_GRAY}（Ctrl+C で停止）${C_RESET}"
echo ""
