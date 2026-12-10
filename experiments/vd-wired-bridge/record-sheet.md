# 記録表：VD 無線 → 有線（USB）× Tailscale 実験（貸し手：`lg`）

## 基本情報

- 日付：
- 貸し手 PC：`lg`（Tailscale `100.107.188.126`、コワーキング有線 LAN）
- 友だちの PC の Tailscale IP（`100.x`）：
- 友だちの Quest の Tailscale IP（`100.y`）：
- 友だちの回線（例：自宅 Wi-Fi／スマホ 5G テザリング）：
- Quest の機種：　　　Horizon OS のバージョン（画面の文字のまま）：
- VD（Quest）のバージョン：　　　Streamer（`lg`）のバージョン：
- USB ケーブル：

## ステップ 1：無線テスト（Quest の VD → Quest の Tailscale → `lg`）

| 項目 | 値 |
|---|---|
| `lg` → Quest の `tailscale ping`（direct / DERP、ms） | |
| 一覧に `lg` が出たか／つながったか | |
| VD の画面の文言（そのまま） | |
| `lg` の `show-vd-connection` の相手 IP と種類 | |
| Latency（合計） / Networking / Bitrate / FPS | |
| 体感（1〜5）・3 分のカクつき回数・メモ | |
| 友だちが有線テストにも進むか（進む / ここで終了） | |

## 事前チェック（有線前：友だちの PC の `precheck.ps1` の「まとめ」）

| 項目 | 値 |
|---|---|
| このパソコンの Tailscale IP | |
| Tailscale の経路（`lg` へ direct / DERP） | |
| tailscale ping 平均 / 最大 | |
| ping 平均 / 最大 / 失敗 | |
| `lg` → 友だちの PC の速さ | |
| netcheck の注意（MappingVariesByDestIP / UDP） | |

## USB をつないだとき（`adapters.ps1`）

| 項目 | 値 |
|---|---|
| Quest の Tailscale と Wi-Fi をオフにしたか | |
| Quest に出たポップアップ文言（そのまま） | |
| 新しく出た・Up になったアダプターの番号と Description | |
| 最初の IPv4（`169.254` / 空 / `192.168` など） | |
| インターネット接続の共有（A-2）をしたか | |
| 友だちの PC にも Streamer を入れたか（A-0） | |

## ステップ 2：有線テストごと（ダメだったときも 4 つの表示を必ず記録）

| テスト | 直前の `tailscale ping lg`（direct/DERP, ms） | `lg` が一覧に出たか | VD の文言（そのまま） | つながったか | `lg` の `show-vd-connection` 相手と種類 | `watch` の Quest の側 Mbps | NAT に `← lg（Tailscale）へ` | Latency（合計） | Networking | Bitrate | FPS | 体感 1〜5 | 3 分のカクつき回数 | メモ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A-4-1 USB・Wi-Fi/TS オフ・remote オン | | | | | | | | | | | | | | |
| A-4-2 USB・Wi-Fi/TS オフ・remote オフ | | | | | | | | | | | | | | |
| A-4-3 USB・Wi-Fi オン/TS オフ・remote オン | | | | | | | | | | | | | | |
| （任意）B-1 ホットスポット・remote オン | | | | | | | | | | | | | | |
| （任意）B-2 ホットスポット・remote オフ | | | | | | | | | | | | | | |
| （任意）Exit Node | | | | | | | | | | | | | | |

## どの仮説が当たったか

- [ ] 仮説 1：USB → 友だちの PC → Tailscale → `lg`（`show-vd-connection` の相手が友だち PC の `100.x`）でつながった
- [ ] 仮説 2：つながったが、Tailscale を通らずインターネット直だった（相手がグローバル IP）
- [ ] 仮説 3：USB モードでは `lg` が出ない／つながらない（USB の先の PC 以外には向かわない）
- [ ] その他：

## 分からないことへの答え（分かった分だけ）

1. VD の USB モードで、USB の先の PC 以外（`lg`）を相手にできたか：
2. USB 側のアドレスを誰が配ったか（Streamer なし／共有／その他）：
3. `lg` の Tailscale アドレス（`100.107.188.126`）で届いたか（`show-vd-connection`）：
4. Wi-Fi オフで USB だけでクラウドに届いたか：
5. OS の数字（v2.4 / v2.5）と Quest 設定画面のバージョン：

## 片づけ（最後に必ず確認）

- [ ] 友だちの PC：USB を抜く前に `.\bridge-off.ps1`（「元に戻しました」を声に出して確認）
- [ ] 友だちの PC：A-2（共有）を使ったならチェックを外した
- [ ] 友だちの PC：ホットスポットを使ったならオフにした
- [ ] 友だちの PC：Streamer を入れたなら終了／削除
- [ ] Exit Node を使ったなら戻した
- [ ] 友だちの Quest：Wi-Fi と Tailscale を元に戻した
- [ ] `lg`：`.\speed-server.ps1 -Cleanup` で一時ルールなしを確認
- [ ] `lg`：VD Streamer の Allow remote connections と Meta Username を元に
