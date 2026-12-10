"""VRChat に「Steam でログイン」(貸し手の Steam アカウント) で入られたら、閉じて起動し直すことのテスト。"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import host_agent as h  # noqa: E402
import vr_timer  # noqa: E402

STEAM = h.compile_login_patterns(h.DEFAULT_STEAM_LOGIN_PATTERNS)

STEAM_LINES = [
    "2026.12.09 20:01:02 Log        -  [Behaviour] Authenticated via steam",
    "2026.12.09 20:01:02 Log        -  Authenticated via Steam.",
    "2026.12.09 20:01:01 Debug      -  [API] Third Party Login: steam.",
    "2026.12.09 20:01:01 Debug      -  [API] Requesting Post auth/steam {{}}",
    "2026.12.09 20:01:03 Log        -  User Authenticated: SteamUser 1a2b (usr_x). hasEmail: False; hasBirthday: False; tos: 12",
    "2026-12-09 20:01:03 Log        -  <b>User Authenticated:</b> SteamUser (usr_x). - hasEmail: False.",
]
EMAIL_LINES = [
    "2026.12.09 20:01:03 Log        -  User Authenticated: Borrower (usr_y). hasEmail: True; hasBirthday: True; tos: 12",
    "2026.12.09 20:01:03 Log        -  [Behaviour] Authenticated via vrchat.",
]
NOT_A_LOGIN = [
    "2026.12.09 20:01:00 Debug      -  [Behaviour] Trying to login with steam...",  # 試しただけ (閉じない)
    "2026.12.09 20:01:00 Log        -  [SteamVR] Initialized. Connected to oculus",
    "2026.12.09 20:01:00 Log        -  Steamworks initialized; steam user id hidden",
    "2026.12.09 20:01:00 Log        -  Loading world wrld_steam_authenticated_gallery",
]


def plain(line):
    return h._VRCHAT_RICH_TEXT_TAG.sub("", line)


class LoginKindTest(unittest.TestCase):
    def test_steam_lines(self):
        for line in STEAM_LINES:
            self.assertEqual(h.vrchat_login_kind(plain(line), STEAM)[0], "steam", line)

    def test_email_lines(self):
        for line in EMAIL_LINES:
            self.assertEqual(h.vrchat_login_kind(line, STEAM)[0], "email", line)

    def test_other_lines_are_not_a_login(self):
        for line in NOT_A_LOGIN:
            self.assertIsNone(h.vrchat_login_kind(line, STEAM), line)

    def test_steam_wins_over_email_in_same_chunk(self):
        # メール紐付け済み Steam アカウントのように、同じチャンクで Steam 認証の後に hasEmail: True が来ても steam を優先
        for lines in (
            [STEAM_LINES[0], EMAIL_LINES[0]],
            [STEAM_LINES[3], EMAIL_LINES[0]],
            [EMAIL_LINES[0], STEAM_LINES[0]],
        ):
            text = "\n".join(lines)
            self.assertEqual(h.vrchat_login_kind(text, STEAM)[0], "steam", text)

    def test_patterns_can_be_replaced_and_bad_ones_are_skipped(self):
        patterns = h.compile_login_patterns([r"Logged in via platform steam", r"([bad"])
        self.assertEqual(len(patterns), 1)
        self.assertEqual(h.vrchat_login_kind("Logged in via platform STEAM", patterns)[0], "steam")
        self.assertIsNone(h.vrchat_login_kind(STEAM_LINES[0], patterns))

    def test_read_log_from_keeps_unfinished_line(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "output_log_1.txt"
            p.write_bytes(b"line1\nAuthenticated via st")
            text, pos = h.read_log_from(p, 0)
            self.assertEqual(text, "line1\n")
            with p.open("ab") as f:
                f.write(b"eam\n")
            text, pos2 = h.read_log_from(p, pos)
            self.assertEqual(text, "Authenticated via steam\n")
            self.assertEqual(pos2, p.stat().st_size)


class SteamLoginFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.logs = self.root / "LocalLow" / "VRChat" / "VRChat"
        self.logs.mkdir(parents=True)
        self.running, self.opened, self.problems, self.registry = set(), [], [], []
        self._log_seq = 0

        def fake_open(target):
            self.opened.append(target)
            self.running.add("VRChat.exe")

        def fake_kill(names, *_a):
            self.running.difference_update(names)
            return []

        for p in (
            mock.patch.object(h.HostAgent, "_guards_steam", return_value=False),
            mock.patch.object(h, "_open_target", side_effect=fake_open),
            mock.patch.object(h, "kill_processes", side_effect=fake_kill),
            mock.patch.object(h, "is_process_running", side_effect=lambda n: bool(self.running & set(n))),
            mock.patch.object(h, "delete_registry_tree", side_effect=lambda k, *_: self.registry.append(k) or []),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _agent(self, **kw):
        cfg = h.AgentConfig(10, vrchat_log_dir=self.logs, steamvr_settle_sec=0, vr_timer=False,
                            wipe_targets=[self.logs], **kw)
        agent = h.HostAgent(cfg, home=self.root / "agent")
        agent.on_problem = self.problems.append
        agent._vr_timer = mock.Mock()
        self.running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()  # Quest がつながった → VR モードで起動
        self.assertEqual(len(self.opened), 1)
        return agent

    def _log(self, *lines, name=None):
        self.logs.mkdir(parents=True, exist_ok=True)
        self._log_seq += 1
        name = name or f"output_log_{time.time_ns()}_{self._log_seq}.txt"
        path = self.logs / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        # Windows の時計刻み (~15.6ms) 内で連続作成したログも別名・新しい mtime にする
        t = time.time() + self._log_seq * 0.01
        os.utime(path, (t, t))
        (self.logs / "Cookies").write_text("auth=secret")
        return name

    def test_steam_login_closes_forgets_and_relaunches(self):
        agent = self._agent()
        self._log("[SteamVR] Initialized. Connected", STEAM_LINES[0])
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 2)  # 閉じて VR モードで起動し直した
        self.assertFalse((self.logs / "Cookies").exists())  # ログイン情報を消した
        self.assertIn(h.VRCHAT_REGISTRY_KEY, self.registry)
        self.assertEqual(self.problems[-1], h.STEAM_LOGIN_PROBLEM)
        agent._vr_timer.show_message.assert_called_with(h.STEAM_LOGIN_MESSAGE, 30.0)

    def test_email_login_is_never_closed_and_clears_the_notice(self):
        agent = self._agent()
        self._log(STEAM_LINES[4])
        agent._check_vrchat()
        self._log("[SteamVR] Initialized. Connected", *NOT_A_LOGIN, EMAIL_LINES[0])
        for _ in range(3):
            agent._check_vrchat()
        self.assertEqual(len(self.opened), 2)  # メールのログインは閉じない
        self.assertEqual(self.problems[-1], "")  # Steam ログインの知らせを消した
        self.assertTrue((self.logs / "Cookies").exists())

    def test_steam_login_after_vr_is_already_up(self):
        agent = self._agent()
        name = self._log("[SteamVR] Initialized. Connected")
        agent._check_vrchat()
        self.assertTrue(agent._vr["ok"])
        with (self.logs / name).open("a", encoding="utf-8") as f:
            f.write(STEAM_LINES[2] + "\n")
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 2)

    def test_stops_relaunching_after_the_limit_until_the_button(self):
        agent = self._agent(steam_login_retry_max=3)
        for i in range(3):
            self._log(STEAM_LINES[0])
            agent._check_vrchat()
        self.assertEqual(len(self.opened), 3)  # 2 回は起動し直し、3 回目で止める
        self.assertNotIn("VRChat.exe", self.running)
        self.assertIn("3 回続いた", self.problems[-1])
        for _ in range(3):
            agent._check_vrchat()
        self.assertEqual(len(self.opened), 3)  # 止めたまま
        agent.launch_requested.set()  # 借り手が予約ページの「VRChat を起動」を押した
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 4)
        self.assertEqual(self.problems[-1], "")  # 再開で 3 回停止の警告が消える

    def test_forget_vrchat_login_skips_cloud_sync_folder(self):
        agent = self._agent()
        self._log(STEAM_LINES[0])
        with mock.patch.object(h, "cloud_sync_root_of", return_value="OneDrive"):
            agent._check_vrchat()
        self.assertTrue((self.logs / "Cookies").exists())
        self.assertTrue(any("クラウド同期フォルダ" in w for w in agent.warnings))

    def test_can_be_turned_off(self):
        agent = self._agent(steam_login_block=False)
        self._log(STEAM_LINES[0])
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 1)

    def test_log_from_before_the_launch_is_not_read(self):
        self._log(STEAM_LINES[0], name="output_log_old.txt")
        agent = self._agent()
        agent._vrchat_logs_before = {"output_log_old.txt"}
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 1)


class ConfigTest(unittest.TestCase):
    def test_patterns_from_the_config_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            path.write_text(
                '{"steam_login_patterns": ["foo steam"], "steam_login_retry_max": 5, "steam_login_block": false}',
                encoding="utf-8",
            )
            args = h.parse_args(["--config", str(path), "--cleanup-only"])
            cfg = h.config_from_args(args)
        self.assertEqual(cfg.steam_login_patterns, ["foo steam"])
        self.assertEqual(cfg.steam_login_retry_max, 5)
        self.assertFalse(cfg.steam_login_block)
        self.assertTrue(cfg.shop_block)


class VrTimerMessageTest(unittest.TestCase):
    def test_message_is_taken_once(self):
        timer = vr_timer.VrTimer(time.monotonic() + 60, Path(tempfile.mkdtemp()))
        self.assertIsNone(timer.take_message())
        timer.show_message("メールアドレスでログインしてください", 20)
        self.assertEqual(timer.take_message(), ("メールアドレスでログインしてください", 20))
        self.assertIsNone(timer.take_message())


if __name__ == "__main__":
    unittest.main()
