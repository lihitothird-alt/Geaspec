"""覆いの画面 (貸し手のデスクトップを隠す) と、貸し手の非常停止のテスト。

本物の画面は出さない (CoverScreen(enabled=False) と、出した・消したを覚えるだけの FakeCover を使う)。
"""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cover_screen  # noqa: E402
import host_agent  # noqa: E402
from host_agent import AgentConfig, HostAgent  # noqa: E402

VK_CTRL, VK_ALT, VK_SHIFT, VK_F12 = 0xA2, 0xA4, 0xA0, 0x7B


class FakeCover:
    """出した・消した順番を覚える。visible は CoverScreen と同じ意味。"""

    def __init__(self, events):
        self.events = events
        self.visible = False
        self.text = ""
        self.closed = False

    def show(self, reason="", text=None):
        if text is not None:
            self.text = text
        if not self.visible:
            self.events.append("cover:show")
        self.visible = True

    def hide(self, reason=""):
        if self.visible:
            self.events.append("cover:hide")
        self.visible = False

    def close(self):
        self.hide()
        self.closed = True


class CoverScreenTest(unittest.TestCase):
    def test_disabled_cover_only_remembers_state(self):
        cover = cover_screen.CoverScreen(enabled=False)
        self.assertFalse(cover.visible)
        cover.show("準備")
        cover.show("もう一度")  # 何度呼んでもよい
        self.assertTrue(cover.visible)
        self.assertIsNone(cover._thread)  # 画面は作らない
        cover.show("片づけ", "片づけています")
        self.assertEqual(cover.text, "片づけています")
        cover.hide()
        cover.hide()
        self.assertFalse(cover.visible)
        cover.set_visible(True)
        cover.close()
        self.assertFalse(cover.visible)

    def test_default_text(self):
        self.assertEqual(cover_screen.CoverScreen(enabled=False).text, "Geaspec：VRChat を準備しています…")

    def test_not_shown_in_dry_run_or_tests(self):
        with mock.patch.object(HostAgent, "_guards_steam", return_value=False):
            agent = HostAgent(AgentConfig(None, dry_run=True, wipe_targets=[Path("/nonexistent-geaspec")]),
                              Path(tempfile.mkdtemp()))
        self.assertFalse(agent.cover.enabled)
        with mock.patch.object(HostAgent, "_guards_steam", return_value=True):
            agent = HostAgent(AgentConfig(None, cover_screen=False, wipe_targets=[Path("/nonexistent-geaspec")]),
                              Path(tempfile.mkdtemp()))
        self.assertFalse(agent.cover.enabled)


class EmergencyComboTest(unittest.TestCase):
    def test_physical_ctrl_alt_shift_f12(self):
        combo = host_agent.EmergencyCombo()
        for vk in (VK_CTRL, VK_ALT, VK_SHIFT):
            self.assertFalse(combo.feed(vk, True, False))
        self.assertTrue(combo.feed(VK_F12, True, False))
        self.assertFalse(combo.feed(VK_F12, True, False))  # 押しっぱなしの繰り返しでは 1 回だけ
        combo.feed(VK_F12, False, False)
        self.assertTrue(combo.feed(VK_F12, True, False))

    def test_injected_keys_from_virtual_desktop_do_not_count(self):
        combo = host_agent.EmergencyCombo()
        for vk in (VK_CTRL, VK_ALT, VK_SHIFT):
            combo.feed(vk, True, True)
        self.assertFalse(combo.feed(VK_F12, True, True))
        self.assertFalse(combo.feed(VK_F12, True, False))  # 修飾キーがソフトで送られたものなら止まらない

    def test_missing_modifier_or_released_key(self):
        combo = host_agent.EmergencyCombo()
        combo.feed(VK_CTRL, True, False)
        combo.feed(VK_ALT, True, False)
        self.assertFalse(combo.feed(VK_F12, True, False))  # Shift がない
        combo.feed(VK_F12, False, False)
        combo.feed(VK_SHIFT, True, False)
        combo.feed(VK_ALT, False, False)
        self.assertFalse(combo.feed(VK_F12, True, False))  # Alt を離した

    def test_input_blocker_calls_emergency_in_another_thread(self):
        blocker = host_agent.InputBlocker()
        called = threading.Event()
        blocker.on_emergency = called.set
        for vk in (VK_CTRL, VK_ALT, VK_SHIFT):
            blocker.handle_key(blocker.WM_SYSKEYDOWN, vk, 0)
        blocker.handle_key(blocker.WM_SYSKEYDOWN, VK_F12, blocker.LLKHF_INJECTED)
        self.assertFalse(called.wait(0.2))
        blocker.handle_key(blocker.WM_KEYDOWN, VK_F12, 0)
        self.assertTrue(called.wait(2))


class CoverTimingTest(unittest.TestCase):
    """覆いを出す・消すタイミング。"""

    VR_OK = "[SteamVR] Initialized. Connected to oculus(oculus_virtualdesktop) : Meta Quest 3\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = self.root / "LocalLow" / "VRChat" / "VRChat"
        self.target.mkdir(parents=True)
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.exe = self.root / "VirtualDesktop.Streamer.exe"
        self.exe.write_text("")
        self.events = []
        self.running = set()

        def fake_popen(args, **_kw):
            self.events.append("popen:" + Path(args[0]).name)

        def fake_open(target):
            self.events.append("open:" + target)
            self.running.add("VRChat.exe")

        def fake_kill(names, *_args):
            self.running.difference_update(names)
            return []

        for p in (
            mock.patch.object(HostAgent, "_guards_steam", return_value=False),
            mock.patch.object(host_agent, "kill_processes", side_effect=fake_kill),
            mock.patch.object(host_agent, "delete_registry_tree", return_value=[]),
            mock.patch.object(host_agent, "set_task_manager_locked", return_value=[]),
            mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(self.running & set(names))),
            mock.patch.object(host_agent.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(host_agent, "_open_target", side_effect=fake_open),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _agent(self, **kw):
        kw.setdefault("duration_min", 10)
        kw.setdefault("streamer_path", self.exe)
        cfg = AgentConfig(launch_delay_sec=0, wipe_targets=[self.target], vr_timer=False,
                          vrchat_log_dir=self.logs, steamvr_settle_sec=0, block_input=False, **kw)
        agent = HostAgent(cfg, home=self.root / "agent")
        agent.cover = FakeCover(self.events)
        return agent

    def test_cover_is_shown_before_the_vd_streamer_starts(self):
        agent = self._agent()
        agent.prepare_session()
        agent.start_session()
        self.assertEqual(self.events[0], "cover:show")
        self.assertLess(self.events.index("cover:show"), self.events.index("popen:VirtualDesktop.Streamer.exe"))
        self.assertTrue(agent.cover.visible)
        self.assertEqual(agent.cover.text, host_agent.COVER_TEXT)

    def test_cover_stays_during_lending_and_only_its_text_changes(self):
        agent = self._agent()
        agent.prepare_session()
        agent.start_session()
        self.running.add("VirtualDesktop.Server.exe")  # Quest がつながった
        agent._check_vrchat()
        agent._update_cover()
        self.assertTrue(agent.cover.visible)
        self.assertEqual(agent.cover.text, host_agent.COVER_TEXT)  # VRChat がまだ VR になっていない
        (self.logs / "output_log_1.txt").write_text(self.VR_OK, encoding="utf-8")
        agent._check_vrchat()
        agent._update_cover()
        # VR で立ち上がっても覆いは出したまま (VD でデスクトップに切り替えても、見えるのは覆いだけ)
        self.assertTrue(agent.cover.visible)
        self.assertEqual(agent.cover.text, host_agent.COVER_TEXT_LENDING)
        self.running.discard("VRChat.exe")  # 借り手が VRChat を閉じた
        agent._update_cover()
        self.assertEqual(agent.cover.text, host_agent.COVER_TEXT)
        self.assertNotIn("cover:hide", self.events)

    def test_wait_loop_keeps_the_cover(self):
        agent = self._agent(duration_min=0.01)
        agent.cover.show()
        agent.wait_for_session()
        self.assertTrue(agent.cover.visible)

    def test_cleanup_covers_until_it_finishes_then_removes_it(self):
        agent = self._agent()
        seen = []
        agent.before_wipe = lambda: seen.append((agent.cover.visible, agent.cover.text))
        agent.cleanup_session()
        self.assertEqual(seen, [(True, host_agent.COVER_TEXT_CLEANUP)])  # VRChat を閉じたあと・削除の前も覆っている
        self.assertEqual(self.events[0], "cover:show")
        self.assertEqual(self.events[-1], "cover:hide")
        self.assertTrue(agent.cover.closed)

    def test_cover_is_removed_even_if_cleanup_fails(self):
        agent = self._agent()
        agent.cover.show()
        with mock.patch.object(agent, "_wipe_all", side_effect=RuntimeError("boom")), \
                mock.patch.object(agent.input_blocker, "stop") as stop:
            with self.assertRaises(RuntimeError):
                agent.cleanup_session()
        self.assertFalse(agent.cover.visible)
        self.assertTrue(agent.cover.closed)
        stop.assert_called()  # キーボードとマウスも戻す

    def test_cover_is_removed_when_the_start_fails(self):
        agent = self._agent(streamer_path=self.root / "missing.exe")
        host_agent.run_session(agent)
        self.assertEqual(agent.end_reason, "start_failed")
        self.assertFalse(agent.cover.visible)
        self.assertTrue(agent.cover.closed)

    def test_cover_is_removed_after_an_unexpected_error(self):
        agent = self._agent()
        with mock.patch.object(agent, "wait_for_session", side_effect=ValueError("bug")):
            host_agent.run_session(agent)
        self.assertEqual(agent.end_reason, "unexpected_error")
        self.assertFalse(agent.cover.visible)

    def test_emergency_stop_ends_the_session_and_removes_the_cover(self):
        agent = self._agent(duration_min=10)
        threading.Timer(0.3, agent.emergency_stop).start()
        start = time.monotonic()
        host_agent.run_session(agent)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(agent.end_reason, "lender_emergency_stop")
        self.assertFalse(agent.cover.visible)
        self.assertTrue(any("非常停止" in w for w in agent.warnings))

    def test_emergency_stop_also_stops_taking_bookings(self):
        class Client:
            reports = {}

            def started(self, _id):
                pass

            def finished(self, booking_id, report):
                self.reports[booking_id] = report

            def booking_info(self, _id):
                return {"status": "active"}

            def booking_status(self, _id):
                return "active"

            def report_problem(self, *_a):
                pass

            def upload_screenshots(self, *_a):
                return True

        cfg = AgentConfig(None, streamer_path=self.exe, launch_delay_sec=0, wipe_targets=[self.target],
                          vrchat_log_dir=self.logs, block_input=False, vr_timer=False)
        created = []
        real_init = HostAgent.__init__

        def init(agent, *a, **kw):
            real_init(agent, *a, **kw)
            agent.cover = FakeCover(self.events)
            created.append(agent)
            threading.Timer(0.3, agent.emergency_stop).start()

        client = Client()
        with mock.patch.object(HostAgent, "__init__", init):
            stop_serving = host_agent.run_server_job(
                {"action": "start", "booking_id": 5, "remaining_seconds": 600}, cfg, client, self.root / "agent")
        self.assertTrue(stop_serving)  # 同じ予約をすぐ始め直さない
        self.assertEqual(client.reports[5]["end_reason"], "lender_emergency_stop")
        self.assertFalse(created[0].cover.visible)


if __name__ == "__main__":
    unittest.main()
