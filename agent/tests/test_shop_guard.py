"""VRChat のショップで購入させない (貸し手の Steam アカウントに請求させない) ことのテスト。"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import host_agent as h  # noqa: E402
from test_steam_login import STEAM_LINES, SteamLoginFlowTest  # noqa: E402

SHOP = h.compile_login_patterns(h.DEFAULT_SHOP_PATTERNS)

SHOP_LINES = [
    "2026.12.09 20:10:00 Log        -  [Steam] MicroTxnAuthorizationResponse received",
    "2026.12.09 20:10:00 Log        -  Steam InitTxn for order 1234",
    "2026.12.09 20:10:00 Debug      -  [API] Steam purchase started: credits_1200",
    "2026.12.09 20:10:00 Debug      -  Starting Steam checkout for order 5678",
    "2026.12.09 20:10:00 Debug      -  Starting checkout for VRC+ subscription",
    "2026.12.09 20:10:00 Debug      -  [Economy] Starting purchase for product prod_xxx",
    "2026.12.09 20:10:00 Debug      -  [Store] Confirming buy for listing lst_xxx",
    "2026.12.09 20:10:00 Debug      -  [Store] Checkout started for lst_xxx",
    "2026.12.09 20:10:00 Debug      -  [Wallet] Initiating transaction for credits",
]
NOT_SHOP = [
    "2026.12.09 20:10:00 Log        -  [SteamVR] Initialized. Connected to oculus",
    "2026.12.09 20:10:00 Log        -  [Behaviour] Authenticated via vrchat.",
    "2026.12.09 20:10:00 Log        -  Steamworks initialized",
    "2026.12.09 20:10:00 Log        -  [Behaviour] Joining wrld_xxx (Avatar Shop World)",
    "2026.12.09 20:10:00 Log        -  [AvatarPedestal] Switching to avatar avtr_xxx",
    "2026.12.09 20:10:00 Log        -  [Economy] Loaded 0 purchased products",
    "2026.12.09 20:10:00 Log        -  [Store] Syncing purchases for user",
    "2026.12.09 20:10:00 Log        -  [Marketplace] Fetching purchase history",
    "2026.12.09 20:10:00 Log        -  [Behaviour] Syncing Steam purchases on startup",
    "2026.12.09 20:10:00 Log        -  Checking purchase status for VRChat+ subscription",
    "2026.12.09 20:10:00 Log        -  Requesting Steam purchase history",
    "2026.12.09 20:10:00 Log        -  Requesting purchase status for VRChat+ subscription",
    "2026.12.09 20:10:00 Log        -  Starting Steam purchase history sync",
    "2026.12.09 20:10:00 Log        -  Confirming purchase status for VRChat+ subscription",
    "2026.12.09 20:10:00 Log        -  [Store] Purchase manager initialized",
    "2026.12.09 20:10:00 Log        -  [Store] Purchase manager started",
    "2026.12.09 20:10:00 Log        -  [Economy] Purchase service initialized",
    "2026.12.09 20:10:00 Log        -  [Wallet] Starting transaction history sync",
    "2026.12.09 20:10:00 Log        -  Steam purchase history confirmed",
    "2026.12.09 20:10:00 Log        -  [Steam] Registered MicroTxn callback handler",
    "2026.12.09 20:10:00 Log        -  [Steam] Callback<MicroTxnAuthorizationResponse_t>.Create",
    "2026.12.09 20:10:00 Log        -  [Economy] Purchase history loaded (0 items)",
    "2026.12.09 20:10:00 Log        -  [Store] Buyer info synced",
    "2026.12.09 20:10:00 Log        -  [Wallet] Loaded transaction history",
    "2026.12.09 20:10:00 Log        -  [Store] Checking purchase status",
]


class ShopLineTest(unittest.TestCase):
    def test_shop_lines(self):
        for line in SHOP_LINES:
            self.assertIsNotNone(h.find_shop_line(line, SHOP), line)

    def test_other_lines(self):
        for line in NOT_SHOP:
            self.assertIsNone(h.find_shop_line(line, SHOP), line)


class ShopFlowTest(SteamLoginFlowTest):
    """Steam ログインのテストの準備 (VRChat を起動・閉じる偽物) を使い回す。親のテストはここでも通る。"""

    def test_shop_closes_and_relaunches_and_tells_the_borrower(self):
        agent = self._agent()
        self._log("[SteamVR] Initialized. Connected", SHOP_LINES[2])
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 2)
        self.assertEqual(self.problems[-1], h.SHOP_PROBLEM)
        agent._vr_timer.show_message.assert_called_with(h.SHOP_MESSAGE, 30.0)
        self.assertTrue((self.logs / "Cookies").exists())  # ログイン情報は消さない

    def test_shop_is_checked_before_the_login(self):
        agent = self._agent()
        self._log(STEAM_LINES[0], SHOP_LINES[0])
        agent._check_vrchat()
        self.assertEqual(self.problems[-1], h.SHOP_PROBLEM)

    def test_shop_stops_after_the_limit(self):
        agent = self._agent()
        for _ in range(3):
            self._log(SHOP_LINES[1])
            agent._check_vrchat()
        self.assertNotIn("VRChat.exe", self.running)
        self.assertIn("ショップ", self.problems[-1])
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 3)
        agent.launch_requested.set()
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 4)
        self.assertEqual(self.problems[-1], "")  # 再開でショップ警告が消える

    def test_shop_warning_clears_after_email_login(self):
        agent = self._agent()
        self._log(SHOP_LINES[0])
        agent._check_vrchat()
        self.assertEqual(self.problems[-1], h.SHOP_PROBLEM)
        self._log("2026.12.09 20:11:00 Log        -  User Authenticated: Borrower (usr_y). hasEmail: True; tos: 12")
        agent._check_vrchat()
        self.assertEqual(self.problems[-1], "")

    def test_shop_warning_clears_after_email_login_even_when_steam_login_block_off(self):
        agent = self._agent(steam_login_block=False, shop_block=True)
        self._log(SHOP_LINES[0])
        agent._check_vrchat()
        self.assertEqual(self.problems[-1], h.SHOP_PROBLEM)
        opened_after_shop = len(self.opened)
        # steam_login_block=False なので Steam ログイン行では閉じない
        self._log(STEAM_LINES[0])
        agent._check_vrchat()
        self.assertEqual(len(self.opened), opened_after_shop)
        self.assertEqual(self.problems[-1], h.SHOP_PROBLEM)
        # メールでログインし直せばショップ警告は消える
        self._log("2026.12.09 20:11:00 Log        -  User Authenticated: Borrower (usr_y). hasEmail: True; tos: 12")
        agent._check_vrchat()
        self.assertEqual(self.problems[-1], "")

    def test_shop_block_can_be_turned_off(self):
        agent = self._agent(shop_block=False)
        self._log(SHOP_LINES[0])
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 1)

    def test_bad_shop_regex_logs_shop_label(self):
        with self.assertLogs(h.log, level="WARNING") as cm:
            patterns = h.compile_login_patterns([r"([bad"], "ショップ購入")
        self.assertEqual(patterns, [])
        self.assertIn("ショップ購入", cm.output[0])
        self.assertNotIn("Steam ログイン", cm.output[0])


class OverlaySettingTest(unittest.TestCase):
    LOGIN = '''"users"
{
\t"76561199764831255"
\t{
\t\t"AccountName"\t\t"geaspec_lend"
\t\t"MostRecent"\t\t"1"
\t}
}
'''

    def _steam(self, local):
        root = Path(tempfile.mkdtemp())
        (root / "config").mkdir()
        (root / "config" / "loginusers.vdf").write_text(self.LOGIN, encoding="utf-8")
        account = 76561199764831255 - h.STEAM_ID64_BASE
        cfg = root / "userdata" / str(account) / "config"
        cfg.mkdir(parents=True)
        (cfg / "localconfig.vdf").write_text(local, encoding="utf-8")
        return root

    def local(self, system="1", app=None):
        app_block = f'\t\t\t\t\t"438100"\n\t\t\t\t\t{{\n\t\t\t\t\t\t"OverlayAppEnable"\t\t"{app}"\n\t\t\t\t\t}}\n' if app else ""
        return ('"UserLocalConfigStore"\n{\n\t"system"\n\t{\n\t\t"EnableGameOverlay"\t\t"' + system + '"\n\t}\n'
                '\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t\t"apps"\n\t\t\t\t{\n'
                + app_block + '\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n')

    def test_enabled_by_default(self):
        self.assertTrue(h.vrchat_steam_overlay_enabled(self._steam(self.local())))

    def test_off_for_vrchat(self):
        self.assertFalse(h.vrchat_steam_overlay_enabled(self._steam(self.local(app="0"))))

    def test_off_everywhere(self):
        self.assertFalse(h.vrchat_steam_overlay_enabled(self._steam(self.local(system="0", app="1"))))

    def test_unknown(self):
        self.assertIsNone(h.vrchat_steam_overlay_enabled(None))
        self.assertIsNone(h.vrchat_steam_overlay_enabled(Path(tempfile.mkdtemp())))

    def test_parse_vdf_escapes(self):
        data = h.parse_vdf('"a"\n{\n\t"Path"\t"C:\\Games\\x"\n\t"Q"\t"say \\"hi\\""\n}\n')
        self.assertEqual(data["a"]["path"], "C:\\Games\\x")
        self.assertEqual(data["a"]["q"], 'say \\"hi\\"')

    def test_broken_vdf_does_not_crash(self):
        # users や system / Software 等が文字列になっていても落ちない
        root = Path(tempfile.mkdtemp())
        (root / "config").mkdir()
        (root / "config" / "loginusers.vdf").write_text('"users" "broken"\n', encoding="utf-8")
        self.assertIsNone(h.steam_localconfig_path(root))
        self.assertIsNone(h.vrchat_steam_overlay_enabled(root))

        root2 = self._steam('"UserLocalConfigStore"\n{\n\t"system" "bad"\n\t"Software" "bad"\n\t"apps" "bad"\n}\n')
        self.assertTrue(h.vrchat_steam_overlay_enabled(root2))

        root3 = self._steam('"UserLocalConfigStore" "bad"\n')
        self.assertIsNone(h.vrchat_steam_overlay_enabled(root3))

    def test_config_file_patterns(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            path.write_text('{"shop_patterns": ["OrderStarted"], "shop_block": false}', encoding="utf-8")
            cfg = h.config_from_args(h.parse_args(["--config", str(path), "--cleanup-only"]))
        self.assertEqual(cfg.shop_patterns, ["OrderStarted"])
        self.assertFalse(cfg.shop_block)
        self.assertTrue(cfg.steam_login_block)


if __name__ == "__main__":
    unittest.main()
