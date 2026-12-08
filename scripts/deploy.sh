#!/usr/bin/env bash
# =============================================================================
# router-monitor 安全デプロイスクリプト（テスト・診断ゲート付き）
#
# 使い方:
#   bash scripts/deploy.sh [--dry-run] [dashboard|monitor|public-push|all]
#
# 既定ターゲット: dashboard
#   --dry-run : 検証ゲートのみ実行し、systemctl restart は実行せず終了する
# =============================================================================

set -euo pipefail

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
warn() { echo -e "  ${C_YELLOW}[WARN]${C_RESET} $*"; }
err()  { echo -e "  ${C_RED}[ERROR]${C_RESET} $*"; }
info() { echo -e "  ${C_GRAY}       $*${C_RESET}"; }

usage() {
    echo "使い方: bash scripts/deploy.sh [--dry-run] [dashboard|monitor|public-push|all]"
}

DRY_RUN=false
TARGET=""

for arg in "$@"; do
    case "$arg" in
        --dry-run)
            DRY_RUN=true
            ;;
        dashboard|monitor|public-push|all)
            if [ -n "$TARGET" ]; then
                err "ターゲットが重複指定されています: $arg"
                usage
                exit 2
            fi
            TARGET="$arg"
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            err "不明な引数です: $arg"
            usage
            exit 2
            ;;
    esac
done

if [ -z "$TARGET" ]; then
    TARGET="dashboard"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_DIR"

if [ -x "$PROJECT_DIR/.venv/bin/python3" ]; then
    PYTEST_PY="$PROJECT_DIR/.venv/bin/python3"
elif command -v python3 &>/dev/null; then
    PYTEST_PY="python3"
else
    err "python3 が見つかりません"
    exit 1
fi

require_pytest() {
    if ! "$PYTEST_PY" -c "import pytest" &>/dev/null; then
        err "pytest が見つかりません ($PYTEST_PY)。検証ゲートを実行できません。"
        echo "  開発用依存を導入してから再実行してください:" >&2
        echo "    uv sync --frozen --extra dev" >&2
        echo "  または:" >&2
        echo "    .venv/bin/pip install -r requirements-dev.txt" >&2
        exit 1
    fi
}

run_node_check() {
    local rel_path="${1:-router_monitor/web/app.js}"
    if command -v node &>/dev/null; then
        echo "▶ node --check ${rel_path}"
        node --check "$PROJECT_DIR/$rel_path"
        ok "${rel_path} 構文チェック完了"
    else
        warn "node が見つからないため ${rel_path} 構文チェックをスキップします"
    fi
}

run_check_env() {
    echo "▶ check_env.py --config config.yaml --env .env"
    local rc=0
    "$PYTEST_PY" "$PROJECT_DIR/check_env.py" --config "$PROJECT_DIR/config.yaml" --env "$PROJECT_DIR/.env" || rc=$?
    if [ "$rc" -eq 0 ]; then
        ok "check_env.py 正常終了 (exit=0)"
    elif [ "$rc" -eq 1 ]; then
        warn "check_env.py 警告あり (exit=1、デプロイ続行可)"
    else
        err "check_env.py が致命的エラーを検出しました (exit=$rc)。再起動を中止します。"
        exit "$rc"
    fi
}

run_service_env_check() {
    local svc="$1"
    echo "▶ check_env.py --only-service-env ${svc}"
    local rc=0
    "$PYTEST_PY" "$PROJECT_DIR/check_env.py" --only-service-env "$svc" --env "$PROJECT_DIR/.env" || rc=$?
    if [ "$rc" -eq 0 ]; then
        ok "${svc} 環境設定チェック正常終了 (exit=0)"
    elif [ "$rc" -eq 1 ]; then
        warn "${svc} 環境設定チェック警告あり (exit=1、デプロイ続行可)"
    else
        err "${svc} 環境設定チェックが致命的エラーを検出しました (exit=$rc)。再起動を中止します。"
        exit "$rc"
    fi
}

detect_public_push_unit() {
    local timer_unit="router-monitor-public-push.timer"
    if command -v systemctl &>/dev/null \
        && systemctl list-unit-files --type=timer --no-legend "$timer_unit" 2>/dev/null \
            | grep -q "^${timer_unit}"; then
        printf '%s\n' "$timer_unit"
    else
        # 旧構成 (--loop 常駐サービス) との互換
        printf '%s\n' "router-monitor-public-push.service"
    fi
}

PUBLIC_PUSH_UNIT="$(detect_public_push_unit)"

echo ""
echo -e "${C_BOLD}router-monitor デプロイを開始します (target=${TARGET}, dry_run=${DRY_RUN})${C_RESET}"
info "作業ディレクトリ: $PROJECT_DIR"

# ---------------------------------------------------------------------------
# 1. 検証ゲート
# ---------------------------------------------------------------------------
require_pytest
case "$TARGET" in
    dashboard)
        run_node_check "router_monitor/web/app.js"
        echo "▶ pytest (dashboard / web / sqlite_store)"
        "$PYTEST_PY" -m pytest -q \
            "$PROJECT_DIR/tests/test_dashboard.py" \
            "$PROJECT_DIR/tests/test_web_app_js.py" \
            "$PROJECT_DIR/tests/test_sqlite_store.py"
        ok "dashboard 関連テスト通過"
        run_service_env_check "dashboard"
        UNITS=(
            "router-monitor-dashboard.service"
            "router-monitor-dashboard-local.service"
        )
        ;;
    monitor)
        echo "▶ pytest (全テストスイート)"
        "$PYTEST_PY" -m pytest -q
        ok "全テスト通過"
        run_check_env
        UNITS=(
            "router-monitor.service"
        )
        ;;
    public-push)
        run_node_check "public-status-worker/public/app.js"
        echo "▶ pytest (public_snapshot)"
        "$PYTEST_PY" -m pytest -q "$PROJECT_DIR/tests/test_public_snapshot.py"
        ok "public-push 関連テスト通過"
        run_service_env_check "public-push"
        UNITS=(
            "$PUBLIC_PUSH_UNIT"
        )
        ;;
    all)
        run_node_check "router_monitor/web/app.js"
        run_node_check "public-status-worker/public/app.js"
        echo "▶ pytest (全テストスイート)"
        "$PYTEST_PY" -m pytest -q
        ok "全テスト通過"
        run_check_env
        UNITS=(
            "router-monitor.service"
        )
        for opt_unit in \
            "router-monitor-dashboard.service" \
            "router-monitor-dashboard-local.service" \
            "$PUBLIC_PUSH_UNIT"
        do
            if systemctl is-active --quiet "$opt_unit" 2>/dev/null || systemctl is-enabled --quiet "$opt_unit" 2>/dev/null; then
                UNITS+=("$opt_unit")
            fi
        done
        ;;
esac

# ---------------------------------------------------------------------------
# 2. --dry-run の場合は再起動せず終了
# ---------------------------------------------------------------------------
if [ "$DRY_RUN" = true ]; then
    echo ""
    ok "--dry-run のため検証ゲートのみで完了しました"
    info "本番実行時に再起動されるサービス:"
    for unit in "${UNITS[@]}"; do
        info "  - $unit"
    done
    exit 0
fi

# ---------------------------------------------------------------------------
# 3. サービス再起動（1ユニットずつ sudo -n /usr/bin/systemctl restart）
# ---------------------------------------------------------------------------
echo ""
echo "▶ サービスを再起動します"
for unit in "${UNITS[@]}"; do
    if ! sudo -n /usr/bin/systemctl restart "$unit"; then
        err "非対話でのサービス再起動に失敗しました: $unit"
        echo ""
        echo "  sudoers が未設定の可能性があります。以下のテンプレートを参考に"
        echo "  sudo visudo -f /etc/sudoers.d/router-monitor で権限を設定するか、"
        echo "  手動で再起動コマンドを実行してください:"
        echo ""
        echo "    テンプレート: systemd/sudoers-router-monitor.example"
        for u in "${UNITS[@]}"; do
            echo "    sudo systemctl restart $u"
        done
        echo ""
        exit 1
    fi
    ok "再起動リクエスト完了: $unit"
done

# ---------------------------------------------------------------------------
# 4. 起動状態確認（Type=simple の起動直後クラッシュを見逃さないよう短時間待機）
# ---------------------------------------------------------------------------
echo ""
echo "▶ サービス稼働状態を確認します（起動安定化を 2 秒待機）"
sleep 2
for unit in "${UNITS[@]}"; do
    state=$(systemctl is-active "$unit" || true)
    unit_type=$(systemctl show -p Type --value "$unit" 2>/dev/null || true)
    if [ "$state" = "active" ]; then
        ok "$unit: active"
    elif [ "$unit_type" = "oneshot" ]; then
        # oneshot は正常終了後 inactive になるため、Result で判定する
        result=$(systemctl show -p Result --value "$unit" 2>/dev/null || true)
        if [ "$result" = "success" ]; then
            ok "$unit: oneshot 正常終了 (inactive)"
        else
            err "$unit の実行結果が異常です: state=$state result=${result:-unknown}"
            exit 1
        fi
    else
        err "$unit の状態が異常です: $state"
        exit 1
    fi
done

echo ""
ok "デプロイが正常に完了しました (target=${TARGET})"
