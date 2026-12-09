# 実際に人が試すテスト（pilot）― 杉井さん向け

テスト環境（`APP_ENV=staging`）を、本番とぶつからない別の URL で外に公開し、
杉井さん（今夜）と大学の友だち（12/9）に試してもらうための手順です。

- [貸し手 PC（コワーキング）の準備](lender-pc-coworking.md)
- [友だち向けの手順書（1 ページ）](friends-guide.md)
- [今日のテスト：ワークフローのストーリー](tester-story.md)
- [今日のテスト：借り手役向けの手順書（Tailscale 共有版・1 ページ）](tester-guide-tailscale.md)
- [今日のテスト：杉井さん向けの当日チェックリスト](owner-checklist-today.md)

## 本番とテスト環境のちがい（この PC で両方動かすとき）

| | 本番 | テスト環境 |
| --- | --- | --- |
| ポート | 8000 | **8001** |
| データ | `%LocalAppData%\GeaspecSite` | **`%USERPROFILE%\GeaspecSite-staging`** |
| 公開 | Tailscale Funnel の 443 番（`https://<PC名>.<tailnet>.ts.net`）／Cloudflare（geaspec.com） | Tailscale Funnel の **8443 番**（`https://<PC名>.<tailnet>.ts.net:8443`） |
| 見た目 | いつもどおり | `VR_ONLY=1`：トップが Geaspec VR（予約が主役）、AI・Studio を隠す、先行登録は下に小さく。上に小さく「テスト環境」の帯 |
| メール・Discord・決済 | 設定どおり | すべて止まる（決済は fake） |
| 合言葉 | 設定どおり | **必須**（`SITE_PASSWORD`） |

本番のプロセス・443 番の Funnel・Cloudflare のトンネル・本番のデータには触りません。

## テスト環境を公開する（この PC で、10 分）

PowerShell で。`<…>` は自分の値に置きかえます。

```powershell
# 1. テスト環境専用のコード置き場と Python（本番のフォルダとは別）
git -C <Geaspec のリポジトリ> worktree add $HOME\GeaspecStaging-src origin/main --detach   # 2 回目からは: git -C $HOME\GeaspecStaging-src pull はせず、checkout --detach origin/main
python -m venv $HOME\GeaspecStaging-venv
& $HOME\GeaspecStaging-venv\Scripts\pip install -r $HOME\GeaspecStaging-src\server\requirements.txt

# 2. 設定（このウィンドウだけに効く）
$env:APP_ENV = "staging"
$env:PORT = "8001"
$env:BASE_URL = "https://<PC名>.<tailnet>.ts.net:8443"
$env:SITE_PASSWORD = "<友だちに伝える合言葉>"
$env:ADMIN_EMAILS = "sugii@test.geaspec.local"
$env:VR_ONLY = "1"
$env:DATABASE_URL = "sqlite:///$($HOME -replace '\\','/')/GeaspecSite-staging/geaspec.db"
$env:MEDIA_DIR = "$HOME\GeaspecSite-staging\media"
$env:TESTER_DB = "$HOME\GeaspecSite-staging\tester_bot.db"
$env:GEASPEC_DATA_DIR = "$HOME\GeaspecSite-staging"

# 3. 初回だけ：テスト用データ（杉井さん・友だち 5 人・コワーキングの PC・今日〜明後日の枠）を作って起動
& $HOME\GeaspecStaging-venv\Scripts\python $HOME\GeaspecStaging-src\server\staging.py --reset --pilot
#    2 回目からは --reset --pilot を付けない（付けるとデータとパスワードが作り直しになる）

# 4. 別のウィンドウで：8443 番だけをテスト環境に向けて公開（443 番の本番はそのまま）
tailscale funnel --bg --https=8443 http://127.0.0.1:8001
tailscale funnel status    # 443 → 8000（本番）と 8443 → 8001（テスト）の 2 つが出れば OK
```

- アカウントのパスワードと貸し手 PC の **接続コード** は `%USERPROFILE%\GeaspecSite-staging\pilot_credentials.txt` に出ます。**人に見せない**（友だちには自分の行だけ送る）。
- 止めるとき：テスト環境のウィンドウで `Ctrl+C`、公開は `tailscale funnel --https=8443 off`（443 番は消えません）。
- この PC がスリープ・シャットダウンするとテスト環境も止まります。12/9 のテストが終わるまで電源を入れたままに。
- **自動で起動し直す**（ログイン時・再起動のあと・Orca やターミナルを閉じたあと）には、下の「[テスト環境の自動起動](#テスト環境の自動起動)」を設定します。

## テスト環境の自動起動

Orca のターミナルから `start-staging.ps1` を動かしていると、Orca を再起動したときにテスト環境も止まり、
Funnel の 8443 番が **502** になります（2026-12-07 に起きたこと）。タスク スケジューラに登録すると、Orca と関係なく動き続けます。

**設定するのは杉井さんの OK が出てから**です。本番（8000 番・`%LocalAppData%\GeaspecSite`・443 番の Funnel）には触りません。

| ファイル（`server/deploy/windows/`） | すること |
| --- | --- |
| `install-staging-autostart.ps1` | タスク「Geaspec Staging (8001)」を登録する。ログインしたとき＋5 分ごとに見張り役を起動（二重には起動しない） |
| `run-staging-watchdog.ps1` | 見張り役。8001 番で誰も待ち受けていなければ `start-staging.ps1` を起動し、止まったら 15 秒後に起動し直す。ログは `%USERPROFILE%\GeaspecSite-staging\autostart.log` |
| `uninstall-staging-autostart.ps1` | 登録を消し、見張り役とテスト環境のサーバー（`staging.py`）を止め、写した見張り役も消す（`-KeepServerRunning` でサーバーは残す。管理者の PowerShell で） |

```powershell
# lg で、テスト環境を動かしているユーザーのまま「管理者として実行」した PowerShell を開き、このリポジトリ（main にマージしたあとのもの）のフォルダで
# いま Orca などで手で動かしているテスト環境は、Ctrl+C で止めておく（動いたままでも二重には起動しない）
.\server\deploy\windows\install-staging-autostart.ps1              # ログインしたら起動（登録には管理者の権限がいる）
#   ログイン前（パソコンの起動直後）から動かしたいときは -AtStartup を付ける
# 確かめる
Get-ScheduledTask -TaskName "Geaspec Staging (8001)" | Get-ScheduledTaskInfo   # LastTaskResult が 267009（実行中）なら OK
Get-Content $HOME\GeaspecSite-staging\autostart.log -Tail 20
tailscale funnel status    # 443 → 8000（本番）と 8443 → 8001（テスト）。--bg で設定した公開は再起動後も残る
```

- 確かめ方：Orca を閉じる → 1 分後にスマホの 4G から `https://<PC名>.<tailnet>.ts.net:8443` が開ける。パソコンを再起動してログイン → 数分後に開ける。
- 元に戻す：`.\server\deploy\windows\uninstall-staging-autostart.ps1`。手で起動するときは、これまでどおり `start-staging.ps1`。
- 見張り役は `%USERPROFILE%\GeaspecSite-staging\` に写してから登録するので、リポジトリで別のブランチに切り替えても自動起動は壊れません。
- `start-staging.ps1` の中身（合言葉など）はスクリプトに書き込みません。これまでの `start-staging.ps1` をそのまま呼びます。
- 予約枠は「今日の残り〜明後日の 10〜24 時」に 1 時間ずつ作られます。足りなければ管理画面（`/admin`）の「スケジュール」で足せます。

## 今夜の順番（目安）

| 時刻 | やること |
| --- | --- |
| 〜18:30 | この PC でテスト環境が動いていて URL が開けることを確かめる（スマホの 4G から URL → 合言葉 → `sugii@test.geaspec.local` でログイン） |
| 18:30〜19:30 | コワーキングで [貸し手 PC の準備](lender-pc-coworking.md) の 0〜3 |
| 19:30〜20:00 | 管理画面で「コワーキングの PC」がオンライン。自分の Meta ユーザー名を「アカウント」に入れ、20 時か 21 時の枠を予約 |
| 20:00〜 | 予約の時間に、**家（またはテザリング）の Quest** から Virtual Desktop → VRChat にログイン → チェックリスト。直接つながらなければ Tailscale 経由に切りかえ（手順 4） |
| 寝る前 | 友だちに [友だち向けの手順書](friends-guide.md) と URL・合言葉・各自のアカウントを送り、Meta ユーザー名を返してもらう |
| 12/8 | 友だちの Meta ユーザー名を貸し手 PC の VD Streamer に追加（リモートでできないので、コワーキングに寄ったとき） |

## 本番に影響しないことの確認

- テスト環境の起動は `APP_ENV=production` では拒否され、データ置き場が本番のフォルダ（`GeaspecSite`）だと止まります。
- `tailscale funnel --https=8443` は 8443 番の設定だけを足します。`tailscale funnel status` で 443 番が `http://127.0.0.1:8000` のままか確かめてください。
- `VR_ONLY` の既定はオフなので、本番の画面は変わりません。
