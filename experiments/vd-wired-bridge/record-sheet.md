# 記録表：VD 有線（USB）× Tailscale 実験

- 日付：
- ノート PC の回線（例：自宅 Wi-Fi／スマホ 5G テザリング）：
- lender-pc の回線：
- Quest の機種：　　　Horizon OS のバージョン（画面の文字のまま）：
- VD（Quest）のバージョン：　　　Streamer（lender-pc）のバージョン：
- USB ケーブル：

## 事前チェック（precheck.ps1 の「まとめ」）

| 項目 | 値 |
|---|---|
| Tailscale の経路（direct / DERP） | |
| tailscale ping 平均 / 最大 | |
| ping 平均 / 最大 / 失敗 | |
| lender-pc → ノート PC の速さ | |
| netcheck の注意（MappingVariesByDestIP / UDP） | |

## USB をつないだとき

| 項目 | 値 |
|---|---|
| Quest に出た文言（そのまま） | |
| 新しく出たアダプターの番号と Description | |
| 最初の IPv4（169.254 / 空 / それ以外） | |
| インターネット接続の共有（A-2）をしたか | |
| ノート PC にも Streamer を入れたか（A-0） | |

## テストごと

| テスト | 直前の tailscale ping（direct/DERP, ms） | lender-pc が一覧に出たか | VD の文言（そのまま） | つながったか | show-vd-connection の相手と種類 | watch の Quest の側 Mbps | NAT に「← Tailscale へ」 | Latency（合計） | Networking | Bitrate | FPS | 体感 1〜5 | 3 分のカクつき回数 | メモ |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A-4-1 USB・Wi-Fi オフ・remote オン | | | | | | | | | | | | | | |
| A-4-2 USB・Wi-Fi オフ・remote オフ | | | | | | | | | | | | | | |
| A-4-3 USB・Wi-Fi オン・remote オン | | | | | | | | | | | | | | |
| B-1 ホットスポット・remote オン | | | | | | | | | | | | | | |
| B-2 ホットスポット・remote オフ | | | | | | | | | | | | | | |
| （任意）Exit Node | | | | | | | | | | | | | | |

## どの仮説が当たったか

- [ ] 仮説 1：USB → ノート PC → Tailscale → lender-pc（相手 100.x）でつながった
- [ ] 仮説 2：つながったが、Tailscale を通らずインターネット直だった
- [ ] 仮説 3：USB モードでは lender-pc が出ない／つながらない
- [ ] その他：

## 分からないことへの答え（分かった分だけ）

1. USB モードで、USB の先の PC 以外（lender-pc）を相手にできたか：
2. USB 側のアドレスを誰が配ったか（Streamer なし／共有／その他）：
3. lender-pc の Tailscale アドレスで届いたか（show-vd-connection）：
4. Wi-Fi オフで USB だけでクラウドに届いたか：
5. OS の数字（v2.4 / v2.5）と設定画面のバージョン：

## 片づけ

- [ ] bridge-off.ps1（「元に戻しました」）
- [ ] 共有のチェックを外した
- [ ] ホットスポット オフ
- [ ] ノート PC の Streamer を終了／削除
- [ ] Exit Node を戻した
- [ ] lender-pc の Allow remote connections を元に
- [ ] Quest の Wi-Fi を元に
