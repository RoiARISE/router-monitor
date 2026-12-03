"""
ステートマシンおよび監視ループが送出する日本語通知文面のプレゼンタ（純粋関数群）。

意思決定・状態遷移ロジックから通知文面生成を分離し、文面の一貫性と単体テスト性を保つ。
"""

from __future__ import annotations

from router_monitor.relay.home_assistant import (
    HomeAssistantAuthError,
    HomeAssistantUnreachable,
)


def classify_relay_failure_reason(exc: BaseException) -> str:
    """リレー例外を通知向けの短い失敗原因ラベルへ分類する。"""
    if isinstance(exc, HomeAssistantUnreachable):
        return "HA到達不可"
    if isinstance(exc, HomeAssistantAuthError):
        return "HA認証失敗"
    return "プラグ操作失敗"


def format_resume_interval(seconds: int) -> str:
    """次回監視再開までの待機秒数を人間向けの目安表記に整形する。"""
    if seconds <= 0:
        return "次回サイクル"
    if seconds >= 60:
        return f"約{max(1, round(seconds / 60))}分後"
    return f"約{seconds}秒後"


def format_upstream_down(effective_wait_seconds: int) -> str:
    """上流回線不通検知時の通知文面を生成する。"""
    if effective_wait_seconds > 0:
        wait_min = max(1, effective_wait_seconds // 60)
        return (
            "⚠️ ルーターは生存していますが、"
            f"外部回線が不通です。(継続時は約{wait_min}分後に再起動を試行します)"
        )
    return (
        "⚠️ ルーターは生存していますが、"
        "上流回線が不通です。再起動は行いません。"
    )


def format_upstream_recovered() -> str:
    """上流回線復旧時の通知文面を生成する。"""
    return "✅ 上流回線が復旧しました"


def format_power_cycle_executed(reason_notify_label: str, stats_message: str) -> str:
    """電源サイクル実行完了時の通知文面を生成する。"""
    return f"🔁 ルーターを再起動しました{reason_notify_label}\n{stats_message}"


def format_router_recovered(retry_count: int) -> str:
    """ルーター障害セッション復旧完了時の通知文面を生成する。"""
    if retry_count > 0:
        return f"✅ ルーターの復旧を確認しました（{retry_count}回目の再起動でネット安定）"
    return "✅ 通信の自然回復を確認しました（電源再起動は未実行）"


def format_router_failed(
    reason: str | None,
    retry_count: int,
    failed_resume_seconds: int,
) -> str:
    """FAILED 状態遷移時の緊急通知文面（原因＋再開目安）を生成する。"""
    reason_label = reason or "プラグ操作失敗"
    resume_str = format_resume_interval(failed_resume_seconds)
    return (
        f"🚨 ルーター復旧失敗（原因: {reason_label} / "
        f"電源操作{retry_count}回試行済み・{resume_str}に監視再開）"
    )


def format_relay_stuck_off_detected() -> str:
    """電源 OFF 放置検知時の緊急通知文面を生成する。"""
    return (
        "🚨【緊急】ルーターの電源をONに戻せませんでした"
        "（電源OFF状態の可能性）。自動ON復旧を最優先で再試行します"
    )


def format_relay_stuck_off_recovered() -> str:
    """電源 OFF 放置からの ON 復旧成功時の通知文面を生成する。"""
    return "✅ 電源OFF放置状態からプラグのON復旧に成功しました"


__all__ = [
    "classify_relay_failure_reason",
    "format_resume_interval",
    "format_upstream_down",
    "format_upstream_recovered",
    "format_power_cycle_executed",
    "format_router_recovered",
    "format_router_failed",
    "format_relay_stuck_off_detected",
    "format_relay_stuck_off_recovered",
]
