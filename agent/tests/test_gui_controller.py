"""GUI の裏側 (AgentController) のテスト。画面 (tkinter) は使わない。"""

import datetime as dt
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dedicated_user as du  # noqa: E402
import geaspec_gui as g  # noqa: E402
import host_agent as h  # noqa: E402


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.json"
        self.env = mock.patch.dict(os.environ, {"USERNAME": "geaspec"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        h.STATUS = h.AgentStatus()

    def tearDown(self):
        self.tmp.cleanup()

    def controller(self):
        return g.AgentController(config_path=self.config, home=self.root / "home")

    def test_gui_does_not_stack_a_second_cover(self):
        # 画面のあるアプリでは CoverWindow が覆うので、host_agent の覆いは出さない (2 枚が手前を取り合わない)
        self.assertFalse(self.controller().cfg.cover_screen)

    def test_first_run_needs_setup_and_cannot_start(self):
        c = self.controller()
        self.assertTrue(c.needs_setup())
        self.assertFalse(c.start())
        self.assertEqual(c.status_text()[0], "はじめにログインしてください")

    def test_save_settings_validates_and_writes_config(self):
        c = self.controller()
        self.assertIn("http", c.save_settings("example.com", "pcvr_0123456789", "Tailscale"))
        self.assertIn("pcvr_", c.save_settings("https://x.example", "abc", ""))
        self.assertIsNone(c.save_settings("https://x.example/", "pcvr_0123456789", "-"))
        saved = json.loads(self.config.read_text())
        self.assertEqual(saved, {"server": "https://x.example", "token": "pcvr_0123456789"})
        self.assertFalse(c.needs_setup())

    def test_launch_first_is_saved_from_the_settings(self):
        """詳しい設定の「SteamVR より先に起動するもの」(内蔵 GPU の PC の ALVR Dashboard)。"""
        c = self.controller()
        exe = self.root / "ALVR" / "ALVR Dashboard.exe"
        exe.parent.mkdir()
        exe.write_text("")
        alvr = str(exe)
        # 使えないパスは保存しない (.exe だけ・絶対パス・ネットワークの場所は不可・ファイルがあること)
        for bad, reason in ((r"\\server\share\ALVR Dashboard.exe", "ネットワーク"), ("ALVR Dashboard.exe", "絶対パス"),
                            (str(self.root / "run.bat"), ".exe"), (str(self.root / "none.exe"), "見つかりません")):
            self.assertIn(reason, c.save_settings("https://x.example", "pcvr_0123456789", "", None, bad))
        self.assertIsNone(c.save_settings("https://x.example", "pcvr_0123456789", "", None, f'"{alvr}" ; '))
        self.assertEqual(json.loads(self.config.read_text())["launch_first"], [alvr])
        self.assertEqual(c.cfg.launch_first, [alvr])
        self.assertIsNone(c.save_settings("https://x.example", "pcvr_0123456789", "", None, ""))
        self.assertNotIn("launch_first", json.loads(self.config.read_text()))

    def test_unregistered_user_is_asked_before_anything(self):
        c = self.controller()
        c.save_settings("https://x.example", "pcvr_0123456789", "")
        self.assertFalse(c.can_start())
        self.assertIn("未登録", c.status_text()[0])
        self.assertIsNotNone(c.cleanup_now())  # 登録前は削除しない
        self.assertEqual(c.register_lending_user(), "geaspec")
        self.assertTrue(c.can_start())

    def test_status_text_for_each_state(self):
        c = self.controller()
        c.save_settings("https://x.example", "pcvr_0123456789", "")
        c.register_lending_user()
        now = dt.datetime(2026, 10, 8, 21, 0, 0)
        h.STATUS.state, h.STATUS.last_poll_at = "idle", now
        self.assertEqual(c.status_text(now)[:1], ("待機中",))
        self.assertIn("21:00:00", c.status_text(now)[1])
        self.assertIn("まだ予約はありません", c.status_text(now)[1])
        h.STATUS.state, h.STATUS.booking_id = "session", 12
        h.STATUS.session_ends_at = now + dt.timedelta(minutes=42, seconds=10)
        title, detail, tone = c.status_text(now)
        self.assertEqual(title, "利用中 · 予約 #12")
        self.assertIn("残り 42:10", detail)
        self.assertEqual(tone, "busy")
        self.assertEqual(c.cleanup_now(), "利用中は削除できません")
        h.STATUS.state = "auth_error"
        self.assertEqual(c.status_text(now)[2], "bad")

    def test_start_and_stop_background_wait(self):
        c = self.controller()
        c.save_settings("http://127.0.0.1:9", "pcvr_0123456789", "-")  # 届かないサーバー
        c.register_lending_user()
        c.poll_interval = 0.05
        # 性能の送信は、サイトに届かないうちは待たされる (Windows では再送で数秒)。それで最初の確認が遅れないこと
        with mock.patch.object(h.ServerClient, "poll", return_value=None), \
                mock.patch.object(h.ServerClient, "send_specs", side_effect=lambda *_: time.sleep(5)):
            self.assertTrue(c.start())
            self.assertFalse(c.start())  # 二重には起動しない
            deadline = time.time() + 2
            while h.STATUS.state != "unreachable" and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(h.STATUS.state, "unreachable")
            c.request_stop()
            c.thread.join(timeout=2)
        self.assertFalse(c.running())
        self.assertEqual(h.STATUS.state, "stopped")

    def test_request_stop_ends_running_session(self):
        c = self.controller()
        agent = mock.Mock()
        with mock.patch.object(h, "_current_agent", agent):
            c.request_stop()
        agent.request_stop.assert_called_once_with("agent_closed")


    def test_countdown_to_next_booking(self):
        c = self.controller()
        c.save_settings("https://x.example", "pcvr_0123456789", "")
        c.register_lending_user()
        now = dt.datetime(2026, 10, 10, 18, 37, 0)
        h.STATUS.state = "idle"
        h.update_next_booking({
            "booking_id": 7,
            "starts_at": h.local_to_server_time(dt.datetime(2026, 10, 10, 20, 0)),
            "ends_at": h.local_to_server_time(dt.datetime(2026, 10, 10, 21, 0)),
        })
        title, detail, tone = c.status_text(now)
        self.assertEqual(title, "あと 1時間23分で貸し出しを開始します")
        self.assertIn("予約 #7 · 10/10（土） 20:00〜21:00", detail)
        self.assertEqual(tone, "busy")
        self.assertEqual(c.status_text(dt.datetime(2026, 10, 10, 19, 37))[0], "あと 23分で貸し出しを開始します")
        self.assertEqual(c.status_text(dt.datetime(2026, 10, 10, 19, 59, 30))[0], "まもなく貸し出しを開始します")
        # 同じ予約を何度知らされても「新しい予約」は 1 回だけ
        self.assertEqual(h.STATUS.new_bookings, 1)
        h.update_next_booking({"booking_id": 7, "starts_at": "2026-10-10T11:00:00Z", "ends_at": "2026-10-10T12:00:00Z"})
        self.assertEqual(h.STATUS.new_bookings, 1)
        h.update_next_booking(None)
        self.assertEqual(c.status_text(now)[0], "待機中")

    def test_login_registers_this_pc(self):
        c = self.controller()
        with mock.patch.object(h, "builtin_server", return_value=""):
            with self.assertRaisesRegex(ValueError, "アドレス"):
                c.login("lender@example.com", "password123")
            ok = {"token": "pcvr_0123456789", "host": "LENDER-PC", "pending": True}
            with mock.patch.object(h.ServerClient, "login", return_value=ok) as login:
                self.assertEqual(c.login(" lender@example.com ", "password123", "https://geaspec.example/"),
                                 ("LENDER-PC", True))
            email, password, pc_name, machine_id = login.call_args.args
            self.assertEqual((email, password), ("lender@example.com", "password123"))
            saved = json.loads(self.config.read_text())
            self.assertEqual(saved["server"], "https://geaspec.example")
            self.assertEqual(saved["token"], "pcvr_0123456789")
            self.assertEqual(saved["machine_id"], machine_id)
            self.assertEqual(h.STATUS.host_state, "pending")
            # ログインし直しても同じ PC の ID を送る
            with mock.patch.object(h.ServerClient, "login", return_value=ok) as login:
                c.login("lender@example.com", "password123")
            self.assertEqual(login.call_args.args[3], machine_id)
            with mock.patch.object(h.ServerClient, "login", return_value={"error": "メールアドレスかパスワードが違います"}):
                with self.assertRaisesRegex(ValueError, "パスワードが違います"):
                    c.login("lender@example.com", "nope")
            with mock.patch.object(h.ServerClient, "login", return_value=None):
                with self.assertRaisesRegex(ValueError, "つながりません"):
                    c.login("lender@example.com", "password123")

    def test_builtin_server_is_used_without_asking(self):
        c = self.controller()
        with mock.patch.object(h, "builtin_server", return_value="https://built.in"):
            self.assertEqual(c.server, "https://built.in")
            ok = {"token": "pcvr_0123456789", "host": "PC", "pending": False}
            with mock.patch.object(h.ServerClient, "login", return_value=ok):
                c.login("lender@example.com", "password123")
            self.assertNotIn("server", json.loads(self.config.read_text()))  # 組み込みのアドレスは保存しない
            self.assertFalse(c.needs_setup())

    def test_pending_pc_says_waiting_for_approval(self):
        c = self.controller()
        c.save_settings("https://x.example", "pcvr_0123456789", "")
        c.register_lending_user()
        h.STATUS.state, h.STATUS.host_state = "idle", "pending"
        self.assertEqual(c.status_text()[0], "運営の確認待ちです")
        h.STATUS.host_state = "paused"
        self.assertEqual(c.status_text()[0], "運営が受付を止めています")

    def test_advanced_settings_accept_connection_code(self):
        import base64

        c = self.controller()
        raw = json.dumps({"server": "https://geaspec.example/", "token": "pcvr_0123456789"}).encode()
        code = "geaspec1:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")
        self.assertIsNone(c.save_settings("", code, ""))
        self.assertEqual((c.server, c.token), ("https://geaspec.example", "pcvr_0123456789"))
        self.assertIn("途中で切れて", c.save_settings("", code[:30], ""))

def server_slot(start, hours=1, state="open", editable=True):
    return {
        "start": h.local_to_server_time(start),
        "end": h.local_to_server_time(start + dt.timedelta(hours=hours)),
        "state": state, "editable": editable, "price_yen": 800,
    }


class ReadinessTest(unittest.TestCase):
    """ホームのチェックリスト (自動で確かめる項目) と「次の貸し出し」の文。"""

    NOW = dt.datetime(2026, 11, 4, 20, 0)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"USERNAME": "geaspec"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        auto_login = mock.patch.object(h, "steam_auto_login_user", return_value=None)
        auto_login.start()
        self.addCleanup(auto_login.stop)
        h.STATUS = h.AgentStatus()

    def steam(self, with_vrchat: bool, extra_library: bool = False) -> Path:
        steam = self.root / "Steam"
        (steam / "steamapps").mkdir(parents=True)
        (steam / "steam.exe").write_text("")
        library = self.root / "Games" if extra_library else steam
        (library / "steamapps").mkdir(parents=True, exist_ok=True)
        (steam / "steamapps" / "libraryfolders.vdf").write_text(
            '"libraryfolders"\n{\n "1"\n {\n  "path"  "%s"\n }\n}\n' % str(library).replace("\\", "\\\\"))
        if with_vrchat:
            (library / "steamapps" / "appmanifest_438100.acf").write_text("")
        return steam

    def test_vrchat_found_in_an_extra_steam_library(self):
        steam = self.steam(with_vrchat=True, extra_library=True)
        self.assertTrue(h.is_steam_app_installed(steam))
        self.assertFalse(h.is_steam_app_installed(self.steam_without()))
        self.assertFalse(h.is_steam_app_installed(None))

    def steam_without(self) -> Path:
        other = self.root / "Other"
        (other / "steamapps").mkdir(parents=True)
        return other

    def controller(self):
        c = g.AgentController(
            config_path=self.root / "config.json",
            home=self.root / "home",
            registry=du.MemoryHkcuRegistry(),
        )
        c.save_settings("https://x.example", "pcvr_0123456789", "")
        c.register_lending_user()
        self.addCleanup(c.close)
        return c

    def test_checklist_reports_each_condition(self):
        c = self.controller()
        c.cfg.streamer_path = self.root / "missing_streamer.exe"
        steam = self.steam(with_vrchat=False)
        with mock.patch.object(h, "steam_root", return_value=steam), mock.patch.object(h, "is_admin_account", return_value=True):
            items = {label: (state, tip) for label, state, tip in c.readiness(now=0)}
        self.assertNotIn("Geaspec にログイン", items)  # できていなければ設定の画面が出るので、ホームには出さない
        self.assertEqual(items["予約サイトにつながっている"][0], "wait")
        self.assertEqual(items["運営の承認"][0], "wait")
        self.assertEqual(items["Steam が入っている"][0], "ok")
        self.assertEqual(items["VRChat が入っている"], ("ng", "Steam で入れる"))
        self.assertEqual(items["Virtual Desktop Streamer が入っている"][0], "ng")
        self.assertEqual(items["貸し出し用の標準ユーザーを使っている"], ("ng", "別に作ってください（やり方）"))

        h.STATUS.state, h.STATUS.last_poll_at, h.STATUS.host_state = "unreachable", self.NOW, "pending"
        (steam / "steamapps" / "appmanifest_438100.acf").write_text("")
        with mock.patch.object(h, "steam_root", return_value=steam), mock.patch.object(h, "is_admin_account", return_value=False):
            cached = {label: state for label, state, _ in c.readiness(now=2)}
            fresh = {label: state for label, state, _ in c.readiness(now=6)}
        self.assertEqual(cached["VRChat が入っている"], "ng")  # ファイルは 5 秒ごとにだけ見直す
        self.assertEqual((fresh["VRChat が入っている"], fresh["貸し出し用の標準ユーザーを使っている"]), ("ok", "ok"))
        self.assertEqual((fresh["予約サイトにつながっている"], fresh["運営の承認"]), ("ng", "wait"))

    def test_lending_needs_a_steam_account_kept_only_for_lending(self):
        c = self.controller()
        steam = self.steam(with_vrchat=True)
        (steam / "config").mkdir()
        label = "貸し出し専用の Steam アカウントを使っている"

        def state(now):
            with mock.patch.object(h, "steam_root", return_value=steam), \
                    mock.patch.object(h, "is_admin_account", return_value=False):
                return {lab: (st, tip) for lab, st, tip in c.readiness(now=now)}[label]

        self.assertEqual(state(0), ("ng", "Steam にログインしてください"))
        login = steam / "config" / "loginusers.vdf"
        login.write_text('"users"\n{\n "76561198000000002"\n {\n  "AccountName" "geaspec_lend"\n  "MostRecent" "1"\n }\n}\n')
        self.assertEqual(state(100), ("ng", "確かめる（作り方）"))
        c.confirm_steam_account("geaspec_lend")
        self.assertEqual(c.config["lending_steam_account"], "geaspec_lend")
        self.assertEqual(state(101), ("ok", ""))  # 記録したらすぐに確かめ直す
        # ふだんのアカウントでログインし直したら、また「できていない」に戻る
        login.write_text('"users"\n{\n "76561198000000001"\n {\n  "AccountName" "main_account"\n  "MostRecent" "1"\n }\n}\n')
        self.assertEqual(state(200), ("ng", "いまは main_account でログインしています"))

    def test_overlay_checklist_handles_true_false_and_none(self):
        c = self.controller()
        steam = self.steam(with_vrchat=True)
        label = "VRChat の Steam オーバーレイを止めている"

        def items_for(overlay_value, now):
            with mock.patch.object(h, "steam_root", return_value=steam), \
                    mock.patch.object(h, "is_admin_account", return_value=False), \
                    mock.patch.object(h, "vrchat_steam_overlay_enabled", return_value=overlay_value):
                return {lab: (st, tip) for lab, st, tip in c.readiness(now=now)}

        self.assertEqual(items_for(True, 0)[label][0], "ng")
        self.assertEqual(items_for(False, 100)[label], ("ok", ""))
        self.assertNotIn(label, items_for(None, 200))  # 判定できないときは ok にしない

    def test_overlay_guide_image_is_bundled_and_readable(self):
        from PIL import Image

        path = g.STEAM_OVERLAY_GUIDE_IMAGE
        self.assertTrue(path.is_file(), f"案内画像がありません: {path}")
        with Image.open(path) as im:
            self.assertGreater(im.width, 200)
            self.assertGreater(im.height, 100)
            self.assertEqual(im.format, "PNG")
        self.assertEqual(len(g.STEAM_OVERLAY_STEPS), 3)
        self.assertIn("Steam を一度終了", g.STEAM_OVERLAY_RESTART_NOTE)
        self.assertIn("Steam を一度終了", g.STEAM_OVERLAY_CHECKLIST_NOTE)

    def test_readiness_reuses_vdf_cache_until_file_changes_and_recheck_forces_reload(self):
        c = self.controller()
        steam = self.steam(with_vrchat=True)
        (steam / "config").mkdir()
        (steam / "config" / "loginusers.vdf").write_text(
            '"users"\n{\n "76561198000000002"\n {\n  "AccountName" "geaspec_lend"\n  "MostRecent" "1"\n }\n}\n',
            encoding="utf-8",
        )
        lc = steam / "userdata" / "39734274" / "config" / "localconfig.vdf"
        lc.parent.mkdir(parents=True)
        lc.write_text(
            '"UserLocalConfigStore"\n{\n "system" { "EnableGameOverlay" "1" }\n "apps" { "438100" { "OverlayAppEnable" "1" } }\n}\n',
            encoding="utf-8",
        )
        label = g.STEAM_OVERLAY_LABEL

        with mock.patch.object(h, "steam_root", return_value=steam), \
                mock.patch.object(g, "windows_ac_sleep_timeout_seconds", return_value=0), \
                mock.patch.object(h, "vrchat_steam_overlay_enabled", wraps=h.vrchat_steam_overlay_enabled) as spy:
            first = dict((lab, st) for lab, st, _ in c.readiness(now=0))
            self.assertEqual(first[label], "ng")
            self.assertEqual(spy.call_count, 1)

            # 5 秒経っても localconfig.vdf が変わっていなければ再パースしない
            second = dict((lab, st) for lab, st, _ in c.readiness(now=6))
            self.assertEqual(second[label], "ng")
            self.assertEqual(spy.call_count, 1)

            # localconfig.vdf が更新されたら 5 秒後の確認で自動的に読み直す
            lc.write_text(
                '"UserLocalConfigStore"\n{\n "system" { "EnableGameOverlay" "1" }\n "apps" { "438100" { "OverlayAppEnable" "0" } }\n}\n ',
                encoding="utf-8",
            )
            third = dict((lab, st) for lab, st, _ in c.readiness(now=12))
            self.assertEqual(third[label], "ok")
            self.assertEqual(spy.call_count, 2)

            # 「もう一度確かめる」は 5 秒未満・ファイル未変更でも即座に読み直す
            c.recheck_readiness(now=13)
            self.assertEqual(spy.call_count, 3)

    def test_booking_summary_warns_to_keep_agent_running(self):
        c = self.controller()
        ready = [("Steam", "ok", ""), ("VRChat", "ok", "")]
        st = h.STATUS
        st.state = "idle"
        st.next_starts_at = self.NOW + dt.timedelta(minutes=58)
        st.next_ends_at = self.NOW + dt.timedelta(hours=2)

        for meta, vd_ready in (("", False), ("guest_a", False), ("guest_a", True)):
            st.next_meta_username = meta
            st.next_vd_ready = vd_ready
            _, _, sub, _ = c.home_summary(ready, self.NOW)
            self.assertIn("Geaspec Agent も起動したまま", sub)
            self.assertIn("閉じると貸し出しが始まりません", sub)

    def test_quit_confirmation_and_hide_to_tray_with_upcoming_booking(self):
        self.assertIsNone(g.quit_confirmation_message(running=False, in_session=False))
        msg_idle = g.quit_confirmation_message(running=True, in_session=False)
        self.assertIn("予約を受け付けなくなります", msg_idle)
        starts = self.NOW + dt.timedelta(minutes=45)
        ends = self.NOW + dt.timedelta(hours=2)
        msg_booked = g.quit_confirmation_message(running=True, in_session=False, next_starts_at=starts, next_ends_at=ends)
        self.assertIn("次の貸し出し", msg_booked)
        self.assertIn("貸し出しが始まりません", msg_booked)
        msg_session = g.quit_confirmation_message(running=True, in_session=True, next_starts_at=starts, next_ends_at=ends)
        self.assertIn("利用中です", msg_session)

        # 予約があるときは 2 回目以降の「×」でも通知領域にしまったことを知らせる
        win = g.AgentWindow.__new__(g.AgentWindow)
        win.root = mock.Mock()
        win.tray = mock.Mock()
        win.told_about_tray = True
        h.STATUS.next_starts_at = starts
        win.hide_to_tray()
        win.root.withdraw.assert_called_once()
        win.tray.notify.assert_called_once()
        self.assertIn("画面右下のアイコンにしまいました", win.tray.notify.call_args.args[0])

    def test_sleep_warning_shows_when_windows_ac_sleep_is_short(self):
        c = self.controller()
        st = h.STATUS
        st.state = "idle"
        st.next_starts_at = self.NOW + dt.timedelta(minutes=50)
        c._ac_sleep_seconds = 0
        self.assertEqual(c.sleep_warning(self.NOW), "")
        c._ac_sleep_seconds = 15 * 60
        warn = c.sleep_warning(self.NOW)
        self.assertIn("15分", warn)
        self.assertIn("スリープ", warn)
        # 利用中や予約なしでは出さない
        st.state = "session"
        self.assertEqual(c.sleep_warning(self.NOW), "")
        st.state = "idle"
        st.next_starts_at = None
        self.assertEqual(c.sleep_warning(self.NOW), "")
        self.assertEqual(g.format_sleep_timeout(3600), "1時間")
        self.assertEqual(g.format_sleep_timeout(5400), "1時間30分")

    def test_home_summary_says_one_thing_at_a_time(self):
        c = self.controller()
        ready = [("Steam", "ok", ""), ("VRChat", "ok", "")]
        st = h.STATUS
        self.assertEqual(c.home_summary(ready, self.NOW)[1], "貸し出しの準備ができています")
        self.assertEqual(c.home_summary(ready + [("VRChat", "ng", "x"), ("Steam", "ng", "y")], self.NOW)[1],
                         "準備があと 2 つ必要です")
        self.assertEqual(c.home_summary(ready + [("運営の承認", "wait", "")], self.NOW)[1], "確認しています")
        st.last_poll_at, st.host_state = self.NOW, "pending"
        self.assertEqual(c.home_summary(ready, self.NOW)[1:4:2], ("運営の承認を待っています", "warn"))
        st.host_state, st.state = "ok", "unreachable"
        self.assertEqual(c.home_summary(ready, self.NOW)[1], "予約サイトにつながりません")
        st.state = "idle"
        st.state = "idle"
        st.next_starts_at, st.next_ends_at = self.NOW + dt.timedelta(hours=2, minutes=15), self.NOW + dt.timedelta(hours=4)
        kicker, headline, sub, tone = c.home_summary(ready, self.NOW)
        self.assertEqual((kicker, headline, tone), ("次の貸し出し", "11/04（水） 22:15〜00:00", "ok"))
        self.assertTrue(sub.startswith("あと 2時間15分で自動で始まります"))
        st.state, st.session_ends_at = "session", self.NOW + dt.timedelta(minutes=30)
        self.assertEqual(c.home_summary(ready, self.NOW)[1], "貸し出し中（20:30 まで）")
        st.state = "cleaning"
        self.assertEqual(c.home_summary(ready, self.NOW)[1], "片づけ中")


class CoverTest(unittest.TestCase):
    def test_desktop_is_covered_only_while_lending(self):
        self.assertTrue(g.should_cover("session"))
        self.assertTrue(g.should_cover("cleaning"))
        for state in ("idle", "stopped", "unreachable", "auth_error"):
            self.assertFalse(g.should_cover(state), state)

    def test_cover_refits_when_a_monitor_is_added(self):
        """VD がつながって仮想モニターが増えたら、幕をその大きさに広げ直す。"""
        cover = g.CoverWindow.__new__(g.CoverWindow)
        cover.window = mock.Mock()
        cover.top = mock.Mock()
        cover.visible, cover.styled, cover.size, cover.rect, cover.dots = False, True, (0, 0), None, 0
        cover._draw = mock.Mock()
        screens = [(0, 0, 2560, 1600), (0, 0, 2560, 1600), (-1920, 0, 4480, 1600)]
        with mock.patch.object(g, "virtual_screen", side_effect=screens):
            for _ in screens:
                cover.show("session", None, 3600)
        geometries = [c.args[0] for c in cover.top.geometry.call_args_list]
        self.assertEqual(geometries, ["2560x1600+0+0", "4480x1600-1920+0"])
        self.assertEqual(cover.size, (4480, 1600))
        cover.top.deiconify.assert_called_once()


class LendingWarningTest(unittest.TestCase):
    def test_warns_only_when_pictures_vrchat_is_inside_synced_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            onedrive = root / "OneDrive"
            local_pics = root / "Pictures"
            synced_pics = onedrive / "Pictures"
            # OneDrive 環境変数があっても Pictures\VRChat が同期フォルダ外なら誤警告しない
            with mock.patch.dict(os.environ, {"OneDrive": str(onedrive)}, clear=True), \
                    mock.patch.object(g.h, "pictures_dir", return_value=local_pics):
                c = g.AgentController(config_path=root / "config.json", home=root)
                c.cfg.wipe_targets = [root / "LocalLow" / "VRChat" / "VRChat", local_pics / "VRChat"]
                self.assertEqual(c.lending_warning(), "")
            # Pictures\VRChat が OneDrive 配下にあるときは警告する
            with mock.patch.dict(os.environ, {"OneDrive": str(onedrive)}, clear=True), \
                    mock.patch.object(g.h, "pictures_dir", return_value=synced_pics):
                c = g.AgentController(config_path=root / "config.json", home=root)
                c.cfg.wipe_targets = [root / "LocalLow" / "VRChat" / "VRChat", synced_pics / "VRChat"]
                self.assertIn("OneDrive", c.lending_warning())
            # 環境変数がなくてもパス名に OneDrive が含まれれば警告する
            named_pics = root / "OneDrive - School" / "Pictures"
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(g.h, "pictures_dir", return_value=named_pics):
                c = g.AgentController(config_path=root / "config.json", home=root)
                c.cfg.wipe_targets = [root / "LocalLow" / "VRChat" / "VRChat", named_pics / "VRChat"]
                self.assertIn("OneDrive - School", c.lending_warning())


class CoverContentTest(unittest.TestCase):
    NOW = dt.datetime(2026, 10, 10, 12, 0, 0)

    def test_countdown_text(self):
        self.assertEqual(g.countdown_text(42 * 60 + 13), "42:13")
        self.assertEqual(g.countdown_text(3723), "1:02:03")
        self.assertEqual(g.countdown_text(-5), "0:00")

    def test_running_then_ending_soon_then_cleaning(self):
        ends = self.NOW + dt.timedelta(minutes=42, seconds=13)
        c = g.cover_content("session", ends, 3600, self.NOW)
        self.assertEqual((c["mode"], c["pill"], c["countdown"], c["end_label"]), ("running", "Geaspec で貸し出し中", "42:13", "12:42 に終了"))
        self.assertAlmostEqual(c["progress"], (42 * 60 + 13) / 3600)
        self.assertIn("ゲームはそのまま続いています", c["lines"])
        c = g.cover_content("session", self.NOW + dt.timedelta(minutes=4), 3600, self.NOW)
        self.assertEqual((c["mode"], c["pill"], c["countdown_fg"]), ("ending", "まもなく終了します", g.COVER["yellow"]))
        c = g.cover_content("cleaning", None, 3600, self.NOW, dots=2)
        self.assertEqual((c["mode"], c["big"]), ("cleaning", "データを片づけています.."))
        self.assertNotIn("countdown", c)


class UrlProtocolTest(unittest.TestCase):
    """説明ページの「アプリに戻る」(geaspec://open) で開くコマンド。"""

    def test_prefers_pythonw_next_to_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "python.exe").write_text("")
            (folder / "pythonw.exe").write_text("")
            command = g.url_protocol_command(str(folder / "python.exe"), r"C:\Geaspec\geaspec_gui.py")
        self.assertEqual(command, f'"{folder / "pythonw.exe"}" "C:\\Geaspec\\geaspec_gui.py" "%1"')

    def test_keeps_executable_without_pythonw(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "python.exe"
            exe.write_text("")
            command = g.url_protocol_command(str(exe), "geaspec_gui.py")
        self.assertEqual(command, f'"{exe}" "geaspec_gui.py" "%1"')

    def test_does_nothing_outside_windows(self):
        with mock.patch.object(sys, "platform", "linux"):
            g.register_url_protocol()
            self.assertFalse(g.bring_existing_window_to_front())


class VdHandoffTest(unittest.TestCase):
    """次の借り手の Meta ユーザー名案内・コピー用データ・準備済み送信・4 人上限案内のテスト。"""

    NOW = dt.datetime(2026, 12, 7, 19, 0, 0)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {"USERNAME": "geaspec"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        auto_login = mock.patch.object(h, "steam_auto_login_user", return_value=None)
        auto_login.start()
        self.addCleanup(auto_login.stop)
        h.STATUS = h.AgentStatus()

    def controller(self):
        c = g.AgentController(config_path=self.root / "config.json", home=self.root / "home")
        c.save_settings("https://x.example", "pcvr_0123456789", "")
        c.register_lending_user()
        return c

    def test_handoff_state_and_notification_for_next_booking(self):
        c = self.controller()
        self.assertIsNone(c.vd_handoff_state())
        self.assertIn("新しい予約が入りました", c.new_booking_notification())

        h.STATUS.state = "idle"
        h.update_next_booking({
            "booking_id": 42,
            "starts_at": h.local_to_server_time(self.NOW + dt.timedelta(minutes=30)),
            "ends_at": h.local_to_server_time(self.NOW + dt.timedelta(minutes=85)),
            "borrower_meta_username": "friend_taro",
            "vd_ready": False,
            "upcoming_meta_usernames": ["friend_taro", "friend_hanako"],
        })
        state = c.vd_handoff_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["booking_id"], 42)
        self.assertEqual(state["meta_username"], "friend_taro")
        self.assertFalse(state["ready"])
        self.assertFalse(state["over_limit"])
        self.assertEqual(state["prompt"], "次の人の Meta ユーザー名：friend_taro。Streamer に貼ってください")
        self.assertEqual(c.new_booking_notification(), "次の人の Meta ユーザー名：friend_taro。Streamer に貼ってください")

        # ホーム要約も未設定のあいだは注意色
        ready_items = [("Steam", "ok", "")]
        _, _, sub, tone = c.home_summary(ready_items, self.NOW)
        self.assertEqual(tone, "warn")
        self.assertIn("Streamer に貼ってください", sub)

        # 利用中は非表示になる
        h.STATUS.state = "session"
        self.assertIsNone(c.vd_handoff_state())

    def test_over_four_users_shows_limit_guidance(self):
        c = self.controller()
        h.STATUS.state = "idle"
        h.update_next_booking({
            "booking_id": 50,
            "starts_at": h.local_to_server_time(self.NOW + dt.timedelta(hours=1)),
            "ends_at": h.local_to_server_time(self.NOW + dt.timedelta(hours=2)),
            "borrower_meta_username": "u1",
            "vd_ready": False,
            "upcoming_meta_usernames": ["u1", "u2", "u3", "u4", "u5"],
        })
        state = c.vd_handoff_state()
        self.assertTrue(state["over_limit"])
        self.assertEqual(state["upcoming_count"], 5)
        self.assertIn("5 人", state["limit_note"])
        self.assertIn("4 人", state["limit_note"])

    def test_mark_next_vd_ready_updates_status_and_handles_errors(self):
        c = self.controller()
        self.assertIn("対象の予約がありません", c.mark_next_vd_ready(True))

        h.STATUS.state = "idle"
        h.update_next_booking({
            "booking_id": 77,
            "starts_at": h.local_to_server_time(self.NOW + dt.timedelta(hours=1)),
            "ends_at": h.local_to_server_time(self.NOW + dt.timedelta(hours=2)),
            "borrower_meta_username": "quest_hiro",
            "vd_ready": False,
        })
        with mock.patch.object(h.ServerClient, "mark_vd_ready", return_value={"ok": True, "vd_ready": True}) as call:
            self.assertIsNone(c.mark_next_vd_ready(True))
        call.assert_called_once_with(77, ready=True)
        self.assertTrue(h.STATUS.next_vd_ready)
        self.assertTrue(c.vd_handoff_state()["ready"])

        # 準備済みになるとホーム要約は緑 (ok) になる
        _, _, sub, tone = c.home_summary([("Steam", "ok", "")], self.NOW)
        self.assertEqual(tone, "ok")
        self.assertIn("Streamer 準備済み", sub)

        # 通信失敗・サーバーエラー時は分かりやすい文章を返す
        with mock.patch.object(h.ServerClient, "mark_vd_ready", return_value=None):
            self.assertIn("つながりませんでした", c.mark_next_vd_ready(False))
        with mock.patch.object(h.ServerClient, "mark_vd_ready", return_value={"error": "準備済みにできません"}):
            self.assertEqual(c.mark_next_vd_ready(False), "準備済みにできません")

    def test_open_streamer_launches_exe_without_touching_config_or_registry(self):
        c = self.controller()
        missing = self.root / "missing.exe"
        c.cfg.streamer_path = missing
        self.assertIn("見つかりません", c.open_streamer())

        exe = self.root / "VirtualDesktop.Streamer.exe"
        exe.write_text("")
        c.cfg.streamer_path = exe
        with mock.patch.object(h.subprocess, "Popen") as popen:
            self.assertIsNone(c.open_streamer())
        popen.assert_called_once_with([str(exe)], cwd=str(exe.parent))

    def test_unsent_photos_notice_shows_count_and_date_without_filenames(self):
        c = self.controller()
        self.assertEqual(c.unsent_photos_notice(), "")

        shots = self.root / "Pictures" / "VRChat"
        shots.mkdir(parents=True)
        p1 = shots / "secret_borrower_selfie_1.png"
        p2 = shots / "secret_borrower_selfie_2.jpg"
        p1.write_bytes(b"img1")
        p2.write_bytes(b"img2")

        now_ts = dt.datetime(2026, 12, 15, 12, 0, 0).timestamp()
        h.record_unsent_photos(c.home, [p1, p2], session_id="booking-55", now=now_ts)
        notice = c.unsent_photos_notice(now=now_ts + 60)
        expected_date = dt.datetime.fromtimestamp(now_ts + 7 * 86400).strftime("%Y/%m/%d")
        self.assertIn("2 枚", notice)
        self.assertIn(expected_date, notice)
        # ファイル名・拡張子・中身は貸し手の画面に一切出さない
        self.assertNotIn("secret_borrower_selfie", notice)
        self.assertNotIn(".png", notice)
        self.assertNotIn(".jpg", notice)
        self.assertNotIn(str(shots), notice)

        # 7 日過ぎると自動削除され、案内も消える
        self.assertEqual(c.unsent_photos_notice(now=now_ts + 7 * 86400 + 60), "")
        self.assertFalse(p1.exists())
        self.assertFalse(p2.exists())

    def test_retry_pending_finished_stops_on_401_until_relogin(self):
        c = self.controller()
        h.save_pending_finished(c.home, 88, {"clean": True}, server_url=c.server)

        with mock.patch.object(h, "flush_pending_finished", side_effect=h.AuthError("invalid token")) as flush:
            c.retry_pending_finished_if_needed(min_interval=0.0)
            self.assertIsNotNone(c._pending_finished_thread)
            c._pending_finished_thread.join(timeout=5.0)
            self.assertEqual(flush.call_count, 1)
            self.assertEqual(h.STATUS.state, "auth_error")

            # 401 のあとはログインし直すまで 30 秒ごとの再送を止める
            c.retry_pending_finished_if_needed(min_interval=0.0)
            self.assertEqual(flush.call_count, 1)

        # 新しいトークンを保存 (再ログイン相当) すると再送が再開する
        self.assertIsNone(c.save_settings(c.server, "pcvr_fresh_token_123", ""))
        self.assertNotEqual(h.STATUS.state, "auth_error")
        with mock.patch.object(h, "flush_pending_finished", return_value=1) as flush_ok:
            c.retry_pending_finished_if_needed(min_interval=0.0)
            c._pending_finished_thread.join(timeout=5.0)
            self.assertEqual(flush_ok.call_count, 1)
