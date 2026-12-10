# テスト環境（staging）の使い方

本番の予約サイト（`geaspec.com`）や本番データ・Discord サーバーに影響を与えずに、
予約・1 時間の利用フロー・写真（スクリーンショット zip）・キャンセル・テストのチェックリスト・管理画面を一通り確認するためのガイドです。

---

## 1. 本番環境とテスト環境の違い

| 項目 | 本番環境 (`APP_ENV=production`) | テスト環境 (`APP_ENV=staging`) |
| --- | --- | --- |
| 画面最上部の帯 | なし（実験バーのみ） | **赤色の「テスト環境」の帯を常時表示**＋タブ名に `[テスト環境]` |
| ポート | `8000` | `8001`（既定） |
| データの保存先 | 本番サーバー `~/GeaspecSite` / Windows `%LocalAppData%\GeaspecSite` | 手元 `server/staging_data/` / 本番サーバー `~/GeaspecSite-staging` |
| データベース | SQLite (`geaspec.db` + `tester_bot.db`) | テスト専用の SQLite（本番とは完全分離） |
| お知らせメール (SMTP) | 設定があれば送信 | **自動で抑止**（`SMTP_USER` が入っていても外部送信しない） |
| Discord ボット | トークンがあれば起動 | **自動で起動しない**（本番チャンネルへの誤投稿を防止） |
| 決済 (Stripe / PayPal) | 設定した手段を使用 | **自動で `fake` に固定**（本番キー `sk_live_` / `PAYPAL_ENV=live` があれば起動を拒否） |
| Tailscale VPN API | `VPN_MODE=tailscale` なら API 呼び出し | **自動で抑止**（`ManualVpn` にフォールバック） |
| 検索エンジン | 案内ページのみ公開 | **すべて拒否**（`noindex, nofollow` / `robots.txt` で `Disallow: /`） |

> **補足：`nixos/` フォルダとの関係**
> リポジトリの `nixos/` は予約サイトのサーバーではなく、**貸し手 PC 用の OS（Geaspec OS 試作）** の設定です。
> 予約サイトの本番サーバー自体は `server/deploy/setup-linux.sh` によって Ubuntu サーバー上の systemd サービス（`geaspec-site.service`）として動いています。

> **人に試してもらうとき（pilot）**：既定の `VR_ONLY=1`（トップを Geaspec VR に・AI/Studio を隠す・先行登録は小さく）と
> `staging.py --reset --pilot`（ランダムなパスワードのアカウント・コワーキングの PC・今日〜明後日の枠）を使います。
> 手順は [docs/pilot/README.md](pilot/README.md)。

---

## 2. 手元の PC で 1 コマンドで起動する

### 準備（初回だけ）

```bash
cd server
pip install -r requirements-dev.txt
```

必要なら、リポジトリ直下のサンプル設定ファイルをコピーします（コピーしなくても既定値でそのまま動きます）。

```bash
cp .env.staging.example .env.staging
```

> `.env.staging` は `.gitignore` に入っているためコミットされません。本番の秘密鍵・パスワード・Discord トークンは入れないでください。

### 起動（1 コマンド）

リポジトリ直下から実行します：

```bash
python server/staging.py
```

- 初回起動時は自動でテスト用データ（借り手・貸し手・PC・予約）が投入されます。
- ブラウザで **`http://localhost:8001`** を開くと、画面の一番上に赤い **「テスト環境」** の帯が表示されます。
- データを毎回まっさらにして起動したい場合：

```bash
python server/staging.py --reset
```

---

## 3. テスト用データの初期化（1 コマンドで入れ直す）

テストで予約を進めたり消したりしたあと、いつでも 1 コマンドで初期状態に戻せます。

```bash
python server/seed_staging.py
# または
python server/staging.py reset
```

※ Windows でサーバーを起動したまま初期化すると SQLite ファイルが使用中エラーになるため、サーバーを `Ctrl+C` で止めてから実行してください。

### 初期化で作られるアカウントと PC

| 役割 | メールアドレス | パスワード | Meta ユーザー名 |
| --- | --- | --- | --- |
| 運営（管理画面） | `admin@staging.geaspec.local` | `staging-admin-pass` | `staging_admin` |
| 貸し手 A | `lender1@staging.geaspec.local` | `staging-pass-123` | `staging_lender1` |
| 貸し手 B | `lender2@staging.geaspec.local` | `staging-pass-123` | `staging_lender2` |
| 借り手 1 | `borrower1@staging.geaspec.local` | `staging-pass-123` | `staging_borrower1` |
| 借り手 2 | `borrower2@staging.geaspec.local` | `staging-pass-123` | `staging_borrower2` |

| PC 名 | 状態 | Agent トークン | 用途 |
| --- | --- | --- | --- |
| `テストPC-1 (RTX 4070)` | 承認済み・オンライン | `pcvr_staging_host_1` | 予約・シミュレーターの通常確認 |
| `テストPC-2 (RTX 4090 / オフライン)` | 承認済み・オフライン | `pcvr_staging_host_2` | オフライン PC・期限切れの確認 |
| `テストPC-3 (承認待ち)` | 承認待ち (`pending`) | `pcvr_staging_host_3` | 管理画面での承認操作の確認 |

あわせて次の初期予約が入ります：

1. **まもなく開始する予約**（PC-1・借り手 1・`confirmed`）：シミュレーターを起動するとすぐ拾えます
2. **今後の予約**（PC-1・借り手 2・`confirmed`）：キャンセルやカレンダー表示の確認用
3. **終了済みの予約**（PC-1・借り手 1・`completed`）：サンプル写真 zip（PNG 2 枚）付きで、ダウンロード確認用

---

## 4. 偽の貸し手 PC（Agent シミュレーター）の動かし方

本物のゲーミング PC がなくても、`agent/simulator.py`（Python 標準ライブラリのみで動作）で Agent API の一連の流れを再現できます。

別のターミナルを開いて実行します（テスト環境が `http://localhost:8001` で動いている前提）。

### A. 通常フロー（オンライン：ポーリング → 開始 → 利用中 → 写真 zip → 片づけ報告）

```bash
python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_1 --scenario online --once
```

- 既定では利用中の待ち時間を 5 秒（`--session-seconds 5`）に短縮して、すぐ写真 zip 送信と終了報告まで進みます。
- 実際の残り時間どおり待ちたい場合は `--realtime` を付けます。
- 動かし続けたい場合は `--once` を外します。
- 片づけエラー（`clean=false`）の管理画面表示を試すには `--dirty-cleanup` を付けます。

### B. 途中で落ちて再起動（`crash-restart`）

```bash
python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_1 --scenario crash-restart --once
```

- 開始報告（`/started`）を送った直後に異常終了を模擬し、3 秒後に再起動して再ポーリングします。
- 終了時刻前なら `resume=true` で再開、終了時刻を過ぎていれば `action="cleanup"` で後片付けと報告を行います。

### C. キャンセル／「いま終わる」の検知（`cancel`）

```bash
python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_1 --scenario cancel --once
```

- 開始後、1 秒ごとにサーバーの予約状態を確認して待ちます。
- その間に、ブラウザで管理画面から「キャンセル」または借り手の予約ページから「いま終わる（PC を返す）」を押すと、シミュレーターが検知して写真送信・終了報告を行います。

### D. オフライン（`offline`）

```bash
python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_2 --scenario offline --offline-seconds 10 --reconnect
```

- 指定秒数のあいだポーリングしないことで PC オフラインを再現します。`--reconnect` を付けると終了後に 1 回だけ復帰ポーリングし、開始できなかった予約が「期限切れ」になることを確認できます。

---

## 5. 本番サーバーに 2 つ目のテスト環境サービスを追加する手順（杉井さん向け）

本番サーバー（Google Cloud VM などの Ubuntu サーバー）に、**本番（port 8000 / `geaspec-site.service` / `~/GeaspecSite`）を一切触らずに** 2 つ目のサービス（port 8001 / `geaspec-staging.service` / `~/GeaspecSite-staging`）を追加できます。

### 手順 1: サーバーへ SSH してセットアップを実行

```bash
curl -fsSLO https://raw.githubusercontent.com/lihitothird-alt/Geaspec/main/server/deploy/setup-staging-linux.sh
bash setup-staging-linux.sh main https://staging.geaspec.com
```

- 第 1 引数：確認したいブランチ名またはタグ名（例：`main` や PR のブランチ名）
- 第 2 引数：公開予定の URL（Tailscale の 8443 番で公開する場合は `https://lg.<tailnet>.ts.net:8443`）
- 初回実行時に `~/GeaspecSite-staging/.env.staging` が作られ、ランダムな合言葉（`SITE_PASSWORD`）と秘密鍵（`SECRET_KEY`）が自動生成されます。
- `geaspec-staging.service` が起動します（`geaspec-site.service` と `geaspec-update.timer` は触れません）。

動作確認：

```bash
systemctl status geaspec-staging
curl -fsS http://127.0.0.1:8001/healthz
```

### 手順 2: 公開方法を選ぶ（本番の 443 番や `geaspec.com` を壊さない方法）

#### 方法 A（おすすめ）：Tailscale Serve（自分の Tailnet 内だけから開ける）

部外者からは開けず、杉井さんの PC・スマホ・Quest（Tailscale ログイン済み）からだけ `https://<サーバー名>.<tailnet>.ts.net:8443` で開けます。

```bash
tailscale serve --bg --https=8443 http://127.0.0.1:8001
```

止める場合：

```bash
tailscale serve --https=8443 off
```

#### 方法 B：Tailscale Funnel（外部テスターにも一時的に見せる場合・ポート 8443）

本番の 443 番とは別ポート（8443）で公開します。**必ず `SITE_PASSWORD` を設定したままにしてください。**

```bash
tailscale funnel --bg --https=8443 http://127.0.0.1:8001
```

#### 方法 C：Cloudflare Tunnel で `staging.geaspec.com` を公開する

本番の `~/GeaspecSite/cloudflared/config.yml` はそのままでも、テスト専用の別トンネル（`geaspec-site-staging`）を作るか、既存トンネルに `staging.geaspec.com` を 1 行足せます。安全のため**別トンネル**をおすすめします：

1. 本番で使っている `~/GeaspecSite/cloudflared/cert.pem` をテスト用にコピーする（再ログイン不要）：
   ```bash
   mkdir -p ~/GeaspecSite-staging/cloudflared
   cp ~/GeaspecSite/cloudflared/cert.pem ~/GeaspecSite-staging/cloudflared/cert.pem
   ```
2. テスト専用トンネルを作成して DNS を向ける：
   ```bash
   CF=~/GeaspecSite/cloudflared/cloudflared
   $CF tunnel --origincert ~/GeaspecSite-staging/cloudflared/cert.pem create \
     --credentials-file ~/GeaspecSite-staging/cloudflared/tunnel.json geaspec-site-staging
   TID=$(python3 -c 'import json; print(json.load(open("/home/'"$USER"'/GeaspecSite-staging/cloudflared/tunnel.json"))["TunnelID"])')
   $CF tunnel --origincert ~/GeaspecSite-staging/cloudflared/cert.pem route dns --overwrite-dns "$TID" staging.geaspec.com
   ```
3. `~/GeaspecSite-staging/cloudflared/config.yml` を作成：
   ```yaml
   tunnel: <上の TID>
   credentials-file: /home/<ユーザー名>/GeaspecSite-staging/cloudflared/tunnel.json
   ingress:
     - hostname: staging.geaspec.com
       service: http://127.0.0.1:8001
     - service: http_status:404
   ```
4. 起動テスト（常駐化するなら `geaspec-staging-tunnel.service` を作成）：
   ```bash
   $CF tunnel --no-autoupdate --config ~/GeaspecSite-staging/cloudflared/config.yml run
   ```

### サーバー上のテストデータを入れ直すとき

```bash
sudo systemctl stop geaspec-staging
(set -a; source ~/GeaspecSite-staging/.env.staging; set +a; cd /opt/geaspec-staging/src/server && /opt/geaspec-staging/venv/bin/python seed_staging.py)
sudo systemctl start geaspec-staging
```

### テスト環境を止める／消すとき

```bash
sudo systemctl disable --now geaspec-staging
# 完全に消す場合（本番の /opt/geaspec と ~/GeaspecSite は残る）:
# sudo rm -f /etc/systemd/system/geaspec-staging.service && sudo systemctl daemon-reload
# rm -rf /opt/geaspec-staging ~/GeaspecSite-staging
```

---

## 6. 本番に反映する前の確認の順番

新しい変更を `main` にマージ・本番反映する前に、次の順番で確認します。

1. **自動テストを通す**
   ```bash
   cd server && python -m pytest
   cd ../agent && python -m unittest discover -s tests
   ```
2. **テスト環境のデータを初期化して起動する**
   ```bash
   python server/staging.py --reset
   ```
3. **「テスト環境」の安全表示を確認する**
   - `http://localhost:8001` を開き、画面最上部に赤い「テスト環境」の帯とタブの `[テスト環境]` が出ていること
   - 外部メール・Discord 通知が飛ばないこと（コンソールログに `[staging] 外部メール送信を抑止しました` と出る）
4. **予約 → 開始 → 利用中 → 終了 → 写真 DL の通し確認（シミュレーター）**
   - 借り手（`borrower1`）で空き枠から予約する（`FREE_MODE=1`・1 時間枠で 5 分前終了の表示になっていること）
   - `python agent/simulator.py --server http://localhost:8001 --token pcvr_staging_host_1 --scenario online --once` を動かす
   - 予約ページが `予約確定` → `利用中` → `終了` に変わり、スクリーンショット zip をダウンロードできること
   - 管理画面（`admin@staging.geaspec.local` → `/admin`）で片づけレポート（`clean: true`）と枚数が見えること
5. **異常系・キャンセル・チェックリストの確認**
   - `crash-restart` シナリオで途中再起動しても再開または片づけ完了できること
   - `cancel` シナリオで運営キャンセル／借り手の「いま終わる」が効くこと
   - 予約ページの「テストのチェックリスト」（開始 → ワールドに入れた → FPS/Ping/遅れ＋アンケート送信）が最後まで進むこと
   - `SIMPLE_MODE=1` のときフォロー・貸し手紹介ページ・アプリ案内が隠れていること
6. **本番へ反映する**
   - すべて通ったら PR を `main` にマージし、新しいリリースタグ（`agent-v*`）を出す（本番の `geaspec-update.timer` が予約のない時間に自動更新します）。
