# 杉井さん用 案内台本（通話で友だちを案内しながら `lg` で確認する）

この台本は、借り手役の友だち（Windows PC＋Quest、共有アカウントの Tailscale 導入済み）と通話しながら実験するときの進行表です。

- **貸し手 PC**：`lg`（Tailscale アドレス **`100.107.188.126`**、コワーキングの有線 LAN）
  - ※`home-pc` は大学から借りている PC なので使いません。
- **友だちに渡す手順書**：[friend-guide.md](friend-guide.md)（1 ページ・コピペ中心）
- **記録する先**：[record-sheet.md](record-sheet.md)（通話中に杉井さんが埋める）
- **進め方の原則**：
  1. **先に無線（Quest の VD → Quest の Tailscale → `lg`）** を試す。
  2. 無線が成功して、友だちが「有線も試していいよ」と言ったら **有線（Quest → USB → 友だちの PC → Tailscale → `lg`）** を試す。
  3. 友だちに難しい操作（`ncpa.cpl` の共有や PC 側への Streamer 追加）を無理にさせない。難しそうならその時点で記録を取って切り上げる。

---

## 0. 通話前に杉井さんが `lg` で済ませておくこと（10 分）

1. **`lg`（`100.107.188.126`）の状態確認**：
   - コワーキングの有線 LAN につながっている、スリープしない設定になっている。
   - タスクバーの Tailscale が **Connected**。
   - ターミナルで `tailscale status` を打ち、下の 3 つのアドレスを `record-sheet.md` に控えておく（超重要：あとで `show-vd-connection.ps1` を見て「友だちの PC 経由」か「Quest 直接」か見分けるため）：
     - `lg`：`100.107.188.126`
     - 友だちの PC：`100.x.x.x`
     - 友だちの Quest：`100.y.y.y`
2. **`lg` の VD Streamer の設定**：
   - ベータ版 Streamer を入れておく（有線も試す可能性があるため）。
   - Meta Username 欄に **友だちの Meta ユーザー名** を入れて **SAVE**。
   - **Allow remote connections** にチェック（まずはオンで開始）。
   - 念のため SteamVR ホームか VRChat を開ける状態にしておく。
3. **`lg` に実験フォルダ（`C:\geaspec-exp`）を置き、見張りコマンドを準備**：
   ```powershell
   cd C:\geaspec-exp
   Set-ExecutionPolicy -Scope Process Bypass -Force
   Get-ChildItem *.ps1 | Unblock-File
   .\show-vd-connection.ps1 -Watch -BorrowerPcIp <友だちPCの100.x> -QuestIp <Questの100.y>
   ```
   （IP がまだ分からなければ `.\show-vd-connection.ps1 -Watch` だけでも OK。）
   - 速さも測りたいときは、もう 1 つ管理者ターミナルで `.\speed-server.ps1` を起動しておく（終わったら Ctrl+C。× で閉じない）。
4. **友だちに渡しておくもの**：
   - `friend-guide.md` のリンクまたはテキスト
   - 実験フォルダ（ZIP または該当フォルダ一式）

---

## 1. 通話の導入（2 分）

### 言うこと（目安）
> 「今日はありがとう！まず最初に、Quest だけで無線で `lg` につながるか 10〜15 分くらい試させてほしい。パソコンは最初は一切触らないよ。
> 無線がうまくいって、もし大丈夫そうなら、そのあと USB でパソコンにつなぐ実験（30 分くらい）も試せたら嬉しいけど、途中でやめたくなったらすぐ終われるし、パソコンの設定もコマンド 1 本で元に戻るよ。もし画面を閉じちゃっても手順書の一番上にある 3 行を貼れば確実に元に戻せるから安心してね。」

---

## 2. ステップ 1：無線テスト（Quest の VD → Tailscale → `lg`、約 10〜15 分）

### 案内する順番とセリフ
1. **バージョン確認（記録用）**
   > 「最初に 2 つだけ数字を教えてほしいな。Quest の設定 → システム → ソフトウェアアップデートに出てるバージョンと、Virtual Desktop を開いたときのバージョンが分かれば教えて！」
   - → `record-sheet.md` の基本情報に記入。
2. **Tailscale 確認**
   > 「Quest で Tailscale がオンになってるか見てもらえる？共有アカウントでつながってれば OK。」
   - 杉井さんは `lg` で `tailscale ping <友だちのQuest名またはIP>` を 1 回打ち、**direct か DERP か** を `record-sheet.md` に記入。
3. **VD で `lg` に接続**
   > 「じゃあ Quest で Virtual Desktop を開いて、Computers の一覧に `lg` が出るか見てみて。出たら押してみて！」

### ここで見えたら成功／失敗
| 見る場所 | 成功のサイン | 失敗・注意のサイン |
|---|---|---|
| **Quest の VD** | 一覧に `lg` が出てデスクトップが映る | `No computers found` / `lg` が出ない → `lg` の Streamer のユーザー名・起動確認。<br>`Computer is unreachable` → `lg` のファイアウォールか Allow remote 確認。 |
| **`lg` の `show-vd-connection.ps1`** | `相手 <Questの100.y> ... Tailscale 経由（友だちの Quest 直接）` | `インターネット直（Tailscale ではない）` → Allow remote 経由で直接来ている。記録に残す。 |
| **体感・Overlay** | VD の Performance overlay で Latency / Networking / Bitrate / FPS を 30 秒じっと＋30 秒首振りで聞く | カクつくときは `tailscale ping` が DERP か確認。 |

### 無線が終わったあとの分岐確認
> 「無線ありがとう、ばっちり確認できた！（※失敗したなら原因を記録してここで終了でも OK）
> ここから先は任意なんだけど、もし時間と気力が大丈夫なら、次は『Quest を USB でパソコンにつないで `lg` につながるか』も試していい？
> 実は VD の USB モードで『USB の先のパソコンじゃない別の PC（`lg`）』につながるかはまだ分かってない実験なんだ。つながらなくても表示を読むだけでめっちゃ価値があるよ。どうする？」

- 相手が「やめとく／時間ない」→ **ここで終了！** お礼を言って終了（設定変更ゼロなので片づけ不要）。
- 相手が「いいよ」→ **ステップ 2 へ**（必要なら Quest の VD をベータ 1.34.19 以上に切替えてもらう。すでにベータならそのまま）。

---

## 3. ステップ 2：有線の準備＆事前チェック（約 5〜10 分・`friend-guide.md` ステップ 2）

### 案内する順番とセリフ
1. **友だちの PC でフォルダ配置＆管理者 PowerShell を開いてもらう**（`friend-guide.md` のステップ 2 をそのまま見ながら）
   > 「`friend-guide.md` のステップ 2 を見て、`C:\geaspec-exp` の**直下に `precheck.ps1` とかが並ぶように**中身を置いたら、スタートボタン右クリック → 『ターミナル (管理者)』を開いて、最初の 3 行をコピペして Enter してくれる？」
   - ※もし「ファイルが見つかりません」と出たら、`C:\geaspec-exp\vd-wired-bridge\precheck.ps1` のように二重フォルダになっていないか確認してもらう。
2. **事前チェック（何も変えない）**
   > 「次に `.\precheck.ps1` を貼って Enter してみて。30 秒くらい待って、最後の『まとめ』を読み上げてもらえる？」
   - **杉井さんが確認・記録すること**：
     - 友だちの PC の Tailscale IP（`100.x.x.x`）→ `lg` の `show-vd-connection.ps1 -Watch -BorrowerPcIp ...` に反映しておくと見分けが確実！
     - Tailscale の経路（`direct（直接）` か `DERP（中継）` か）
     - `tailscale ping` の平均 / 最大 ms、速さ（`speed-server.ps1` を動かしていれば Mbps）
   - **失敗のサイン**：`応答なし` や `Logged out` → 友だちの PC の Tailscale がオンか、`lg` が生きているか確認。`lg` に届かない状態では進めない。

---

## 4. ステップ 3：USB 接続と `bridge-on.ps1`（約 10 分・`friend-guide.md` ステップ 3）

### 案内する順番とセリフ
1. **つなぐ前の記録**
   > 「ここからステップ 3 ね。USB をさす前に、`.\adapters.ps1 -Before` を貼って Enter してみて。」
2. **Quest 側の準備（超重要：Quest の Tailscale を切る！）**
   > 「ここだけ大事なポイントで、Quest の **Tailscale をオフ** にして、**Wi-Fi もオフ** にしてもらえる？Quest 自身の無線じゃなくて、USB → パソコンの Tailscale で通るかをちゃんと見たいんだ。」
   - ※Quest の Tailscale がオンのままだと、Quest 自身が `100.107.188.126` を握ってしまい、パソコン経由のブリッジか判定できなくなる。
3. **VD を開いてから USB 接続**
   > 「Quest で Virtual Desktop を開いた状態にして、USB ケーブルでパソコンにつないでみて。Quest の画面に何かポップアップが出たら、そのまま読んでくれる？」
   - VD の USB ネットワーク許可 →「**許可**」
   - Meta Quest Link の案内 →「**キャンセル**」
   - ファイルアクセス →「**拒否**」で OK
   - **出た文言をそのまま `record-sheet.md` に書く。**
4. **新しく出たネットワークを確認**
   > 「つないだら、パソコンで `.\adapters.ps1` を貼って Enter してみて。『新しく出た・つながったもの』に何番と IPv4 が出たか教えて！」

### `adapters.ps1` の結果による分岐
- **パターン A：新しい行が出て、IPv4 が `192.168.x.x` など** → そのまま次の `bridge-on.ps1` へ！
- **パターン B：新しい行が出たが、IPv4 が `169.254.x.x` または空**
  - 「アドレスがまだ配られていない」状態。`README.md` の A-2（Windows のインターネット接続の共有 `ncpa.cpl`）が必要。
  - **判断**：友だちに「ちょっとだけ Windows のネットワーク共有のチェックを入れる手順になるけど、やってみる？難しそうならここで『169.254 だった』と記録して終わりでも全然いいよ」と確認する。
- **パターン C：何も出ない**
  - ① 充電専用ケーブルの可能性 → 別ケーブルがあれば試す。
  - ② Quest で USB ネットワーク許可が出ていない → VD を開き直す／ケーブル抜き差し。
  - ③ **分からないこと（仮説 3 関連）**：USB の先の PC に VD Streamer が入っていないと USB NCM 自体が立ち上がらない可能性がある。
  - **判断**：友だちの PC に VD Streamer を入れるのは負担が増えるので、相手が「入れてもいいよ」と言わない限り無理せず **「Streamer なしでは USB アダプターが出なかった」と記録して終了** して OK。

5. **ブリッジをオンにする**
   > 「じゃあ出た番号（たとえば `23`）を入れて、`.\bridge-on.ps1 -Side Usb -InterfaceIndex 23` を貼って Enter してみて。
   > 最初に `lg` に届くか自動でチェックして、『これから次のことをします』って出るから、中身を見て大丈夫そうなら `y` で Enter してね。」
   - 杉井さんが確認すること：
     - 事前チェックで `lg（100.107.188.126）に届きました`（direct / DERP）が出たか。
     - 選ばれたアダプターがふだんの Wi-Fi ではなく USB のものか（スクリプト側でも出口付きアダプターは自動ブロックされる）。
     - 「**できました**」と出たか（もし途中で失敗したらスクリプトが自動で元に戻す）。

---

## 5. ステップ 4：有線テスト本番と「ダメだったときに見るべき表示」（約 10 分・`friend-guide.md` ステップ 4）

- 余裕があれば、友だちにもう 1 つ管理者 PowerShell を開いてもらい、`friend-guide.md` ステップ 4 の **3 行**（`cd C:\geaspec-exp` / `Set-ExecutionPolicy -Scope Process Bypass -Force` / `.\watch.ps1`）を貼って見張り画面を出してもらう（新しいウィンドウでは `cd` と `Set-ExecutionPolicy` が再度必要）。

### 試す順番（無理のない範囲で）
各テストの直前に、友だちの PC で `tailscale ping lg`（または `bridge-on.ps1` の直後ならその結果）で direct / DERP を記録する。

1. **A-4-1（本番・最優先）**：Quest Wi-Fi オフ・Quest Tailscale オフ・`lg` の Allow remote **オン**
   > 「Quest の Virtual Desktop の一覧（Computers）を見てみて！`lg` は出てる？何か英語が出てたらそのまま読んでくれる？」
   - 出たら `lg` を押してつなぐ。つながったら Overlay の数字（Latency / Networking / Bitrate / FPS）と体感を記録。
2. **A-4-2（A-4-1 でつながったときだけ）**：`lg` の Allow remote を **オフ** にして SAVE → Quest の VD を一度閉じて開き直す
   - 目的：Tailscale（`100.107.188.126`）経由で通っているか（仮説 1）か、インターネット直（仮説 2）かを切り分ける。
3. **A-4-3（A-4-1 で一覧に出なかった／つながらなかったとき）**：Quest の Wi-Fi を **オン**（Quest の Tailscale はオフのまま）にして `lg` が出るか・USB と Wi-Fi のどちらを流れるか見る。

### 成功・半分成功・失敗の見分け方
- **◎ 成功（仮説 1・ねらいどおり）**：
  - `lg` が映る ＋ **`lg` の `show-vd-connection.ps1` の相手が「友だちの PC の Tailscale IP（`100.x`）」** ＋（見られれば）友だち PC の `watch.ps1` の `Quest の側` が数十 Mbps ＆ NAT に `→ 100.107.188.126 ← lg（Tailscale）へ`。
- **△ 半分成功**：
  - 映るが、`show-vd-connection.ps1` の相手が **グローバル IP（インターネット直：仮説 2）**、または **友だちの Quest の `100.y`**（Quest の Tailscale が残っていた）、または `watch.ps1` の Quest の側が 0 Mbps（Wi-Fi で流れている）。
- **× 失敗（仮説 3 など）**：
  - 一覧に `lg` が出ない、または押してもつながらない。

### 【重要】ダメだったときに見るべき 4 つの表示（必ず記録する）
**VD の USB モードが「USB の先の PC 以外（`lg`）」につながるかは未確認です。** ダメだったときは、次の 4 つを必ず見て `record-sheet.md` に残します。

| # | 見る場所 | 何を見るか（友だちに聞く／`lg` で見る） | 分かること |
|---|---|---|---|
| **1** | **Quest の VD 画面** | 一覧に `lg` が出るか・出ないか。出たエラー文言を **英語そのまま**（例：`No computers found` / `Not on same network` / `Computer is unreachable` / `Unable to connect`） | クラウド発見まで行けたか、接続段階で弾かれたか |
| **2** | **友だちの PC：`adapters.ps1`** | USB 接続後に新しく出たアダプターの `Description` と `IPv4`（空 / `169.254` / `192.168`） | USB NCM のネットワーク自体ができているか |
| **3** | **友だちの PC：`watch.ps1`** | ① `Quest の側` の Mbps（0 か増えるか）<br>② `Quest の側に見える相手` に Quest の IP があるか<br>③ `NAT を通った通信` に `→ 100.107.188.126 ← lg（Tailscale）へ` が出るか | Quest の通信が USB を通って `lg` へ向かっているか、それとも PC に届いていないか |
| **4** | **`lg`：`show-vd-connection.ps1`** | VD プロセスが動いているか。接続行が増えるか、増えたなら相手 IP はどれか（友だち PC の `100.x` / Quest の `100.y` / グローバル IP / 増えない） | 通信が `lg` に到達しているか、どの経路で来たか |

---

## 6. ステップ 5：片づけ＆元戻しの確認（絶対にスキップしない・3 分・`friend-guide.md` ステップ 5）

### 案内する順番とセリフ
1. **USB を抜く前に `bridge-off.ps1`**
   > 「ありがとう、めちゃくちゃ助かった！最後にステップ 5 で元に戻すね。**まだ USB を抜かないで**、`.\bridge-off.ps1` を貼って Enter → `y` を押してくれる？『元に戻しました』って出た？」
   - **声に出して「元に戻しました」を確認する。**
   - ※もし先に USB を抜いたり画面を閉じたり再起動してしまった場合でも、**NAT 設定（`GeaspecVdBridge`）は再起動だけでは消えない** ため、必ず新しい管理者 PowerShell で `friend-guide.md` 一番上の 3 行（`cd C:\geaspec-exp` / `Set-ExecutionPolicy -Scope Process Bypass -Force` / `.\bridge-off.ps1`）を実行して「元に戻しました」または「NAT はありません」を確認する。
2. **見張り終了＆USB を抜く**
   > 「`watch.ps1` を開いてたら Ctrl+C で閉じて、USB を抜いて大丈夫だよ！」
3. **Quest を元に戻す**
   > 「Quest の Wi-Fi をオンに戻して、ふだん通りに戻してね（Tailscale も必要ならオンに）。VD をベータにしていて戻したいときはリリースチャンネルを LIVE に戻せるよ。」
4. **もし追加設定を触っていたら一緒に戻す**
   - A-2（`ncpa.cpl` の共有）をした場合：Wi-Fi のプロパティ → 共有のチェックを外す。
   - A-0（友だちの PC に Streamer）を入れた場合：終了／アンインストール。
5. **杉井さんの `lg` 側の片づけ**
   - `show-vd-connection.ps1` を Ctrl+C で止める。
   - `speed-server.ps1` を使った場合、念のため管理者ターミナルで `.\speed-server.ps1 -Cleanup`（「ありません」か「消しました」を確認）。
   - `lg` の VD Streamer の Allow remote connections / Meta Username を元の状態に戻す。

---

## 7. 記録表（`record-sheet.md`）の埋め方

通話中に全部をきれいに書こうとすると大変なので、**通話中は「最低限 5 つ」だけメモ** し、通話後に清書します。

### 通話中に最優先で埋める 5 つ
1. **各テストの Tailscale 経路**：`direct` か `DERP` か、平均 ms（無線と有線でそれぞれ）
2. **Quest の画面文言（そのまま）**：USB 接続時のポップアップと、VD で `lg` を選んだときの表示
3. **`adapters.ps1` の結果**：出たか出ないか、Description、IPv4（`169.254` か `192.168` か）
4. **`lg` の `show-vd-connection.ps1` の相手 IP**：友だち PC の `100.x` か、Quest の `100.y` か、グローバル IP か、来ないか
5. **つながった場合の数字と体感**：Latency / Networking / Bitrate / FPS、体感 1〜5

### 通話後に必ずチェックする欄
- 「どの仮説が当たったか」（仮説 1 / 2 / 3 / その他）
- 「分からないことへの答え」（分かった分だけ記入。「未確認」ならそのまま書く）
- 「片づけ」チェックリスト（友だち側・`lg` 側の両方）
