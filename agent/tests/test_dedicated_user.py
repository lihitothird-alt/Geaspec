"""貸し出し専用 Windows ユーザー向け機能 (ブラウザ遮断・各種チェック) のテスト。

レジストリは MemoryHkcuRegistry でモックし、実機のレジストリ・VD 設定には一切書き込まない。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import browser_blocked  # noqa: E402
import dedicated_user as du  # noqa: E402
import geaspec_gui as g  # noqa: E402
import host_agent as h  # noqa: E402
import lending_lockdown as ll  # noqa: E402


class DisallowRunTest(unittest.TestCase):
    def test_apply_and_remove_exact_browsers_without_other_entries(self):
        reg = du.MemoryHkcuRegistry()
        reg.set_dword(du.POLICIES_EXPLORER_KEY, "NoDriveTypeAutoRun", 145)

        added = du.apply_disallow_run(reg)
        self.assertEqual(added, list(du.DISALLOW_RUN_BROWSERS))
        self.assertEqual(reg.get_value(du.POLICIES_EXPLORER_KEY, du.DISALLOW_RUN_VALUE), 1)
        self.assertEqual(reg.get_value_type(du.POLICIES_EXPLORER_KEY, du.DISALLOW_RUN_VALUE), "REG_DWORD")
        self.assertTrue(du.disallow_run_applied(reg))
        vals = reg.enum_values(du.DISALLOW_RUN_SUBKEY)
        self.assertEqual(set(vals.values()), set(du.DISALLOW_RUN_BROWSERS))
        self.assertEqual(set(vals.keys()), {"1", "2", "3", "4", "5"})

        # 2 回目も重複追加しない (冪等)
        self.assertEqual(du.apply_disallow_run(reg), [])
        self.assertEqual(len(reg.enum_values(du.DISALLOW_RUN_SUBKEY)), 5)

        # オフで 5 ブラウザのみ削除し、空になったサブキーと DisallowRun 値も掃除する
        removed = du.remove_disallow_run(reg)
        self.assertEqual(set(removed), set(du.DISALLOW_RUN_BROWSERS))
        self.assertFalse(du.disallow_run_applied(reg))
        self.assertFalse(reg.has_key(du.DISALLOW_RUN_SUBKEY))
        self.assertIsNone(reg.get_value(du.POLICIES_EXPLORER_KEY, du.DISALLOW_RUN_VALUE))
        # Policies\Explorer の他の値には触らない
        self.assertEqual(reg.get_value(du.POLICIES_EXPLORER_KEY, "NoDriveTypeAutoRun"), 145)

    def test_preserves_unrelated_disallow_run_entries_on_apply_and_remove(self):
        reg = du.MemoryHkcuRegistry()
        reg.set_dword(du.POLICIES_EXPLORER_KEY, du.DISALLOW_RUN_VALUE, 1)
        reg.set_sz(du.DISALLOW_RUN_SUBKEY, "1", "calc.exe")
        reg.set_sz(du.DISALLOW_RUN_SUBKEY, "2", "notepad.exe")

        added = du.apply_disallow_run(reg)
        self.assertEqual(added, list(du.DISALLOW_RUN_BROWSERS))
        vals = reg.enum_values(du.DISALLOW_RUN_SUBKEY)
        self.assertEqual(vals["1"], "calc.exe")
        self.assertEqual(vals["2"], "notepad.exe")
        self.assertEqual(len(vals), 7)

        # オフにしても calc.exe / notepad.exe と DisallowRun=1 はそのまま残す
        du.remove_disallow_run(reg)
        after = reg.enum_values(du.DISALLOW_RUN_SUBKEY)
        self.assertEqual(after, {"1": "calc.exe", "2": "notepad.exe"})
        self.assertEqual(reg.get_value(du.POLICIES_EXPLORER_KEY, du.DISALLOW_RUN_VALUE), 1)

    def test_case_insensitive_existing_browser_entry_is_not_duplicated(self):
        reg = du.MemoryHkcuRegistry()
        reg.set_sz(du.DISALLOW_RUN_SUBKEY, "1", "MSEdge.EXE")
        added = du.apply_disallow_run(reg)
        self.assertNotIn("msedge.exe", added)
        self.assertEqual(len(reg.enum_values(du.DISALLOW_RUN_SUBKEY)), 5)
        du.remove_disallow_run(reg)
        self.assertEqual(reg.enum_values(du.DISALLOW_RUN_SUBKEY), {})


class BrowserHandlerRegistrationTest(unittest.TestCase):
    def test_register_and_unregister_hkcu_handler(self):
        reg = du.MemoryHkcuRegistry()
        reg.set_sz(du.REGISTERED_APPS_KEY, "ExistingApp", r"Software\Existing\Capabilities")

        cmd = '"C:\\Agent\\python\\pythonw.exe" "C:\\Agent\\browser_blocked.py" "%1"'
        du.register_browser_block_handler(reg, command=cmd, icon_value=r"C:\Agent\geaspec.ico,0")

        self.assertEqual(reg.get_value(du.CLASSES_PROGID_KEY, ""), du.BROWSER_BLOCK_APP_NAME)
        self.assertEqual(reg.get_value(du.CLASSES_PROGID_KEY, "URL Protocol"), "")
        self.assertEqual(reg.get_value(rf"{du.CLASSES_PROGID_KEY}\shell\open\command", ""), cmd)
        self.assertEqual(reg.get_value(du.CAPABILITIES_KEY, "ApplicationName"), du.BROWSER_BLOCK_APP_NAME)
        self.assertEqual(reg.get_value(rf"{du.CAPABILITIES_KEY}\URLAssociations", "http"), du.BROWSER_BLOCK_PROGID)
        self.assertEqual(reg.get_value(rf"{du.CAPABILITIES_KEY}\URLAssociations", "https"), du.BROWSER_BLOCK_PROGID)
        self.assertEqual(reg.get_value(du.REGISTERED_APPS_KEY, du.BROWSER_BLOCK_REG_NAME), du.CAPABILITIES_KEY)

        du.unregister_browser_block_handler(reg)
        self.assertFalse(reg.has_key(du.CLASSES_PROGID_KEY))
        self.assertFalse(reg.has_key(du.START_MENU_INTERNET_KEY))
        self.assertIsNone(reg.get_value(du.REGISTERED_APPS_KEY, du.BROWSER_BLOCK_REG_NAME))
        # 他の RegisteredApplications には触らない
        self.assertEqual(reg.get_value(du.REGISTERED_APPS_KEY, "ExistingApp"), r"Software\Existing\Capabilities")

    def test_read_user_choice_and_readiness_ok_or_unset(self):
        reg = du.MemoryHkcuRegistry()
        # 未設定
        status = du.browser_handler_readiness(reg)
        self.assertFalse(status["ok"])
        self.assertEqual(status["status_text"], "未設定")

        # HTTP のみ Geaspec、HTTPS は Edge -> 未設定
        reg.set_sz(rf"{du.URL_ASSOC_BASE}\http\UserChoice", "ProgId", du.BROWSER_BLOCK_PROGID)
        reg.set_sz(rf"{du.URL_ASSOC_BASE}\https\UserChoice", "ProgId", "MSEdgeHTM")
        status = du.browser_handler_readiness(reg)
        self.assertTrue(status["http_ok"])
        self.assertFalse(status["https_ok"])
        self.assertFalse(status["ok"])
        self.assertEqual(status["status_text"], "未設定")

        # 両方設定済み (UserChoiceLatest\ProgId が優先されることも確認)
        reg.set_sz(rf"{du.URL_ASSOC_BASE}\https\UserChoiceLatest\ProgId", "ProgId", du.BROWSER_BLOCK_PROGID)
        status = du.browser_handler_readiness(reg)
        self.assertTrue(status["ok"])
        self.assertEqual(status["status_text"], "OK")

        # UserChoiceLatest が別ブラウザに変わったら未設定に戻る
        reg.set_sz(rf"{du.URL_ASSOC_BASE}\http\UserChoiceLatest\ProgId", "ProgId", "ChromeHTML")
        status = du.browser_handler_readiness(reg)
        self.assertFalse(status["http_ok"])
        self.assertFalse(status["ok"])
        self.assertEqual(status["status_text"], "未設定")

    def test_browser_block_command_prefers_pythonw(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "python.exe").write_text("")
            (folder / "pythonw.exe").write_text("")
            script = folder / "browser_blocked.py"
            cmd = du.browser_block_command(str(folder / "python.exe"), script)
            self.assertEqual(cmd, f'"{folder / "pythonw.exe"}" "{script}" "%1"')

    def test_browser_blocked_main_shows_message_and_exits_zero(self):
        with mock.patch.object(browser_blocked, "_acquire_mutex", return_value=(True, None)), \
                mock.patch.object(browser_blocked, "show_blocked_message") as show:
            rc = browser_blocked.main(["https://phishing.example/"])
        self.assertEqual(rc, 0)
        show.assert_called_once()

        # すでに表示中 (ミューテックス取得済み) なら重複表示せずに終了
        with mock.patch.object(browser_blocked, "_acquire_mutex", return_value=(False, None)), \
                mock.patch.object(browser_blocked, "show_blocked_message") as show:
            rc = browser_blocked.main(["https://phishing.example/"])
        self.assertEqual(rc, 0)
        show.assert_not_called()

    def test_never_references_hklm_in_dedicated_user_module(self):
        src = (Path(__file__).resolve().parent.parent / "dedicated_user.py").read_text(encoding="utf-8")
        self.assertNotIn("HKEY_LOCAL_MACHINE", src)


class ProtectedPoliciesRegistry(du.MemoryHkcuRegistry):
    """実機の標準ユーザーと同じく、Policies キーへの書き込みを拒む。"""

    @staticmethod
    def _deny(subkey):
        if subkey.lower().startswith(du.POLICIES_EXPLORER_KEY.lower()):
            raise PermissionError(5, "Access is denied")

    def set_sz(self, subkey, name, value):
        self._deny(subkey)
        super().set_sz(subkey, name, value)

    def set_dword(self, subkey, name, value):
        self._deny(subkey)
        super().set_dword(subkey, name, value)

    def delete_value(self, subkey, name):
        self._deny(subkey)
        return super().delete_value(subkey, name)


class ReadOnlyPoliciesTest(unittest.TestCase):
    def test_switch_still_registers_and_removes_handler(self):
        reg = ProtectedPoliciesRegistry()
        self.assertIsNone(du.enable_dedicated_user_browser_block(
            reg, is_admin=False, command="cmd", icon_value="", notify_policy=lambda: None))
        self.assertEqual(reg.get_value(du.REGISTERED_APPS_KEY, du.BROWSER_BLOCK_REG_NAME), du.CAPABILITIES_KEY)
        self.assertFalse(du.disallow_run_applied(reg))
        self.assertIsNone(du.disable_dedicated_user_browser_block(reg, notify_policy=lambda: None))
        self.assertIsNone(reg.get_value(du.REGISTERED_APPS_KEY, du.BROWSER_BLOCK_REG_NAME))
        self.assertFalse(reg.has_key(du.CLASSES_PROGID_KEY))

    def test_entries_set_by_an_admin_do_not_stop_switching_off(self):
        reg = ProtectedPoliciesRegistry()
        du.MemoryHkcuRegistry.set_sz(reg, du.DISALLOW_RUN_SUBKEY, "1", "msedge.exe")
        du.register_browser_block_handler(reg, command="cmd", icon_value="")
        self.assertIsNone(du.disable_dedicated_user_browser_block(reg, notify_policy=lambda: None))
        self.assertFalse(reg.has_key(du.CLASSES_PROGID_KEY))
        self.assertEqual(reg.enum_values(du.DISALLOW_RUN_SUBKEY), {"1": "msedge.exe"})


class AdminRefusalAndSwitchControllerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"USERNAME": "geaspec-lend"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        auto_login = mock.patch.object(h, "steam_auto_login_user", return_value=None)
        auto_login.start()
        self.addCleanup(auto_login.stop)
        h.STATUS = h.AgentStatus()
        self.reg = du.MemoryHkcuRegistry()

    def controller(self, token_guard=None):
        c = g.AgentController(
            config_path=self.root / "config.json",
            home=self.root / "home",
            registry=self.reg,
            token_guard=token_guard,
        )
        c.save_settings("https://x.example", "pcvr_0123456789", "")
        c.register_lending_user()
        self.addCleanup(c.close)
        return c

    def test_switch_is_off_by_default_and_writes_nothing(self):
        c = self.controller()
        self.assertFalse(c.is_dedicated_lending_user())
        self.assertFalse(self.reg.has_key(du.DISALLOW_RUN_SUBKEY))
        self.assertFalse(self.reg.has_key(du.CLASSES_PROGID_KEY))
        with mock.patch.object(h, "steam_root", return_value=None), \
                mock.patch.object(h, "is_admin_account", return_value=False):
            items = dict((lab, st) for lab, st, _ in c.readiness(now=0))
        self.assertNotIn(g.DEFAULT_APPS_LABEL, items)

    def test_refuses_to_turn_on_for_admin_or_unknown_account(self):
        c = self.controller()
        for admin_val in (True, None):
            with mock.patch.object(h, "is_admin_account", return_value=admin_val):
                err = c.set_dedicated_lending_user(True)
            self.assertIsNotNone(err)
            self.assertFalse(c.is_dedicated_lending_user())
            self.assertFalse(self.reg.has_key(du.DISALLOW_RUN_SUBKEY))
            self.assertFalse(self.reg.has_key(du.CLASSES_PROGID_KEY))
            self.assertIsNone(self.reg.get_value(du.REGISTERED_APPS_KEY, du.BROWSER_BLOCK_REG_NAME))

    def test_standard_user_can_toggle_on_and_off_and_readiness_tracks_user_choice(self):
        c = self.controller()
        self.reg.set_sz(du.DISALLOW_RUN_SUBKEY, "1", "keep_me.exe")
        with mock.patch.object(h, "is_admin_account", return_value=False), \
                mock.patch.object(du, "broadcast_policy_change"):
            self.assertIsNone(c.set_dedicated_lending_user(True))
        self.assertTrue(c.is_dedicated_lending_user())
        self.assertTrue(du.disallow_run_applied(self.reg))
        self.assertEqual(self.reg.get_value(du.DISALLOW_RUN_SUBKEY, "1"), "keep_me.exe")
        self.assertEqual(self.reg.get_value(du.REGISTERED_APPS_KEY, du.BROWSER_BLOCK_REG_NAME), du.CAPABILITIES_KEY)

        with mock.patch.object(h, "steam_root", return_value=None), \
                mock.patch.object(h, "is_admin_account", return_value=False):
            items = {lab: (st, tip) for lab, st, tip in c.readiness(now=0, force=True)}
        self.assertEqual(items[g.DEFAULT_APPS_LABEL], ("ng", "未設定"))

        # Windows の「既定のアプリ」で HTTP / HTTPS の両方を設定すると OK になる
        self.reg.set_sz(rf"{du.URL_ASSOC_BASE}\http\UserChoice", "ProgId", du.BROWSER_BLOCK_PROGID)
        self.reg.set_sz(rf"{du.URL_ASSOC_BASE}\https\UserChoice", "ProgId", du.BROWSER_BLOCK_PROGID)
        with mock.patch.object(h, "steam_root", return_value=None), \
                mock.patch.object(h, "is_admin_account", return_value=False):
            items_ok = {lab: (st, tip) for lab, st, tip in c.readiness(now=10, force=True)}
        self.assertEqual(items_ok[g.DEFAULT_APPS_LABEL], ("ok", ""))

        # オフに戻すと 5 ブラウザとハンドラー登録のみ削除し、既存エントリは残す
        with mock.patch.object(du, "broadcast_policy_change"):
            self.assertIsNone(c.set_dedicated_lending_user(False))
        self.assertFalse(c.is_dedicated_lending_user())
        self.assertEqual(self.reg.enum_values(du.DISALLOW_RUN_SUBKEY), {"1": "keep_me.exe"})
        self.assertFalse(self.reg.has_key(du.CLASSES_PROGID_KEY))
        with mock.patch.object(h, "steam_root", return_value=None), \
                mock.patch.object(h, "is_admin_account", return_value=False):
            items_off = {lab: st for lab, st, _ in c.readiness(now=20, force=True)}
        self.assertNotIn(g.DEFAULT_APPS_LABEL, items_off)

    def test_startup_sync_refuses_if_config_copied_to_admin_account(self):
        c = self.controller()
        data = {**h.load_config_file(c.config_path), "dedicated_lending_user": True}
        h.save_config_file(c.config_path, data)
        c.reload()
        with mock.patch.object(h, "is_admin_account", return_value=True):
            err = c.sync_dedicated_user_registration()
        self.assertIsNotNone(err)
        self.assertFalse(self.reg.has_key(du.DISALLOW_RUN_SUBKEY))
        self.assertFalse(self.reg.has_key(du.CLASSES_PROGID_KEY))

    def test_default_apps_guide_screenshot_is_bundled_and_readable(self):
        from PIL import Image

        path = g.DEFAULT_APPS_GUIDE_IMAGE
        self.assertTrue(path.is_file(), f"案内画像がありません: {path}")
        with Image.open(path) as im:
            self.assertEqual(im.format, "PNG")
            self.assertGreater(im.width, 200)
            self.assertGreater(im.height, 100)

    def test_is_admin_account_handles_cp932_japanese_whoami_output(self):
        cp932_admin = "グループ名  BUILTIN\\Administrators  S-1-5-32-544\r\n".encode("cp932")
        cp932_standard = "グループ名  BUILTIN\\Users  S-1-5-32-545\r\n".encode("cp932")
        with mock.patch.object(sys, "platform", "win32"):
            with mock.patch.object(h.subprocess, "run", return_value=mock.Mock(stdout=cp932_admin)):
                self.assertTrue(h.is_admin_account())
            with mock.patch.object(h.subprocess, "run", return_value=mock.Mock(stdout=cp932_standard)):
                self.assertFalse(h.is_admin_account())


class VdVideosRootPathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _write(self, payload: str) -> Path:
        p = self.root / "StreamerSettings.json"
        p.write_text(payload, encoding="utf-8")
        return p

    def test_detects_other_users_videos_folder_readonly(self):
        p = self._write(json.dumps({"VideosRootPath": r"C:\Users\owner\Videos", "UseTouchInput": False}))
        before = p.read_bytes()
        safe, other, raw = du.vd_videos_path_check(p, current_user="geaspec-lend", user_profile=r"C:\Users\geaspec-lend")
        self.assertFalse(safe)
        self.assertEqual(other, "owner")
        self.assertEqual(raw, r"C:\Users\owner\Videos")
        # 設定ファイルは絶対に書き換えない
        self.assertEqual(p.read_bytes(), before)

    def test_allows_own_user_empty_public_or_non_user_folders(self):
        for path_val in (
            "",
            None,
            r"C:\Users\geaspec-lend\Videos",
            r"C:/Users/GEASPEC-LEND/Videos",
            r"C:\Users\Public\Videos",
            r"C:\GeaspecEmptyVideos",
            r"D:\EmptyVideos",
        ):
            payload = {} if path_val is None else {"VideosRootPath": path_val}
            p = self._write(json.dumps(payload))
            safe, other, _ = du.vd_videos_path_check(p, current_user="geaspec-lend", user_profile=r"C:\Users\geaspec-lend")
            self.assertTrue(safe, f"should be safe: {path_val!r}")
            self.assertIsNone(other)

    def test_allows_matching_userprofile_folder_name_when_username_differs(self):
        p = self._write(json.dumps({"VideosRootPath": r"C:\Users\geaspec.000\Videos"}))
        safe, other, _ = du.vd_videos_path_check(p, current_user="geaspec", user_profile=r"C:\Users\geaspec.000")
        self.assertTrue(safe)
        self.assertIsNone(other)

    def test_missing_or_corrupt_file_returns_none(self):
        self.assertEqual(du.vd_videos_path_check(self.root / "missing.json", current_user="geaspec"), (None, None, None))
        p = self._write("{not json")
        self.assertEqual(du.vd_videos_path_check(p, current_user="geaspec"), (None, None, None))

    def test_readiness_warns_when_vd_videos_points_to_other_user(self):
        vd_json = self._write(json.dumps({"VideosRootPath": r"C:\Users\owner\Videos", "UseTouchInput": False}))
        streamer = self.root / "VirtualDesktop.Streamer.exe"
        streamer.write_text("")
        with mock.patch.dict(os.environ, {"USERNAME": "geaspec-lend", "USERPROFILE": r"C:\Users\geaspec-lend"}, clear=True), \
                mock.patch.object(ll, "VD_STREAMER_SETTINGS_DEFAULT", vd_json), \
                mock.patch.object(h, "steam_auto_login_user", return_value=None), \
                mock.patch.object(h, "steam_root", return_value=None), \
                mock.patch.object(h, "is_admin_account", return_value=False):
            c = g.AgentController(
                config_path=self.root / "config.json",
                home=self.root / "home",
                registry=du.MemoryHkcuRegistry(),
            )
            self.addCleanup(c.close)
            c.cfg.streamer_path = streamer
            items = {lab: (st, tip) for lab, st, tip in c.readiness(now=0, force=True)}
        self.assertEqual(items[g.VD_VIDEOS_PATH_LABEL][0], "ng")
        self.assertIn("owner", items[g.VD_VIDEOS_PATH_LABEL][1])
        self.assertEqual(c.vd_videos_issue(), ("owner", r"C:\Users\owner\Videos"))


class SteamAutoLoginUserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.steam = Path(self.tmp.name) / "Steam"
        (self.steam / "config").mkdir(parents=True)
        (self.steam / "config" / "loginusers.vdf").write_text(
            '''"users"
{
    "76561198000000001"
    {
        "AccountName" "owner_steam"
        "MostRecent" "1"
    }
    "76561198000000002"
    {
        "AccountName" "geaspec_lend"
        "MostRecent" "0"
    }
}
''',
            encoding="utf-8",
        )

    def test_reads_hkcu_auto_login_user_from_registry(self):
        reg = du.MemoryHkcuRegistry()
        self.assertIsNone(du.steam_auto_login_user(reg))
        reg.set_sz(du.STEAM_HKCU_KEY, "AutoLoginUser", "  geaspec_lend  ")
        self.assertEqual(du.steam_auto_login_user(reg), "geaspec_lend")
        reg.set_sz(du.STEAM_HKCU_KEY, "AutoLoginUser", "")
        self.assertIsNone(du.steam_auto_login_user(reg))

    def test_prefers_hkcu_auto_login_user_over_machine_wide_most_recent(self):
        # 他ユーザーで Steam を使った直後 (loginusers.vdf の MostRecent=1 が owner_steam) でも、
        # このユーザーの HKCU AutoLoginUser が geaspec_lend なら geaspec_lend と判定する
        with mock.patch.object(h, "steam_auto_login_user", return_value="GEASPEC_LEND"):
            self.assertEqual(h.steam_logged_in_account(self.steam), "geaspec_lend")
            expected_id = 76561198000000002 - h.STEAM_ID64_BASE
            self.assertEqual(
                h.steam_localconfig_path(self.steam),
                self.steam / "userdata" / str(expected_id) / "config" / "localconfig.vdf",
            )

        # AutoLoginUser が空なら loginusers.vdf の MostRecent=1 にフォールバックする
        with mock.patch.object(h, "steam_auto_login_user", return_value=None):
            self.assertEqual(h.steam_logged_in_account(self.steam), "owner_steam")

    def test_readiness_invalidates_login_cache_when_auto_login_user_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.dict(os.environ, {"USERNAME": "geaspec-lend"}, clear=True):
                c = g.AgentController(
                    config_path=root / "config.json",
                    home=root / "home",
                    registry=du.MemoryHkcuRegistry(),
                )
                self.addCleanup(c.close)
                c.confirm_steam_account("geaspec_lend")
                label = "貸し出し専用の Steam アカウントを使っている"
                with mock.patch.object(h, "steam_root", return_value=self.steam), \
                        mock.patch.object(h, "is_admin_account", return_value=False), \
                        mock.patch.object(h, "steam_auto_login_user", return_value="geaspec_lend"):
                    first = {lab: st for lab, st, _ in c.readiness(now=0)}
                self.assertEqual(first[label], "ok")
                # loginusers.vdf を変えずに AutoLoginUser だけ変わっても 5 秒後の更新で検知する
                with mock.patch.object(h, "steam_root", return_value=self.steam), \
                        mock.patch.object(h, "is_admin_account", return_value=False), \
                        mock.patch.object(h, "steam_auto_login_user", return_value="owner_steam"):
                    second = {lab: (st, tip) for lab, st, tip in c.readiness(now=10)}
                self.assertEqual(second[label], ("ng", "いまは owner_steam でログインしています"))


class OneDriveSummaryTest(unittest.TestCase):
    def test_lending_user_summary_does_not_false_warn_from_env_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            onedrive = root / "OneDrive"
            local_targets = [root / "LocalLow" / "VRChat" / "VRChat", root / "Pictures" / "VRChat"]
            with mock.patch.dict(os.environ, {"OneDrive": str(onedrive)}, clear=True):
                summary = h.lending_user_summary(local_targets)
            self.assertNotIn("OneDrive", summary)

            synced_targets = [root / "LocalLow" / "VRChat" / "VRChat", onedrive / "Pictures" / "VRChat"]
            with mock.patch.dict(os.environ, {"OneDrive": str(onedrive)}, clear=True):
                summary_synced = h.lending_user_summary(synced_targets)
            self.assertIn("OneDrive", summary_synced)
            self.assertIn("削除しないもの", summary_synced)


class FakeMutexBackend:
    """他セッションのミューテックス競合 (ERROR_ALREADY_EXISTS / ERROR_ACCESS_DENIED) を再現するモック。"""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode  # "ok", "already_exists", "access_denied"
        self.created: list[str] = []
        self.closed: list[int] = []
        self._next_handle = 100

    def create_mutex(self, name: str) -> tuple[int, int]:
        self.created.append(name)
        if self.mode == "access_denied":
            return 0, du.ERROR_ACCESS_DENIED
        self._next_handle += 1
        if self.mode == "already_exists":
            return self._next_handle, du.ERROR_ALREADY_EXISTS
        return self._next_handle, 0

    def close_handle(self, handle: int) -> None:
        self.closed.append(handle)


class DuplicateAgentDetectionTest(unittest.TestCase):
    def test_mutex_name_hashes_token_and_never_exposes_raw_secret(self):
        secret = "pcvr_super_secret_token_999"
        name = du.token_mutex_name(secret)
        self.assertIsNotNone(name)
        self.assertTrue(name.startswith("Global\\GeaspecAgent_Token_"))
        self.assertNotIn(secret, name)
        self.assertEqual(name, du.token_mutex_name(secret))
        self.assertNotEqual(name, du.token_mutex_name("pcvr_another_token_111"))
        self.assertIsNone(du.token_mutex_name(""))

    def test_detects_duplicate_across_windows_users_and_recovers_when_other_exits(self):
        backend = FakeMutexBackend("access_denied")
        guard = du.TokenDuplicateGuard(backend=backend, use_process_table=False)
        self.assertTrue(guard.sync("pcvr_0123456789"))
        self.assertTrue(guard.duplicate_detected)

        backend.mode = "already_exists"
        self.assertTrue(guard.sync("pcvr_0123456789"))
        self.assertEqual(len(backend.closed), 1)  # ERROR_ALREADY_EXISTS の一時ハンドルは即閉じる

        # 他ユーザー側が終了したら正常取得でき、警告が消える
        backend.mode = "ok"
        self.assertFalse(guard.sync("pcvr_0123456789"))
        self.assertFalse(guard.duplicate_detected)
        guard.close()
        self.assertEqual(len(backend.closed), 2)

    def test_readiness_shows_duplicate_agent_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = FakeMutexBackend("access_denied")
            guard = du.TokenDuplicateGuard(backend=backend, use_process_table=False)
            with mock.patch.dict(os.environ, {"USERNAME": "geaspec-lend"}, clear=True), \
                    mock.patch.object(h, "steam_auto_login_user", return_value=None), \
                    mock.patch.object(h, "steam_root", return_value=None), \
                    mock.patch.object(h, "is_admin_account", return_value=False):
                c = g.AgentController(
                    config_path=root / "config.json",
                    home=root / "home",
                    registry=du.MemoryHkcuRegistry(),
                    token_guard=guard,
                )
                self.addCleanup(c.close)
                c.save_settings("https://x.example", "pcvr_0123456789", "")
                items = {lab: (st, tip) for lab, st, tip in c.readiness(now=0, force=True)}
                self.assertIn(g.DUPLICATE_AGENT_LABEL, items)
                self.assertEqual(items[g.DUPLICATE_AGENT_LABEL][0], "ng")

                backend.mode = "ok"
                items_clear = {lab: st for lab, st, _ in c.readiness(now=10, force=True)}
                self.assertNotIn(g.DUPLICATE_AGENT_LABEL, items_clear)


if __name__ == "__main__":
    unittest.main()
