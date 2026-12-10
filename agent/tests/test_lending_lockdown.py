"""貸し出し中の抜け道対策 (explorer.exe 停止・回復、ショートカット遮断、非常停止即時復帰、
セッション ID 判定、同時回復競合、トースト抑止、VD タッチ設定確認) のテスト。

すべてのテストはモックと一時ディレクトリ・読み取りのみで動作し、
実行 PC の設定・レジストリ・explorer.exe・実フックには一切触れない。
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import geaspec_gui as g  # noqa: E402
import host_agent as h  # noqa: E402
import lending_lockdown as ll  # noqa: E402


class FakeExplorerBackend:
    """WindowsExplorerBackend の代わり (OS のレジストリや explorer.exe には一切触れない)。"""

    def __init__(
        self,
        *,
        explorer_running: bool = True,
        graceful_stops: bool = True,
        start_succeeds: bool = True,
        runonce_ok: bool = True,
        start_delay: float = 0.0,
    ) -> None:
        self.explorer_running = explorer_running
        self.graceful_stops = graceful_stops
        self.start_succeeds = start_succeeds
        self.runonce_ok = runonce_ok
        self.start_delay = start_delay

        self.taskbar_visible = True
        self.runonce_command: str | None = None
        self.active_guardians = 0
        self.max_concurrent_guardians = 0
        self.guardians_spawned: list[tuple[int, Path, str]] = []
        self.start_explorer_calls = 0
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

    def start_explorer(self) -> None:
        self.events.append("start_explorer")
        self.start_explorer_calls += 1
        if self.start_delay > 0:
            time.sleep(self.start_delay)
        if not self.start_succeeds:
            raise OSError("explorer start failed")
        self.explorer_running = True

    def set_taskbar_visible(self, visible: bool) -> bool:
        self.events.append(f"taskbar:{'show' if visible else 'hide'}")
        self.taskbar_visible = visible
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

    def spawn_crash_guardian(self, parent_pid: int, home: Path, session_token: str) -> bool:
        self.events.append("spawn_guardian")
        if self.active_guardians == 0:
            self.active_guardians += 1
            self.max_concurrent_guardians = max(self.max_concurrent_guardians, self.active_guardians)
            self.guardians_spawned.append((parent_pid, home, session_token))
        return True

    def stop_crash_guardian(self) -> None:
        self.events.append("stop_guardian")
        self.active_guardians = 0

    def sleep(self, seconds: float) -> None:
        pass


class FakeToastBackend:
    def __init__(self, initial: int | None = 1) -> None:
        self.value = initial

    def get_toast_enabled(self) -> int | None:
        return self.value

    def set_toast_enabled(self, value: int | None) -> None:
        self.value = value


class FakeProc:
    def __init__(self, pid: int, name: str) -> None:
        self.pid = pid
        self.info = {"pid": pid, "name": name}


class WindowsExplorerBackendSessionTest(unittest.TestCase):
    """本物の WindowsExplorerBackend のセッション ID 判定・HKLM 非変更・強制終了なしのテスト。"""

    def test_ignores_other_session_explorer_and_detects_only_current_session(self):
        procs = [
            FakeProc(100, "explorer.exe"),  # 別ユーザー (セッション 2)
            FakeProc(200, "notepad.exe"),   # 自分 (セッション 1)
        ]
        sessions = {100: 2, 200: 1, 300: 1}
        tray_hwnd = [0]

        backend = ll.WindowsExplorerBackend(
            find_tray_fn=lambda: tray_hwnd[0],
            session_id_fn=lambda pid: sessions.get(pid),
            my_session_fn=lambda: 1,
            process_iter_fn=lambda _attrs: list(procs),
        )
        # 別セッションの explorer.exe しか無いときは「自分のセッションでは止まっている」と判定
        self.assertEqual(backend.current_session_explorer_pids(), [])
        self.assertFalse(backend.is_explorer_running())

        # Shell_TrayWnd が見つかれば (現在デスクトップ固有) 動いていると判定
        tray_hwnd[0] = 0x1234
        self.assertTrue(backend.is_explorer_running())

        # 自分のセッション (セッション 1) に explorer.exe がいればその PID だけを返す
        tray_hwnd[0] = 0
        procs.append(FakeProc(300, "Explorer.EXE"))
        self.assertEqual(backend.current_session_explorer_pids(), [300])
        self.assertTrue(backend.is_explorer_running())

    def test_backend_has_no_hklm_auto_restart_write_or_force_terminate(self):
        backend = ll.WindowsExplorerBackend()
        self.assertFalse(hasattr(backend, "terminate_explorer"))
        self.assertFalse(hasattr(backend, "set_auto_restart_shell"))
        self.assertFalse(hasattr(backend, "get_auto_restart_shell"))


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

    def test_graceful_stop_registers_recovery_before_stopping_and_restores_cleanly(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True)
        lock = self._lock(backend)

        warnings = lock.apply(session_id="booking-1")
        self.assertEqual(warnings, [])
        self.assertFalse(backend.explorer_running)
        self.assertTrue(lock.is_locked())
        self.assertIsNotNone(backend.runonce_command)
        self.assertIn("--recover-lockdown", backend.runonce_command)
        self.assertEqual(len(backend.guardians_spawned), 1)
        self.assertLess(backend.events.index("register_runonce"), backend.events.index("post_exit_explorer"))
        self.assertLess(backend.events.index("spawn_guardian"), backend.events.index("post_exit_explorer"))

        problems = lock.restore()
        self.assertEqual(problems, [])
        self.assertTrue(backend.explorer_running)
        self.assertTrue(backend.taskbar_visible)
        self.assertFalse(lock.is_locked())
        self.assertIsNone(backend.runonce_command)
        self.assertEqual(backend.active_guardians, 0)
        self.assertEqual(lock.restore(), [])

    def test_non_graceful_fallback_hides_taskbar_without_force_kill_and_restores(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=False)
        lock = self._lock(backend)

        warnings = lock.apply()
        self.assertTrue(any("自動再起動" in w for w in warnings))
        self.assertFalse(backend.taskbar_visible)

        self.assertEqual(lock.restore(), [])
        self.assertTrue(backend.taskbar_visible)
        self.assertTrue(backend.explorer_running)
        self.assertFalse(lock.is_locked())

    def test_corrupted_lock_file_unconditionally_restores_taskbar_and_explorer(self):
        backend = FakeExplorerBackend(explorer_running=False)
        backend.taskbar_visible = False
        backend.runonce_command = "stale-cmd"
        lock = self._lock(backend)
        self.home.mkdir(parents=True, exist_ok=True)
        # 壊れたバイナリ／不正 JSON でも無条件にタスクバー表示・explorer 起動・RunOnce 削除を行う
        lock.lock_file.write_bytes(b"\x00\xff{broken json")

        problems = lock.restore()
        self.assertEqual(problems, [])
        self.assertTrue(backend.taskbar_visible)
        self.assertTrue(backend.explorer_running)
        self.assertIsNone(backend.runonce_command)
        self.assertFalse(lock.lock_file.exists())

    def test_multiple_consecutive_bookings_do_not_leak_guardians_or_locks(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True)
        for idx in range(1, 5):
            lock = self._lock(backend)
            self.assertEqual(lock.apply(session_id=f"booking-{idx}"), [])
            self.assertFalse(backend.explorer_running)
            self.assertEqual(backend.active_guardians, 1)
            self.assertEqual(lock.restore(), [])
            self.assertTrue(backend.explorer_running)
            self.assertEqual(backend.active_guardians, 0)
            self.assertFalse(lock.is_locked())
        self.assertEqual(backend.max_concurrent_guardians, 1)

    def test_concurrent_recovery_calls_are_serialized_and_start_explorer_once(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True, start_delay=0.05)
        lock = self._lock(backend)
        lock.apply("booking-race")
        self.assertFalse(backend.explorer_running)

        barrier = threading.Barrier(5)
        results = []

        def worker():
            barrier.wait()
            res = self._lock(backend).restore()
            results.append(res)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)

        self.assertEqual(results, [[] for _ in range(5)])
        self.assertEqual(backend.start_explorer_calls, 1)
        self.assertTrue(backend.explorer_running)
        self.assertFalse(lock.is_locked())

    def test_ensure_stopped_never_recloses_after_mark_released(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True)
        lock = self._lock(backend)
        lock.apply()
        self.assertFalse(backend.explorer_running)

        # 利用中なら復活した explorer を再度閉じる
        backend.explorer_running = True
        lock.ensure_stopped()
        self.assertFalse(backend.explorer_running)

        # 片づけ・非常停止が宣言されたあとは絶対に再停止しない
        lock.mark_released()
        backend.explorer_running = True
        lock.ensure_stopped()
        self.assertTrue(backend.explorer_running)

    def test_failed_restore_keeps_lock_file_for_next_recovery_attempt(self):
        backend = FakeExplorerBackend(explorer_running=True, graceful_stops=True, start_succeeds=False)
        lock = self._lock(backend)
        lock.apply()
        self.assertFalse(backend.explorer_running)

        problems = lock.restore()
        self.assertTrue(problems)
        self.assertTrue(lock.is_locked())
        self.assertIsNotNone(backend.runonce_command)

        backend.start_succeeds = True
        self.assertEqual(lock.restore(), [])
        self.assertTrue(backend.explorer_running)
        self.assertFalse(lock.is_locked())
        self.assertIsNone(backend.runonce_command)


class ParentWatcherTest(unittest.TestCase):
    """--watch-parent 見張り役の誤判定防止・正常終了時自動撤退テスト。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "agent"
        self.lock_file = self.home / ll.EXPLORER_LOCK_FILENAME

    def test_open_process_access_denied_does_not_falsely_recover_while_parent_alive(self):
        ll._write_json_durable(self.lock_file, {"owner_pid": 9999, "session_token": "tok1"})
        called = []

        outcome = ll.wait_for_parent_exit(
            9999,
            lock_file=self.lock_file,
            session_token="tok1",
            open_process_fn=lambda _pid: (0, ll.ERROR_ACCESS_DENIED),
            pid_exists_fn=lambda _pid: True,
        )
        self.assertEqual(outcome, "inaccessible")

        problems = ll.run_parent_watcher(
            9999,
            self.home,
            session_token="tok1",
            recover_fn=lambda home: called.append(home) or [],
            wait_fn=lambda _pid: outcome,
        )
        self.assertEqual(problems, [])
        self.assertEqual(called, [])
        self.assertTrue(self.lock_file.exists())

    def test_watcher_exits_cleanly_when_lock_file_removed_after_normal_session(self):
        ll._write_json_durable(self.lock_file, {"owner_pid": 1234, "session_token": "tokA"})
        polls = [0]

        def fake_wait(_handle, _ms):
            polls[0] += 1
            if polls[0] == 2:
                self.lock_file.unlink()
            return ll.WAIT_TIMEOUT

        closed = []
        outcome = ll.wait_for_parent_exit(
            1234,
            lock_file=self.lock_file,
            session_token="tokA",
            open_process_fn=lambda _pid: (77, 0),
            wait_single_fn=fake_wait,
            close_handle_fn=closed.append,
        )
        self.assertEqual(outcome, "cancelled")
        self.assertEqual(closed, [77])

    def test_watcher_recovers_when_parent_actually_exits_with_lock_present(self):
        ll._write_json_durable(self.lock_file, {"owner_pid": 4321, "session_token": "tokB"})
        recovered = []
        outcome = ll.wait_for_parent_exit(
            4321,
            lock_file=self.lock_file,
            session_token="tokB",
            open_process_fn=lambda _pid: (88, 0),
            wait_single_fn=lambda _h, _ms: ll.WAIT_OBJECT_0,
            close_handle_fn=lambda _h: None,
        )
        self.assertEqual(outcome, "exited")
        ll.run_parent_watcher(
            4321,
            self.home,
            session_token="tokB",
            recover_fn=lambda home: recovered.append(home) or [],
            wait_fn=lambda _pid: outcome,
        )
        self.assertEqual(recovered, [self.home])


class ShellShortcutAndHookHardeningTest(unittest.TestCase):
    """Win キー・Alt+Tab・Ctrl+Esc 遮断、KEYUP 取りこぼし自動回復、脱落検知フラグのテスト。"""

    def test_shell_escape_keys_are_identified_for_physical_and_vd_injected_events(self):
        for flags in (0, h.InputBlocker.LLKHF_INJECTED, h.InputBlocker.LLKHF_SOFTWARE):
            self.assertTrue(ll.is_shell_escape_key(ll.VK_LWIN, flags))
            self.assertTrue(ll.is_shell_escape_key(ll.VK_RWIN, flags))
            self.assertTrue(ll.is_shell_escape_key(ll.VK_APPS, flags))
            for vk in (ord("R"), ord("D"), ord("E"), ll.VK_TAB):
                self.assertTrue(ll.is_shell_escape_key(vk, flags, win_down=True))
            for vk in (ll.VK_TAB, ll.VK_ESCAPE, ll.VK_F4, ll.VK_SPACE):
                self.assertTrue(ll.is_shell_escape_key(vk, flags | ll.LLKHF_ALTDOWN))
                self.assertTrue(ll.is_shell_escape_key(vk, flags, alt_down=True))
            self.assertTrue(ll.is_shell_escape_key(ll.VK_ESCAPE, flags, ctrl_down=True))
            self.assertFalse(ll.is_shell_escape_key(ord("A"), flags))
            self.assertFalse(ll.is_shell_escape_key(ll.VK_TAB, flags))

    def test_missed_win_keyup_auto_expires_instead_of_blocking_all_keys_forever(self):
        blocker = h.InputBlocker(block_all=False)
        inj = blocker.LLKHF_INJECTED
        # Win キー押下直後は Win+R も通常キーも遮断される
        self.assertTrue(blocker.handle_key(blocker.WM_KEYDOWN, ll.VK_LWIN, inj, now=100.0))
        self.assertTrue(blocker.handle_key(blocker.WM_KEYDOWN, ord("R"), inj, now=100.2))
        # KEYUP を取りこぼしても MODIFIER_STUCK_TIMEOUT_SEC 経過後に自動解除され、通常キーは通る
        later = 100.0 + blocker.MODIFIER_STUCK_TIMEOUT_SEC + 0.5
        self.assertFalse(blocker.handle_key(blocker.WM_KEYDOWN, ord("A"), 0, now=later))

    def test_needs_rehook_flag_marks_blocker_unhealthy_and_ensure_running_respects_stop(self):
        blocker = h.InputBlocker(block_all=True)
        blocker.active = True
        blocker.thread = mock.Mock()
        blocker.thread.is_alive.return_value = True
        self.assertTrue(blocker.is_healthy())
        blocker._needs_rehook.set()
        self.assertFalse(blocker.is_healthy())
        # mark_stopping 後は ensure_running が絶対に再装着しない
        blocker.mark_stopping()
        with mock.patch.object(blocker, "start") as start:
            self.assertFalse(blocker.ensure_running())
        start.assert_not_called()


class ToastGuardAndTaskMgrAndVdCheckTest(unittest.TestCase):
    """トースト通知抑止、既存 Taskmgr 終了、VD Use touch input チェックと画像案内のテスト。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_toast_guard_apply_restore_and_corrupted_backup(self):
        backend = FakeToastBackend(initial=1)
        guard = ll.ToastGuard(self.root / "agent", backend=backend)
        self.assertEqual(guard.apply(), [])
        self.assertEqual(backend.value, 0)
        self.assertTrue(guard.backup.exists())
        self.assertEqual(guard.restore(), [])
        self.assertEqual(backend.value, 1)
        self.assertFalse(guard.backup.exists())

        # バックアップが壊れていても安全側 (通知オン=1) へ復元する
        guard.backup.write_text("{corrupt", encoding="utf-8")
        backend.value = 0
        self.assertEqual(guard.restore(), [])
        self.assertEqual(backend.value, 1)
        self.assertFalse(guard.backup.exists())

    def test_close_current_session_task_manager_only_targets_current_session(self):
        closed = []
        errs = ll.close_current_session_task_manager(
            pids_fn=lambda _names: [501],
            post_close_fn=lambda pids: closed.extend(pids) or len(pids),
        )
        self.assertEqual(errs, [])
        self.assertEqual(closed, [501])

    def test_vd_touch_input_read_only_check_and_gui_checklist_and_guide_image(self):
        from PIL import Image

        settings = self.root / "StreamerSettings.json"
        self.assertIsNone(ll.vd_touch_input_enabled(settings))
        # キー省略は VD 既定値 (オン = True)
        settings.write_text(json.dumps({"AllowRemoteConnections": True}), encoding="utf-8")
        self.assertTrue(ll.vd_touch_input_enabled(settings))
        # 明示的に False ならオフ (= False)
        settings.write_text(json.dumps({"UseTouchInput": False}), encoding="utf-8")
        self.assertFalse(ll.vd_touch_input_enabled(settings))
        # 壊れた JSON でも落ちない
        settings.write_text("{bad", encoding="utf-8")
        self.assertIsNone(ll.vd_touch_input_enabled(settings))

        # 画像ファイルが同梱されていて読めること
        img_path = g.VD_TOUCH_GUIDE_IMAGE
        self.assertTrue(img_path.is_file(), f"案内画像がありません: {img_path}")
        with Image.open(img_path) as im:
            self.assertGreater(im.width, 400)
            self.assertGreater(im.height, 200)
            self.assertEqual(im.format, "PNG")

        # GUI の準備チェックリストに反映される
        exe = self.root / "VirtualDesktop.Streamer.exe"
        exe.write_text("")
        h.STATUS = h.AgentStatus()
        c = g.AgentController(config_path=self.root / "config.json", home=self.root / "home")
        c.cfg.streamer = "vd"
        c.cfg.streamer_path = exe
        with mock.patch.object(h, "steam_root", return_value=None), \
                mock.patch.object(g, "windows_ac_sleep_timeout_seconds", return_value=0), \
                mock.patch.object(h, "vd_touch_input_enabled", return_value=True):
            items = {lab: (st, tip) for lab, st, tip in c.readiness(now=0, force=True)}
        self.assertEqual(items[g.VD_TOUCH_INPUT_LABEL], ("ng", "オフにする"))
        with mock.patch.object(h, "steam_root", return_value=None), \
                mock.patch.object(g, "windows_ac_sleep_timeout_seconds", return_value=0), \
                mock.patch.object(h, "vd_touch_input_enabled", return_value=False):
            items_ok = {lab: (st, tip) for lab, st, tip in c.readiness(now=10, force=True)}
        self.assertEqual(items_ok[g.VD_TOUCH_INPUT_LABEL], ("ok", ""))


class EmergencyStopAndLifecycleTest(unittest.TestCase):
    """非常停止の即時復帰・prepare での開始順序・cleanup 競合防止の統合テスト (全モック)。"""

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
        self.toast_backend = FakeToastBackend(initial=1)
        h.STATUS = h.AgentStatus()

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
        agent.toast_guard = ll.ToastGuard(self.home, backend=self.toast_backend)
        agent.browser_guard = ll.BrowserGuard(
            backend=mock.Mock(
                find_browsers=mock.Mock(return_value=[]),
                post_close=mock.Mock(return_value=0),
                wait_exit=mock.Mock(return_value=[]),
                terminate_pids=mock.Mock(return_value=([], [], [])),
            ),
            poll_interval=0.05,
            graceful_timeout=0.01,
            on_blocked=agent._on_browser_blocked,
        )
        self.addCleanup(agent.browser_guard.stop)
        return agent

    def test_prepare_session_starts_input_blocker_before_stopping_explorer(self):
        agent = self._agent()
        order = []

        def fake_start():
            order.append("input:start")
            agent.input_blocker.active = True
            return True

        orig_apply = agent.explorer_lock.apply

        def tracked_apply(sid=""):
            order.append("explorer:apply")
            return orig_apply(sid)

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(agent.input_blocker, "start", side_effect=fake_start), \
                mock.patch.object(agent.explorer_lock, "apply", side_effect=tracked_apply), \
                mock.patch.object(h, "close_current_session_task_manager", return_value=[]), \
                mock.patch.object(agent, "_terminate_all"), \
                mock.patch.object(agent.steamvr_lock, "restore", return_value=[]), \
                mock.patch.object(agent.audio_guard, "restore", return_value=[]), \
                mock.patch.object(agent, "_recover_vd_steamvr_driver"), \
                mock.patch.object(agent, "_wipe_all"), \
                mock.patch.object(agent, "_write_state"), \
                mock.patch.object(agent, "_launch_first"):
            agent.prepare_session()

        self.assertEqual(order, ["input:start", "explorer:apply"])
        self.assertEqual(self.toast_backend.value, 0)

    def test_emergency_stop_immediately_restores_input_explorer_and_gui_cover_even_if_cleanup_blocks(self):
        agent = self._agent(duration_min=10.0)
        upload_started = threading.Event()
        release_upload = threading.Event()
        gui_cover_hidden = threading.Event()

        # GUI の CoverWindow 模擬
        h.STATUS.state = "session"
        h.STATUS.on_emergency_ui = gui_cover_hidden.set
        self.assertTrue(g.should_cover("session", h.STATUS.emergency))

        # 写真送信 (before_wipe) が長時間ブロックする状況を再現
        def slow_upload():
            upload_started.set()
            release_upload.wait(5.0)

        agent.before_wipe = slow_upload
        agent.cover.show("利用中")
        agent.input_blocker.active = True
        agent.explorer_lock.apply("booking-em")
        agent.toast_guard.apply()
        self.assertFalse(self.backend.explorer_running)
        self.assertEqual(self.toast_backend.value, 0)

        # cleanup が別スレッドで写真送信待ちに入って詰まっている最中に非常停止を押す
        cleanup_thread = threading.Thread(target=agent.cleanup_session)
        with mock.patch.object(agent, "_terminate_all"), \
                mock.patch.object(agent, "_wipe_all"), \
                mock.patch.object(agent, "_write_state"), \
                mock.patch.object(agent, "_save_report"), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]) as tm_lock, \
                mock.patch.object(agent.input_blocker, "stop", side_effect=lambda: setattr(agent.input_blocker, "active", False)):
            # 非常停止を直接呼ぶ: slow_upload の完了を一切待たずに即座にすべて戻る
            t0 = time.monotonic()
            agent.emergency_stop()
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 1.0)
            self.assertTrue(agent.emergency)
            self.assertTrue(h.STATUS.emergency)
            self.assertFalse(g.should_cover("session", h.STATUS.emergency))
            self.assertFalse(g.should_cover("cleaning", h.STATUS.emergency))
            self.assertTrue(gui_cover_hidden.is_set())
            self.assertFalse(agent.cover.visible)
            self.assertFalse(agent.input_blocker.active)
            self.assertTrue(self.backend.explorer_running)
            self.assertEqual(self.toast_backend.value, 1)
            tm_lock.assert_any_call(False, False)

            # そのあと cleanup_session が走っても、非常停止後は覆いを出し直さない
            cleanup_thread.start()
            self.assertTrue(upload_started.wait(2.0))
            self.assertFalse(agent.cover.visible)
            release_upload.set()
            cleanup_thread.join(3.0)
            self.assertFalse(agent.cover.visible)

    def test_maintain_lockdown_does_not_re_lock_once_cleanup_starts(self):
        agent = self._agent()
        agent._input_started = True
        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent.explorer_lock, "ensure_stopped") as ensure_exp, \
                mock.patch.object(agent.input_blocker, "ensure_running") as ensure_inp:
            agent._maintain_lockdown()
            ensure_exp.assert_called_once()
            ensure_inp.assert_called_once()

            # 片づけ開始後は二度と呼ばれない
            agent._lockdown_released = True
            ensure_exp.reset_mock()
            ensure_inp.reset_mock()
            agent._maintain_lockdown()
            ensure_exp.assert_not_called()
            ensure_inp.assert_not_called()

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

    def test_recover_lockdown_restores_leftover_explorer_and_toast_and_task_manager(self):
        lock = ll.ExplorerLock(self.home, backend=self.backend, graceful_timeout=0.01, recheck_delay=0.0,
                               restore_timeout=0.01, register_atexit_hook=False)
        toast = ll.ToastGuard(self.home, backend=self.toast_backend)
        lock.apply("leftover")
        toast.apply()
        self.assertFalse(self.backend.explorer_running)
        self.assertEqual(self.toast_backend.value, 0)

        t0 = time.monotonic()
        with mock.patch.object(h, "set_task_manager_locked", return_value=[]) as tm_lock, \
                mock.patch.object(h.SteamVRLock, "restore", return_value=[]), \
                mock.patch.object(h.AudioGuard, "restore", return_value=[]):
            problems = h.recover_lockdown(self.home, explorer_lock=lock, toast_guard=toast)

        self.assertLess(time.monotonic() - t0, 1.0)  # 再入ロックで待たされないこと
        self.assertEqual(problems, [])
        self.assertTrue(self.backend.explorer_running)
        self.assertEqual(self.toast_backend.value, 1)
        self.assertFalse(lock.is_locked())
        self.assertFalse(toast.backup.exists())
        tm_lock.assert_called_once_with(False, False)

    def test_cli_recover_lockdown_flag_runs_without_config_or_lending_user(self):
        with mock.patch.object(h, "recover_lockdown", return_value=[]) as rec:
            rc = h.main(["--recover-lockdown", "--home", str(self.home), "--dry-run"])
        self.assertEqual(rc, 0)
        rec.assert_called_once_with(self.home, dry_run=True)

    def test_emergency_during_prepare_session_prevents_start_session_and_vd_launch(self):
        """prepare_session 中に非常停止が起きたら start_session・DisableTaskMgr・Toast・VD 起動は一切走らない。"""
        agent = self._agent(duration_min=10.0)
        tm_calls = []

        def trigger_emergency_during_terminate():
            agent.emergency_stop()

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(agent.input_blocker, "start", return_value=True), \
                mock.patch.object(agent.input_blocker, "stop"), \
                mock.patch.object(agent, "_terminate_all", side_effect=trigger_emergency_during_terminate), \
                mock.patch.object(agent.steamvr_lock, "apply", return_value=[]) as svr_apply, \
                mock.patch.object(agent.steamvr_lock, "restore", return_value=[]), \
                mock.patch.object(agent.audio_guard, "apply", return_value=[]), \
                mock.patch.object(agent.audio_guard, "restore", return_value=[]), \
                mock.patch.object(agent, "_recover_vd_steamvr_driver"), \
                mock.patch.object(h, "close_current_session_task_manager", return_value=[]), \
                mock.patch.object(h, "set_task_manager_locked", side_effect=lambda v, *_: tm_calls.append(v) or []), \
                mock.patch.object(h, "delete_registry_tree", return_value=[]), \
                mock.patch.object(h.subprocess, "Popen") as popen:
            h.run_session(agent)

        self.assertTrue(agent.emergency)
        # start_session が走っていない (SteamVR ロック・DisableTaskMgr=True・VD 起動は一切起きない)
        svr_apply.assert_not_called()
        popen.assert_not_called()
        self.assertNotIn(True, tm_calls)
        self.assertIn(False, tm_calls)
        # explorer とトースト通知は元に戻っている
        self.assertTrue(self.backend.explorer_running)
        self.assertEqual(self.toast_backend.value, 1)

    def test_recovery_continues_without_lock_when_mutex_file_cannot_be_opened(self):
        """回復ロックファイルが開けない OSError でも復元全体が止まらず、explorer と通知が必ず戻る。"""
        lock = ll.ExplorerLock(self.home, backend=self.backend, graceful_timeout=0.01, recheck_delay=0.0,
                               restore_timeout=0.01, register_atexit_hook=False)
        toast = ll.ToastGuard(self.home, backend=self.toast_backend)
        lock.apply("unopenable-lock-test")
        toast.apply()
        self.assertFalse(self.backend.explorer_running)
        self.assertEqual(self.toast_backend.value, 0)

        # lockdown_recover.lock の場所にディレクトリを置いて open("a+b") が必ず OSError を出す状態にする
        bad_lock = self.home / ll.RECOVERY_LOCK_FILENAME
        if bad_lock.exists():
            bad_lock.unlink()
        bad_lock.mkdir()

        with mock.patch.object(h, "set_task_manager_locked", return_value=[]) as tm_lock, \
                mock.patch.object(h.SteamVRLock, "restore", return_value=[]), \
                mock.patch.object(h.AudioGuard, "restore", return_value=[]):
            problems = h.recover_lockdown(self.home, explorer_lock=lock, toast_guard=toast)

        self.assertEqual(problems, [])
        self.assertTrue(self.backend.explorer_running)
        self.assertEqual(self.toast_backend.value, 1)
        self.assertFalse(lock.is_locked())
        self.assertFalse(toast.backup.exists())
        tm_lock.assert_called_once_with(False, False)

    def test_runonce_is_armed_when_lock_explorer_false_and_cleared_only_after_all_restores(self):
        """lock_explorer=False でも HKCU 書込時に RunOnce を張り、recover_lockdown では全復元後にだけ消す。"""
        agent = self._agent(lock_explorer=False)
        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(h, "close_current_session_task_manager", return_value=[]):
            agent._apply_hkcu_guards(lock_task_manager=True)
        self.assertIsNotNone(self.backend.runonce_command)
        self.assertEqual(self.toast_backend.value, 0)

        # ToastGuard の復元が失敗したら RunOnce を消さない
        with mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.toast_guard, "restore", return_value=["toast error"]), \
                mock.patch.object(h.SteamVRLock, "restore", return_value=[]), \
                mock.patch.object(h.AudioGuard, "restore", return_value=[]):
            problems = h.recover_lockdown(self.home, explorer_lock=agent.explorer_lock, toast_guard=agent.toast_guard)
        self.assertEqual(problems, ["toast error"])
        self.assertIsNotNone(self.backend.runonce_command)

        # すべて成功したあとで初めて clear_runonce が走る (Toast 復元より後)
        order = []
        orig_toast_restore = agent.toast_guard.restore
        orig_clear = self.backend.clear_logon_recovery

        def tracked_toast():
            order.append("toast:restore")
            return orig_toast_restore()

        def tracked_clear():
            order.append("runonce:clear")
            return orig_clear()

        with mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.toast_guard, "restore", side_effect=tracked_toast), \
                mock.patch.object(self.backend, "clear_logon_recovery", side_effect=tracked_clear), \
                mock.patch.object(h.SteamVRLock, "restore", return_value=[]), \
                mock.patch.object(h.AudioGuard, "restore", return_value=[]):
            problems = h.recover_lockdown(self.home, explorer_lock=agent.explorer_lock, toast_guard=agent.toast_guard)
        self.assertEqual(problems, [])
        self.assertEqual(order, ["toast:restore", "runonce:clear"])
        self.assertIsNone(self.backend.runonce_command)


class TouchShieldAndShutdownOrderTest(unittest.TestCase):
    """GUI 終了時の解放順 (cleanup が root.destroy より先)・Canvas サブクラス・コールバック中解放防止・修飾キー競合。"""

    def test_gui_shutdown_uninstalls_touch_shields_before_root_destroy(self):
        events = []
        win = g.AgentWindow.__new__(g.AgentWindow)
        win.closing = False
        win.c = mock.Mock()
        win.c.running.return_value = False
        win.c.in_session.return_value = False
        win.tray = mock.Mock()
        win.tray.stop.side_effect = lambda: events.append("tray:stop")
        win.root = mock.Mock()
        win.root.destroy.side_effect = lambda: events.append("root:destroy")

        cover = g.CoverWindow.__new__(g.CoverWindow)
        cover._canvas_touch_shield = mock.Mock()
        cover._canvas_touch_shield.uninstall.side_effect = lambda: events.append("canvas_shield:uninstall")
        cover._touch_shield = mock.Mock()
        cover._touch_shield.uninstall.side_effect = lambda: events.append("top_shield:uninstall")
        win.cover = cover

        win.quit_app()
        self.assertEqual(
            events,
            ["canvas_shield:uninstall", "top_shield:uninstall", "tray:stop", "root:destroy"],
        )

    def test_touch_shield_uninstall_keeps_callback_ref_if_called_reentrantly(self):
        shield = ll.WindowTouchShield()
        sentinel = object()
        shield.installed = True
        shield.hwnd = 0  # OS API を呼ばない
        shield._subclass_ref = sentinel
        shield._in_callback = 1
        before = len(ll._retired_wndproc_refs)
        shield.uninstall()
        self.assertFalse(shield.installed)
        self.assertIsNone(shield._subclass_ref)
        self.assertEqual(len(ll._retired_wndproc_refs), before + 1)
        self.assertIs(ll._retired_wndproc_refs[-1], sentinel)
        ll._retired_wndproc_refs.pop()

    def test_cover_window_no_activate_shields_both_toplevel_and_canvas_hwnds(self):
        cover = g.CoverWindow.__new__(g.CoverWindow)
        cover.styled = False
        cover._hwnd = 0
        cover.top = mock.Mock()
        cover.top.winfo_id.return_value = 0x1000
        cover.canvas = mock.Mock()
        cover.canvas.winfo_id.return_value = 0x2000
        cover._touch_shield = mock.Mock()
        cover._canvas_touch_shield = mock.Mock()

        fake_user32 = mock.Mock()
        fake_user32.GetParent.return_value = 0x3000
        fake_user32.GetWindowLongPtrW.return_value = 0
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch("ctypes.WinDLL", return_value=fake_user32):
            cover._no_activate()

        self.assertEqual(cover._hwnd, 0x3000)
        cover._touch_shield.install.assert_called_once_with(0x3000)
        cover._canvas_touch_shield.install.assert_called_once_with(0x2000)

    def test_expire_stale_modifiers_is_safe_under_concurrent_dict_mutation(self):
        blocker = h.InputBlocker(block_all=False)
        errors = []
        stop = threading.Event()

        def mutator():
            t = 100.0
            while not stop.is_set():
                blocker.handle_key(blocker.WM_KEYDOWN, ll.VK_LWIN, 0, now=t)
                blocker.handle_key(blocker.WM_KEYDOWN, ll.VK_LCONTROL, 0, now=t)
                blocker.reset_modifiers()
                t += 0.1

        def expirer():
            try:
                for i in range(500):
                    blocker._expire_stale_modifiers(200.0 + i)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=mutator)
        t2 = threading.Thread(target=expirer)
        t1.start()
        t2.start()
        t2.join(5)
        stop.set()
        t1.join(5)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
