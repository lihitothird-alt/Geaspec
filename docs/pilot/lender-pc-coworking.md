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
3. **ショップで買わせない（決済の防止）**：PC 版 VRChat の購入（VRChat+・クレジット・マーケット）は、この PC でログインしている **Steam アカウントの Steam ウォレット**で払われます。
   - **貸し出し用の Steam アカウントには、支払い方法（カード・PayPal など）を登録せず、ウォレットの残高も入れない**（残高がなければ購入は完了しません）。
   - Steam のライブラリ → VRChat を右クリック →「プロパティ」→「一般」の **「ゲーム中に Steam オーバーレイを有効にする」をオフ**（購入の確認は Steam オーバーレイに出るため）。貸し出しアプリの「準備のチェック」に「VRChat の Steam オーバーレイを止めている」が出ます。
   - （任意）Steam の「設定」→「ファミリー」で、ファミリービュー（保護者による制限）を有効にしてストアを止める。
   - 貸し出しアプリも、VRChat のログに購入の行が出たら VRChat を閉じて、予約ページと VR の中に「ショップは使えません」と出します。
   - 出典：Steamworks「マイクロトランザクションの実装」（購入の確認は Steam オーバーレイのダイアログで行い、残高が足りなければオーバーレイで入金に案内される） https://partner.steamgames.com/doc/features/microtransactions/implementation ／ VRChat「Purchasing Credits」（Steam ウォレットで購入） https://creators.vrchat.com/economy/purchasing-credits ／ VRChat「VRC+ FAQ」（購入の画面が出ないときは、Steam の設定と VRChat のプロパティの両方で Steam オーバーレイを有効に、ヘッドセットでは Steam のポップアップを確かめる） https://hello.vrchat.com/vrchat-plus-faq

## 2. Virtual Desktop Streamer（10 分）

1. https://www.vrdesktop.net/ から **Virtual Desktop Streamer** を入れて起動。
2. 「**Oculus/Meta Username(s)**」に、杉井さんと友だちの Meta ユーザー名を入れて **SAVE**。
   - 複数の人はカンマ区切りで入れられます（入らないときは、その日に遊ぶ人の名前に入れ替える）。
   - 名前は 1 文字でも違うとつながりません。友だちには事前に送ってもらう（[友だち向けの手順書](friends-guide.md)）。
3. **Options → 「Allow remote connections」をオン**（インターネット越しにつなぐ設定）。
4. **抜け道ふさぎの手動設定（Virtual Desktop Streamer の画面で行う。Geaspec Agent は VD の設定を自動で書き換えません）**：
   - **Options → 「Use touch input」をオフ**：オンのままだと、Quest のデスクトップ画面でのスワイプが Windows のタッチ入力（`InjectTouchInput`）になり、マウス停止フック（`WH_MOUSE_LL`）をすり抜けてタスクバーやスタートメニューのジェスチャーを起こします。オフにすると通常のマウス入力に切り替わります。
   - **Videos（動画フォルダ）→ 「Change location...」で、あらかじめ作った空のフォルダ（例：`C:\GeaspecEmptyVideos`）を指定**：個人の動画ファイルを消したり動かしたりせず、Quest の VD 側「VIDEOS」タブに PC 内の動画が出なくなります。下に別の動画フォルダが追加されている場合は横の **「Remove」** で外してください。
5. Windows の「ファイアウォールでの許可」を聞かれたら、**プライベートとパブリックの両方**を許可。
6. 自分の Quest（杉井さん）で Virtual Desktop を開き、この PC が一覧に出て映ることを確かめる。
7. Streamer は**貸し出しアプリが予約ごとに起動し、終わったら閉じます**（SteamVR も）。どちらも先に「閉じて」を送って自分で終わるのを待ち（最長 20 秒）、終わらないときだけ強制終了します。**VirtualDesktop.Service（サービス）は止めません**。Windows の起動時に Streamer を自動で起動する設定はオンのままで構いません（次の準備で起動し直します）。
   - 実機で確かめること（lg）：予約が終わったあと、貸し出しアプリの記録（`agent.log`）に「自分で終わりました」が出て、「力ずくで終了します」が出ないか。数時間あけてから自分の Quest で、PC が VD の一覧に出るか。

### 2-1. 貸し出し中のデスクトップの見え方・止め方

- 貸し出しの準備が始まると、**非常停止キー（Ctrl + Alt + Shift + F12）を有効にしたうえで、全部の画面を Geaspec の幕で覆い、現在のセッションの `explorer.exe`（タスクバー・スタートメニュー）と Windows のトースト通知を止めます**（既に開いていたタスクマネージャーも閉じ、片づけが終わったら自動で元に戻します）。HKLM レジストリは一切書き換えず、`explorer.exe` も強制終了しません（正規終了 `0x5B4` と非表示のみ）。借り手が VD のメニューで「デスクトップ」に切り替えてスワイプしても、スタートメニューやタスクバーは出ません。VRChat はヘッドセットの中で動き続けます。
  - 万が一、貸し出し中に Agent が強制終了したり PC の電源が切れたりしても、**単一の親監視プロセス（即座に復帰）・Windows サインイン時の自動回復（`HKCU\...\RunOnce`）・次回の Agent 起動時回復**の 3 重の仕組みで `explorer.exe`・タスクバー表示・タスクマネージャー・通知を無条件に元に戻します。
- 利用中は**キーボードとマウスが効きません**（Win キー・`Win+*`・Alt+Tab・Alt+Esc・Alt+F4・Ctrl+Esc・Ctrl+Shift+Esc も、VD がソフトから送る入力を含めて止めます）。GUI の幕にもタッチ入力の吸い取り（`RegisterTouchWindow` + `WM_TOUCH`/`WM_POINTER*`）と Per-Monitor DPI 対応を入れており、拡大率の違うモニターが混在してもすき間を作らないようにしています。
- **非常停止**：PC の前で **Ctrl + Alt + Shift + F12** を同時に押す → **通信や後片づけ・写真送信の完了を待たず、押した瞬間にキーボード・マウス・`explorer.exe`・通知・幕（GUI の覆いを含む）が即座に元に戻ります**。そのあと裏で VRChat / VD の終了とデータ削除を行い、予約の受付も止まります（アプリの表示は「停止中」）。あとで貸し出しアプリを終了して起動し直すと待機に戻ります。効かないときは Ctrl+Alt+Del →「サインアウト」（サインインし直すと自動で元に戻ります）。
  - ノート PC で F1〜F12 がメディアキー（音量・明るさなど）になっている設定では、**Fn も一緒に押す**（Ctrl + Alt + Shift + Fn + F12）。貸し出しを始める前に、効くか 1 回試しておく。
- 貸し出しアプリの「準備のチェック」には **「Virtual Desktop の『Use touch input』をオフにしている」**（画像つき案内・読み取り専用確認）が出ます。オフになっていることを確認してから貸し出してください。
- 借り手が VRChat のログイン画面で「Steam でログイン」を選ぶと、アプリが VRChat を閉じて起動し直し、「メールアドレス（VRChat アカウント）でログインしてください」と出します（3 回続くと止まり、予約ページの「VRChat を起動」で再開）。友だちには「メールアドレスでログイン」と前もって伝える。
- 実機で確かめること（lg）：「Steam でログイン」を 1 回押して、VRChat が閉じて起動し直すか。閉じないときは `%USERPROFILE%\AppData\LocalLow\VRChat\VRChat\output_log_*.txt` の、ログインした前後の行を運営に送る（`config.json` の `steam_login_patterns` に足す）。
- 実機で確かめること（lg）：本体の画面（拡大 150%）と VD の仮想モニターの拡大率が違うとき、幕の端にすき間ができないか。
- Virtual Desktop には、デスクトップの操作自体を切る設定が **PC 側の Streamer にはありません**（ヘッドセット側の「Controllers interact with desktop」は借り手が戻せます）。そのため、上の **Streamer の「Use touch input」オフ＋ `explorer.exe` 停止＋低レベルフック＋幕** で防ぎます。
- 貸し出しの準備から片づけまで、**現在セッションのブラウザ（Chrome / Edge / Firefox / Brave / Opera / Vivaldi など、`msedgewebview2.exe` は対象外）は準備で正規終了を試し、利用中に新しく起動したらすぐ閉じます**。VRChat のプロフィール URL などからブラウザが開かれた場合は自動で閉じ、借り手へ VR の中と予約ページに「この PC ではブラウザは開けません」と知らせます（OS の設定や既定アプリ関連付けは一切書き換えないため、非常停止・片づけでそのまま元に戻ります）。
  - VRChat の設定・`config.json`・起動オプションにはプロフィール等の外部 URL を開かないようにする項目がないため、起動直後の即時終了で抑止します。**根本の解決は、ブラウザに一切ログインしていない貸し出し専用の Windows 標準ユーザーで動かすことです。**
- 管理者権限がないとできないこと（このアプリはしていません）：Ctrl+Alt+Del を止める、管理者権限で開いたウィンドウ（高整合性レベル）への入力を止める。**根本の対策として、貸し出し専用の「標準ユーザー」で動かすのが安全です。**

## 3. Geaspec Agent（貸し出しアプリ）（10 分）

1. GitHub の Releases から `GeaspecAgent-Setup-x.y.z.exe`（最新）を入れる。アプリが開く。
2. ログイン画面では**ログインせず**、下の「**詳しい設定**」を押す →
   「**合言葉（pcvr_ か geaspec1: で始まる文字）**」の欄に、`pilot_credentials.txt` の **接続コード**（`geaspec1:...`）をまるごと貼って「保存」。
   ※ ここに入れるのは**接続コード**です。サイトの合言葉（`vr-...`）ではありません。
   - 接続コードの中に **テスト環境の URL** が入っているので、本番（geaspec.com）にはつながりません。
   - うまくいかないときは、杉井さんの PC（テスト環境を動かしている PC）で、管理画面の PC 一覧の「**接続コード再発行**」を押して新しいコードを貼り直す。
3. 「貸し出し専用ユーザー」の確認にチェック →「**登録してはじめる**」。
4. 「貸し出しの準備」のチェックリストが全部 ✓ になるまで、出てくる案内どおりに直す。
5. 管理画面（テスト環境の `/admin`、杉井さんのアカウント）で「コワーキングの PC」が **オンライン** になっていれば OK。

### 3-1. 内蔵 GPU だけの PC（Intel Arc など）：ALVR を先に起動する設定（5 分）

lg のように **内蔵 GPU だけ**（例：Intel Arc 140V）の PC は、SteamVR だけでは GPU を認識せず、
Quest に SteamVR の画面は出ても **VR モードの VRChat が映りません**（2026-12-07 のテストで起きたこと）。
**先に ALVR（ALVR Dashboard）を起動して GPU を認識させる**必要があります。Agent 0.7.57 からは、これを自動でできます。

1. この PC に **ALVR** を入れ、ALVR Dashboard を 1 回手で起動して、初回の設定（SteamVR の登録など）を済ませて閉じる。
2. ALVR Dashboard の実行ファイルの場所を確かめる（例：`C:\Program Files\ALVR\ALVR Dashboard.exe`。
   入れ方によっては `C:\Users\<ユーザー>\AppData\Local\ALVR\ALVR Dashboard.exe` など。エクスプローラーでファイルを右クリック →「パスのコピー」）。
3. Agent の「**詳しい設定**」の「**SteamVR より先に起動するもの**」にそのパスを貼って「保存」（`"` は付いていても大丈夫。複数は `;` で区切る）。
   - 設定ファイルに直接書くときは `%LocalAppData%\GeaspecAgent\config.json` に
     `"launch_first": ["C:\\Program Files\\ALVR\\ALVR Dashboard.exe"]` を足す（`"launch_first_wait_sec": 15` で待つ秒数も変えられる）。
4. これで、貸し手の作業なしで、次の順に動きます（2026-12-08 に lg で確認した順番。`agent.log` に 1 行ずつ残ります）：
   1. 貸し出しの準備で **ALVR Dashboard**（もう動いていれば起動しない）→ 立ち上がってから 15 秒待つ
   2. Virtual Desktop Streamer
   3. **借り手の Quest がつながるのを待つ**（Virtual Desktop なら `VirtualDesktop.Server.exe` が動き出したら「つながった」）
   4. **VR モードの VRChat**（`steam://launch/438100/vr`）。SteamVR は VRChat が立ち上げます
   - **SteamVR を Agent から先に起動することはしません**。SteamVR だけが動いていると、借り手が SteamVR のライブラリからほかのゲームを起動できてしまうためです。
   - Quest がつながる前に VRChat を起動すると、SteamVR のエラーで VR にならず真っ暗になります（12/7 の原因）。だから「つながってから」起動します。
5. **VR になったかを VRChat のログで確かめます**（`output_log_*.txt`）。
   - `[SteamVR] Initialized` が出たら成功。
   - `Could not initialize OpenVR`（`Init_HmdNotFound`・`VendorSpecific_OculusRuntimeBadInstall` など）が出たら、VRChat がデスクトップのウィンドウで起動している。
     SteamVR が動いて Quest を認識するのを待ってから、**VRChat を閉じて VR モードで起動し直します**（最大 3 回）。
   - 3 回やっても VR にならないときは、予約ページと管理画面に「VR モードで VRChat を起動できませんでした（…「VRChat を起動」を押してください）」が出ます。
6. **予約ページの「VRChat を起動」ボタン**（利用中だけ出る）：Quest がつながったのに VRChat が映らないとき、借り手が押すと、10 秒ほどで PC のアプリが VR モードで起動し直します。
   つながったかを見分けられない PC（ストリーマーの作りが違うなど）でも、これで起動できます。
7. 貸し出し中の分離（貸し手の作業はいりません）：
   - **SteamVR のメニュー（ダッシュボード）と SteamVR Home は止めます**（貸し出しの前に設定を書き換え、終わったら戻す。書き換えられていたら止め直す）。
   - **VRChat・SteamVR・ALVR・Virtual Desktop 以外のゲームやアプリ**が Steam や SteamVR から起動されたら、**すぐに閉じます**。`agent.log` と、予約ページ・管理画面のお知らせに「VRChat 以外のゲームやアプリ（…）が起動されたので閉じました」が残ります。
   - 借り手が VRChat を閉じたら、**3 秒後に VR モードで起動し直します**（Quest が切れているときは、つながり直すのを待つ）。
   - 貸し出し中に **Virtual Desktop Streamer が止まったら、自動で起動し直します**。
8. 確かめ方：自分の Quest で 1 回予約し、Virtual Desktop でつなぐ → 数十秒で Quest に **VR モードの VRChat** が映る。
   `agent.log` に「先に起動しました: …ALVR Dashboard.exe」「借り手の Quest がつながりました」「VRChat を起動しました: steam://launch/438100/vr」「VRChat が VR で起動しました」が順に出ていれば OK。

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
3. 管理画面（`/admin`）の PC 一覧で「コワーキングの PC」の「**接続先を変える**」を開き、この PC の Tailscale のアドレス（`100.x.x.x`）を入れて「保存」。
   予約ページの案内が「Quest の Tailscale をオンにする」＋接続先の表示に変わります。直接接続に戻すときは空にして保存。

> **Tailscale をアカウント共有で使うときの注意**：共有アカウントでログインした人には、同じ tailnet の**全部の端末が見えます**。
> テスト用の tailnet には**貸し手の PC（と、テストに使う Quest）だけ**を入れ、本番のサーバーや自分の PC・`home-pc` は入れない。
> テストが終わったら、管理画面（https://login.tailscale.com/admin/machines）で**端末を外し**、パスワードを変えてください。

## 5. 帰る前のチェック

- [ ] スリープしない設定・電源つないだまま
- [ ] 貸し出し専用ユーザーでサインインしたまま（ロック画面でも可）
- [ ] Agent が「待機中」、管理画面でオンライン
- [ ] Virtual Desktop Streamer が起動していて、ユーザー名が全員ぶん入っている
- [ ] 内蔵 GPU だけの PC なら、「SteamVR より先に起動するもの」に ALVR Dashboard のパスが入っている（3-1）
- [ ] 自分の Quest から 1 回つながった（または Tailscale 経由に切りかえ済み）
- [ ] 非常停止のキー（Ctrl + Alt + Shift + F12）を覚えた（2-1）
- [ ] コワーキングの人に、PC を置いておくことを伝えた
