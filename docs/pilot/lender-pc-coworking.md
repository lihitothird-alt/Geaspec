# 貸し手 PC（コワーキングスペースの PC）の準備

今夜、杉井さんがコワーキングスペースに置く Windows の PC を、テスト環境の「貸し手の PC」にする手順です。
所要時間の目安：**40〜60 分**（ダウンロードの速さしだい）。

> **使わない PC**：`home-pc`（大学から借りている PC）は、貸し手の PC にも実験の相手にもしません。
> Tailscale の共有アカウントにも入れないでください。

用意するもの：テスト環境の URL と合言葉、`pilot_credentials.txt` の **接続コード**（`geaspec1:` で始まる文字列）、
杉井さんと友だちの **Meta ユーザー名**の一覧、共有の Tailscale アカウント、Steam のアカウント（VRChat を入れる用）。

---

## 0. Windows の準備（10 分）

1. 電源の設定：**スリープしない**・画面オフは可。コンセントにつないだまま。
2. **貸し出し専用の Windows ユーザー**（ローカルアカウント・OneDrive とつながない）を作り、そのユーザーでサインイン。
   以下はすべてそのユーザーで行います。
3. Windows Update を済ませておく（テスト中に再起動しないように「更新を一時停止」）。
4. ネットは **有線 LAN がいちばん**。無ければ 5GHz の Wi-Fi。

## 1. Steam と VRChat（10〜20 分）

1. Steam を入れてログイン → **SteamVR** と **VRChat** をインストール。
2. VRChat を 1 回起動して、立ち上がることだけ確かめて閉じる（**自分の VRChat ではログインしない**。ログインしたらログアウト）。

## 2. Virtual Desktop Streamer（10 分）

1. https://www.vrdesktop.net/ から **Virtual Desktop Streamer** を入れて起動。
2. 「**Oculus/Meta Username(s)**」に、杉井さんと友だちの Meta ユーザー名を入れて **SAVE**。
   - 複数の人はカンマ区切りで入れられます（入らないときは、その日に遊ぶ人の名前に入れ替える）。
   - 名前は 1 文字でも違うとつながりません。友だちには事前に送ってもらう（[友だち向けの手順書](friends-guide.md)）。
3. **Options → 「Allow remote connections」をオン**（インターネット越しにつなぐ設定）。
4. Windows の「ファイアウォールでの許可」を聞かれたら、**プライベートとパブリックの両方**を許可。
5. 自分の Quest（杉井さん）で Virtual Desktop を開き、この PC が一覧に出て映ることを確かめる。

## 3. Geaspec Agent（貸し出しアプリ）（10 分）

1. GitHub の Releases から `GeaspecAgent-Setup-x.y.z.exe`（最新）を入れる。アプリが開く。
2. ログイン画面では**ログインせず**、下の「**詳しい設定**」を押す → トークンの欄に `pilot_credentials.txt` の
   **接続コード**（`geaspec1:...`）をまるごと貼って「保存」。
   - 接続コードの中に **テスト環境の URL** が入っているので、本番（geaspec.com）にはつながりません。
   - うまくいかないときは、いったんアプリを閉じて、`%LocalAppData%\GeaspecAgent\config.json` を次の 1 行にしてから開き直す：
     ```json
     {"server": "https://<テスト環境の URL>", "token": "<pilot_credentials.txt のトークン>"}
     ```
3. 「貸し出し専用ユーザー」の確認にチェック → はじめる。
4. 「貸し出しの準備」のチェックリストが全部 ✓ になるまで、出てくる案内どおりに直す。
5. 管理画面（テスト環境の `/admin`、杉井さんのアカウント）で「コワーキングの PC」が **オンライン** になっていれば OK。

## 4. つながり方を確かめる（10 分）

コワーキングの Wi-Fi は、**ポート開放や UPnP ができないことが多い**ので、
Virtual Desktop の「インターネット越しの直接接続」（Allow remote connections）が**使えない可能性**があります。
今夜、**家の回線の Quest**（またはスマホのテザリングにつないだ Quest）からつないで確かめてください。

| 結果 | 当日の道 |
| --- | --- |
| 家の回線の Quest から一覧に出て映る | そのまま（借り手は VPN オフで Virtual Desktop を開くだけ） |
| 一覧に出ない／`unreachable` などで映らない | 下の **Tailscale 経由** に切りかえ |

### Tailscale 経由（直接接続が使えないとき）

1. この PC に Tailscale を入れ、**共有のテスト用アカウント**でログイン。マシン名は `lender-pc` にしておくと分かりやすい。
2. 借り手側は、どちらか：
   - **A. Quest に Tailscale を入れる**（同じ共有アカウントでログインしてオン）。Virtual Desktop で PC が見えるか確かめる。
   - **B. 借り手 PC 経由**：Quest を USB で借り手のノート PC につなぎ、ノート PC の Tailscale を通す実験キット
     `experiments/vd-wired-bridge/`（PR #55）を使う。手順の「貸し手の PC」がこの PC です。
3. 管理画面で「コワーキングの PC」の **接続先（VPN アドレス）** に、この PC の Tailscale のアドレス（`100.x.x.x`）を入れる。
   予約ページの案内が「Quest の Tailscale をオンにする」＋接続先の表示に変わります。

> **Tailscale をアカウント共有で使うときの注意**：共有アカウントでログインした人には、同じ tailnet の**全部の端末が見えます**。
> テスト用の tailnet には**貸し手の PC（と、テストに使う Quest）だけ**を入れ、本番のサーバーや自分の PC・`home-pc` は入れない。
> テストが終わったら、管理画面（https://login.tailscale.com/admin/machines）で**端末を外し**、パスワードを変えてください。

## 5. 帰る前のチェック

- [ ] スリープしない設定・電源つないだまま
- [ ] 貸し出し専用ユーザーでサインインしたまま（ロック画面でも可）
- [ ] Agent が「待機中」、管理画面でオンライン
- [ ] Virtual Desktop Streamer が起動していて、ユーザー名が全員ぶん入っている
- [ ] 自分の Quest から 1 回つながった（または Tailscale 経由に切りかえ済み）
- [ ] コワーキングの人に、PC を置いておくことを伝えた
