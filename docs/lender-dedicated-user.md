# 貸し出し専用 Windows ユーザーの作り方と使い方

普段使いの Windows ユーザーとは別に「貸し出し専用の標準ユーザー」を作る手順です。  
借り手が Virtual Desktop でデスクトップ画面に触れても、**普段のファイル・ブラウザのログイン（X など）・OneDrive は一切見えなくなります**。

- 対象：Windows 11 Home（管理者権限の特別な設定やレジストリ編集は不要）
- 目安：**15〜20 分**（Steam / VRChat / Virtual Desktop Streamer は再ダウンロード不要）

---

## 1. 貸し出し専用の標準ユーザーを作る（管理者アカウントで 1 回だけ）

1. 普段のユーザーにある大事なファイル（接続コードのメモなど）が `C:\` 直下や別ドライブに置かれていたら、`C:\Users\<普段のユーザー>` の中へ移しておきます（標準ユーザーからは他のユーザーフォルダを開けません）。
2. **Tailscale を使う場合**：普段のユーザーでタスクバー右下の Tailscale アイコンを右クリック → **Preferences → Run unattended** をオンにします。これでユーザーを切り替えても Tailscale が切れず、貸し出し用ユーザーから設定を変更できません。
3. Windows の **設定 →「アカウント」→「他のユーザー」** を開きます。

![設定の「アカウント」から「他のユーザー」を開く](images/dedicated-user/01-accounts-other-users.png)

4. 「**アカウントの追加**」を押します。

![「その他のユーザー」画面の「アカウントの追加」を押す](images/dedicated-user/02-other-users-add.png)

5. サインイン画面が出たら、次の順に押します（Microsoft アカウントも OneDrive も使いません）。
   1. 「**このユーザーのサインイン情報がありません**」
   2. 「**Microsoft アカウントを持たないユーザーを追加する**」
   3. ユーザー名（例：`geaspec-lend`）とパスワードを入力して「**次へ**」
6. 追加されたユーザーは最初から「**標準ユーザー**」（管理者ではない）です。管理者に変更しないでそのまま使います。

---

## 2. 貸し出し専用ユーザーで 1 回サインインして準備する

**普段のユーザーは一度「サインアウト」** してから、作ったユーザー（例：`geaspec-lend`）でサインインします。以降はすべて `geaspec-lend` で行います。

### 2-1. スリープしない設定

**設定 →「システム」→「電源とバッテリー」→「画面、スリープ、休止状態のタイムアウト」** を開き、電源接続時のスリープを「**なし**」にします（画面オフは可）。

![「電源とバッテリー」でスリープ設定を開く](images/dedicated-user/03-power-no-sleep.png)

### 2-2. Steam・SteamVR・VRChat

- Steam 本体は PC 全体（`C:\Program Files (x86)\Steam`）に入っているため、**再インストールもゲームの再ダウンロードも不要**です。
- Steam を開き、**貸し出し専用の Steam アカウント**でログインします（「パスワードを記憶する」にチェック）。
- ライブラリ → VRChat を右クリック →「プロパティ」→「一般」で、**「ゲーム中に Steam オーバーレイを有効にする」がオフ**になっていることを確認します（課金防止・Steam 内蔵ブラウザ防止）。可能なら Steam の「ファミリービュー」も有効にして VRChat だけ許可します。
- VRChat を 1 回だけ起動し、ログイン画面まで出ることを確認して閉じます（**自分の VRChat アカウントではログインしない**）。

### 2-3. Virtual Desktop Streamer

- VD Streamer は PC 全体に入っており、設定（`C:\ProgramData\Virtual Desktop\StreamerSettings.json`）も **PC 全体で共通**です。再インストールは不要です。
- `geaspec-lend` で VD Streamer を開き、次を確認します。
  - **Oculus/Meta Username(s)** が入っている
  - **OPTIONS →「Allow remote connections」がオン**、**「Use touch input」がオフ**
  - **【重要】「Videos」フォルダの指定先**：普段のユーザー側で設定したパス（`C:\Users\<普段のユーザー>\...`）がそのまま引き継がれるため、必ず **`geaspec-lend` の空の「ビデオ」フォルダ**（または `C:\GeaspecEmptyVideos` などの空フォルダ）に変更します。

### 2-4. Tailscale（使う場合）

- Tailscale のサービス自体は PC 全体で動きますが、Windows の既定ではサインアウト／ユーザー切替で接続が切れます。
- 手順 1 で **Run unattended** をオンにしていれば、そのままつながった状態が保たれます（トレイアイコンに他ユーザー利用中と出ても通信は生きています）。オンにしていない場合は、`geaspec-lend` で Tailscale にログインします。

### 2-5. Geaspec Agent（貸し出しアプリ）

- Geaspec Agent はユーザーごと（`%LocalAppData%`）に入るため、`geaspec-lend` でもう一度 `GeaspecAgent-Setup-x.y.z.exe` を実行して入れます（管理者権限の確認は出ません）。
- アプリが開いたら「**詳しい設定**」→ **接続コード**（`geaspec1:...`）を貼って保存 →「貸し出し専用ユーザー」の確認にチェック → チェックリストがすべて ✓ になることを確認します。
- 内蔵 GPU の PC で ALVR を使う場合：ALVR が全ユーザーから読める場所（例：`C:\Program Files\ALVR`）にあることを確認し、「詳しい設定」の「SteamVR より先に起動するもの」にパスを入れます。
- **二重起動の防止**：普段のユーザーにも Geaspec Agent が入っている場合は、同じ予約を二重に拾わないよう、普段のユーザー側の Geaspec Agent はアンインストールしておきます。

---

## 3. ブラウザを最初から開けなくする（フィッシング対策）

借り手が VRChat 内のリンクなどからブラウザを開き、フィッシングサイトを踏むリスクを減らすため、**「開いたあと閉じる」だけでなく最初から開かせない** 構成にします（Windows 11 Home・管理者権限なし・`geaspec-lend` のみに適用）。

### おすすめの組み合わせ（3 重）

1. **【主軸】`HTTP` / `HTTPS` の既定のアプリを Geaspec の案内用ハンドラーに変える（1 回だけ手動）**
   - Windows 11 では保護機能（UCPD）により、アプリから自動で既定ブラウザを書き換えられません。
   - Geaspec Agent が対応したら、`geaspec-lend` で **設定 →「アプリ」→「既定のアプリ」** を開き、赤枠の欄に `HTTP` と `HTTPS` をそれぞれ入力して、Edge/Chrome の代わりに Geaspec の「ブラウザは使えません」ハンドラーを選びます。
   - これで VRChat がリンクを開こうとした瞬間（`Application.OpenURL` / `ShellExecute`）に、本物のブラウザが一切立ち上がらなくなります。

![「既定のアプリ」で HTTP / HTTPS の既定ハンドラーを選ぶ欄](images/dedicated-user/04-default-apps-http.png)

2. **`HKCU` の `DisallowRun` で主要ブラウザの起動を禁止**
   - ユーザー単位のポリシー（`HKCU\Software\Microsoft\Windows\CurrentVersion\Policies\Explorer\DisallowRun`）に `msedge.exe`・`chrome.exe`・`firefox.exe`・`brave.exe`・`opera.exe` を登録します（Windows 11 Home でも管理者権限なしで動作し、普段のユーザーには影響しません）。
   - エクスプローラーやショートカット、`ShellExecute` 経由のブラウザ起動（`Application.OpenURL` や `microsoft-edge:` を含む）を止めます。エラーの警告窓が出ないようにするため、①の既定ハンドラーと併用するのがおすすめです。
   - ※ 初回セットアップ（Agent のダウンロードなど）が終わってから有効にします。
3. **安全網：Geaspec Agent のロック ＋ Steam オーバーレイオフ／ファミリービュー**
   - 貸し出し中は `BrowserGuard` がブラウザ起動を監視して即座に閉じ、Steam 内蔵ブラウザ（`steamwebhelper.exe`）もオーバーレイオフとファミリービューで塞ぎます。

### これでもすり抜けるもの（限界）

- **`ShellExecute` を通さない直接起動（`CreateProcess`）**：①②では止められず、起動直後に Agent の `BrowserGuard` が閉じる形になります。
- **一覧外のブラウザ・組み込み WebView**：別名のポータブルブラウザや、`msedgewebview2.exe`・Steam 内蔵ブラウザ（Steam 側はオーバーレイオフ＋ファミリービューで対策）。
- **`microsoft-edge:` 専用スキーム**：①の `HTTP`/`HTTPS` 変更はすり抜けますが、②の `DisallowRun`（`msedge.exe`）で止められます。
- ※ Windows 11 Home では AppLocker は使えず、Microsoft ファミリー機能もローカルアカウント非対応です。`HKLM` ポリシーや IFEO は管理者権限が必要で普段のユーザーまで使えなくなるため採用しません。

---

## 4. 普段使い ⇄ 貸し出し の切り替え方

- 貸し出すときは **「ユーザーの切り替え」ではなく、普段のユーザーを「サインアウト」してから `geaspec-lend` でサインイン** してください。
  - **画面の分離**：普段のユーザーのセッションや通知が裏に残りません。
  - **メモリ節約**：メモリ 16GB クラスの内蔵 GPU PC では、メインメモリを CPU と GPU（VR 描画）で分け合います。普段のユーザーをサインインしたままにすると、ブラウザや裏アプリが数 GB 占有し、VRChat が重くなったり落ちたりしやすくなります。
  - **アプリ競合の防止**：Steam と Virtual Desktop Streamer は PC 全体で 1 つを共有するため、2 ユーザー同時サインインだと競合しやすくなります。
- 貸し出しが終わって普段使いに戻るときも、`geaspec-lend` をサインアウトしてから普段のユーザーでサインインします。

---

## 5. 再起動したあと・自動サインイン

- **自動サインインはオフのまま**をおすすめします（自動サインインを使うとパスワード管理や普段使いへの切り替えが煩雑になるため）。
- PC が再起動したら、サインイン画面で `geaspec-lend` を選んでサインインします。
- サインインすると、スタートアップ登録済みの **Geaspec Agent** が自動で開き、待機状態になります（Steam や VD Streamer は予約時に Agent が起動します）。
- Tailscale は手順 1 で **Run unattended** をオンにしてあれば、再起動後も自動でつながります。

---

## 6. 専用ユーザーでも残る範囲と、Geaspec Agent の保護

専用ユーザーにしても、OS だけでは「`geaspec-lend` 内の画面（デスクトップ・タスクバー・設定画面）」や「全ユーザーから読める `C:\` 直下のファイル」には触れ得ます。そこで Geaspec Agent のロック（PR #66 / #68）がそのまま重なって効きます。

- **画面と操作のロック**：貸し出し中は全画面を幕で覆い、`explorer.exe`（タスクバー・スタートメニュー）を一時停止し、キーボード・マウス入力（Win キー・Alt+Tab 等）を遮断します。
- **非常停止**：PC の前の本物のキーボードで **Ctrl + Alt + Shift + F12** を押すと即座に解除・片づけします（効かないときは `Ctrl + Alt + Del` → サインアウト）。
- **写真の確実な削除**：ローカルの専用ユーザーでは `Pictures\VRChat` が OneDrive の外になるため、終了時に借り手のスクリーンショットも残らず削除できます。
- **OS レベルの壁**：標準ユーザーのため、管理者確認（UAC）が必要な設定変更や、普段のユーザーフォルダ（`C:\Users\<普段のユーザー>`）へのアクセスは Windows が拒否します。

---

## 7. 元に戻す手順（やめたくなったとき）

1. `geaspec-lend` からサインアウトし、普段のユーザー（管理者）でサインインします。
2. 必要なら Virtual Desktop Streamer の Videos フォルダや、Tailscale の **Run unattended** を元の設定に戻します。
3. **設定 →「アカウント」→「他のユーザー」** を開き、`geaspec-lend` の右端の **`∨`** を押します。

![削除するユーザーの右端の「∨」を押す](images/dedicated-user/05-other-users-remove.png)

4. 「**削除**」→「**アカウントとデータの削除**」を押します。
   - Steam・VRChat・Virtual Desktop Streamer 本体はそのまま残り、普段のユーザーのデータには影響しません。
