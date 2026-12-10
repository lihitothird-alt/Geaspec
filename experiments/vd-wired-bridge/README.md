# 実験：VD 有線（USB）で、借り手のパソコンを経由して `lg` につながるか

この実験キットは、**借り手役の友だちのパソコン（Windows、共有アカウントの Tailscale 導入済み）＋ 友だちの Quest（Tailscale あり・Virtual Desktop あり）** と、**貸し手 PC `lg`（Tailscale アドレス `100.107.188.126`、コワーキングの有線 LAN）** を使って、杉井さんが通話で案内しながら進めるためのものです。

> **最初に読むファイル（役割別）**
> - **友だち（借り手）に渡す 1 ページ手順**：[friend-guide.md](friend-guide.md)（やさしい日本語・コピーして貼るだけ）
> - **杉井さん（案内・貸し手側）の通話台本**：[sugii-script.md](sugii-script.md)（言う順番・成功／失敗の見分け方・記録表の埋め方）
> - **記録表**：[record-sheet.md](record-sheet.md)
> - **この `README.md`**：全体の設計、技術的な背景、トラブル対応、比較用手順（ホットスポット／Exit Node）のリファレンス

> **貸し手の PC について**：この実験のつなぐ先（貸し手）は **`lg`（Tailscale アドレス `100.107.188.126`、コワーキングの有線 LAN）** です。
> `home-pc`（大学から借りている PC）は開発・テストに使わないため、このキットでは使いません（Tailscale の共有アカウントにも入れません）。

## 実験の順番と確かめたいこと

1. **まず無線で試す（約 10〜15 分）**：Quest の VD → Quest の Tailscale → **`lg`（`100.107.188.126`）** がつながるか確かめる（友だちのパソコンは触りません）。
2. **無線が成功して、友だちが「試していいよ」と言ったら有線を試す（約 30 分）**：
   > **Quest を USB で友だちのパソコンにつなぎ、Virtual Desktop（VD）を開くだけで、Tailscale の先にある `lg`（`100.107.188.126`）の画面が映るか。**

```
lg（100.107.188.126、コワーキング有線 LAN、GPU、VD Streamer）
   │  Tailscale（インターネットの上の専用の道）
   ├─ ステップ 1（無線）：Quest の Tailscale ── Quest（VD）
   └─ ステップ 2（有線）：友だちのパソコン（Windows） ← ここで「USB の側」と「Tailscale の側」をつなぐ
         │  USB ケーブル（VD ベータの有線モード＝USB NCM）  … 手順 A
         │  または パソコンのモバイル ホットスポット（Wi-Fi） … 手順 B（任意・くらべる用）
         Quest（有線時は Quest の Tailscale と Wi-Fi をオフ）
```

所要時間：無線だけなら **約 10〜15 分**、有線（手順 A）までなら **合計 約 40〜50 分**（手順 B の比較まで全部やると約 65 分）。

> **途中でやめたくなったら・エラーで止まったら** → [7. 元に戻す](#7-元に戻す最後に必ず)。まず友だちのパソコンで `.\bridge-off.ps1` を実行すれば、スクリプトが変えたものは戻ります（**USB を抜く・ホットスポットを止める「前」に**）。IP 転送は「いまだけ」（ActiveStore）の設定なので再起動で消えますが、**Windows の NAT（`GeaspecVdBridge`）は再起動しても残る** ため、画面を閉じた・再起動したあとでも必ず新しい管理者 PowerShell で `cd C:\geaspec-exp` → `Set-ExecutionPolicy -Scope Process Bypass -Force` → `.\bridge-off.ps1` を実行してください。

---

## 0. 先に読む：分かっていること・分からないこと・ダメだったときに見る表示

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

> **いちばん大きい分からないこと**：
> **VD の USB モードは「USB の先のパソコン」の Streamer だけを相手にするのか、それともクラウドで見つけた別の PC（`lg` / `100.107.188.126`）にも USB を通ってつながるのか。**
> どの公開記事も「USB のときに別の PC（Tailscale の先）につながるか」に触れていないため、つながらなくても想定内の結果です。

ほかに分からないこと：
1. **Quest の USB 側のアドレスを誰が配るのか**（友だちのパソコンに Streamer がないとき、USB のネットワークが出てくるのかも含めて）。
2. **`lg` の Streamer がクラウドに Tailscale のアドレス（`100.107.188.126`）も登録するか。** 登録すれば、Quest は友だちのパソコン経由で `100.107.188.126` へ行ける（下の仮説 1）。
3. Quest が USB をふつうのネットの出口として使うか（Wi-Fi を切ったとき、USB だけでクラウドに届くか）。
4. 必要な OS の数字（v2.4 / v2.5）が、Quest の設定画面に出るバージョンのどれにあたるか。

### ダメだったときに見るべき表示（4 か所）

有線で `lg` につながらなかったときは、やり直す前に次の **4 か所の表示** をそのまま記録してください（これだけで原因の切り分けができます）。

1. **Quest の VD 画面（英語の文言そのまま）**
   - `Computers` 一覧に `lg` が出るか／`No computers found` か／友だちのパソコンだけ出るか。
   - `lg` を押したときのエラー文字（例：`Not on same network`、`Computer is unreachable`、`Unable to connect`）。
2. **友だちのパソコン：`.\adapters.ps1` の結果**
   - USB 接続後に新しく出た・`Up` になったアダプターがあるか。`Description` と `IPv4`（空 / `169.254.x.x` / `192.168.x.x`）。
3. **友だちのパソコン：`.\watch.ps1` の表示**
   - `Quest の側` の通信量（0.0 Mbps のままか、増えているか）。
   - `Quest の側に見える相手` に Quest の IP が出ているか。
   - `NAT を通った通信` に `→ 100.107.188.126:... ← lg（Tailscale）へ` が出ているか（出ていなければ Quest が USB から `lg` へ向かっていない）。
4. **`lg`（貸し手 PC）：`.\show-vd-connection.ps1 -Watch` の表示**
   - VD のプロセスが動いているか。
   - 接続の行が増えたか。増えた場合の相手アドレスが **友だちのパソコンの `100.x`** か、**Quest の `100.y`** か、**グローバル IP** か、**まったく増えない** か。

### 仮説（どれが当たるかを記録する）

| 仮説 | 中身 | 当たったときの見え方 |
|---|---|---|
| 仮説 1（ねらい） | クラウドで `lg` が見つかり、Quest は友だちのパソコン経由で `lg`（`100.107.188.126`）へ行く | つながる。`lg` の `show-vd-connection.ps1` に **相手が友だちのパソコンの `100.x.x.x`「Tailscale 経由」** |
| 仮説 2 | Allow remote connections のせいで、Tailscale を通らずインターネット直で行く | つながる。でも相手が **グローバル IP「インターネット直」** |
| 仮説 3 | USB モードは USB の先のパソコンしか相手にしない | `lg` が一覧に出ない、つながらない、または Wi-Fi で行く |

---

## 1. 事前準備（通話前〜導入）

### 1-1. このフォルダを両方の PC に置く

1. GitHub のこのブランチから ZIP をダウンロード（または杉井さんから渡されたフォルダを使う）。
2. `experiments\vd-wired-bridge` の中身（`precheck.ps1` など）が **`lg` と 友だちのパソコンの両方** の `C:\geaspec-exp` の **直下に並ぶように** コピーする（`C:\geaspec-exp\vd-wired-bridge\precheck.ps1` のように二重フォルダにしない）。
   ※ステップ 1（無線）だけ試す間は、友だちのパソコンには置かなくて OK です。
3. スクリプトの動かし方（以下、毎回この形）：
   1. スタート ボタンを右クリック →「**ターミナル (管理者)**」（または「**Windows PowerShell (管理者)**」）。「このアプリがデバイスに変更を加えることを許可しますか?」→「**はい**」。
   2. 次の 3 行を入れる（1 行ずつ Enter、またはまとめて貼って Enter）。
      ```powershell
      cd C:\geaspec-exp
      Set-ExecutionPolicy -Scope Process Bypass -Force
      Get-ChildItem *.ps1 | Unblock-File
      ```
   3. あとは `.\precheck.ps1` のように実行する。設定を変えるスクリプトは、**変更する前に「これから次のことをします」と出して `続けますか？ (y/N)` と聞きます**。`y` を入れたときだけ変更します。

### 1-2. Tailscale（`lg`・友だちのパソコン・友だちの Quest）

1. 3 台とも **共有アカウント（同じ tailnet）** でログインしていること。
2. タスクバー（または Quest の Tailscale アプリ）で「**Connected**」になっていること。
3. `lg` の Tailscale 名は `lg`、アドレスは **`100.107.188.126`**。スクリプトの既定の相手は `lg`（名前を引けない環境では自動で `100.107.188.126` にフォールバック）です。別の名前に変えたときだけ `-Target <名前またはIP>` を付けてください。
4. 杉井さんは通話前に `lg` で `tailscale status` を実行し、**友だちのパソコンの `100.x`** と **友だちの Quest の `100.y`** をメモしておきます。

### 1-3. VD Streamer（`lg`）

1. `lg` に **ベータ版 Streamer** を入れる：`https://download.vrdesktop.net/files/beta/VirtualDesktop.Streamer.Setup.exe`
2. Streamer の画面で、ユーザー名の欄（「**Meta Username**」など）に **友だち（借り手）の Meta ユーザー名** を入れて「**SAVE**」。
3. 「**Allow remote connections**」に **チェックを入れる**（手順 A-4-2 で外して比べます）。
4. `lg` は **起動したまま・スリープしない** ようにしておく。

### 1-4. ステップ 1：無線テスト（先に必ず実施、約 10〜15 分）

1. `lg` で見張りを動かしておく（管理者でなくてよい）：
   ```powershell
   .\show-vd-connection.ps1 -Watch -BorrowerPcIp <友だちPCの100.x> -QuestIp <Questの100.y>
   ```
2. 友だちの Quest で **Tailscale がオン** になっていることを確認し、Virtual Desktop を開いて **`lg`** につながるか試す。
3. 杉井さんは `lg` で `tailscale ping <友だちのQuest>`（direct / DERP）、`show-vd-connection.ps1` の相手 IP、VD の Performance overlay の数字と体感を `record-sheet.md` に記録する。
4. 無線が成功し、友だちが「有線も試していいよ」と言ったら、下の 1-5 以降（有線の準備・手順 A）へ進む。

### 1-5. Quest の VD をベータに（有線を試すとき）

1. Quest のアプリ一覧で **Virtual Desktop のアイコンを長押し** →「**設定**」（Settings）→「**リリースチャンネル**」（Release Channels）→「**BETA**」を選ぶ。
2. 出てこないときは、スマホの Meta Horizon アプリ → ストア → Virtual Desktop → リリースチャンネル から選ぶ。
3. 更新が来るまで数分かかることがあります。VD を開き、設定のどこかに出るバージョンが **1.34.19 以上** か確かめる。

### 1-6. Horizon OS のバージョンを記録

1. Quest の「**設定**」→「**システム**」→「**ソフトウェアアップデート**」（または「情報」）。
2. 出ているバージョンの文字を **そのまま** 記録表に書く（v2.4 / v2.5 との対応は分かっていないので、写すだけで OK）。

### 1-7. 用意するもの（有線）

- **データ通信できる USB-C ケーブル**（充電専用はダメ。Quest 付属の線や USB 3 の線がよい）。
- `record-sheet.md`（記録表）と `sugii-script.md`（杉井さん用台本）。

---

## 2. 有線前の事前チェック（約 5〜10 分）

1. （速さも測りたいときだけ）**`lg` で**（管理者のターミナル）：
   ```powershell
   .\speed-server.ps1
   ```
   `続けますか？ (y/N)` → `y`。「**待っています…**」と出たらそのまま。
2. **友だちのパソコンで**（管理者でなくてよい）：
   ```powershell
   .\precheck.ps1
   ```
3. 最後の「**まとめ**」を記録表に写す（このパソコンの Tailscale IP、`lg` への経路、遅れ、速さ）。見方：

   | 項目 | よい | まあまあ | だめ |
   |---|---|---|---|
   | Tailscale の経路 | `direct（直接）` | `最初は DERP、のちに direct` | `DERP（中継）` |
   | 往復の遅れ（平均） | 20 ms 未満 | 40 ms 未満 | 60 ms 以上 |
   | `lg` → 友だちの PC の速さ | 80 Mbps 以上 | 40 Mbps 以上 | 30 Mbps 未満 |

4. `lg` の speed-server は 5 回測ると自動で終わります。途中でやめるときは **Ctrl+C** で止めてください（どちらでも一時ルールは消えます）。
   **ウィンドウの × で閉じると、ファイアウォールの一時ルールが残ります。** 閉じてしまったら、`lg` の管理者ターミナルで `.\speed-server.ps1 -Cleanup` を実行してください。

**direct にならないとき**：友だちのパソコンの回線を変える（スマホのテザリング ↔ 別の Wi-Fi）。`tailscale netcheck` に `MappingVariesByDestIP: true` や `UDP: false` が出る回線は直接になりにくいです。DERP のままでも実験は進められますが、記録表に「DERP」と書いてください（遅れの数字がまったく変わるため）。

> 実験のあいだに経路が変わることがあります。各テストの直前に `tailscale ping lg` を 1 回打ち、`via <数字>:<数字>` なら direct、`via DERP(...)` なら中継、と記録してください。

---

## 3. 手順 A：USB（約 30 分）

### A-1. USB をつないで、新しいネットワークを確かめる

1. 友だちのパソコンの管理者ターミナルで（USB をつなぐ **前** に）：
   ```powershell
   .\adapters.ps1 -Before
   ```
2. Quest の **Tailscale をオフ** にし、**Wi-Fi もオフ** にする（Quest 自身の Tailscale ではなく、USB → パソコンの Tailscale で通るかを見るため）。
3. Quest で **VD を開いてから**、USB ケーブルで Quest と友だちのパソコンをつなぐ。
4. Quest に出た画面の文言を **そのまま記録** する。
   - VD のネットワーク（USB）に関する許可 →「**許可**」。
   - 「Meta Quest Link を有効にしますか」のような Link の案内 →「**キャンセル**」（Link は使いません）。
   - 「データへのアクセスを許可」（ファイル）→「**拒否**」で OK。
5. 友だちのパソコンで：
   ```powershell
   .\adapters.ps1
   ```
   「**USB をつないだあとに新しく出た・つながったもの**」を見る。
   - **出た**、IPv4 が `192.168.x.x` など → そのまま A-3 へ。
   - **出た**、IPv4 が `169.254.x.x` か空 → 友だちが大丈夫なら A-2 へ（難しそうならここで記録して終了でも OK）。
   - **何も出ない** → 「6. うまくいかないとき」の **A-0**（友だちに負担をかけないよう、無理せず記録して終了でも OK）。
   - 出た **番号（Index）と Description** を記録表に書く。

### A-2. （169.254 のとき・友だちが OK なら）インターネット接続の共有でアドレスを配る

Quest がアドレスをもらえず、インターネットにも出られない状態です。Windows の「インターネット接続の共有」で配ります。

1. `Win + R` →「`ncpa.cpl`」→ Enter（「ネットワーク接続」が開く）。
2. パソコンがいまインターネットに使っているもの（ふつうは「**Wi-Fi**」）を右クリック →「**プロパティ**」→「**共有**」タブ。
3. 「**ネットワークのほかのユーザーに、このコンピューターのインターネット接続をとおしての接続を許可する**」にチェック。
4. 「**ホーム ネットワーク接続**」で、A-1 で新しく出たアダプター（USB のもの）を選ぶ →「**OK**」。
5. もう一度 `.\adapters.ps1` → USB のアダプターが `192.168.137.1` になっていれば OK。
   ※モバイル ホットスポットも同じしくみを使うので、手順 A のあいだはホットスポットを使わないでください。

### A-3. 転送を有効にする

**先に止めておくもの**：WSL（`wsl --shutdown`）、Docker Desktop、Hyper-V の仮想マシン、Tailscale 以外の VPN。動いていると、スクリプトが「ぶつかるかもしれない」と止まります。

A-1 で記録した **番号** を付けて実行します（`23` のところを実際の番号に）：

```powershell
.\bridge-on.ps1 -Side Usb -InterfaceIndex 23
```

1. **自動の事前チェック**：最初に Tailscale がオンで `lg`（`100.107.188.126`）に届くか（`tailscale ping`、direct か DERP か）を確認します。届かなければ何も変えずに止まります。
2. 「**選びました:**」の行が、A-1 で新しく出たアダプター（USB のもの）か確かめる。ちがったら `N` でやめる。
3. 「**これから次のことをします**」に、相手 `lg`（`100.107.188.126`）、(1) IP 転送を有効、(2) NAT を作る、と出る。内容を見て `y`。
   - ふだんの Wi-Fi・有線・USB の LAN アダプター（ドック）・vEthernet・VPN は「**選べません**」と止まります（安全のため）。
   - 「すでに Windows の NAT があります」「ぶつかるかもしれないネットワーク」で止まったら → 「6. うまくいかないとき」の該当行へ。
   - 途中で失敗・Ctrl+C で中断したときは、スクリプトがその場で自動的に元に戻します。「一部戻せませんでした」と出たときだけ `.\bridge-off.ps1` を実行。
4. 「**できました**」と出たら、余裕があれば **もう 1 つ** 管理者ターミナルを開いて見張りを動かす：
   ```powershell
   cd C:\geaspec-exp; Set-ExecutionPolicy -Scope Process Bypass -Force
   .\watch.ps1
   ```
5. **`lg` で**、見張りを動かしておく（管理者でなくてよい）：
   ```powershell
   .\show-vd-connection.ps1 -Watch -BorrowerPcIp <友だちPCの100.x> -QuestIp <Questの100.y>
   ```

### A-4. Quest の VD で `lg` が出るか（テストの本番）

各テストの前に `tailscale ping lg` で direct / DERP を記録します（`bridge-on.ps1` の直後ならその結果を使って OK）。

| テスト | Quest の Wi-Fi / Tailscale | `lg` の Allow remote connections | 見ること |
|---|---|---|---|
| **A-4-1** | 両方オフ | **オン** | 一覧に `lg` が出るか。つながるか。相手は友だち PC の `100.x` か |
| **A-4-2** | 両方オフ | **オフ** | Tailscale だけで通るか（仮説 1 と 2 の区別） |
| **A-4-3** | **Wi-Fi オン** / Tailscale オフ | オン | Wi-Fi があると USB を使うか、Wi-Fi で行くか |

1. Quest で VD を開き、PC の一覧（「**Computers**」など）を見る。**`lg` が出るか** と、出た画面の文言を記録。
2. `lg` を選んでつなぐ。つながったら：
   - **`lg` の画面**：`show-vd-connection.ps1` の行を記録。
     - `相手 <友だちPCの100.x> … Tailscale 経由（友だちの PC ＝有線ブリッジ成功）` → **仮説 1 が当たり**
     - `相手 <Questの100.y> … Tailscale 経由（友だちの Quest 直接）` → Quest の Tailscale がオフになっていない
     - `インターネット直（Tailscale ではない）` → **仮説 2**。A-4-2 で Allow remote を外して比べる
   - **友だちのパソコンの `watch.ps1`**：「Quest の側：Quest へ ○○ Mbps」が数十 Mbps になっていれば **映像は USB を流れている**。「NAT を通った通信」に `→ 100.107.188.126:... ← lg（Tailscale）へ` の行が出ていれば、Quest → 友だちのパソコン → Tailscale → `lg` の道を通っている。
3. つながったら **遅れ・ビットレート・カクつき** を測る（下の「計り方」）。
4. A-4-2 のときは、`lg` の Streamer で Allow remote connections を外して「SAVE」（あれば）→ Quest の VD をいったん閉じて開き直す。

#### 計り方（各テスト 3〜5 分）

1. VD の設定 →「**Streaming**」タブ →「**Performance overlay**」（「Show performance overlay」など）をオンにする。
2. 30 秒じっとする → 30 秒首を振る。表示される数字（**Latency（合計の遅れ）、Networking、Decoding、Bitrate、FPS** など）を記録表に写す。Quest のスクリーンショット（Meta ボタン＋トリガー）も撮っておくと楽です。
3. SteamVR ホームか VRChat で **3 分** 動かす。カクつき・止まった回数、首を振ったときの黒いふち、手の遅れを **5 段階** で記録。

#### 成功・失敗の見分け方

- **成功（ねらいどおり）**：`lg` が一覧に出て映る ＋ `show-vd-connection` の相手が **友だちのパソコンの `100.x`** ＋ `watch.ps1` の「Quest の側」が数十 Mbps。
- **半分成功**：映るが、相手が **グローバル IP**（Tailscale を通っていない）、**Quest の `100.y`**（Quest の Tailscale 経由）、または Quest の側がほぼ 0 Mbps（Wi-Fi で流れている）。
- **失敗**：`lg` が一覧に出ない、出てもつながらない。→ 上の「ダメだったときに見るべき表示（4 か所）」と「6. うまくいかないとき」を見て、出た文言をそのまま記録。

### A-5. 手順 A の片づけ

```powershell
.\bridge-off.ps1
```
**USB を抜く前に** 実行します。`y` →「元に戻しました」。A-2 をした場合は、`ncpa.cpl` →「Wi-Fi」→「プロパティ」→「共有」→ チェックを外す →「OK」。そのあと USB を抜く。

---

## 4. 手順 B：ホットスポット（任意・くらべる用、約 15 分）

※友だちに余裕があるときだけ実施します。

1. 友だちのパソコン：「設定」→「**ネットワークとインターネット**」→「**モバイル ホットスポット**」→「**インターネット接続を共有する**」で今の回線（Wi-Fi など）を選ぶ →「**プロパティ**」の「編集」でネットワーク名・パスワードを確認（帯域は **5 GHz** があれば 5 GHz）→ いちばん上のスイッチを **オン**。
2. Quest の Tailscale はオフのまま、Wi-Fi をオンにしてパソコンのホットスポットにつなぐ。
3. 友だちのパソコン（管理者）で：
   ```powershell
   .\bridge-on.ps1 -Side Hotspot
   ```
   `y`。範囲が `192.168.137.0/24` と出るはずです。
4. もう 1 つのターミナルで `.\watch.ps1`、`lg` で `.\show-vd-connection.ps1 -Watch`。
5. **B-1**（Allow remote オン）、**B-2**（Allow remote オフ）を、A-4 と同じように試して記録する。
6. 片づけ：**ホットスポットを止める前に** `.\bridge-off.ps1` → そのあとホットスポットのスイッチを **オフ**。

---

## 5. 記録表

`record-sheet.md` に書きます。いちばん大事なのは次の 5 つです。

1. **Tailscale が direct か DERP か**（無線・有線それぞれの直前の `tailscale ping`）
2. **`lg` が一覧に出たか／つながったか／VD の画面の文言そのまま**
3. **`adapters.ps1` の結果**（出たか、Description、IPv4）
4. **`show-vd-connection` の相手のアドレスと種類**（友だち PC の `100.x` か、Quest の `100.y` か、グローバル IP か、来ないか）
5. **VD の表示する遅れ（Latency・Networking）とビットレート、体感（5 段階）**

---

## 6. うまくいかないとき（画面の文言ごと）

VD の英語の文言は版によって少しちがいます。**出た文言をそのまま記録** してから、近いものを見てください。

| 出たもの | 考えられること | やってみること |
|---|---|---|
| `adapters.ps1` で **何も新しく出ない**（**A-0**） | 充電専用の線／Quest で許可していない／VD は「USB の先の PC に Streamer があるとき」だけ USB を使う（分からないこと） | ①線を替える ②Quest の許可の画面を探す ③友だちに無理をさせない範囲で、ここで「Streamer なしでは USB アダプターが出ない」と記録して終了して OK（もし友だちが OK ならパソコンにもベータ版 Streamer を入れて再確認） |
| PC の一覧に **何も出ない**／`No computers found` など | Quest がクラウドに届いていない（Wi-Fi オフで USB にインターネットがない）／ユーザー名ちがい | ①A-2（共有）をしたか ②`lg` の Streamer のユーザー名が友だちのものか ③A-4-3（Wi-Fi オン）で出るか |
| 一覧に友だちの PC だけ出て **`lg` が出ない** | `lg` の Streamer が止まっている／ベータでない／VD の USB モードが USB の先の PC しか出さない | `lg` で Streamer を開き直す。`show-vd-connection.ps1` に「VD のプロセス」が出るか確認。それでも出なければ「USB モードは USB の先の PC のみ」の有力な証拠として記録 |
| `Not on same network` など「同じネットワークにない」 | クラウドでは見つかったが、遠い PC として扱われ、Allow remote が オフ | Allow remote を オン にして比べる（記録すること自体が結果です） |
| `Computer is unreachable`／`Unable to connect` など「届かない」 | 見つかったが道が通っていない | `watch.ps1` の「NAT を通った通信」に `← lg（Tailscale）へ` が **出ない** → Quest がパソコンの Tailscale へ行っていない（Wi-Fi 側へ出た／USB が出口になっていない）。**出るのにつながらない** → `lg` のファイアウォール（VD Streamer の許可が「パブリック」で止まっている等）か Tailscale の ACL |
| つながるが **カクつく** | DERP 中継／速さ不足／ホットスポットの電波 | `tailscale ping lg` で DERP か確認。VD のビットレートを下げる（例：50 Mbps）。速さが足りないときは回線を変える |
| `bridge-on.ps1` が「**`lg` から tailscale ping の返事がありません**」で止まる | `lg` の電源・スリープ・Tailscale が落ちている、または共有アカウントで接続されていない | `lg` の状態と `tailscale status` を確認（何も変更せずに止まっています） |
| `bridge-on.ps1` が「**すでに Windows の NAT があります**」で止まる | Hyper-V・WSL・Docker などが NAT を使っている（Windows の NAT は 1 つだけ） | `.\bridge-on.ps1 -Side Usb -Mode Route` を試す（Tailscale 管理画面でルート承認、`lg` は accept-routes オン）。または一時的にその NAT を使うソフトを止める |
| `bridge-on.ps1` が「**ぶつかるかもしれないネットワークが動いています**」で止まる | WSL2・Hyper-V（vEthernet）や別の VPN が動いている。これらは見えない NAT を使うことがある | `wsl --shutdown`、Docker Desktop を終了、VPN を切ってからもう一度。止められないときは `-Mode Route` |
| `bridge-on.ps1` が「**選べません**」で止まる | 選んだ番号がふだんのインターネットの出口（Wi-Fi・有線・USB の LAN・ドック）や vEthernet・VPN | `.\adapters.ps1` で、USB をつないだあとに **新しく出た** 番号を選び直す |
| `bridge-on.ps1` が「**すでに転送が有効です**」「**前回の NAT が残っています**」で止まる | 前回の片づけ忘れ | `.\bridge-off.ps1` を先に実行 |
| 「**Tailscale のネットワークが見つかりません／切れています**」 | Tailscale が止まっている | タスクバーの Tailscale →「Connect」 |
| `precheck.ps1` の速さが「**未測定**」 | `lg` で speed-server が動いていない／終わった | 速さを測りたいときだけ `lg` で `.\speed-server.ps1` を動かしてからもう一度 |

### 時間が余ったら（任意）：Exit Node

調査メモのテスト③。`lg` を友だちのパソコンのインターネットの出口にすると、Quest も `lg` と同じグローバル IP から出るので、VD が「同じネットワーク」と思うかを見られます。

1. `lg`：`tailscale set --advertise-exit-node` → Tailscale の管理画面で `lg` の「Edit route settings」→「Use as exit node」を承認。
2. 友だちのパソコン：`tailscale set --exit-node=lg --exit-node-allow-lan-access`
3. A-4 か B と同じように試す。
4. 戻す：友だちのパソコン `tailscale set --exit-node=`、`lg` `tailscale set --advertise-exit-node=false`。
   ※このあいだ、友だちのパソコンのインターネットは全部 `lg` 経由になります。

---

## 7. 元に戻す（最後に必ず）

1. 友だちのパソコン：**USB を抜く・ホットスポットを止める前に** `.\bridge-off.ps1`（「元に戻しました」か「NAT はありません」と出れば OK）。
   - 記録ファイルが無くても（または壊れていても）安全に動きます（名前 `GeaspecVdBridge` の NAT を探して消し、残りの確認方法を表示します）。
   - IP 転送は「いまだけ」（ActiveStore）の設定なので再起動で消えますが、**Windows の NAT（`GeaspecVdBridge`）は再起動しても残ります**。画面を閉じた・再起動したあとでも、必ず新しい管理者 PowerShell で `cd C:\geaspec-exp` → `Set-ExecutionPolicy -Scope Process Bypass -Force` → `.\bridge-off.ps1` を実行してください。
2. 友だちのパソコン：A-2 の「共有」のチェックを外す。モバイル ホットスポットを オフ。
3. 友だちのパソコン：`-Mode Route` を使った場合は、Tailscale の管理画面（https://login.tailscale.com/admin/machines）→ 友だちのパソコンの「…」→「**Edit route settings**」で、実験で承認したルート（`192.168.137.0/24` など）のチェックを外す。
4. 友だちのパソコン：A-0 で Streamer を入れた場合は、タスクバーから終了（いらなければ「アプリ」からアンインストール）。
5. Exit Node を試した場合は、上の「戻す」を実行。
6. `lg`：Allow remote connections と Meta Username を、実験前の状態に戻す。
7. `lg`：speed-server の一時ルールが残っていないか確かめる（× で閉じた場合の保険。管理者ターミナルで）：
   ```powershell
   .\speed-server.ps1 -Cleanup
   ```
   「一時ルール…はありません」か「消しました」と出れば OK。
8. `lg`：ベータ版 Streamer をふつうの版に戻したいときは、https://www.vrdesktop.net/ からふつうの版の Streamer を入れ直す（上書きでよい）。
9. Quest：Wi-Fi と Tailscale をふだんの状態に戻す。VD をベータから戻したいときは、アイコン長押し →「設定」→「リリースチャンネル」で LIVE（ふつうの版）に戻す。
10. `C:\geaspec-exp` にできた `bridge-state.json` / `adapters-before.json`（やフォルダ自体）は消してかまいません（秘密の値は入っていません）。

---

## ファイルの一覧

| ファイル | どこで | 管理者 | 変更するか | 中身 |
|---|---|---|---|---|
| `friend-guide.md` | 友だちが読む | — | — | 友だち用の 1 ページ手順（やさしい日本語・コピペ用） |
| `sugii-script.md` | 杉井さんが読む | — | — | 通話での案内台本・成功/失敗の見分け方・記録表の埋め方 |
| `record-sheet.md` | 杉井さんが書く | — | — | 記録表（無線＋有線） |
| `precheck.ps1` | 友だちの PC | いらない | しない | Tailscale で `lg`（`100.107.188.126`）への direct/DERP・遅れ・速さ |
| `speed-server.ps1` | `lg` | いる | 一時ルールを作って最後に消す（残ったら `-Cleanup`） | 速さを測るためにデータを送る |
| `adapters.ps1` | 友だちの PC | いらない | しない | USB で新しく出た・つながったネットワークを表示 |
| `bridge-on.ps1` | 友だちの PC | いる | する（先に `lg` への `tailscale ping` チェック、確認を取る、失敗・中断したらその場で戻す） | Quest の側と Tailscale の側（`lg`）をつなぐ |
| `bridge-off.ps1` | 友だちの PC | いる | 元に戻す | bridge-on の変更を戻す |
| `bridge-common.ps1` | — | — | — | bridge-on / bridge-off / precheck が使う共通の関数（直接は実行しない） |
| `watch.ps1` | 友だちの PC | いる | しない | 流れる量・Quest のアドレス・NAT の通信（`lg` あて強調）を 2 秒ごとに表示 |
| `show-vd-connection.ps1` | `lg` | いらない | しない | VD に「どこから」つながっているか（友だち PC / Quest / 直の判定） |

## 調べた資料

- 調査メモ：`Obsidian/Storage2026/調査/2026-12-03 Geaspec：Virtual Desktop を中継に通せるか（Gemini）.md`（VD は IP の手入力不可、Meta ユーザー名でクラウド経由で見つける、ローカル発見は UDP ブロードキャストで Tailscale を通らない、Windows ホットスポット＋WinNAT の例 [NightMean/Tailscale-WiFi-Bridge](https://github.com/NightMean/Tailscale-WiFi-Bridge)、トラベルルーター＋Tailscale の成功例）
- [UploadVR：Virtual Desktop Beta Adds Wired USB Support On Quest Headsets](https://www.uploadvr.com/virtual-desktop-beta-adds-wired-usb-support-on-quest-headsets/)
- [DTF：Virtual Desktop стал поддерживать подключение через USB](https://dtf.ru/5226633-virtual-desktop-stal-podderzhivat-podklyuchenie-cherez-usb)
- [VR.org：Steam Link wired USB NCM public beta](https://vr.org/articles/steam-link-wired-usb-ncm-quest-public-beta-2026)（Steam Link の同じしくみ。Wi-Fi なしで見つからなかった件、USB にインターネットが要る件）
- どの資料も「USB のときに VD が **別の PC（Tailscale の先の `lg`）** を探せるか」には触れていません。だからこの実験をします。
