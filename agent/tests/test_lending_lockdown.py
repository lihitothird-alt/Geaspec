"""貸し出し中の抜け道対策 (explorer.exe 停止・回復、ショートカット遮断、非常停止復帰) のテスト。

すべてのテストはモックと一時ディレクトリのみで動作し、実行 PC の設定・レジストリ・
explorer.exe・実フックには一切触れない。
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import host_agent as h  # noqa: E402
import lending_lockdown as ll  # noqa: E402


class FakeExplorerBackend:
    """WindowsExplorerBackend の代わり (OS のレジストリや explorer.exe には一切触れない)。"""

    def __init__(
        self,
        *,
        explorer_running: bool = True,
        graceful_stops: bool = True,
        auto_restart_shell: int | None = 1,
        can_write_hklm: bool = False,
        respawn_on_terminate_when_auto_restart: bool = True,
        start_succeeds: bool = True,
        runonce_ok: bool = True,
    ) -> None:
        self.explorer_running = explorer_running
        self.graceful_stops = graceful_stops
        self.auto_restart_shell = auto_restart_shell
        self.can_write_hklm = can_write_hklm
        self.respawn_on_terminate_when_auto_restart = respawn_on_terminate_when_auto_restart
        self.start_succeeds = start_succeeds
        self.runonce_ok = runonce_ok

        self.taskbar_visible = True
        self.runonce_command: str | None = None
        self.guardians_spawned: list[tuple[int, Path]] = []
        self.events: list[str] = []

    def is_explorer_running(self) -> bool:
        return self.explorer_running

    def post_exit_explorer(self) -> bool:
        self.events.append("post_exit_explorer")
        if self.graceful_stops:
            self.explorer_running = False
            return True
        return True

    def close_explorer_windows(self) -> int:
        self.events.append("close_explorer_windows")
        return 1

    def terminate_explorer(self, timeout: float) -> list[str]:
        self.events.append("terminate_explorer")
        if self.respawn_on_terminate_when_auto_restart and self.auto_restart_shell == 1:
            # AutoRestartShell=1 で Winlogon が即座に再起動した状況を再現
            self.explorer_running = True
        else:
            self.explorer_running = False
        return []

    def start_explorer(self) -> None:
        self.events.append("start_explorer")
        if not self.start_succeeds:
            raise OSError("explorer start failed")
        self.explorer_running = True

    def set_taskbar_visible(self, visible: bool) -> bool:
        self.events.append(f"taskbar:{'show' if visible else 'hide'}")
        self.taskbar_visible = visible
        return True

    def get_auto_restart_shell(self) -> int | None:
        return self.auto_restart_shell

    def set_auto_restart_shell(self, value: int) -> bool:
        self.events.append(f"set_auto_restart:{value}")
        if not self.can_write_hklm:
            return False
        self.auto_restart_shell = value
        return True

    def register_logon_recovery(self, command: str) -> bool:
        self.events.append("register_runonce")
        if not self.runonce_ok:
            return False
        self.runonce_command = command
        return True

    def clear_logon_recovery(self) -> None:
        self.events.append("clear_runonce")
        self.runonce_command = None

    def spawn_crash_guardian(self, parent_pid: int, home: Path) -> bool:
        self.events.append("spawn_guardian")
        self.guardians_spawned.append((parent_pid, home))
        return True

    def sleep(self, seconds: float) -> None:
        pass


class ExplorerLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "agent"

    def _lock(self, backend: FakeExplorerBackend) -> ll.ExplorerLock:
        return ll.ExplorerLock(
            self.home,
            backend=backend,
            graceful_timeout=0.01,
            recheck_delay=0.0,
            restore_timeout=0.01,
            register_atexit_hook=False,
        )

    def test_graceful_stop_does_not_touch_hklm_and_restores_cleanly(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True, auto_restart_shell=1)
        lock = self._lock(backend)

        warnings = lock.apply(session_id="booking-1")
        self.assertEqual(warnings, [])
        self.assertFalse(backend.explorer_running)
        self.assertTrue(lock.is_locked())
        # 正規終了 (0x5B4) で止まれば HKLM AutoRestartShell を書き換えない
        self.assertEqual(backend.auto_restart_shell, 1)
        self.assertNotIn("set_auto_restart:0", backend.events)
        # 止める前にログオン回復と親監視ガードが張られている
        self.assertIsNotNone(backend.runonce_command)
        self.assertIn("--recover-lockdown", backend.runonce_command)
        self.assertEqual(len(backend.guardians_spawned), 1)
        self.assertLess(backend.events.index("register_runonce"), backend.events.index("post_exit_explorer"))
        self.assertLess(backend.events.index("spawn_guardian"), backend.events.index("post_exit_explorer"))

        # 終了時に必ず元に戻る
        problems = lock.restore()
        self.assertEqual(problems, [])
        self.assertTrue(backend.explorer_running)
        self.assertFalse(lock.is_locked())
        self.assertIsNone(backend.runonce_command)
        # 2 回呼んでも安全 (何もしない)
        self.assertEqual(lock.restore(), [])

    def test_auto_restart_shell_is_backed_up_and_restored_when_elevated(self):
        backend = FakeExplorerBackend(
            explorer_running=True,
            graceful_stops=False,
            auto_restart_shell=1,
            can_write_hklm=True,
        )
        lock = self._lock(backend)

        warnings = lock.apply(session_id="booking-2")
        self.assertEqual(warnings, [])
        self.assertFalse(backend.explorer_running)
        self.assertEqual(backend.auto_restart_shell, 0)
        state = json.loads(lock.lock_file.read_text(encoding="utf-8"))
        self.assertTrue(state["auto_restart_shell_modified"])
        self.assertEqual(state["auto_restart_shell_original"], 1)

        # クラッシュ後に 2 回目の apply が走っても元の値 (1) を 0 で上書きしない
        lock2 = self._lock(backend)
        lock2.apply(session_id="booking-3")
        state2 = json.loads(lock2.lock_file.read_text(encoding="utf-8"))
        self.assertEqual(state2["auto_restart_shell_original"], 1)

        # restore で AutoRestartShell=1 と explorer.exe が両方戻る
        self.assertEqual(lock2.restore(), [])
        self.assertEqual(backend.auto_restart_shell, 1)
        self.assertTrue(backend.explorer_running)
        self.assertFalse(lock2.is_locked())

    def test_non_admin_fallback_hides_taskbar_and_restores_visibility(self):
        backend = FakeExplorerBackend(
            explorer_running=True,
            graceful_stops=False,
            auto_restart_shell=1,
            can_write_hklm=False,
        )
        lock = self._lock(backend)

        warnings = lock.apply()
        self.assertTrue(any("自動再起動" in w for w in warnings))
        self.assertFalse(backend.taskbar_visible)
        self.assertEqual(backend.auto_restart_shell, 1)

        self.assertEqual(lock.restore(), [])
        self.assertTrue(backend.taskbar_visible)
        self.assertTrue(backend.explorer_running)
        self.assertFalse(lock.is_locked())

    def test_ensure_stopped_recloses_respawned_explorer_during_session(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True)
        lock = self._lock(backend)
        lock.apply()
        self.assertFalse(backend.explorer_running)

        # 貸し出し中に何かが explorer.exe を再起動させた
        backend.explorer_running = True
        lock.ensure_stopped()
        self.assertFalse(backend.explorer_running)
        self.assertEqual(backend.events.count("post_exit_explorer"), 2)

    def test_failed_restore_keeps_lock_file_for_next_recovery_attempt(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True, start_succeeds=False)
        lock = self._lock(backend)
        lock.apply()
        self.assertFalse(backend.explorer_running)

        problems = lock.restore()
        self.assertTrue(problems)
        # 戻せなかったら記録ファイルと RunOnce を消さずに残す (次回起動・サインイン時に再試行)
        self.assertTrue(lock.is_locked())
        self.assertIsNotNone(backend.runonce_command)

        # 次の試行で成功すれば消える
        backend.start_succeeds = True
        self.assertEqual(lock.restore(), [])
        self.assertTrue(backend.explorer_running)
        self.assertFalse(lock.is_locked())
        self.assertIsNone(backend.runonce_command)

    def test_crash_recovery_on_next_startup_and_parent_watcher(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True)
        lock = self._lock(backend)
        lock.apply(session_id="crashed-session")
        self.assertFalse(backend.explorer_running)

        # Agent がクラッシュして落ちた想定: 親監視ガードが即座に recover_lockdown を呼ぶ
        recovered_homes = []

        def fake_recover(home: Path):
            recovered_homes.append(home)
            return ll.ExplorerLock(
                home, backend=backend, restore_timeout=0.01, register_atexit_hook=False
            ).restore()

        problems = ll.run_parent_watcher(
            os.getpid(),
            self.home,
            recover_fn=fake_recover,
            wait_fn=lambda _pid: None,
        )
        self.assertEqual(problems, [])
        self.assertEqual(recovered_homes, [self.home])
        self.assertTrue(backend.explorer_running)
        self.assertFalse(lock.is_locked())

    def test_parent_watcher_ignores_lock_owned_by_newer_agent(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True)
        lock = self._lock(backend)
        lock.apply()
        called = []
        ll.run_parent_watcher(
            os.getpid() + 99999,
            self.home,
            recover_fn=lambda home: called.append(home) or [],
            wait_fn=lambda _pid: None,
        )
        self.assertEqual(called, [])
        self.assertTrue(lock.is_locked())


class ShellShortcutBlockingTest(unittest.TestCase):
    """Win キー・Alt+Tab・Ctrl+Esc などが物理入力でも VD 注入入力でも遮断されること。"""

    def test_shell_escape_keys_are_identified_for_physical_and_vd_injected_events(self):
        for flags in (0, h.InputBlocker.LLKHF_INJECTED, h.InputBlocker.LLKHF_SOFTWARE):
            # Win キー単体・メニューキー
            self.assertTrue(ll.is_shell_escape_key(ll.VK_LWIN, flags))
            self.assertTrue(ll.is_shell_escape_key(ll.VK_RWIN, flags))
            self.assertTrue(ll.is_shell_escape_key(ll.VK_APPS, flags))
            # Win+R / Win+D / Win+E / Win+Tab
            for vk in (ord("R"), ord("D"), ord("E"), ll.VK_TAB):
                self.assertTrue(ll.is_shell_escape_key(vk, flags, win_down=True))
            # Alt+Tab / Alt+Esc / Alt+F4 / Alt+Space
            for vk in (ll.VK_TAB, ll.VK_ESCAPE, ll.VK_F4, ll.VK_SPACE):
                self.assertTrue(ll.is_shell_escape_key(vk, flags | ll.LLKHF_ALTDOWN))
                self.assertTrue(ll.is_shell_escape_key(vk, flags, alt_down=True))
            # Ctrl+Esc (スタート) / Ctrl+Shift+Esc (タスクマネージャー)
            self.assertTrue(ll.is_shell_escape_key(ll.VK_ESCAPE, flags, ctrl_down=True))
            self.assertTrue(ll.is_shell_escape_key(ll.VK_ESCAPE, flags, ctrl_down=True, shift_down=True))
            # 普通の文字キーはシェル脱出ではない
            self.assertFalse(ll.is_shell_escape_key(ord("A"), flags))
            self.assertFalse(ll.is_shell_escape_key(ll.VK_TAB, flags))

    def test_input_blocker_shortcuts_only_mode_blocks_vd_injected_escape_combos(self):
        blocker = h.InputBlocker(block_all=False)
        inj = blocker.LLKHF_INJECTED

        # 通常のキーは通す
        self.assertFalse(blocker.handle_key(blocker.WM_KEYDOWN, ord("A"), inj))
        self.assertFalse(blocker.handle_key(blocker.WM_KEYUP, ord("A"), inj))

        # VD 注入の Win キーを遮断
        self.assertTrue(blocker.handle_key(blocker.WM_KEYDOWN, ll.VK_LWIN, inj))
        self.assertTrue(blocker.handle_key(blocker.WM_KEYDOWN, ord("R"), inj))  # Win+R
        self.assertTrue(blocker.handle_key(blocker.WM_KEYUP, ll.VK_LWIN, inj))

        # VD 注入の Alt+Tab を遮断
        self.assertFalse(blocker.handle_key(blocker.WM_SYSKEYDOWN, ll.VK_LMENU, inj))
        self.assertTrue(blocker.handle_key(blocker.WM_SYSKEYDOWN, ll.VK_TAB, inj | ll.LLKHF_ALTDOWN))
        self.assertFalse(blocker.handle_key(blocker.WM_KEYUP, ll.VK_LMENU, inj))

        # VD 注入の Ctrl+Esc を遮断
        self.assertFalse(blocker.handle_key(blocker.WM_KEYDOWN, ll.VK_LCONTROL, inj))
        self.assertTrue(blocker.handle_key(blocker.WM_KEYDOWN, ll.VK_ESCAPE, inj))
        self.assertFalse(blocker.handle_key(blocker.WM_KEYUP, ll.VK_LCONTROL, inj))

    def test_input_blocker_full_mode_blocks_all_and_triggers_emergency_only_for_physical(self):
        blocker = h.InputBlocker(block_all=True)
        called = threading.Event()
        blocker.on_emergency = called.set

        # VD 注入の Ctrl+Alt+Shift+F12 は遮断するが非常停止は発火しない
        for vk in (ll.VK_LCONTROL, ll.VK_LMENU, ll.VK_LSHIFT, h.VK_F12):
            self.assertTrue(blocker.handle_key(blocker.WM_KEYDOWN, vk, blocker.LLKHF_INJECTED))
        self.assertFalse(called.wait(0.1))

        # 物理キーボードの Ctrl+Alt+Shift+F12 は非常停止を発火する
        for vk in (ll.VK_LCONTROL, ll.VK_LMENU, ll.VK_LSHIFT):
            self.assertTrue(blocker.handle_key(blocker.WM_KEYDOWN, vk, 0))
        self.assertTrue(blocker.handle_key(blocker.WM_KEYDOWN, h.VK_F12, 0))
        self.assertTrue(called.wait(2.0))


class SessionLockdownLifecycleTest(unittest.TestCase):
    """セッションの準備〜片づけ・例外・非常停止で explorer.exe と入力が必ず戻ることの統合テスト (全モック)。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "agent"
        self.wipe = self.root / "LocalLow" / "VRChat" / "VRChat"
        self.wipe.mkdir(parents=True)
        self.streamer = self.root / "VirtualDesktop.Streamer.exe"
        self.streamer.write_text("")
        self.backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True)

    def _agent(self, **kw) -> h.HostAgent:
        cfg = h.AgentConfig(
            duration_min=kw.pop("duration_min", 10.0),
            streamer_path=self.streamer,
            launch_delay_sec=0,
            vr_timer=False,
            cover_screen=False,
            wipe_targets=[self.wipe],
            **kw,
        )
        agent = h.HostAgent(cfg, home=self.home)
        agent.explorer_lock = ll.ExplorerLock(
            self.home,
            backend=self.backend,
            graceful_timeout=0.01,
            recheck_delay=0.0,
            restore_timeout=0.01,
            register_atexit_hook=False,
        )
        return agent

    def test_emergency_stop_always_restores_explorer_and_input_blocker(self):
        agent = self._agent(duration_min=10.0)
        input_events = []

        def fake_start():
            input_events.append("input:start")
            agent.input_blocker.active = True
            return True

        def fake_stop():
            input_events.append("input:stop")
            agent.input_blocker.active = False

        threading.Timer(0.15, agent.emergency_stop).start()
        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent.steamvr_lock, "apply", return_value=[]), \
                mock.patch.object(agent.steamvr_lock, "restore", return_value=[]), \
                mock.patch.object(agent.audio_guard, "apply", return_value=[]), \
                mock.patch.object(agent.audio_guard, "restore", return_value=[]), \
                mock.patch.object(agent, "_recover_vd_steamvr_driver"), \
                mock.patch.object(h, "vrchat_steam_overlay_enabled", return_value=False), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]) as tm_lock, \
                mock.patch.object(h, "kill_processes", return_value=[]), \
                mock.patch.object(h, "close_processes", return_value=([], [])), \
                mock.patch.object(h, "delete_registry_tree", return_value=[]), \
                mock.patch.object(h, "is_process_running", return_value=False), \
                mock.patch.object(h.subprocess, "Popen"), \
                mock.patch.object(agent.input_blocker, "start", side_effect=fake_start), \
                mock.patch.object(agent.input_blocker, "stop", side_effect=fake_stop):
            h.run_session(agent)

        self.assertTrue(agent.emergency)
        self.assertEqual(agent.end_reason, "lender_emergency_stop")
        # 準備で explorer が止まり、非常停止の片づけで必ず戻っている
        self.assertIn("post_exit_explorer", self.backend.events)
        self.assertIn("start_explorer", self.backend.events)
        self.assertTrue(self.backend.explorer_running)
        self.assertFalse(agent.explorer_lock.is_locked())
        self.assertIsNone(self.backend.runonce_command)
        # キーボード・マウスフックも止まっており、タスクマネージャーも戻っている
        self.assertIn("input:start", input_events)
        self.assertIn("input:stop", input_events)
        self.assertFalse(agent.input_blocker.active)
        tm_lock.assert_any_call(False, False)

    def test_explorer_is_restored_even_when_cleanup_crashes(self):
        agent = self._agent()
        agent.explorer_lock.apply("booking-crash")
        self.assertFalse(self.backend.explorer_running)

        with mock.patch.object(agent, "_terminate_all", side_effect=RuntimeError("boom")), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.input_blocker, "stop") as stop:
            with self.assertRaises(RuntimeError):
                agent.cleanup_session()

        self.assertTrue(self.backend.explorer_running)
        self.assertFalse(agent.explorer_lock.is_locked())
        stop.assert_called()

    def test_open_target_uses_steam_exe_directly_so_vrchat_launches_without_explorer(self):
        steam_dir = self.root / "Steam"
        steam_dir.mkdir()
        steam_exe = steam_dir / "steam.exe"
        steam_exe.write_text("")
        with mock.patch.object(h, "steam_root", return_value=steam_dir), \
                mock.patch.object(h.subprocess, "Popen") as popen, \
                mock.patch.object(h.os, "startfile", create=True) as startfile:
            h._open_target("steam://launch/438100/vr")
        popen.assert_called_once_with([str(steam_exe), "steam://launch/438100/vr"], cwd=str(steam_dir))
        startfile.assert_not_called()

    def test_recover_lockdown_restores_leftover_lock_and_unlocks_task_manager(self):
        lock = ll.ExplorerLock(self.home, backend=self.backend, graceful_timeout=0.01, recheck_delay=0.0,
                               restore_timeout=0.01, register_atexit_hook=False)
        lock.apply("leftover")
        self.assertFalse(self.backend.explorer_running)

        with mock.patch.object(h, "set_task_manager_locked", return_value=[]) as tm_lock, \
                mock.patch.object(h.SteamVRLock, "restore", return_value=[]), \
                mock.patch.object(h.AudioGuard, "restore", return_value=[]):
            problems = h.recover_lockdown(self.home, explorer_lock=lock)

        self.assertEqual(problems, [])
        self.assertTrue(self.backend.explorer_running)
        self.assertFalse(lock.is_locked())
        tm_lock.assert_called_once_with(False, False)

    def test_cli_recover_lockdown_flag_runs_without_config_or_lending_user(self):
        with mock.patch.object(h, "recover_lockdown", return_value=[]) as rec:
            rc = h.main(["--recover-lockdown", "--home", str(self.home), "--dry-run"])
        self.assertEqual(rc, 0)
        rec.assert_called_once_with(self.home, dry_run=True)

    def test_build_recovery_command_prefers_pythonw(self):
        py_dir = self.root / "py"
        py_dir.mkdir()
        (py_dir / "python.exe").write_text("")
        (py_dir / "pythonw.exe").write_text("")
        cmd = ll.build_recovery_command(self.home, script_path=Path(r"C:\Geaspec\host_agent.py"),
                                        executable=str(py_dir / "python.exe"))
        self.assertIn("pythonw.exe", cmd)
        self.assertIn("--recover-lockdown", cmd)
        self.assertIn(str(self.home), cmd)


if __name__ == "__main__":
    unittest.main()
