"""キーボードとマウス・タスクマネージャー・幕が、どんな終わり方でも必ず戻ることのテスト (PR #61 の安全レビュー)。"""

import ctypes
import gc
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cover_screen  # noqa: E402
import host_agent as h  # noqa: E402

ON_WINDOWS = sys.platform == "win32"


@unittest.skipUnless(ON_WINDOWS, "Windows のフックは Windows でだけ確かめられる")
class InputBlockerAlwaysReleasesTest(unittest.TestCase):
    def assert_released(self, blocker, thread):
        self.assertFalse(blocker.active)
        self.assertIsNone(blocker.thread)
        self.assertTrue(blocker.passing_through())
        self.assertFalse(thread.is_alive())  # フックのスレッドが終わっている = フックは外れている

    def test_stop_right_after_start_many_times(self):
        """始めた直後に止めても (起動の失敗ですぐ片づけるとき) 必ず戻る。"""
        blocker = h.InputBlocker()
        for _ in range(20):
            blocker.start()
            thread = blocker.thread
            blocker.stop()
            self.assert_released(blocker, thread)

    def test_lost_wm_quit_still_releases(self):
        """WM_QUIT が届かなくても、スレッドは自分で止める指示に気づいて終わる。"""
        blocker = h.InputBlocker()
        self.assertTrue(blocker.start())
        thread = blocker.thread
        with mock.patch.object(ctypes.windll.user32, "PostThreadMessageW", return_value=0):
            start = time.monotonic()
            blocker.stop()
        self.assertLess(time.monotonic() - start, 3)
        self.assert_released(blocker, thread)

    def test_stop_before_hooks_are_installed(self):
        """フックを張る前に止める指示が来たら、張らない。"""
        blocker = h.InputBlocker()
        real_run = blocker._run

        def late_run():
            blocker._stopping.set()  # 張る前に止める指示が来た
            real_run()

        blocker._run = late_run
        self.assertFalse(blocker.start())
        thread = blocker.thread
        thread.join(2)
        self.assertFalse(thread.is_alive())
        blocker.stop()
        self.assert_released(blocker, thread)

    def test_second_booking_blocks_and_releases_again(self):
        blocker = h.InputBlocker()
        for _ in range(2):
            self.assertTrue(blocker.start())
            self.assertFalse(blocker.passing_through())  # 2 回目も、ちゃんと止める
            thread = blocker.thread
            blocker.stop()
            self.assert_released(blocker, thread)

    def test_unhook_has_64bit_handle_type(self):
        blocker = h.InputBlocker()
        blocker.start()
        blocker.stop()
        argtypes = ctypes.windll.user32.UnhookWindowsHookEx.argtypes
        self.assertEqual(len(argtypes), 1)
        self.assertEqual(ctypes.sizeof(argtypes[0]), ctypes.sizeof(ctypes.c_void_p))

    def test_failing_unhook_still_ends_the_thread(self):
        blocker = h.InputBlocker()
        self.assertTrue(blocker.start())
        thread = blocker.thread
        real = ctypes.windll.user32.UnhookWindowsHookEx
        calls = []

        def flaky(hook):
            calls.append(hook)
            if len(calls) == 1:
                raise OverflowError("1 本目だけ失敗")
            return real(hook)

        with mock.patch.object(ctypes.windll.user32, "UnhookWindowsHookEx", side_effect=flaky):
            blocker.stop()
        self.assertEqual(len(calls), 2)  # 1 本目で失敗しても 2 本目は外す
        self.assert_released(blocker, thread)


class SoftwareKeysTest(unittest.TestCase):
    def test_lower_il_injected_keys_do_not_trigger_the_emergency_stop(self):
        blocker = h.InputBlocker()
        called = threading.Event()
        blocker.on_emergency = called.set
        for vk in (0xA2, 0xA4, 0xA0):
            blocker.handle_key(blocker.WM_KEYDOWN, vk, 0)
        blocker.handle_key(blocker.WM_KEYDOWN, 0x7B, 0x02)  # LLKHF_LOWER_IL_INJECTED
        self.assertFalse(called.wait(0.2))


@unittest.skipUnless(ON_WINDOWS, "Windows の画面は Windows でだけ確かめられる")
class CoverScreenTwiceTest(unittest.TestCase):
    def test_second_cover_after_the_first_is_gone(self):
        """2 回目の予約 (前の覆いが片づけられ GC されたあと) でも、覆いの画面を作れて落ちない。"""
        first = cover_screen.CoverScreen(enabled=True)
        with first._lock:
            first._start_thread()  # 画面を出さずに作るだけ
        self.assertTrue(first._hwnd)
        first.close()
        del first
        gc.collect()
        second = cover_screen.CoverScreen(enabled=True)
        with second._lock:
            second._start_thread()
        hwnd = second._hwnd
        self.assertTrue(hwnd)
        ctypes.windll.user32.SendMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
        ctypes.windll.user32.SendMessageW(hwnd, 0x0010, 0, 0)  # 2 回目の画面の関数がちゃんと動く (閉じない)
        self.assertTrue(ctypes.windll.user32.IsWindow(ctypes.c_void_p(hwnd)))
        second.close()
        self.assertFalse(ctypes.windll.user32.IsWindow(ctypes.c_void_p(hwnd)))


class CleanupAlwaysRestoresTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        p = mock.patch.object(h.HostAgent, "_guards_steam", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def _agent(self):
        cfg = h.AgentConfig(None, wipe_targets=[self.root / "LocalLow" / "VRChat" / "VRChat"], vr_timer=False)
        return h.HostAgent(cfg, home=self.root / "agent")

    def test_task_manager_input_and_cover_are_restored_when_cleanup_fails(self):
        agent = self._agent()
        agent.cover.show()
        locks = []
        with mock.patch.object(agent, "_terminate_all", side_effect=RuntimeError("boom")), \
                mock.patch.object(h, "set_task_manager_locked", side_effect=lambda v, *_: locks.append(v) or []), \
                mock.patch.object(agent.input_blocker, "stop") as stop:
            with self.assertRaises(RuntimeError):
                agent.cleanup_session()
        self.assertIn(False, locks)  # タスクマネージャーを戻した
        stop.assert_called()
        self.assertFalse(agent.cover.visible)

    def test_restore_steps_continue_when_one_fails(self):
        agent = self._agent()
        with mock.patch.object(agent, "_cleanup_steps"), \
                mock.patch.object(agent.input_blocker, "stop", side_effect=OSError("x")), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]) as lock:
            agent.cleanup_session()
        lock.assert_called_with(False, False)
        self.assertFalse(agent.cover.visible)

    def test_status_goes_idle_before_reporting_to_the_site(self):
        """片づけが終わったら、予約サイトへの報告 (通信が悪いと遅い) より前に幕を消す。"""
        seen = []

        class Client:
            def started(self, _id):
                pass

            def finished(self, _id, _report):
                seen.append(h.STATUS.state)

            def booking_info(self, _id):
                return {"status": "active"}

            def booking_status(self, _id):
                return "active"

            def report_problem(self, *_a):
                pass

            def upload_screenshots(self, *_a):
                return True

        exe = self.root / "VirtualDesktop.Streamer.exe"
        exe.write_text("")
        cfg = h.AgentConfig(None, streamer_path=exe, launch_delay_sec=0, vr_timer=False, block_input=False,
                            wipe_targets=[self.root / "LocalLow" / "VRChat" / "VRChat"])
        with mock.patch.object(h, "kill_processes", return_value=[]), \
                mock.patch.object(h, "delete_registry_tree", return_value=[]), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(h, "is_process_running", return_value=False), \
                mock.patch.object(h.subprocess, "Popen"):
            h.run_server_job({"action": "start", "booking_id": 3, "remaining_seconds": 1}, cfg, Client(),
                             self.root / "agent")
            h.run_server_job({"action": "cleanup", "booking_id": 4}, cfg, Client(), self.root / "agent")
        self.assertEqual(seen, ["idle", "idle"])


if __name__ == "__main__":
    unittest.main()
