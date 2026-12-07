# 実験：VD 有線（USB）で、ノート PC を経由して離れた PC につながるか

この実験で確かめたいことは 1 つです。

> **貸し手の PC について**：この手順書の `lender-pc` は **貸し手の PC（杉井さんがコワーキングスペースに置く Windows の PC）** です。
> `home-pc`（大学から借りている PC）は開発・テストに使えないので、貸し手役にも実験の相手にもしません。Tailscale の共有アカウント（tailnet）にも入れないでください。

> **Quest を USB でノート PC につなぎ、Virtual Desktop（VD）を開くだけで、Tailscale の先にある lender-pc の画面が映るか。**

```
lender-pc（GPU、VD Streamer）
   │  Tailscale（インターネットの上の専用の道）
借り手のノート PC（Windows 11）  ← ここで「USB の側」と「Tailscale の側」をつなぐ
   │  USB ケーブル（VD ベータの有線モード＝USB NCM）  … 手順 A
   │  または ノート PC のモバイル ホットスポット（Wi-Fi） … 手順 B（くらべる用）
Quest（VD を操作するだけ。開発者モードなし）
```

全部で **約 90 分**（準備 25 分・事前チェック 10 分・手順 A 30 分・手順 B 15 分・片づけ 10 分）。

> **途中でやめたくなったら・エラーで止まったら** → [7. 元に戻す](#7-元に戻す最後に必ず)。まずノート PC で `.\bridge-off.ps1` を実行すれば、スクリプトが変えたものは戻ります（**USB を抜く・ホットスポットを止める「前」に**）。

---

## 0. 先に読む：分かっていること・分からないこと

### 分かっていること（調べた範囲）

- VD は **Quest 版ベータ 1.34.19** で USB 有線を追加した。Quest の USB の口を「ネットワーク」（USB NCM）として使い、Windows には **新しいネットワーク アダプター** が 1 つ出る。
  （[UploadVR 2026-08-06](https://www.uploadvr.com/virtual-desktop-beta-adds-wired-usb-support-on-quest-headsets/)、[DTF](https://dtf.ru/5226633-virtual-desktop-stal-podderzhivat-podklyuchenie-cherez-usb)、[VR.org](https://vr.org/articles/steam-link-wired-usb-ncm-quest-public-beta-2026)）
- 必要な Quest の OS は記事によって **「v2.4 以上」（UploadVR）と「v2.5 以上」（DTF・VR.org）** で食いちがう。
- PC 側は **ベータ版の Streamer** を入れる（`https://download.vrdesktop.net/files/beta/VirtualDesktop.Streamer.Setup.exe`、UploadVR より）。
- Meta の仕組みでは、アプリ（VD）が「つないだ PC との直接のネットワーク」を求め、**Quest の画面で全体の許可を出す** とつながる（VR.org が Meta の資料を引用）。
- 同じしくみの Steam Link ベータでは、UploadVR の試験で **Wi-Fi を切ると PC が見つからなかった**（先に Wi-Fi で見つけてから USB に移すように見えた）。
- Android は、**USB の先に本物のインターネットがあると確認できたときだけ** USB を Wi-Fi より優先する、という報告がある（VR.org、第三者のツールの説明）。
- VD の Quest 側には **IP アドレスを手で入れる画面がない**。相手の PC は ①クラウド（Meta ユーザー名が一致する PC の一覧）か ②同じネットワーク内の呼びかけ（ブロードキャスト）で見つける。Tailscale はブロードキャストを通さないので、この実験で頼れるのは **①クラウド** だけ。
  （調査メモ「2026-12-03 Geaspec：Virtual Desktop を中継に通せるか（Gemini）」）
- VD の公式 FAQ は VPN を「つながらない原因」の 1 つとして挙げている（公式には VPN 越しはサポート外）。

### 分からないこと（この実験で確かめる）

1. **VD の USB モードは「USB の先の PC（ノート PC）の Streamer」だけを相手にするのか、クラウドで見つけた別の PC（lender-pc）にも USB を通って行くのか。**
2. **Quest の USB 側のアドレスを誰が配るのか**（ノート PC に Streamer がないとき、USB のネットワークが出てくるのかも含めて）。
3. **lender-pc の Streamer がクラウドに Tailscale のアドレス（100.x.x.x）も登録するか。** 登録すれば、Quest はノート PC 経由で 100.x へ行ける（下の仮説 1）。
4. Quest が USB をふつうのネットの出口として使うか（Wi-Fi を切ったとき、USB だけでクラウドに届くか）。
5. 必要な OS の数字（v2.4 / v2.5）が、Quest の設定画面に出るバージョンのどれにあたるか。

### 仮説（どれが当たるかを記録する）

| 仮説 | 中身 | 当たったときの見え方 |
|---|---|---|
| 仮説 1（ねらい） | クラウドで lender-pc が見つかり、Quest はノート PC 経由で lender-pc の 100.x へ行く | つながる。lender-pc の `show-vd-connection.ps1` に **相手 100.x.x.x「Tailscale 経由」** |
| 仮説 2 | Allow remote connections のせいで、Tailscale を通らずインターネット直で行く | つながる。でも相手が **グローバル IP「インターネット直」** |
| 仮説 3 | USB モードは USB の先の PC しか相手にしない | lender-pc が一覧に出ない、または Wi-Fi で行く |

---

## 1. 事前準備（約 25 分）

### 1-1. このフォルダを両方の PC に置く

1. ブラウザで GitHub のこのブランチを開き、「**Code**」→「**Download ZIP**」。
2. ZIP を開き、`experiments\vd-wired-bridge` を **ノート PC と lender-pc の両方** の `C:\geaspec-exp` にコピーする。
3. スクリプトの動かし方（以下、毎回この形）：
   1. スタート ボタンを右クリック →「**ターミナル (管理者)**」。「このアプリがデバイスに変更を加えることを許可しますか?」→「**はい**」。
   2. 次の 3 行を入れる（1 行ずつ Enter）。
      ```powershell
      cd C:\geaspec-exp
      Set-ExecutionPolicy -Scope Process Bypass -Force
      Get-ChildItem *.ps1 | Unblock-File
      ```
   3. あとは `.\precheck.ps1` のように実行する。どのスクリプトも、**変更する前に「これから次のことをします」と出して `続けますか？ (y/N)` と聞きます**。`y` を入れたときだけ変更します。

### 1-2. Tailscale（両方の PC）

1. https://tailscale.com/download から入れて、**同じアカウント（同じ tailnet）** でログインする。
2. タスクバーの Tailscale アイコン → 自分の PC 名の下に「**Connected**」と出ていれば OK。
3. lender-pc の名前を確かめる：ノート PC で `tailscale status` → 2 列目が名前。この手順書は `lender-pc`（貸し手の PC＝コワーキングの PC）と書きます。貸し手の PC の Tailscale のマシン名を `lender-pc` にしておくと、そのまま使えます。ちがう名前なら、スクリプトに `-Target <名前>` を付けてください。

### 1-3. VD Streamer（lender-pc）

1. lender-pc に **ベータ版 Streamer** を入れる：`https://download.vrdesktop.net/files/beta/VirtualDesktop.Streamer.Setup.exe`
2. Streamer の画面で、ユーザー名の欄（「**Meta Username**」など）に **杉井さんの Meta ユーザー名** を入れて「**SAVE**」。
3. 「**Allow remote connections**」に **チェックを入れる**（手順 A-4-2 で外して比べます）。
4. lender-pc は **起動したまま・スリープしない** ようにしておく。

### 1-4. Quest の VD をベータに

1. Quest のアプリ一覧で **Virtual Desktop のアイコンを長押し** →「**設定**」（Settings）→「**リリースチャンネル**」（Release Channels）→「**BETA**」を選ぶ。
2. 出てこないときは、スマホの Meta Horizon アプリ → ストア → Virtual Desktop → リリースチャンネル から選ぶ。
3. 更新が来るまで数分かかることがあります。VD を開き、設定のどこかに出るバージョンが **1.34.19 以上** か確かめる。

### 1-5. Horizon OS のバージョンを記録

1. Quest の「**設定**」→「**システム**」→「**ソフトウェアアップデート**」（または「情報」）。
2. 出ているバージョンの文字を **そのまま** 記録表に書く（v2.4 / v2.5 との対応は分かっていないので、写すだけで OK）。

### 1-6. 用意するもの

- **データ通信できる USB-C ケーブル**（充電専用はダメ。Quest 付属の線や USB 3 の線がよい）。
- `record-sheet.md`（記録表）を印刷するか、別の画面に開いておく。

---

## 2. 事前チェック（約 10 分）

1. **lender-pc で**（管理者のターミナル）：
   ```powershell
   .\speed-server.ps1
   ```
   `続けますか？ (y/N)` → `y`。「**待っています…**」と出たらそのまま。
2. **ノート PC で**（管理者でなくてよい）：
   ```powershell
   .\precheck.ps1
   ```
3. 最後の「**まとめ**」を記録表に写す。見方：

   | 項目 | よい | まあまあ | だめ |
   |---|---|---|---|
   | Tailscale の経路 | `direct（直接）` | `最初は DERP、のちに direct` | `DERP（中継）` |
   | 往復の遅れ（平均） | 20 ms 未満 | 40 ms 未満 | 60 ms 以上 |
   | lender-pc → ノート PC の速さ | 80 Mbps 以上 | 40 Mbps 以上 | 30 Mbps 未満 |

4. lender-pc の speed-server は 5 回測ると自動で終わります。途中でやめるときは **Ctrl+C** で止めてください（どちらでも一時ルールは消えます）。
   **ウィンドウの × で閉じると、ファイアウォールの一時ルールが残ります。** 閉じてしまったら、lender-pc の管理者ターミナルで `.\speed-server.ps1 -Cleanup` を実行してください。

**direct にならないとき**：ノート PC の回線を変える（スマホのテザリング ↔ 別の Wi-Fi）。`tailscale netcheck` に `MappingVariesByDestIP: true` や `UDP: false` が出る回線は直接になりにくいです。DERP のままでも実験は進められますが、記録表に「DERP」と書いてください（遅れの数字がまったく変わるため）。

> 実験のあいだに経路が変わることがあります。各テストの直前に `tailscale ping lender-pc` を 1 回打ち、`via <数字>:<数字>` なら direct、`via DERP(...)` なら中継、と記録してください。

---

## 3. 手順 A：USB（約 30 分）

### A-1. USB をつないで、新しいネットワークを確かめる

1. ノート PC の管理者ターミナルで（USB をつなぐ **前** に）：
   ```powershell
   .\adapters.ps1 -Before
   ```
2. Quest の **Wi-Fi を切る**（Quest の「設定」→「Wi-Fi」→ オフ）。※USB だけで通るかを見るため。
3. Quest で **VD を開いてから**、USB ケーブルで Quest とノート PC をつなぐ。
4. Quest に出た画面の文言を **そのまま記録** する。
   - VD のネットワーク（USB）に関する許可 →「**許可**」。
   - 「Meta Quest Link を有効にしますか」のような Link の案内 →「**キャンセル**」（Link は使いません）。
   - 「データへのアクセスを許可」（ファイル）→ どちらでもよい（「拒否」で可）。
5. ノート PC で：
   ```powershell
   .\adapters.ps1
   ```
   「**USB をつないだあとに新しく出たもの**」を見る。
   - **出た**、IPv4 が `192.168.x.x` など → そのまま A-3 へ。
   - **出た**、IPv4 が `169.254.x.x` か空 → A-2 へ。
   - **何も出ない** → 「6. うまくいかないとき」の **A-0**（ノート PC にも Streamer を入れる）へ。
   - 出た **番号（Index）と Description** を記録表に書く。

### A-2. （169.254 のときだけ）インターネット接続の共有で、アドレスとインターネットを配る

Quest がアドレスをもらえず、インターネットにも出られない状態です。Windows の「インターネット接続の共有」で配ります。

1. `Win + R` →「`ncpa.cpl`」→ Enter（「ネットワーク接続」が開く）。
2. ノート PC がいまインターネットに使っているもの（ふつうは「**Wi-Fi**」）を右クリック →「**プロパティ**」→「**共有**」タブ。
3. 「**ネットワークのほかのユーザーに、このコンピューターのインターネット接続をとおしての接続を許可する**」にチェック。
4. 「**ホーム ネットワーク接続**」で、A-1 で新しく出たアダプター（USB のもの）を選ぶ →「**OK**」。
5. もう一度 `.\adapters.ps1` → USB のアダプターが `192.168.137.1` になっていれば OK。
   ※モバイル ホットスポットも同じしくみを使うので、手順 A のあいだはホットスポットを使わないでください。

### A-3. 転送を有効にする

**先に止めておくもの**：WSL（`wsl --shutdown`）、Docker Desktop、Hyper-V の仮想マシン、Tailscale 以外の VPN。動いていると、スクリプトが「ぶつかるかもしれない」と止まります。

A-1 で記録した **番号** を付けて実行します（`23` のところを自分の番号に）：

```powershell
.\bridge-on.ps1 -Side Usb -InterfaceIndex 23
```

1. 「**選びました:**」の行が、A-1 で新しく出たアダプター（USB のもの）か確かめる。ちがったら `N` でやめる。
2. 「**これから次のことをします**」に、(1) IP 転送を有効、(2) NAT を作る、と出る。内容を見て `y`。
   - ふだんの Wi-Fi・有線・USB の LAN アダプター（ドック）・vEthernet・VPN は「**選べません**」と止まります（安全のため）。
   - 「すでに Windows の NAT があります」「ぶつかるかもしれないネットワーク」で止まったら → 「6. うまくいかないとき」の該当行へ。
   - 途中で「失敗しました」と出たときは、スクリプトがその場で元に戻します。「一部戻せませんでした」と出たときだけ `.\bridge-off.ps1` を実行。
3. 「**できました**」と出たら、**もう 1 つ** 管理者ターミナルを開いて見張りを動かす：
   ```powershell
   cd C:\geaspec-exp; Set-ExecutionPolicy -Scope Process Bypass -Force
   .\watch.ps1
   ```
4. **lender-pc で**、見張りを動かす（管理者でなくてよい）：
   ```powershell
   .\show-vd-connection.ps1 -Watch
   ```

### A-4. Quest の VD で lender-pc が出るか（テストの本番）

各テストの前に `tailscale ping lender-pc` で direct / DERP を記録します。

| テスト | Quest の Wi-Fi | lender-pc の Allow remote connections | 見ること |
|---|---|---|---|
| **A-4-1** | オフ | **オン** | 一覧に lender-pc が出るか。つながるか。相手は 100.x か |
| **A-4-2** | オフ | **オフ** | Tailscale だけで通るか（仮説 1 と 2 の区別） |
| **A-4-3** | **オン**（ふだんの Wi-Fi） | オン | Wi-Fi があると USB を使うか、Wi-Fi で行くか |

1. Quest で VD を開き、PC の一覧（「**Computers**」など）を見る。**lender-pc が出るか** と、出た画面の文言を記録。
2. lender-pc を選んでつなぐ。つながったら：
   - **lender-pc の画面**：`show-vd-connection.ps1` の行を記録。
     - `相手 100.x.x.x … Tailscale 経由（ねらいどおり）` → **仮説 1 が当たり**
     - `インターネット直（Tailscale ではない）` → **仮説 2**。A-4-2 で Allow remote を外して比べる
   - **ノート PC の `watch.ps1`**：「Quest の側：Quest へ ○○ Mbps」が数十 Mbps になっていれば **映像は USB を流れている**。「NAT を通った通信」に `← Tailscale へ` の行が出ていれば、Quest → ノート PC → Tailscale の道を通っている。
3. つながったら **遅れ・ビットレート・カクつき** を測る（下の「計り方」）。
4. A-4-2 のときは、lender-pc の Streamer で Allow remote connections を外して「SAVE」（あれば）→ Quest の VD をいったん閉じて開き直す。

#### 計り方（各テスト 5 分）

1. VD の設定 →「**Streaming**」タブ →「**Performance overlay**」（「Show performance overlay」など）をオンにする。
2. 30 秒じっとする → 30 秒首を振る。表示される数字（**Latency（合計の遅れ）、Networking、Decoding、Bitrate、FPS** など）を記録表に写す。Quest のスクリーンショット（Meta ボタン＋トリガー）も撮っておくと楽です。
3. SteamVR ホームか VRChat で **3 分** 動かす。カクつき・止まった回数、首を振ったときの黒いふち、手の遅れを **5 段階** で記録。

#### 成功・失敗の見分け方

- **成功（ねらいどおり）**：lender-pc が一覧に出て映る ＋ `show-vd-connection` の相手が **100.x.x.x** ＋ `watch.ps1` の「Quest の側」が数十 Mbps。
- **半分成功**：映るが、相手が **グローバル IP**（Tailscale を通っていない）、または Quest の側がほぼ 0 Mbps（Wi-Fi で流れている）。
- **失敗**：lender-pc が一覧に出ない、出てもつながらない。→ 「6. うまくいかないとき」で文言ごとに切り分け、出た文言を記録。

### A-5. 手順 A の片づけ

```powershell
.\bridge-off.ps1
```
**USB を抜く前に** 実行します。`y` →「元に戻しました」。A-2 をした場合は、`ncpa.cpl` →「Wi-Fi」→「プロパティ」→「共有」→ チェックを外す →「OK」。そのあと USB を抜く。

---

## 4. 手順 B：ホットスポット（くらべる用、約 15 分）

1. ノート PC：「設定」→「**ネットワークとインターネット**」→「**モバイル ホットスポット**」→「**インターネット接続を共有する**」で今の回線（Wi-Fi など）を選ぶ →「**プロパティ**」の「編集」でネットワーク名・パスワードを確認（帯域は **5 GHz** があれば 5 GHz）→ いちばん上のスイッチを **オン**。
2. Quest の Wi-Fi をオンにして、ノート PC のホットスポットにつなぐ。
3. ノート PC（管理者）で：
   ```powershell
   .\bridge-on.ps1 -Side Hotspot
   ```
   `y`。範囲が `192.168.137.0/24` と出るはずです。
4. もう 1 つのターミナルで `.\watch.ps1`、lender-pc で `.\show-vd-connection.ps1 -Watch`。
5. **B-1**（Allow remote オン）、**B-2**（Allow remote オフ）を、A-4 と同じように試して記録する。
6. 片づけ：**ホットスポットを止める前に** `.\bridge-off.ps1` → そのあとホットスポットのスイッチを **オフ**。

---

## 5. 記録表

`record-sheet.md` に書きます。いちばん大事なのは次の 4 つです。

1. **Tailscale が direct か DERP か**（各テストの直前の `tailscale ping lender-pc`）
2. **lender-pc が一覧に出たか／つながったか／VD の画面の文言**
3. **`show-vd-connection` の相手のアドレスと種類**（100.x か、それ以外か）
4. **VD の表示する遅れ（Latency・Networking）とビットレート、体感（5 段階）**

---

## 6. うまくいかないとき（画面の文言ごと）

VD の英語の文言は版によって少しちがいます。**出た文言をそのまま記録** してから、近いものを見てください。

| 出たもの | 考えられること | やってみること |
|---|---|---|
| `adapters.ps1` で **何も新しく出ない**（**A-0**） | 充電専用の線／Quest で許可していない／VD は「USB の先の PC に Streamer があるとき」だけ USB を使う（分からないことの 1・2） | ①線を替える ②Quest の許可の画面を探す ③**ノート PC にもベータ版 Streamer を入れ**（同じ Meta ユーザー名）、VD で **ノート PC 自身** が USB で映るか試す。映るなら、Streamer を動かしたまま A-1 からやり直し、一覧で **lender-pc のほう** を選ぶ |
| PC の一覧に **何も出ない**／`No computers found` など | Quest がクラウドに届いていない（Wi-Fi オフで USB にインターネットがない）／ユーザー名ちがい | ①A-2（共有）をしたか ②lender-pc の Streamer のユーザー名 ③A-4-3（Wi-Fi オン）で出るか |
| 一覧にノート PC だけ出て **lender-pc が出ない** | lender-pc の Streamer が止まっている／ベータでない | lender-pc で Streamer を開き直す。`show-vd-connection.ps1` に「VD のプロセス」が出るか |
| `Not on same network` など「同じネットワークにない」 | クラウドでは見つかったが、遠い PC として扱われ、Allow remote が オフ | Allow remote を オン にして比べる（記録すること自体が結果です） |
| `Computer is unreachable`／`Unable to connect` など「届かない」 | 見つかったが道が通っていない | `watch.ps1` の「NAT を通った通信」に `← Tailscale へ` が **出ない** → Quest がノート PC を通っていない（Wi-Fi 側へ出た／USB が出口になっていない）。**出るのにつながらない** → lender-pc のファイアウォール（VD Streamer の許可が「パブリック」で止まっている等）か Tailscale の ACL |
| つながるが **カクつく** | DERP 中継／速さ不足／ホットスポットの電波 | `tailscale ping` で DERP か確認。VD のビットレートを下げる（例：50 Mbps）。速さが足りないときは回線を変える |
| `bridge-on.ps1` が「**すでに Windows の NAT があります**」で止まる | Hyper-V・WSL・Docker などが NAT を使っている（Windows の NAT は 1 つだけ） | `.\bridge-on.ps1 -Side Usb -Mode Route` を試す（Tailscale の管理画面の「Machines」→ ノート PC →「**Edit route settings**」で `192.168.137.0/24` などを承認。lender-pc は Tailscale の「Use Tailscale subnets」がオン）。または一時的にその NAT を使うソフトを止める |
| `bridge-on.ps1` が「**ぶつかるかもしれないネットワークが動いています**」で止まる | WSL2・Hyper-V（vEthernet）や別の VPN が動いている。これらは見えない NAT を使うことがある | `wsl --shutdown`、Docker Desktop を終了、VPN を切ってからもう一度。止められないときは `-Mode Route` |
| `bridge-on.ps1` が「**選べません**」で止まる | 選んだ番号がふだんのインターネットの出口（Wi-Fi・有線・USB の LAN・ドック）や vEthernet・VPN | `.\adapters.ps1` で、USB をつないだあとに **新しく出た** 番号を選び直す |
| `bridge-on.ps1` が「**すでに転送が有効です**」「**前回の NAT が残っています**」で止まる | 前回の片づけ忘れ | `.\bridge-off.ps1` を先に実行 |
| 「**Tailscale のネットワークが見つかりません／切れています**」 | Tailscale が止まっている | タスクバーの Tailscale →「Connect」 |
| `precheck.ps1` の速さが「**未測定**」 | lender-pc で speed-server が動いていない／終わった | lender-pc で `.\speed-server.ps1` を動かしてからもう一度 |

### 時間が余ったら（任意）：Exit Node

調査メモのテスト③。lender-pc をノート PC のインターネットの出口にすると、Quest も lender-pc と同じグローバル IP から出るので、VD が「同じネットワーク」と思うかを見られます。

1. lender-pc：`tailscale set --advertise-exit-node` → Tailscale の管理画面で lender-pc の「Edit route settings」→「Use as exit node」を承認。
2. ノート PC：`tailscale set --exit-node=lender-pc --exit-node-allow-lan-access`
3. A-4 か B と同じように試す。
4. 戻す：ノート PC `tailscale set --exit-node=`、lender-pc `tailscale set --advertise-exit-node=false`。
   ※このあいだ、ノート PC のインターネットは全部 lender-pc 経由になります。

---

## 7. 元に戻す（最後に必ず）

1. ノート PC：**USB を抜く・ホットスポットを止める前に** `.\bridge-off.ps1`（「元に戻しました」か「NAT はありません」と出れば OK）。
   - 記録ファイルが無くても安全に動きます（名前 `GeaspecVdBridge` の NAT を探して消し、残りの確認方法を表示します）。
   - IP 転送は「いまだけ」の設定なので、**PC を再起動すれば必ず元に戻ります**。
2. ノート PC：A-2 の「共有」のチェックを外す。モバイル ホットスポットを オフ。
3. ノート PC：`-Mode Route` を使った場合は、Tailscale の管理画面（https://login.tailscale.com/admin/machines）→ ノート PC の「…」→「**Edit route settings**」で、実験で承認したルート（`192.168.137.0/24` など）のチェックを外す。
4. ノート PC：A-0 で Streamer を入れた場合は、タスクバーから終了（いらなければ「アプリ」からアンインストール）。
5. Exit Node を試した場合は、上の「戻す」を実行。
6. lender-pc：Allow remote connections を、実験前の状態に戻す。
7. lender-pc：speed-server の一時ルールが残っていないか確かめる（× で閉じた場合の保険。管理者ターミナルで）：
   ```powershell
   .\speed-server.ps1 -Cleanup
   ```
   「一時ルール…はありません」か「消しました」と出れば OK。
8. lender-pc：ベータ版 Streamer をふつうの版に戻したいときは、https://www.vrdesktop.net/ からふつうの版の Streamer を入れ直す（上書きでよい）。
9. Quest：Wi-Fi をふだんのものに戻す。VD をベータから戻したいときは、アイコン長押し →「設定」→「リリースチャンネル」で LIVE（ふつうの版）に戻す。
10. `C:\geaspec-exp` にできた `bridge-state.json` / `adapters-before.json` は消してかまいません（秘密の値は入っていません）。

---

## ファイルの一覧

| ファイル | どこで | 管理者 | 変更するか | 中身 |
|---|---|---|---|---|
| `precheck.ps1` | ノート PC | いらない | しない | Tailscale の direct/DERP・遅れ・速さ |
| `speed-server.ps1` | lender-pc | いる | 一時ルールを作って最後に消す（残ったら `-Cleanup`） | 速さを測るためにデータを送る |
| `adapters.ps1` | ノート PC | いらない | しない | USB で新しく出たネットワークを表示 |
| `bridge-on.ps1` | ノート PC | いる | する（記録して確認を取る。失敗したらその場で戻す） | Quest の側と Tailscale の側をつなぐ（IP 転送＋NAT、または Tailscale のサブネット ルート） |
| `bridge-off.ps1` | ノート PC | いる | 元に戻す | bridge-on の変更を戻す |
| `bridge-common.ps1` | — | — | — | bridge-on / bridge-off が使う共通の関数（直接は実行しない） |
| `watch.ps1` | ノート PC | いる | しない | 流れる量・Quest のアドレス・NAT の通信を 2 秒ごとに表示 |
| `show-vd-connection.ps1` | lender-pc | いらない | しない | VD に「どこから」つながっているか |
| `record-sheet.md` | — | — | — | 記録表 |

## 調べた資料

- 調査メモ：`Obsidian/Storage2026/調査/2026-12-03 Geaspec：Virtual Desktop を中継に通せるか（Gemini）.md`（VD は IP の手入力不可、Meta ユーザー名でクラウド経由で見つける、ローカル発見は UDP ブロードキャストで Tailscale を通らない、Windows ホットスポット＋WinNAT の例 [NightMean/Tailscale-WiFi-Bridge](https://github.com/NightMean/Tailscale-WiFi-Bridge)、トラベルルーター＋Tailscale の成功例）
- [UploadVR：Virtual Desktop Beta Adds Wired USB Support On Quest Headsets](https://www.uploadvr.com/virtual-desktop-beta-adds-wired-usb-support-on-quest-headsets/)
- [DTF：Virtual Desktop стал поддерживать подключение через USB](https://dtf.ru/5226633-virtual-desktop-stal-podderzhivat-podklyuchenie-cherez-usb)
- [VR.org：Steam Link wired USB NCM public beta](https://vr.org/articles/steam-link-wired-usb-ncm-quest-public-beta-2026)（Steam Link の同じしくみ。Wi-Fi なしで見つからなかった件、USB にインターネットが要る件）
- どの資料も「USB のときに VD が **別の PC（Tailscale の先）** を探せるか」には触れていません。だからこの実験をします。
