# AGENTS.md — router-monitor 開発・実装・レビューガイド

本ドキュメントは、本リポジトリ（`router-monitor`）で実装・改修・敵対的レビューを行うすべての AI エージェント（OpenCode / Claude Code / Codex / Antigravity 等）向けの共通ガイドラインです。作業前に必ず一読してください。

---

## 1. プロジェクト概要

- **目的**: Linux 環境で稼働するルーター死活監視・自動物理再起動（Home Assistant 経由スマートプラグ制御）・回線品質監視（ICMP / DNS / HTTP / WAN IP）・SQLite / JSONL 蓄積・読み取り専用 Web ダッシュボード・Cloudflare Workers 公開ステータス配信システム。
- **対象環境**: Linux（Python 3.10 / 3.12、`uv` 管理）、Cloudflare Workers（`public-status-worker/`、TypeScript / Vitest）。
- **主要エントリポイント**:
  - [main.py](main.py): 監視メインループ・状態機械統合・通知・日次レポート
  - [dashboard.py](dashboard.py): 読み取り専用 Web ダッシュボードサーバ
  - [publish_public_status.py](publish_public_status.py): Cloudflare Worker への公開スナップショット送信
  - [check_env.py](check_env.py): 環境・設定・systemd 検証 CLI
  - [query.py](query.py): SQLite / JSONL 照会 CLI
  - [manual_relay_test.py](manual_relay_test.py): 手動リレーテスト（実機操作用・自動テストでは呼ばない）
  - [router_monitor/](router_monitor/): コアパッケージ（`config.py`, `checkers.py`, `events.py`, `netutil.py`, `stats.py`, `probes/`, `quality/`, `relay/`, `state_machines/`, `storage/`, `notify/`, `web/`）
  - [public-status-worker/](public-status-worker/): Cloudflare Worker（`src/`, `public/`, `tests/`）

---

## 2. 絶対に壊してはいけない安全設計（Invariants）

このシステムの不具合は**「不要なルーター再起動（＝ネット断）」「電源 OFF 放置」「監視のサイレント停止」**に直結します。実装・リファクタ時は以下を厳守してください。

### 2.1 再起動トリガーと Probe エラー分離
- **自動再起動トリガーは厳格に ICMP 全断（`received == 0`）のみ**。部分的なパケロス・遅延・DNS/HTTP 失敗・品質アラートをトリガーにして再起動を発火させてはいけない。
- **実行基盤エラー（`probe_error=True` / `PingProbeError`）と通常疎通断の分離**:
  - 権限不足・`ping` 実行失敗・ソケット作成不可などの実行基盤エラーは `probe_error=True` として状態機械の tick をスキップし、誤再起動を防ぐ。
  - 一方、`Network is unreachable` / `No route to host` / 名前解決失敗など**ネットワーク経路・DNS 起因の終了コード `>= 2`** は `is_ping_network_error()` により `probe_error=False`（通常疎通断）として扱い、本当の回線断で監視がフリーズしないようにする。
  - 複数ターゲットの並列 Ping（`ping_targets_parallel`）では 1 ターゲットの異常でサイクル全体を巻き込まない。

### 2.2 電源 OFF 放置（`relay_stuck_off`）防止と状態整合
- `power_cycle()` 実行前に `power_cycle_in_flight=True` を永続化（`.router_state.json`）し、クラッシュ・再起動後も未完了サイクルを検知できるようにする。
- `turn_off` 後の通信エラー・タイムアウト時は物理的に OFF になった可能性があるため、`needs_on_recovery=True` を必ず維持する。
- `SIGTERM` / `SIGINT` 受信時は OFF 待機を中断して ON 復旧を最優先し、終了前にも `relay_stuck_off` なら最終 `ensure_on(max_retries=1)` を試行する。
- `relay_stuck_off` 中でも Ping 監視を止めず、`try_recover_stuck_off()` やルーター Ping 応答による復旧時は未計上リブートを計上して `POWER_CYCLE_WAIT` へ遷移させ、同サイクル内での二重電源サイクルを防ぐ。
- `systemd` テンプレートの `TimeoutStopSec` は `config.py` の `estimate_power_cycle_worst_case_seconds()` より十分大きく保つ。

### 2.3 上流障害・片系断・ホスト NIC 断ガード
- **IPv4 不通かつ IPv6 生存（`partial_upstream_ok=True`）**を「上流全断」と混同しない。`upstream_prolonged` 再起動や `UPSTREAM_DOWN` 遷移による `ipv4_only_down` 品質アラート抑止を誤発火させない。
- `upstream_prolonged` による再起動は 1 連続障害あたり最大 1 回に制限する。
- 品質アラートはルーター障害・上流全断（初サイクル含む）・NIC リンクダウン中は抑止する。

### 2.4 スレッド安全性・ストレージ・レイヤー境界
- `Notifier` はメインループと品質スケジューラ（`ThreadPoolExecutor`）の両方から呼ばれる。`_pending` / `_blocked_until` のロック保護、ロック保持中の `sleep` 禁止、チャンネル結果の戻り値返却（インスタンス属性でのエラー状態共有禁止）を維持する。
- SQLite（`data/monitor.db`）は `ProtectSystem=strict` の読み取り専用ダッシュボードと共存させるため **`journal_mode=DELETE` を維持**する（WAL に変更しない）。
- 同一 `/64` 内の IPv6 プライバシーアドレス更新は最新行の `ip_address` を in-place 更新し、`detected_at` / `previous_ip` / 変更回数集計を歪めない。
- `router_monitor/storage/` から `router_monitor/probes/`（`requests` 依存）へ逆依存しない。共有ネットワークユーティリティは [router_monitor/netutil.py](router_monitor/netutil.py) に配置する。

### 2.5 セキュリティ境界
- **ダッシュボード（[dashboard.py](dashboard.py)）**: 共有 `127.0.0.1` リバースプロキシ配下を前提とするため、**認証チェック（`verify_authorization`）をレートリミットより先に評価**し、正規ユーザーが他者の失敗で 429 締め出しされないようにする。エラー・認証失敗応答でもセキュリティヘッダと `Connection: close` を維持する。
- **公開ステータス（[public_snapshot.py](router_monitor/public_snapshot.py) / [public-status-worker/](public-status-worker/)）**: LAN IP・WAN IP・ホスト名・トークン・内部エラー詳細など機密情報を絶対に公開ペイロードに含めない。
- **HTTP プローブ**: SSRF 防止のため `allow_redirects=False` を維持する。
- **ロックファイル**: インスタンスロックは `O_NOFOLLOW` で開く。

---

## 3. 意図的な設計判断（Won't Fix / 再提案不要）

過去の複数回の敵対的レビューで検討済み・意図的に維持している仕様です。要件変更の明示指示がない限り変更しないでください。

1. **`host_link_ok()` のフェイルオープン（不明時は `True`）**: コンテナや `/sys/class/net` が非標準な環境で監視が恒久停止するのを防ぐため意図的。
2. **`power_cycle()` の `turn_off` 後通信エラーで `needs_on_recovery=True`**: タイムアウト時にプラグ側が既に OFF になっているケースで電源 OFF 放置を防ぐ安全側設計。
3. **`scripts/deploy.sh` で `systemctl daemon-reload` を実行しない**: 最小権限 `sudoers`（`systemctl restart` のみ許可）運用と両立させるため。ユニット定義変更は管理者が `sudo` で明示適用する。
4. **ダッシュボード認証シークレットの最小長は 8 文字**: 既存運用との後方互換維持のため 16〜32 文字へ強制引き上げしない。
5. **HTTP プローブの `allow_redirects=False`**: 内部ネットワーク向けリダイレクトによる SSRF 防止のため意図的。
6. **`public_snapshot.py` で短い一般単語の部分一致禁止を入れない**: 正常メッセージに対する誤検知（False Positive）を防ぐため。
7. **SQLite `journal_mode=DELETE`**: 読み取り専用 `systemd` サービス（`ProtectSystem=strict`）からの安全な読み取りと両立するため。

---

## 4. 機密情報・実機操作の禁止事項

- **絶対に読込内容の転載・変更・コミットをしないファイル（`.gitignore` 管理）**:
  - `.env`, `.dashboard.env`, `.public-status.env`, `config.yaml`
  - `data/*.db`, `data/*.jsonl*`, `data/.router_state.json`, `data/*.lock`
  - `systemd/*.service`（`.example` を除くローカル生成ユニット）
- 設定項目を追加・変更する場合は、必ず `.example` ファイル（`config.yaml.example`, `.env.example`, `.dashboard.env.example`, `.public-status.env.example`, `systemd/*.service.example`）および [check_env.py](check_env.py) / [README.md](README.md) と同期する。
- **実機操作禁止**: エージェントの作業・テスト中に Home Assistant API への実通信、`manual_relay_test.py` の実機実行、本番 `systemctl restart`、本番 `wrangler deploy` を行わない（明示指示がある場合を除く）。

---

## 5. 実装ワークフローと検証コマンド

### 5.1 実装時のルール
- **Python 3.10 互換を守る**: CI は Python 3.10 / 3.12 マトリクス。3.11+ 専用 API（例: `datetime.UTC`, `tomllib` 等）を無条件に使わない。
- **単一ソース化**: `check_env.py` と実行側（`dashboard.py`, `publish_public_status.py`, `config.py`）でバリデーションロジックを重複させない。
- **イベント定義の整合**: 新しいイベント名を追加したら [router_monitor/events.py](router_monitor/events.py) の `EVENT_META` に登録する（AST ベースの網羅テストあり）。
- **テスト必須**: バグ修正・安全機構追加には必ず対応する回帰テストを `tests/`（Worker は `public-status-worker/tests/`）に追加する。既存テストファイルの構成に揃え、無闇に細分化ファイルを作らない。
- **依存関係**: Python 依存は `pyproject.toml` + `uv.lock` が Single Source of Truth。変更時は `uv lock` を更新し `requirements*.txt` との整合を確認する。
- **原子的コミット**: 修正は関心事ごと（例: `fix(safety):`, `fix(storage):`, `fix(security,ops):`）に論理分割してコミットする。

### 5.2 変更後に必ず実行する検証コマンド（CI 準拠）

```bash
# Python テスト・Lint・型チェック・ロック検証
uv run pytest -q
uv run ruff check .
uv run mypy .
uv lock --check

# シェルスクリプト・フロントエンド JS 構文チェック
bash -n setup.sh && bash -n scripts/deploy.sh
node --check router_monitor/web/app.js && node --check public-status-worker/public/app.js

# Cloudflare Worker 型チェック・テスト
(cd public-status-worker && npm run typecheck && npm test)
```

※ デプロイ前確認を行う場合は `uv run python check_env.py --help` や `--only-service-env` の挙動をモックテストで確認し、本番 `.env*` の値を出力しないこと。

---

## 6. 敵対的レビューの実施方法とトリアージ基準

### 6.1 外部モデルへ敵対的レビューを依頼する際の原則
- **Read-only 厳守**: ファイル変更・テストコード改変・git commit/push はさせない（再現実験が必要なら `/tmp` のみ）。
- **対象リビジョンの固定**: `git rev-parse --short HEAD` と `git status -s` の状態をレポート冒頭に明記させる。
- **本書の事前共有**: `AGENTS.md`（特にセクション 2・3）を読ませ、意図的な設計判断の再指摘を減らす。
- **根拠必須**: すべての指摘に「ファイルパス＋行番号＋実行経路」「具体的な故障/攻撃シナリオ」「影響度（P0/P1/P2）」「最小修正案」を要求する。

### 6.2 レビュー指摘のトリアージ基準（実装側エージェント向け）
外部レビューの結果を受け取ったら、**鵜呑みにせず必ず現行コードを読んで検証**した上で以下の 3 分類に整理してから実装する。

1. **P0（最優先修正）**: 誤再起動、電源 OFF 放置、監視停止、安全ガード無効化、実データ破損・情報漏洩。
2. **P1（早期修正）**: 通知の取りこぼし・誤報、認証/レートリミット不備、長期運用での性能劣化・集計不整合、デプロイ前チェック漏れ。
3. **P2（任意改善 / 対応不要）**: 現行コードで既に防止済みの誤指摘（False Positive）、セクション 3 の意図的設計に反する提案、保守コストに見合わない過剰最適化は理由を明記して却下する。

---

## 7. 外部エージェント向けコピペ用プロンプトテンプレート

### A. 敵対的レビュー依頼用（Read-only）

```markdown
このリポジトリ（`router-monitor`）に対して、**Read-only（ファイル編集・コミット禁止）** で敵対的レビューを行ってください。

### 前提と制約
1. 最初に `AGENTS.md` を読み、安全不変条件（セクション 2）および意図的な設計判断（セクション 3: Won't Fix）を前提としてください。セクション 3 の既知仕様の再指摘は不要です（前提を覆す新たな致命的脆弱性がある場合のみ可）。
2. `.env`, `.dashboard.env`, `.public-status.env`, `config.yaml`, `data/*`, `systemd/*.service`（`.example` 以外）の機密値や実データを読み上げ・出力しないでください。
3. 本番サービス（`systemctl`）・Home Assistant・外部本番エンドポイントには一切アクセスしないでください。
4. レポート冒頭に `git rev-parse --short HEAD` と `git status -s`（未コミット変更の有無）を記載してください。

### 重点レビュー観点
- 誤検知による不要なルーター電源再起動、または本番障害時の再起動不発・監視フリーズ
- `relay_stuck_off`（電源 OFF 放置）やシャットダウン/再起動境界での状態不整合
- スレッド安全性・並行実行（`Notifier`, `QualityEvaluator`, 品質スケジューラ）
- IPv4/IPv6 片系断、DNS/HTTP/WAN IP プローブのエッジケース
- SQLite / JSONL の整合性・保持期間・ロールアップ・読み取り専用ダッシュボード互換
- 認証・レートリミット・リバースプロキシ・公開ステータス（Cloudflare Worker 含む）からの情報漏洩や DoS
- `check_env.py` / `setup.sh` / `scripts/deploy.sh` / `systemd/*.example` / CI 間の設定ドリフト

### 出力フォーマット
- 優先度ごとに分類: **P0（安全・セキュリティ致命） / P1（高・運用障害） / P2（中〜低・改善）**
- 各指摘に必須の項目:
  1. **根拠**: ファイルパス・行番号・具体的な実行経路
  2. **故障/攻撃シナリオ**: どのような条件で何が壊れるか
  3. **最小修正案**: 安全不変条件を壊さない具体的な修正方針と必要な回帰テスト
- 最後に、実行した読み取り専用検証（`pytest` / `ruff` / `mypy` / Worker テスト等）の結果を添えてください。
```

### B. 引き継ぎ実装依頼用（他エージェントへ作業移行時）

```markdown
`AGENTS.md` を必ず先に読み込み、すべての安全不変条件（セクション 2）・意図的な設計判断（セクション 3）・禁止事項（セクション 4）を遵守して作業してください。

### 作業手順
1. 指示またはレビュー指摘を現行コードと突き合わせてトリアージし、**対応するもの / 対応不要（理由付き）** を最初に簡潔に報告してください。
2. 承認後（または一任されている場合はそのまま）、最小限の差分と回帰テストで実装してください。
3. 完了前に `AGENTS.md` セクション 5.2 の全検証コマンド（`pytest`, `ruff`, `mypy`, `uv lock --check`, `bash -n`, `node --check`, Worker `typecheck` & `test`）を実行し、すべて成功することを確認してください。
4. 関心事ごとに論理的なコミットへ分割し、日本語で変更概要と検証結果を報告してください。
```
