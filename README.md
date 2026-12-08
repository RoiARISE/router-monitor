# router-monitor

ルーターの死活監視・自動再起動（自己修復）と、回線品質の深掘り監視・可視化を統合したネットワーク監視システムです。
ルーターのLAN IPおよび外部（インターネット）のIPアドレスへ定期的にPingを送信し、通信断を検知した場合に、Home Assistant の API 経由でスマートプラグを制御してルーターの電源を自動で物理的に再起動（パワーサイクル）します。
あわせて、パケットロス・ジッター・IPv4/IPv6 片系断・ルーターDNS/外部DNS比較・HTTP到達性・WANグローバルIP変化を SQLite に蓄積し、読み取り専用 Web ダッシュボードや CLI、Discord / Misskey への通知・日次レポートで確認できます。

> [!NOTE]
> このREADMEは私にとっての備忘録としての役割もあります。そのため書いている内容が細かいですが、自分以外の人が使うということは大きくは考慮しておりません。
> このプログラムはGoogle Antigravity上にあるGeminiおよびClaudeが大部分を作成しています。いわゆるバイブコーディングによるものです。ご了承ください。

## 主な機能

- **死活監視・回線品質監視 (ICMP / DNS / HTTP / WAN IP)**
  - ルーター自身（LAN）と外部（IPv4 / IPv6）へ複数パケットの Ping を送信し、疎通の成否に加えて RTT（min/avg/max）・パケットロス率・ジッター（mdev）を計測します。**自動再起動トリガーは厳格に従来の ICMP 疎通断（`received == 0`）のみに限定**されており、部分的なパケロスだけでは再起動は発火しません。
  - オプトインの `quality_monitor` により、**DNS 解決監視**（純 Python RFC 1035 UDP でルーター DNS と外部 DNS を比較）、**IPv4 / IPv6 片系断検知**、**HTTP/HTTPS L7 到達性監視**、**WAN グローバル IP 変化検知**（DB 記録＋日次レポート集約のみ・即時通知なし）を実行できます。
- **品質評価・相関エンジン (`QualityEvaluator`)**
  - 静的しきい値＋連続回数（ヒステリシス）で品質悪化・復旧を判定し、ルーター障害・外部全断・NIC リンクダウン中の**根本原因によるアラート抑制**で通知ストームを防止します。
- **自動復旧・電源制御 (Home Assistant連携)**
  - ネットワークの切断が設定されたしきい値（例：6回連続失敗）に達すると、Home Assistantを介してスマートプラグ（例: SwitchBot プラグミニ）をオフ・オンし、ルーターを強制再起動させます。
  - `SIGTERM` / `SIGINT` 受信時は OFF 保持待機を中断して速やかに ON 復旧を完了し、終了時にも `relay_stuck_off` 状態なら最終 `ensure_on()` を試行してから安全に終了します。
- **高度な状態管理 (ステートマシン)**
  - 再起動ループを防ぐための「再起動ロック（`reboot_lock_seconds`）」や、起動完了を待つ「クールダウン（`cooldown_seconds`）」、復旧の確実性を確認する「復旧検証（`verify_success_required`）」など、厳密なステートマシンで状態を管理します。最大リトライ回数を超えた場合は、再起動を一時停止して通知のみを行います。
- **通知・レポート (Discord / Misskey)**
  - 障害検知、再起動の実行、復旧の成功/失敗時にリアルタイムで通知を送信します。回線断などで送信に失敗した通知はメモリ上に保留され、外部疎通の回復時に自動で再送されます。
  - 毎日、前日の Ping 成功率・再起動回数に加え、IPv4/IPv6 の平均・P95 RTT と平均パケロス率、ルーター/外部 DNS の応答時間・失敗回数、HTTP 失敗回数、品質インシデント件数、WAN IP 変更有無をまとめた「日次安定性レポート」を送信します（0時跨ぎでサービスが再起動していた場合も起動時に未送信分を補完します）。
- **ハイブリッドストレージ・統計・Web ダッシュボード**
  - すべてのイベント・再起動履歴を JSON Lines 形式（`events.jsonl`, `state_events.jsonl`, `reboots.jsonl`）で保存しつつ、**SQLite（`data/monitor.db`）**へ生サンプル・時間/日次ロールアップ・品質インシデント・WAN IP 履歴を蓄積します（`ProtectSystem=strict` の完全読み取り専用ダッシュボードと両立するため `journal_mode=DELETE` を採用）。
  - Web ダッシュボードでは、品質サマリーカード & WAN IP、24時間（48スロット）ステータスバー、期間切替（1h〜30d）・ホバー数値表示・再起動マーカー付きの軽量 SVG グラフ、インシデントタイムライン、WAN IP 変更履歴を読み取り専用で閲覧できます。

---

## このシステムを動かすために必要なもの（前提条件）

セットアップを始める前に、以下がすべて揃っているか確認してください。

### ソフトウェア

| 必要なもの | 確認方法 | 備考 |
|---|---|---|
| **Linux OS** | `uname -s` | Ubuntu / Debian / Raspberry Pi OS 等の Linux 環境向け（`ping` オプション・`/sys/class/net`・`nmcli`・`arping`・`systemd` 等は Linux 前提。macOS / Windows は非対応） |
| **Python 3.10 以上** | `python3 --version` | 3.10 未満の場合は [python.org](https://www.python.org/downloads/) からインストール |
| **Git**（任意） | `git --version` | リポジトリをクローンする場合のみ必要 |

### ハードウェア・サービス

| 必要なもの | 備考 |
|---|---|
| **Home Assistant** が同一 LAN で稼働していること | Raspberry Pi などで動かすのが一般的 |
| **スマートプラグ**（例: SwitchBot プラグミニ推奨、Bluetoothで操作できるものを推奨） | Home Assistant から制御できる状態にしておくこと |

> [!NOTE]
> Home Assistant のセットアップ方法は本ドキュメントの範囲外です。
> [Home Assistant 公式ドキュメント](https://www.home-assistant.io/getting-started/) を参照してください。

---

### Home Assistant 長期アクセストークンの取得方法

`.env` に設定する `HA_TOKEN` の取得手順です。

1. ブラウザで Home Assistant を開く（例: `http://localhost:8123`）
2. 左下のユーザーアイコン → **「プロフィール」** をクリック
3. ページ下部の **「長期アクセストークン」** セクションへスクロール
4. **「トークンを作成」** ボタンをクリックし、名前（例: `router-monitor`）を入力
5. 表示されたトークン文字列をコピーして `.env` の `HA_TOKEN=` に貼り付ける

> [!IMPORTANT]
> トークンはダイアログを閉じると二度と表示されません。必ずコピーしてから閉じてください。

---

### スマートプラグの `entity_id` の調べ方

`config.yaml` に設定する `entity_id`（例: `switch.switchbot_plug_router`）の調べ方です。

1. Home Assistant のサイドバーから **「開発者ツール」**（`</>` アイコン）を開く
2. **「状態」** タブをクリック
3. 検索欄にスマートプラグの名前（例: `switchbot` や `plug`）を入力して絞り込む
4. 一覧に表示される `switch.xxxxx` の形式の文字列が `entity_id` です

---

## ステートマシン（状態遷移）の概要

本システムは、無駄な再起動や誤検知を防ぐため、以下のような状態遷移を持ちます。

1. **NORMAL (正常)**: Pingによる監視を継続中。連続失敗が `fail_threshold` に達すると DOWN へ遷移。
2. **DOWN (障害確定)**: 障害が確定した状態。再起動ロック期間中でなければ `POWER_CYCLE_REQUEST` へ遷移。最大リトライ回数を超えている場合は `FAILED` へ。
3. **POWER_CYCLE_REQUEST (再起動要求)**: Home Assistantへ電源OFF/ONをリクエスト。成功すれば `POWER_CYCLE_WAIT` へ。
4. **POWER_CYCLE_WAIT (再起動待機)**: ルーターが起動するまでのクールダウン期間。待機後 `VERIFYING` へ。
5. **VERIFYING (復旧検証)**: 復旧したかPingで確認。`verify_success_required` 回連続で成功すれば `NORMAL` へ復帰。失敗が続けば再度 `DOWN` へ。
6. **FAILED (復旧失敗)**: リトライ上限に達した、あるいは致命的なエラーが起きた状態。通知を送り、一定時間後に監視（`SUSPECT`）を再開します。

> [!TIP]
> **外部回線・WANハングへの対応**: 通常、ルーター自身（LAN）が生きていて外部のみ不通の場合は上流障害と判定して再起動を抑制しますが、`upstream_reboot_after_seconds` を設定することで、外部不通が長時間（デフォルト10分、UbuntuでWiFiアイコンに「？」が出ている状態では5分に短縮）継続した際にルーター再起動を試行できます。自ホストのNICリンクダウン時は誤動作防止ガードが働きます。

---

## セットアップ手順

本システムは Python 3.10+ で動作します。

### 方法 1: セットアップスクリプトを使う

以下の1コマンドで、仮想環境の作成・依存パッケージのインストール・設定ファイルのコピー・ディレクトリ作成をまとめて行えます。

```bash
bash setup.sh
```

スクリプト実行後、`config.yaml` と `.env` を編集して自分の環境に合わせてください。
編集が終わったら [起動前チェック](#起動前チェックcheck_envpy) を実行することをお勧めします。

---

### 方法 2: 手動でセットアップする

#### 1. リポジトリのクローンと依存パッケージのインストール

`uv` を使う場合（`pyproject.toml` + `uv.lock` が依存管理の Single Source of Truth です）：

```bash
git clone <repository_url>
cd router-monitor

uv sync
```

従来の `venv` + `pip` を使う場合：

```bash
git clone <repository_url>
cd router-monitor

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

#### 2. 設定ファイルの準備

テンプレートから設定ファイルをコピーして、ご自身の環境に合わせて編集します。

```bash
cp config.yaml.example config.yaml
cp .env.example .env
chmod 600 .env
```

> [!IMPORTANT]
> `.env` にはアクセストークンや Webhook URL などの機密情報が含まれるため、必ず `chmod 600 .env` で所有者のみ読み書き可能にしてください（`bash setup.sh` 使用時は自動で `600` に設定されます）。

**`.env` の設定項目**
機密情報を設定します。
| 変数名 | 説明 |
|--------|------|
| `HA_TOKEN` | Home Assistant の長期アクセストークン（**必須**） |
| `DISCORD_WEBHOOK_URL` | Discord の Webhook URL |
| `MISSKEY_API_TOKEN` | Misskey の API トークン |
| `MISSKEY_INSTANCE_URL` | Misskey の インスタンス URL (例: `https://misskey.io`) |

**`.env` の記述例：**
```
HA_TOKEN=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJ4eHh4...（長い文字列）
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/1234567890/xxxxxxxx
MISSKEY_API_TOKEN=
MISSKEY_INSTANCE_URL=
```

**`config.yaml` の設定項目**
監視のしきい値や対象のIPなどを設定します。
| キー | 説明 |
|------|------|
| `ping_targets.router_lan_ip` | ルーターのローカルIP（例: `192.168.0.1`） |
| `ping_targets.external` | 外部疎通確認用のIPリスト |
| `thresholds.fail_threshold` | 連続失敗でDOWNと判定する回数 |
| `thresholds.cooldown_seconds` | 再起動後にルーターの起動を待つ秒数 |
| `thresholds.reboot_lock_seconds` | 再起動後に次の再起動を禁止するロック秒数 |
| `thresholds.max_retry` | 障害発生時の最大再起動試行回数 |
| `thresholds.verify_success_required` | 復旧検証（`VERIFYING`）で `NORMAL` 復帰に必要な連続成功回数 |
| `thresholds.failed_resume_seconds` | `FAILED` 状態から監視（`SUSPECT`）を再開するまでの待機秒数（デフォルト 300） |
| `thresholds.upstream_reboot_after_seconds` | 外部のみ不通が継続した場合にルーター再起動を行う秒数（テンプレート値 600、省略時デフォルト 0 で無効） |
| `thresholds.upstream_reboot_after_seconds_limited` | NetworkManagerが「？」(limited)検知時の短縮再起動秒数（テンプレート値 300、省略時デフォルト 0 で無効） |
| `thresholds.session_reset_seconds` | 復旧しない障害が長引いた際に再起動試行回数をリセットして再試行する間隔（秒、デフォルト1800=30分、0で無効） |
| `interval_seconds` | 監視サイクルの実行間隔（秒、例: 30） |
| `power_cycle.off_duration_seconds` | スマートプラグを OFF に保つ秒数（例: 30） |
| `home_assistant.base_url` | Home Assistant のURL（例: `http://localhost:8123`） |
| `home_assistant.entity_id` | 操作するスマートプラグのエンティティID |
| `home_assistant.request_timeout_seconds` | Home Assistant へのリクエストタイムアウト秒数（Bluetoothプラグ考慮で35推奨） |
| `home_assistant.retries` | スイッチ操作失敗時のリトライ回数（例: 3） |
| `home_assistant.retry_interval_seconds` | スイッチ操作リトライ間の待機秒数（例: 5） |
| `notify.discord_enabled` | Discord通知を有効にするか（true/false） |
| `notify.misskey_enabled` | Misskey通知を有効にするか（true/false） |
| `notify.misskey_visibility` | Misskeyノートの公開範囲（`public` / `home` / `followers` / `specified`、デフォルト `specified`） |
| `notify.quiet_hours_enabled` | 夜間（睡眠時間帯）の即時通知を抑制するか（`true`/`false`。`config.yaml.example` では `true`、キー省略時デフォルトは `false`） |
| `notify.quiet_hours_start` | 夜間通知抑制の開始時刻（例: `"23:00"`） |
| `notify.quiet_hours_end` | 夜間通知抑制の終了時刻（例: `"07:00"`） |
| `logging.events_path` | イベントログ（JSONL）の出力先パス（例: `data/events.jsonl`） |
| `logging.reboots_path` | 再起動履歴（JSONL）の出力先パス（例: `data/reboots.jsonl`） |
| `logging.events_max_bytes` | `events.jsonl` のローテーション上限サイズ（バイト、デフォルト 10485760 = 10MB、0で無効） |
| `logging.events_backup_count` | ローテーション済みイベントログの保持世代数（デフォルト 5） |
| `arp.enabled` | 診断用 ARP チェックを有効にするか（`true`/`false`、デフォルト `false`。再起動判断には影響しません） |
| `arp.interface` | ARP チェックに使用するネットワークインターフェース名（デフォルト `eth0`） |
| `storage.enabled` | SQLite ストレージを有効にするか（デフォルト `true`） |
| `storage.sqlite_path` | SQLite DB ファイルパス（デフォルト `data/monitor.db`） |
| `storage.raw_retention_days` | 生サンプル（`probe_samples`）の保持日数（デフォルト `30`、長期分はロールアップ保持） |
| `storage.keep_jsonl_mirror` | 予約オプション（互換用・現在 JSONL 併記は常に有効です） |
| `quality_monitor.icmp.*` | 複数パケット ICMP 設定（`count`, `interval_ms`, `external_v6`） |
| `quality_monitor.dns.*` | DNS 解決監視設定（`enabled`, `interval_seconds`, `query_domain`, `check_router_dns`, `external_servers`, `timeout_seconds`） |
| `quality_monitor.http.*` | HTTP/HTTPS 到達性監視設定（`enabled`, `interval_seconds`, `targets`, `timeout_seconds`） |
| `quality_monitor.wan_ip.*` | WAN IP 変化検知設定（`enabled`, `interval_seconds`, `v4_url`, `v6_url`, `timeout_seconds`） |
| `quality_monitor.thresholds.*` | 品質アラートしきい値・連続回数（`consecutive_alert`, `consecutive_recover`, 各種 warn しきい値） |

> [!TIP]
> **既存 JSONL ログからの SQLite 移行**: 既存の `data/events.jsonl` / `data/reboots.jsonl` を `data/monitor.db` に取り込むには以下を実行します（べき等・破損行スキップ対応）：
> ```bash
> python3 -m router_monitor.storage.migrate_jsonl --events data/events.jsonl --reboots data/reboots.jsonl --db data/monitor.db
> ```

#### 3. データディレクトリの作成

ログファイルを出力するディレクトリを作成します。

```bash
mkdir -p data
```

#### 4. 起動前チェック（推奨）

`python3 main.py` を実行する前に、設定に問題がないか確認できます。

```bash
python3 check_env.py
```

#### 5. 手動での起動テスト

```bash
python3 main.py
```
正常に起動し、設定に問題がなければ監視がスタートします。`Ctrl+C`で終了できます。

---

## 起動前チェック（`check_env.py`）

`python3 main.py` を実行する前に、設定ファイルの問題を事前に検出できます。

```bash
# 基本チェック（設定ファイルの内容を確認）
python3 check_env.py

# Home Assistant への実際の HTTP 疎通も含めてチェック
python3 check_env.py --check-ha

# エラーのみ表示（OK 項目を省略）
python3 check_env.py --quiet
```

出力例：
```
✅ config.yaml が見つかりました
✅ .env が見つかりました
✅ HA_TOKEN が設定されています
✅ router_lan_ip が設定されています (192.168.0.1)
✅ home_assistant.base_url が設定されています (http://localhost:8123)
✅ data/ ディレクトリが存在します
```

終了コード: `0` = 全 OK、`1` = 警告あり（起動は可能）、`2` = エラーあり（起動不可）

---

## リレー動作テスト（`manual_relay_test.py`）

Home Assistant 経由でスマートプラグが正しく制御できるか、ステートマシンを介さずに単体テストできます。

> [!WARNING]
> **サービス停止に関する注意**: `router-monitor` が systemd サービス等で稼働中に実機電源サイクルを実行すると、監視側が障害を検知して同時に再起動制御が競合する可能性があります。電源サイクルを伴うテストを行う前に、必ずサービスを停止してください（終了後に再起動してください）。
> ```bash
> sudo systemctl stop router-monitor
> # ... テスト実行 ...
> sudo systemctl start router-monitor
> ```

```bash
source .venv/bin/activate

# 疎通と現在状態の確認のみ（電源 OFF しない・安全）
python3 manual_relay_test.py --dry-run

# 電源サイクル実機テスト（実行前に [y/N] の確認プロンプトが表示されます）
python3 manual_relay_test.py --off-duration 10

# 確認プロンプトをスキップして実行する場合（--off-duration は 1〜600 秒）
python3 manual_relay_test.py --off-duration 10 --yes
```

---

## systemd による自動起動（推奨）

サーバーなどで常時稼働させる場合は、systemd でのサービス化を推奨します。

### サービスファイルの編集

まずテンプレート `systemd/router-monitor.service.example` をコピーして `systemd/router-monitor.service` を作成し、自分の環境に合わせて編集します（`bash setup.sh` を使った場合は自動生成・自動置換されます）。

```bash
cp systemd/router-monitor.service.example systemd/router-monitor.service

# 自分のユーザー名を確認
whoami

# このプログラムの絶対パスを確認
pwd
```

`systemd/router-monitor.service` をテキストエディタで開き、以下の箇所を書き換えてください：

```ini
[Service]
# ↓ このディレクトリのパスを「pwd の出力結果」に書き換える
WorkingDirectory=/home/username/router_reboot_system/router-monitor

# ↓ 仮想環境の python3 と各ファイルの絶対パスを自分の環境に書き換える
ExecStart=/home/username/router_reboot_system/router-monitor/.venv/bin/python3 /home/username/router_reboot_system/router-monitor/main.py \
    --config /home/username/router_reboot_system/router-monitor/config.yaml \
    --env /home/username/router_reboot_system/router-monitor/.env

# ↓ User と Group を「whoami の出力結果」に書き換える
User=username
Group=username

# ↓ data/ ディレクトリのパスも書き換える
ReadWritePaths=/home/username/router_reboot_system/router-monitor/data
```

> [!TIP]
> `setup.sh` を使った場合、テンプレートからの生成とパス置換は自動で行われます（sudo が必要な `cp` と `systemctl` の部分のみ手動）。

> [!NOTE]
> 各サービステンプレートには、glibc の非メインアリーナ増殖を抑える `Environment=MALLOC_ARENA_MAX=2` が入っています。SQLite のページキャッシュもコード側で小さめに設定しています。メモリ使用量を抑えるための既定値なので、特別な理由がない限り削除しないでください。

### サービスの有効化と起動

```bash
sudo cp systemd/router-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable router-monitor
sudo systemctl start router-monitor
```

ログの確認方法:
```bash
journalctl -u router-monitor -f
```

---

## ログの照会・統計確認

稼働状況は `data/` 内に SQLite（`monitor.db`）および JSON Lines 形式（`events.jsonl`, `state_events.jsonl`, `reboots.jsonl`）で永続的に保存されます（サービス再起動後も消えません）。  
確認方法は **CLI** と **Web ダッシュボード** の2通りです。どちらも `requirements.txt` 以外の追加パッケージは不要ですが、設定読み込みに仮想環境（`.venv`）の依存パッケージを使用します。

---

### CLI ツール（`query.py`）

ターミナルからカラー付きで確認できます。どのディレクトリからでも呼び出せるよう、仮想環境の Python を使ったエイリアスの設定を推奨します。

```bash
# ~/.bashrc に追記（一度だけ実行）
echo "alias router='~/router_reboot_system/router-monitor/.venv/bin/python3 ~/router_reboot_system/router-monitor/query.py'" >> ~/.bashrc
source ~/.bashrc
```

設定後はどこからでも `router` コマンドで操作できます。

```bash
# 全体サマリー（再起動回数・今日の通信安定性）
router
# または: .venv/bin/python3 query.py

# 今日の安定レポート（SQLite 有効時は IPv4/IPv6・DNS・HTTP・インシデントの品質サマリーも表示）
router --today

# 指定日のレポート
router --date 2026-07-01

# 重要イベントのみ表示（品質劣化・復旧・障害・再起動イベントなど、ping_cycle 除外）
router --important --limit 20

# 直近30件のイベントログ（ping_cycle 正常分を除く）
router --events

# 直近50件 ─ ping_cycle も含む全件
router --events 50 --all

# 再起動の全履歴
router --reboots
```

---

### Web ダッシュボード（`dashboard.py`）

ブラウザで視覚的に確認できます。ターミナルで起動してブラウザを開くだけです。

```bash
cd ~/router_reboot_system/router-monitor
.venv/bin/python3 dashboard.py                 # http://localhost:8088 で起動 (ローカル限定・無認証)
DASHBOARD_AUTH_TOKEN="$(openssl rand -hex 24)" .venv/bin/python3 dashboard.py --host 0.0.0.0  # API クライアント向け Bearer 認証（ブラウザ閲覧は下の Basic 認証を使用）
DASHBOARD_BASIC_AUTH="admin:$(openssl rand -base64 24)" .venv/bin/python3 dashboard.py --host 0.0.0.0  # Basic 認証で公開する場合
.venv/bin/python3 dashboard.py --port 9000     # ポートを変更する場合
```

ブラウザで **http://localhost:8088** を開いてください。  
`Ctrl+C` で停止します。

> [!WARNING]
> **セキュリティに関する注意**: デフォルトでは `127.0.0.1`（ローカル環境限定）にバインドされます。`--host 0.0.0.0` などの非ループバックアドレスで起動する場合は、`DASHBOARD_BASIC_AUTH`（`user:pass` 形式）または `DASHBOARD_AUTH_TOKEN`（`Authorization: Bearer`）の設定が必須です（未設定時は起動を拒否します。明示的に `--allow-insecure-no-auth` を指定した場合のみ警告付きで無認証起動します）。いずれの場合もインターネットへ直接公開（ポートフォワーディング等）することは行わないでください。

**表示内容：**
- サマリーカード：監視稼働ステータス（最新 ping・RTT・遅延警告）/ 累計・選択日の再起動回数 / 通信安定性 / 監視回数（日付セレクタによる過去日参照対応）
- 回線品質 & WAN IP カード：ルーター LAN / 外部 IPv4 / 外部 IPv6（RTT・ロス率・ジッター）、ルーター DNS vs 外部 DNS、HTTP 到達性、現在の WAN グローバル IP（IPv4/IPv6）と状態バッジ
- 24 時間ステータスバー：各プローブの直近 24 時間（30 分刻み・48 スロット）を色分け表示（凡例・時間軸・スロット別ツールチップ付き）
- 回線品質推移グラフ（ゼロビルド軽量 SVG）：期間切替（`1h` / `6h` / `24h` / `7d` / `30d`）、① RTT 推移（再起動の縦点線マーカー付き）・② パケットロス率推移・③ DNS & HTTP 応答時間推移、ホバー／タップによる時刻・詳細数値のリアルタイム表示
- イベントログ：日本語ラベル付き直近イベントと Ping RTT（`重要イベント` / `異常ping含む` / `すべて` の 3 段階フィルタ、イベント種別・キーワード検索、表示件数 30〜200 件の切替に対応）
- 再起動履歴・品質インシデント・WAN IP 変更履歴：日本語種別ラベル・重要度色分け付きの一覧（内部スクロール・スマホ幅でのカード表示対応）
- 自動更新：自動リフレッシュ（手動更新・一時停止・非表示タブ時の自動停止に対応）

#### ダッシュボードの常時起動・外部ネットワークからの安全なアクセス（ポート分離構成）

`dashboard.py` は Python 標準ライブラリの平文 HTTP サーバーであるため、ルーターのポート開放で直接公開せず、**Tailscale Serve** や **Cloudflare Tunnel + Cloudflare Access** などの暗号化経路から `127.0.0.1` へ中継する構成を推奨します。

ローカル直アクセスだけパスワード不要にしたい場合は、外部プロキシ（`127.0.0.1` から転送してくる）と混ざらないよう、以下のように **ポートを 2 つに物理分離** します。

| サービス | 待受アドレス | 用途 | 認証・Host 制限 |
|---|---|---|---|
| `router-monitor-dashboard-local` | `127.0.0.1:8088` | ローカルブラウザ直アクセス専用 | 無認証・`localhost` / `127.0.0.1` のみ許可（`.env` / `.dashboard.env` を遮断） |
| `router-monitor-dashboard` | `127.0.0.1:8089` | 外部リバースプロキシ専用（Tailscale / Cloudflare） | `DASHBOARD_BASIC_AUTH` 必須・`DASHBOARD_ALLOWED_HOSTS` で許可ホスト限定（`.env` を遮断） |

> [!WARNING]
> **外部プロキシの転送先は必ず `127.0.0.1:8089`（認証あり）に向けてください。** ローカル専用ポート（`8088`）には絶対に向けないでください。

##### 1. 外部用環境ファイル（`.dashboard.env`）の準備
```bash
cd ~/router_reboot_system/router-monitor
cp .dashboard.env.example .dashboard.env
chmod 600 .dashboard.env
nano .dashboard.env
```

`DASHBOARD_ALLOWED_HOSTS`（カンマ区切りで複数指定可）と `DASHBOARD_BASIC_AUTH`（`user:pass` 形式、強力なランダムパスワード推奨）を設定します。なおテンプレートのダミーパスワード（`change-me-...` 等）のままでは起動時にエラーで拒否されます。
```ini
DASHBOARD_ALLOWED_HOSTS=my-host.tail1234.ts.net,router.example.com
# 例: openssl rand -base64 24 で生成したランダムパスワードへ置き換えてください
DASHBOARD_BASIC_AUTH=admin:<openssl rand -base64 24 の出力>
```

##### 2. systemd サービスの登録・起動
テンプレートから実環境用のユニットを作成し、パスと `User` / `Group` を環境に合わせて編集してから登録します（いずれも `ProtectSystem=strict` による完全読み取り専用・`.env` 遮断のサンドボックス設定済み）。

```bash
cp systemd/router-monitor-dashboard.service.example systemd/router-monitor-dashboard.service
cp systemd/router-monitor-dashboard-local.service.example systemd/router-monitor-dashboard-local.service
# 各ファイルの WorkingDirectory / EnvironmentFile / ExecStart / User / Group / InaccessiblePaths を環境に合わせて編集

sudo cp systemd/router-monitor-dashboard.service /etc/systemd/system/
sudo cp systemd/router-monitor-dashboard-local.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now router-monitor-dashboard router-monitor-dashboard-local
```

起動確認（`8088` が `200`、`8089` が `401` になれば正常）：
```bash
curl -s -o /dev/null -w "8088 (local): %{http_code}\n" http://localhost:8088/api/summary
curl -s -o /dev/null -w "8089 (external): %{http_code}\n" http://localhost:8089/api/summary
```

##### 3. Tailscale Serve で外部公開する（Tailnet 内限定 HTTPS）
Tailscale 管理画面（Admin Console → DNS）で **MagicDNS** と **HTTPS Certificates** を有効にしたうえで実行します。

```bash
sudo tailscale serve --bg 8089
tailscale serve status
```

- Tailscale 接続端末から `https://<ホスト名>.<tailnet>.ts.net` で開けます（Basic 認証あり）。
- **注意**: 全世界公開になる `tailscale funnel` は使用しないでください。
- **トラブルシュート**: スマホ（Android / Chrome 等）で `DNS_PROBE_FINISHED_NXDOMAIN` が出る場合は、Chrome の「セキュア DNS」や Android の「プライベート DNS」が Tailscale の MagicDNS をバイパスしていないか確認してください。

##### 4. Cloudflare Tunnel + Cloudflare Access を併用する（任意）
Tailscale を入れていない端末からも独自ドメイン（例: `router.example.com`）で開きたい場合は、同じ `127.0.0.1:8089` に対して Cloudflare Tunnel を併用できます。

1. **先に Cloudflare Access を作成（必須）**:
   Cloudflare Zero Trust → **Access → アプリケーション → セルフホスト** で対象サブドメイン（1 階層、`router.example.com` のような形式。パス空欄）を登録し、**自分のメールアドレスのみ Allow** のポリシーを関連付け、認証プロバイダー（`One-time PIN` 等）を有効にして保存します。
2. **Cloudflare Tunnel の作成・接続**:
   **ネットワーク → Tunnels** で `cloudflared` トンネルを作成してサーバーへサービス登録し、公開アプリケーション ルートで同じサブドメイン → `HTTP` / `127.0.0.1:8089` を設定します（DNS の CNAME は自動作成されます）。
3. **`.dashboard.env` の反映**:
   `DASHBOARD_ALLOWED_HOSTS` にそのホスト名をカンマ区切りで追記し、`sudo systemctl restart router-monitor-dashboard` を実行します。
4. **公開後の確認**:
   Tailscale OFF のシークレットウィンドウからトップページおよび `/api/summary` を開き、未認証時は Cloudflare Access のログイン画面でブロックされ、Access 通過後にさらに Basic 認証（二重ロック）を求められることを確認してください。

> [!NOTE]
> ルーターやインターネット回線自体がダウンしている間は外部からのトンネルも到達できません。リアルタイムの障害把握は Discord / Misskey 通知を利用し、外部ダッシュボードは平常時の確認や自動復旧後の履歴分析に活用してください。

---

## 公開ステータスの配信（任意）

Cloudflare Workers の公開ステータスページへスナップショットを送る場合、`publish_public_status.py` を常駐させる `--loop` 運用ではなく、**systemd timer から `--once` を定期実行**する構成を推奨します。常駐プロセスを持たないため、アイドル時のメモリを消費しません。

### 1. 環境ファイルの準備

```bash
cp .public-status.env.example .public-status.env
chmod 600 .public-status.env
# PUBLIC_STATUS_PUSH_URL / PUBLIC_STATUS_PUSH_TOKEN を実際の値に変更
```

`PUBLIC_STATUS_PUSH_INTERVAL_SECONDS` と、後述する timer の `OnUnitActiveSec` は**必ず同じ値**にしてください（既定 180 秒）。`check_env.py` は、ローカルに生成済みの timer ユニットがある場合、この不一致を警告します。

### 2. systemd ユニットの作成と有効化

```bash
cp systemd/router-monitor-public-push.service.example systemd/router-monitor-public-push.service
cp systemd/router-monitor-public-push.timer.example systemd/router-monitor-public-push.timer
# 各ファイルの WorkingDirectory / ExecStart / User / Group / InaccessiblePaths を環境に合わせて編集

sudo cp systemd/router-monitor-public-push.service /etc/systemd/system/
sudo cp systemd/router-monitor-public-push.timer /etc/systemd/system/
sudo systemctl daemon-reload

# 旧 --loop サービスから移行する場合
sudo systemctl disable --now router-monitor-public-push.service

sudo systemctl enable --now router-monitor-public-push.timer
```

確認:

```bash
systemctl list-timers | grep public-push
journalctl -u router-monitor-public-push.service -n 50
```

`router-monitor-public-push.service` は oneshot のため、正常終了後は `inactive` になります。異常時は `systemctl status router-monitor-public-push.service` で `Result` を確認してください。

### 3. 手動で 1 回だけ送信する

```bash
sudo systemctl start router-monitor-public-push.service
# または
.venv/bin/python3 publish_public_status.py --config config.yaml --once
```

### 4. 旧 `--loop` 運用へ戻す

timer を停止し、サービス例を `Type=simple` / `--loop` に戻してから有効化してください。

```bash
sudo systemctl disable --now router-monitor-public-push.timer
sudo systemctl enable --now router-monitor-public-push.service
```

> [!NOTE]
> `scripts/deploy.sh public-push` は、timer ユニットがインストールされていれば timer を再起動し、未インストールの旧構成では従来どおり service を再起動します。oneshot の正常終了は `inactive` になるため、deploy 後の確認は timer または `Result=success` で行います。

---

## よくあるエラーと対処法（トラブルシューティング）

### `python3: command not found`

Python がインストールされていません。

- **Ubuntu/Debian**: `sudo apt install python3 python3-pip python3-venv`
- **macOS**: `brew install python3` または [python.org](https://www.python.org/downloads/) からインストール
- **Windows**: [python.org](https://www.python.org/downloads/) からインストーラーをダウンロード

---

### `config error: HA_TOKEN が .env に設定されていません`

`.env` ファイルに `HA_TOKEN` が設定されていません。

```bash
# .env ファイルを開いて確認・編集
nano .env
```

以下のように `=` の右側にトークンを貼り付けてください（スペースなし）：
```
HA_TOKEN=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...（長い文字列）
```

取得方法は [Home Assistant 長期アクセストークンの取得方法](#home-assistant-長期アクセストークンの取得方法) を参照してください。

---

### `config error: 必須の設定キーが不足しています`

`config.yaml` に必要なキーが存在しないか、書式が間違っています。

```bash
# テンプレートと比較する
diff config.yaml config.yaml.example
```

`config.yaml.example` を参考に、不足している項目を追記してください。

---

### `Connection refused` / `Failed to connect` (Home Assistant に接続できない)

`config.yaml` の `home_assistant.base_url` が正しいか確認してください。

```bash
# ブラウザまたは curl で HA に疎通できるか確認
curl http://localhost:8123/api/
```

- URL が `http://` または `https://` で始まっているか
- ポート番号（通常 `8123`）が正しいか
- Home Assistant が起動中か（HA のログを確認）

---

### `entity ... not found (HTTP 404)`

`config.yaml` の `entity_id` が間違っています。

Home Assistant の **開発者ツール → 状態** で正確な `entity_id` を確認してください（[調べ方はこちら](#スマートプラグの-entity_id-の調べ方)）。

---

### `No module named 'yaml'` / `No module named 'dotenv'` 等

依存パッケージがインストールされていません。仮想環境を有効化してからインストールしてください。

```bash
source .venv/bin/activate
pip install -r requirements.txt
```

---

### `Permission denied: 'data/events.jsonl'`

`data/` ディレクトリが存在しないか、書き込み権限がありません。

```bash
mkdir -p data
```

---

### IPv6 非対応環境で `ipv6_only_down` や IPv6 取得エラーが出る

プロバイダやルーターが IPv6 非対応の場合は、`config.yaml` で IPv6 ターゲットを空にして無効化できます：

```yaml
quality_monitor:
  icmp:
    external_v6: []
  wan_ip:
    v6_url: ""
```

---

### ダッシュボードの画面修正（`styles.css` / `app.js`）がブラウザに反映されない

`dashboard.py` は `styles.css` / `app.js` / `index.html` のファイル更新（mtime / サイズ）を検知して自動で再読込します。反映されない場合はブラウザのスーパーリロード（`Ctrl+Shift+R`）を試し、必要に応じてダッシュボードサービスを再起動してください（2 系統構成の場合は両方）：

```bash
sudo systemctl restart router-monitor-dashboard-local.service router-monitor-dashboard.service
```

> [!NOTE]
> `router-monitor-dashboard*.service` は `ProtectSystem=strict`（書き込み不可）で動作するため、SQLite は `-shm` 書き込みを要する WAL モードではなく `journal_mode=DELETE`＋`?mode=ro` で接続しています。手動で SQLite を `WAL` モードへ変更するとダッシュボード側から読み取れなくなるため変更しないでください。

---

## ディレクトリ構成

- `main.py`: プログラムのエントリーポイント。
- `setup.sh`: セットアップを半自動化するスクリプト（初心者向け）。
- `check_env.py`: 起動前に設定の問題を検出するチェックツール（`config.diagnose_config()` を利用）。
- `manual_relay_test.py`: スマートプラグ電源サイクルの実機テストツール（`--dry-run` / 確認プロンプト対応）。
- `publish_public_status.py`: 公開ステータスページ（Cloudflare Workers）へサニタイズ済みスナップショットを定期／単発 PUT 送信する CLI・常駐プッシャー。
- `query.py`: CLIログ照会ツール（カラー・`--json`・`--important`・`--event` 対応）。
- `dashboard.py`: ブラウザで確認できる Web ダッシュボードの HTTP サーバーおよび CLI。
- `pyproject.toml` / `uv.lock`: 依存パッケージ定義およびバージョンロックの Single Source of Truth（`setuptools`・`[project.scripts]`・`pytest` / `ruff` / `mypy` 設定含む）。
- `requirements.txt` / `requirements-dev.txt`: `setup.sh` および `pip` 互換用の実行用・開発用依存パッケージ定義。
- `config.yaml` / `.env` / `.dashboard.env` / `.public-status.env`: 設定ファイル（`.dashboard.env` は外部ダッシュボード常駐用、`.public-status.env` は公開ステータス配信用。テンプレートは `.dashboard.env.example` / `.public-status.env.example`、権限 `600`）。
- `scripts/deploy.sh`: テスト・構文チェック・診断ゲート付き安全デプロイスクリプト（`dashboard` / `monitor` / `public-push` / `all`、`--dry-run` 対応）。
- `scripts/disable_bt_autosuspend.sh`: Bluetooth USB アダプタの自動サスペンド無効化用 udev 設定スクリプト（Linux 向け）。
- `systemd/router-monitor.service.example`: 監視本体用 systemd サービスファイルのテンプレート。
- `systemd/router-monitor-dashboard.service.example`: 外部プロキシ専用 Web ダッシュボード（`127.0.0.1:8089`・認証必須）用 systemd テンプレート。
- `systemd/router-monitor-dashboard-local.service.example`: ローカル直アクセス専用 Web ダッシュボード（`127.0.0.1:8088`・無認証）用 systemd テンプレート。
- `systemd/router-monitor-public-push.service.example`: 公開ステータス送信用 oneshot サービス（`--once`）の systemd テンプレート（任意）。
- `systemd/router-monitor-public-push.timer.example`: 公開ステータス送信を定期実行する systemd timer テンプレート（任意）。
- `systemd/sudoers-router-monitor.example`: `scripts/deploy.sh` 用の最小権限 sudoers テンプレート。
- `public-status-worker/`: Cloudflare Workers 上の読み取り専用公開ステータスページ（TypeScript / Workers KV / `public/app.js` / Vitest テスト）。
- `router_monitor/`: アプリケーションのコアロジック。
  - `env.py`: `PROJECT_ROOT` および `.env` ファイル読み込み（下位基盤モジュール）。
  - `types.py`: 共通コールバック・プロトコル型エイリアス定義。
  - `config.py`: 設定ファイルの読み込み・バリデーション・構造化診断 API（`diagnose_config()`）。
  - `checkers.py`: Ping（並列実行・RTT計測含む）、ARP、NICリンクおよび Bluetooth 状態チェック。
  - `scheduler.py`: 監視周期を妨げないマルチ間隔タスクスケジューラ（`TaskScheduler`）。
  - `probes/`: 回線品質プローブ群（`icmp.py`, `dns.py`, `http.py`, `wan_ip.py`, `types.py`）。
  - `quality/`: 品質評価・相関エンジン（`evaluator.py`, `signals.py`）。
  - `storage/`: SQLite ストレージ基盤（`sqlite_store.py`）および JSONL 移行 CLI（`migrate_jsonl.py`）。
  - `events.py`: イベント種別・日本語ラベル・再起動理由のメタデータ定義。
  - `cli_utils.py`: CLI共通の引数・カラー・表示幅ヘルパー。
  - `logging_utils.py`: JSON Lines ログ出力（`state_events.jsonl` 併記対応）・ローテーション・逆順読み込み。
  - `stats.py`: JSON Lines / SQLite からの日次レポート・安定性評価・品質統計・再起動統計の算出。
  - `dashboard_service.py`: Web ダッシュボードの集計・品質 API・LRU キャッシュ・ETag 生成を担う読み取り専用サービス層。
  - `public_snapshot.py`: 公開ステータスページ向けのサニタイズ済みスナップショット生成・ホワイトリスト／RFC1918 IP 除外検証モジュール。
  - `state_machines/`: 障害検知や再起動のステートマシン（`router_sm.py`, `upstream_sm.py`）および通知文面プレゼンタ（`presenter.py`）。
  - `relay/`: Home Assistant API 経由のスマートプラグ制御（`Relay` Protocol / `RelayController`）。
  - `notify/`: Discord/Misskey への通知送信・夜間抑制・オフライン保留再送処理。
  - `web/`: Web ダッシュボードの静的アセット（`index.html`, `styles.css`, `app.js`）。
- `data/`: `monitor.db`（SQLite）および `events.jsonl` / `state_events.jsonl` / `reboots.jsonl` などのログデータが保存されます。
- `tests/`: ユニットテスト群（共通フィクスチャ・環境変数隔離は `tests/conftest.py` に集約）。

### 運用上の設計仕様・既知の制約

- **通知保留キューの保持範囲**: 夜間抑制中や外部回線断時に一時保留される通知（`Notifier` 内の保留キュー）はプロセス内メモリのみで保持されます。監視プロセスの再起動・クラッシュ時には保留中の未送信通知は破棄されます。
- **品質スケジューラの実行タイミング**: DNS / HTTP / WAN IP プローブは監視サイクル内で同期実行されます。ICMP 監視周期の厳密な固定間隔よりシンプルさと安定性を優先しているため、外部プローブがタイムアウトまで遅延したサイクルではその分だけ監視間隔が伸びることがあります。
- **SQLite 読み取り専用アクセスとクラッシュ復旧**: ダッシュボードおよび公開ステータスプッシャーは `ProtectSystem=strict` と整合させるため SQLite を `?mode=ro`（`journal_mode=DELETE`）で開きます。監視本体が異常終了してホットジャーナルが残った直後は、`Restart=always`（既定 10 秒）で監視本体が再起動してジャーナルを回収するまでの短時間、ダッシュボードの DB 参照 API が一時的に `503` または品質データ未取得になる場合があります。
- **日次レポートの起動時補完範囲**: 0 時跨ぎの再起動時などに未送信の日次レポートを補完する対象は **前日分（1 日分）のみ** です。2 日以上にわたって監視サービスが停止していた期間は自動補完対象外です。
- **ローカル無認証ダッシュボード（`127.0.0.1:8088`）の境界注意**: `router-monitor-dashboard-local.service` は同一ホスト内からの閲覧専用です。マルチユーザー環境や `--network=host` で動作する他コンテナ（Home Assistant アドオン等）が同居する場合は、ローカルポートを無効化して認証必須の `8089`（`router-monitor-dashboard.service`）へ一本化してください。
- **Home Assistant 長期アクセストークンの権限分離**: HA の長期アクセストークンは発行ユーザーの権限を継承します。専用の非管理者ユーザーを作成し、必要最小限の権限で発行することを推奨します（また LAN 外・共有ネットワーク経由では `https://` を使用してください）。

### 安全デプロイ（`scripts/deploy.sh`）

変更後にテスト・JS 構文チェック・`check_env.py` の検証ゲートを通過した場合のみ systemd サービスを再起動できます（`systemd/sudoers-router-monitor.example` を設定すると非対話で再起動可能です）。

```bash
# 検証ゲートのみ実行（サービス再起動なし）
bash scripts/deploy.sh --dry-run dashboard
bash scripts/deploy.sh --dry-run public-push
bash scripts/deploy.sh --dry-run all

# 本番再起動（対象: dashboard / monitor / public-push / all、既定: dashboard）
bash scripts/deploy.sh dashboard
bash scripts/deploy.sh public-push
bash scripts/deploy.sh all
```

`all` 指定時は、`router-monitor-public-push.timer`（旧構成では `.service`）が有効化または稼働中の環境でのみ再起動対象に含めます。`public-push` 単体指定でも、timer がインストール済みなら timer を再起動し、未インストールなら従来の service を再起動します。

### テスト・静的チェック実行方法

`uv` を使う場合（推奨）：

```bash
uv sync --extra dev
uv run pytest -v
uv run ruff check .
uv run mypy .
node --check router_monitor/web/app.js
node --check public-status-worker/public/app.js
```

`pip` を使う場合：

```bash
source .venv/bin/activate
pip install -r requirements-dev.txt
python3 -m pytest -v
```

`public-status-worker/` の型チェック・テスト：

```bash
cd public-status-worker
npm ci
npm run typecheck
npm test
```
