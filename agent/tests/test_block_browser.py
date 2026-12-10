"""貸し出し中のブラウザ起動抑止 (BrowserGuard) のテスト。

すべてのテストはモックと一時ディレクトリのみで動作し、
実行 PC の実際のブラウザ・プロセス・レジストリ・設定には一切触れない。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import host_agent as h  # noqa: E402
import lending_lockdown as ll  # noqa: E402


class FakeProc:
    def __init__(self, pid: int, name: str) -> None:
        self.pid = pid
        self.info = {"pid": pid, "name": name}


class FakeBrowserBackend:
    """WindowsBrowserBackend のモック (実プロセス・Win32 API には一切触れない)。"""

    def __init__(
        self,
        initial: list[tuple[int, str]] | None = None,
        *,
        graceful_close: bool = True,
        access_denied_pids: set[int] | None = None,
        wait_delay: float = 0.0,
    ) -> None:
        self._lock = threading.Lock()
        self.procs: dict[int, str] = dict(initial or [])
        self.graceful_close = graceful_close
        self.access_denied_pids: set[int] = set(access_denied_pids or ())
        self.wait_delay = wait_delay
        self.post_close_calls: list[list[int]] = []
        self.terminate_calls: list[list[int]] = []
        self.events: list[str] = []

    def spawn(self, pid: int, name: str) -> None:
        with self._lock:
            self.procs[pid] = name

    def remove(self, pid: int) -> None:
        with self._lock:
            self.procs.pop(pid, None)

    def find_browsers(self) -> list[tuple[int, str]]:
        with self._lock:
            return [
                (pid, name)
                for pid, name in self.procs.items()
                if ll.is_blocked_browser_name(name)
            ]

    def post_close(self, pids: list[int]) -> int:
        with self._lock:
            self.post_close_calls.append(list(pids))
            self.events.append("post_close")
            if self.graceful_close:
                for pid in pids:
                    if pid not in self.access_denied_pids:
                        self.procs.pop(pid, None)
            return len(pids)

    def wait_exit(self, pids: list[int], timeout: float) -> list[int]:
        if self.wait_delay > 0:
            time.sleep(min(self.wait_delay, max(0.0, timeout)))
        with self._lock:
            return [pid for pid in pids if pid in self.procs]

    def terminate_pids(self, pids: list[int], *, kill_timeout: float = 1.0) -> tuple[list[int], list[int], list[str]]:
        with self._lock:
            self.terminate_calls.append(list(pids))
            self.events.append("terminate")
            closed: list[int] = []
            failed: list[int] = []
            errors: list[str] = []
            for pid in pids:
                if pid in self.access_denied_pids:
                    failed.append(pid)
                    errors.append(f"ブラウザ (pid={pid}) を閉じられませんでした (アクセス拒否)")
                else:
                    self.procs.pop(pid, None)
                    closed.append(pid)
            return closed, failed, errors


class BrowserNameAndSessionFilterTest(unittest.TestCase):
    """対象ブラウザ名・除外対象 (msedgewebview2 等)・セッション分離のテスト。"""

    def test_blocks_major_browsers_case_insensitively(self):
        for name in (
            "chrome.exe",
            "Chrome.EXE",
            "msedge.exe",
            "MsEdge.exe",
            "firefox.exe",
            "brave.exe",
            "opera.exe",
            "vivaldi.exe",
            "arc.exe",
            "chromium.exe",
            "waterfox.exe",
            "librewolf.exe",
            "floorp.exe",
            "zen.exe",
            "thorium.exe",
            "iexplore.exe",
        ):
            self.assertTrue(ll.is_blocked_browser_name(name), f"{name} は対象のはず")

    def test_never_blocks_webview2_or_steam_or_vr_or_system_apps(self):
        for name in (
            "msedgewebview2.exe",
            "MSEdgeWebView2.exe",
            "steamwebhelper.exe",
            "vrwebhelper.exe",
            "VRChat.exe",
            "VirtualDesktop.Streamer.exe",
            "VirtualDesktop.Server.exe",
            "explorer.exe",
            "python.exe",
            "pythonw.exe",
            "orca.exe",
            "",
        ):
            self.assertFalse(ll.is_blocked_browser_name(name), f"{name} は対象外のはず")

        # 仮にカスタム一覧へ msedgewebview2.exe が混ざっても絶対に除外する
        self.assertFalse(ll.is_blocked_browser_name("msedgewebview2.exe", ("msedgewebview2.exe", "chrome.exe")))

    def test_current_session_browser_procs_ignores_other_sessions_and_webview2(self):
        procs = [
            FakeProc(101, "chrome.exe"),          # 現在セッション (1) -> 対象
            FakeProc(102, "msedge.exe"),          # 現在セッション (1) -> 対象
            FakeProc(103, "msedgewebview2.exe"),  # 現在セッション (1) -> 除外 (VD 等が使う)
            FakeProc(104, "firefox.exe"),         # 別ユーザー (セッション 2) -> 絶対に除外
            FakeProc(105, "VRChat.exe"),          # 現在セッション (1) -> 対象外
        ]
        sessions = {101: 1, 102: 1, 103: 1, 104: 2, 105: 1}
        found = ll.current_session_browser_procs(
            session_id_fn=lambda pid: sessions.get(pid),
            my_session_fn=lambda: 1,
            process_iter_fn=lambda _attrs: list(procs),
        )
        self.assertEqual(found, [(101, "chrome.exe"), (102, "msedge.exe")])

    def test_current_session_browser_procs_returns_empty_when_session_unknown(self):
        procs = [FakeProc(101, "chrome.exe")]
        found = ll.current_session_browser_procs(
            session_id_fn=lambda _pid: 1,
            my_session_fn=lambda: None,
            process_iter_fn=lambda _attrs: list(procs),
        )
        self.assertEqual(found, [])


class BrowserGuardUnitTest(unittest.TestCase):
    """BrowserGuard の準備時終了・監視時即時終了・通知制御・解放のテスト。"""

    def test_close_existing_uses_graceful_close_first_and_does_not_notify_borrower(self):
        backend = FakeBrowserBackend(
            [(201, "chrome.exe"), (202, "msedgewebview2.exe"), (203, "firefox.exe")],
            graceful_close=True,
        )
        notified: list[list[str]] = []
        guard = ll.BrowserGuard(backend=backend, graceful_timeout=0.1, on_blocked=notified.append)

        errors = guard.close_existing()
        self.assertEqual(errors, [])
        self.assertEqual(backend.events, ["post_close"])
        self.assertEqual(backend.terminate_calls, [])
        # ブラウザは閉じ、msedgewebview2.exe は残る
        self.assertEqual(backend.procs, {202: "msedgewebview2.exe"})
        # 準備で閉じた既存ブラウザでは借り手へ通知しない
        self.assertEqual(notified, [])

    def test_close_existing_falls_back_to_terminate_if_browser_does_not_exit_gracefully(self):
        backend = FakeBrowserBackend([(301, "msedge.exe")], graceful_close=False)
        guard = ll.BrowserGuard(backend=backend, graceful_timeout=0.02)

        errors = guard.close_existing()
        self.assertEqual(errors, [])
        self.assertEqual(backend.events, ["post_close", "terminate"])
        self.assertEqual(backend.procs, {})

    def test_close_existing_aborts_immediately_when_emergency_triggers_during_wait(self):
        backend = FakeBrowserBackend([(401, "chrome.exe")], graceful_close=False, wait_delay=0.05)
        aborted = [False]

        def abort_check() -> bool:
            return aborted[0]

        orig_wait = backend.wait_exit

        def wait_then_abort(pids, timeout):
            aborted[0] = True
            return orig_wait(pids, timeout)

        backend.wait_exit = wait_then_abort  # type: ignore[method-assign]
        guard = ll.BrowserGuard(backend=backend, graceful_timeout=5.0)
        errors = guard.close_existing(abort_check=abort_check)
        self.assertEqual(errors, [])
        self.assertEqual(backend.terminate_calls, [])

    def test_close_existing_respects_dry_run(self):
        backend = FakeBrowserBackend([(501, "chrome.exe")])
        guard = ll.BrowserGuard(backend=backend, dry_run=True)
        self.assertEqual(guard.close_existing(), [])
        self.assertEqual(backend.post_close_calls, [])
        self.assertEqual(backend.terminate_calls, [])
        self.assertIn(501, backend.procs)

    def test_check_once_immediately_closes_newly_launched_browsers_and_coalesces_notifications(self):
        now = [100.0]
        backend = FakeBrowserBackend([(601, "msedgewebview2.exe")])
        notified: list[list[str]] = []
        guard = ll.BrowserGuard(
            backend=backend,
            notify_cooldown=4.0,
            on_blocked=notified.append,
            clock=lambda: now[0],
        )

        # ブラウザ未起動なら何もしない
        self.assertEqual(guard.check_once(), [])
        self.assertEqual(notified, [])

        # Chrome がマルチプロセスで起動 → 1 回で全 PID を閉じ、通知は 1 回
        backend.spawn(602, "chrome.exe")
        backend.spawn(603, "chrome.exe")
        closed = guard.check_once()
        self.assertEqual(closed, ["chrome.exe"])
        self.assertEqual(backend.procs, {601: "msedgewebview2.exe"})
        self.assertEqual(notified, [["chrome.exe"]])

        # クールダウン内に別ブラウザが起動 → 即座に閉じるが通知スパムは抑える
        now[0] = 101.0
        backend.spawn(604, "brave.exe")
        closed2 = guard.check_once()
        self.assertEqual(closed2, ["brave.exe"])
        self.assertEqual(backend.procs, {601: "msedgewebview2.exe"})
        self.assertEqual(notified, [["chrome.exe"]])

        # クールダウン経過後に起動 → 閉じて再び通知する
        now[0] = 106.0
        backend.spawn(605, "vivaldi.exe")
        closed3 = guard.check_once()
        self.assertEqual(closed3, ["vivaldi.exe"])
        self.assertEqual(notified, [["chrome.exe"], ["vivaldi.exe"]])

    def test_access_denied_pid_is_not_retried_endlessly(self):
        backend = FakeBrowserBackend([(701, "chrome.exe")], access_denied_pids={701})
        notified: list[list[str]] = []
        guard = ll.BrowserGuard(backend=backend, on_blocked=notified.append)

        self.assertEqual(guard.check_once(), [])
        self.assertEqual(len(backend.terminate_calls), 1)
        self.assertEqual(notified, [])

        # 同じ PID は再試行しない
        self.assertEqual(guard.check_once(), [])
        self.assertEqual(len(backend.terminate_calls), 1)

        # 別の通常ブラウザは普通に閉じる
        backend.spawn(702, "opera.exe")
        self.assertEqual(guard.check_once(), ["opera.exe"])
        self.assertEqual(notified, [["opera.exe"]])

    def test_background_watcher_closes_browser_and_stops_cleanly_after_release(self):
        backend = FakeBrowserBackend([(801, "msedgewebview2.exe")])
        notified_event = threading.Event()
        notified: list[list[str]] = []

        def on_blocked(names: list[str]) -> None:
            notified.append(names)
            notified_event.set()

        guard = ll.BrowserGuard(backend=backend, poll_interval=0.05, on_blocked=on_blocked)
        self.assertTrue(guard.start())
        self.addCleanup(guard.stop)
        self.assertTrue(guard.is_running())

        backend.spawn(802, "chrome.exe")
        self.assertTrue(notified_event.wait(2.0))
        self.assertEqual(notified, [["chrome.exe"]])
        self.assertEqual(backend.procs, {801: "msedgewebview2.exe"})

        # 停止後は新しいブラウザを絶対に閉じない・ensure_running でも再開しない
        guard.stop()
        self.assertFalse(guard.is_running())
        self.assertFalse(guard.ensure_running())
        backend.spawn(803, "chrome.exe")
        self.assertEqual(guard.check_once(), [])
        self.assertIn(803, backend.procs)


class HostAgentBrowserGuardIntegrationTest(unittest.TestCase):
    """HostAgent の準備〜利用中〜片づけ・非常停止・通知・設定との結合テスト (全モック)。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "agent"
        self.wipe = self.root / "LocalLow" / "VRChat" / "VRChat"
        self.wipe.mkdir(parents=True)
        self.streamer = self.root / "VirtualDesktop.Streamer.exe"
        self.streamer.write_text("")
        self.orig_status = h.STATUS
        h.STATUS = h.AgentStatus()

    def tearDown(self):
        h.STATUS = self.orig_status

    def _agent(self, backend: FakeBrowserBackend, **kw) -> h.HostAgent:
        cfg = h.AgentConfig(
            duration_min=kw.pop("duration_min", 10.0),
            streamer_path=self.streamer,
            launch_delay_sec=0,
            vr_timer=False,
            cover_screen=False,
            lock_explorer=False,
            wipe_targets=[self.wipe],
            **kw,
        )
        agent = h.HostAgent(cfg, home=self.home)
        agent.browser_guard = ll.BrowserGuard(
            backend=backend,
            poll_interval=0.05,
            graceful_timeout=0.05,
            on_blocked=agent._on_browser_blocked,
            dry_run=cfg.dry_run,
        )
        self.addCleanup(agent.browser_guard.stop)
        return agent

    def test_prepare_closes_preexisting_browser_and_lending_closes_new_browser_with_vr_and_page_notice(self):
        backend = FakeBrowserBackend([(901, "chrome.exe"), (902, "msedgewebview2.exe")], graceful_close=True)
        agent = self._agent(backend)
        problems: list[str] = []
        agent.on_problem = problems.append
        fake_timer = mock.Mock()
        agent._vr_timer = fake_timer

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent.explorer_lock, "ensure_recovery_armed"), \
                mock.patch.object(agent.toast_guard, "apply", return_value=[]), \
                mock.patch.object(h, "close_current_session_task_manager", return_value=[]), \
                mock.patch.object(agent, "_terminate_all"), \
                mock.patch.object(agent.steamvr_lock, "restore", return_value=[]), \
                mock.patch.object(agent.audio_guard, "restore", return_value=[]), \
                mock.patch.object(agent, "_recover_vd_steamvr_driver"), \
                mock.patch.object(agent, "_wipe_all"), \
                mock.patch.object(agent, "_write_state"), \
                mock.patch.object(agent, "_launch_first"):
            agent.prepare_session()

        # 準備で既存 chrome.exe は正規終了され、msedgewebview2.exe はそのまま残る。借り手通知はまだ出ない
        self.assertEqual(backend.procs, {902: "msedgewebview2.exe"})
        self.assertEqual(problems, [])
        fake_timer.show_message.assert_not_called()
        self.assertTrue(agent.browser_guard.is_running())

        # 利用中に VRChat のプロフィールリンク等から Chrome が新しく起動した
        notified = threading.Event()
        orig_report = agent.on_problem

        def track_problem(msg: str) -> None:
            orig_report(msg)
            if msg == ll.BROWSER_BLOCKED_MESSAGE:
                notified.set()

        agent.on_problem = track_problem
        backend.spawn(903, "chrome.exe")
        self.assertTrue(notified.wait(2.0))

        self.assertEqual(backend.procs, {902: "msedgewebview2.exe"})
        self.assertEqual(problems, [ll.BROWSER_BLOCKED_MESSAGE])
        self.assertEqual(agent.problem, ll.BROWSER_BLOCKED_MESSAGE)
        self.assertEqual(agent._problem_kind, "browser")
        fake_timer.show_message.assert_called_once_with(ll.BROWSER_BLOCKED_MESSAGE, 10.0)
        self.assertTrue(any("chrome.exe" in w for w in agent.warnings))

        # 片づけ後は監視が止まり、貸し手がブラウザを開いても閉じられない
        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent, "_ensure_vrchat_audio"), \
                mock.patch.object(agent, "_terminate_all"), \
                mock.patch.object(agent.input_blocker, "stop"), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.explorer_lock, "restore", return_value=[]), \
                mock.patch.object(agent.toast_guard, "restore", return_value=[]), \
                mock.patch.object(agent.steamvr_lock, "restore", return_value=[]), \
                mock.patch.object(agent.audio_guard, "restore", return_value=[]), \
                mock.patch.object(agent.explorer_lock, "finalize_recovery"), \
                mock.patch.object(agent, "_wipe_all"), \
                mock.patch.object(agent, "_write_state"), \
                mock.patch.object(agent, "_save_report"):
            agent.cleanup_session()

        self.assertFalse(agent.browser_guard.is_running())
        backend.spawn(904, "chrome.exe")
        time.sleep(0.12)
        self.assertIn(904, backend.procs)

    def test_cleanup_keeps_browser_guard_until_terminate_all_finishes_and_stops_on_error(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)
        agent.browser_guard.start()
        was_running_during_terminate = []

        def terminate_that_raises():
            was_running_during_terminate.append(agent.browser_guard.is_running())
            raise RuntimeError("boom")

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent, "_ensure_vrchat_audio"), \
                mock.patch.object(agent, "_terminate_all", side_effect=terminate_that_raises), \
                mock.patch.object(agent.input_blocker, "stop"), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.explorer_lock, "restore", return_value=[]), \
                mock.patch.object(agent.toast_guard, "restore", return_value=[]):
            with self.assertRaises(RuntimeError):
                agent.cleanup_session()

        # VD Streamer 終了中 (_terminate_all 中) はまだ動いており、例外が起きても finally で確実に止まる
        self.assertEqual(was_running_during_terminate, [True])
        self.assertFalse(agent.browser_guard.is_running())

    def test_emergency_stop_immediately_stops_browser_guard_without_breaking_anything(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)
        agent.browser_guard.start()
        self.assertTrue(agent.browser_guard.is_running())

        with mock.patch.object(agent.input_blocker, "stop"), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.explorer_lock, "restore", return_value=[]), \
                mock.patch.object(agent.toast_guard, "restore", return_value=[]):
            agent.emergency_stop()

        self.assertTrue(agent.emergency)
        self.assertFalse(agent.browser_guard.is_running())
        # 非常停止直後に貸し手がブラウザを開いても閉じられない
        backend.spawn(950, "chrome.exe")
        time.sleep(0.12)
        self.assertIn(950, backend.procs)

    def test_maintain_lockdown_restarts_browser_guard_only_while_active(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)
        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent.browser_guard, "ensure_running") as ensure_browser:
            agent._maintain_lockdown()
            ensure_browser.assert_called_once()

            agent._lockdown_released = True
            ensure_browser.reset_mock()
            agent._maintain_lockdown()
            ensure_browser.assert_not_called()

    def test_config_block_browser_defaults_true_and_can_be_disabled(self):
        cfg_path = self.root / "config.json"
        cfg_path.write_text(json.dumps({"block_browser": False}), encoding="utf-8")
        args = h.parse_args(["--config", str(cfg_path), "--cleanup-only"])
        cfg = h.config_from_args(args)
        self.assertFalse(cfg.block_browser)

        cfg_default_path = self.root / "default_config.json"
        cfg_default_path.write_text("{}", encoding="utf-8")
        args_default = h.parse_args(["--config", str(cfg_default_path), "--cleanup-only"])
        cfg_default = h.config_from_args(args_default)
        self.assertTrue(cfg_default.block_browser)

    def test_windows_browser_backend_find_browsers_isolates_session_and_excludes_webview2(self):
        procs = [
            FakeProc(11, "opera.exe"),
            FakeProc(12, "msedgewebview2.exe"),
            FakeProc(13, "brave.exe"),
        ]
        sessions = {11: 1, 12: 1, 13: 2}
        backend = ll.WindowsBrowserBackend(
            session_id_fn=lambda pid: sessions.get(pid),
            my_session_fn=lambda: 1,
            process_iter_fn=lambda _attrs: list(procs),
        )
        self.assertEqual(backend.find_browsers(), [(11, "opera.exe")])

    def test_launch_request_clears_browser_blocked_problem(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)
        problems: list[str] = []
        agent.on_problem = problems.append
        agent._on_browser_blocked(["chrome.exe"])
        self.assertEqual(agent.problem, ll.BROWSER_BLOCKED_MESSAGE)
        self.assertEqual(agent._problem_kind, "browser")

        agent.launch_requested.set()
        with mock.patch.object(h, "is_process_running", return_value=False), \
                mock.patch.object(agent, "_headset_connected", return_value=False), \
                mock.patch.object(agent, "_relaunch_vr"):
            agent._check_vrchat()
        self.assertEqual(agent.problem, "")
        self.assertEqual(problems[-1], "")

    def test_emergency_during_close_existing_prevents_starting_browser_guard(self):
        backend = FakeBrowserBackend([(999, "chrome.exe")], graceful_close=False)
        agent = self._agent(backend)

        def abort_during_post_close(_pids):
            agent.emergency_stop()
            return 1

        backend.post_close = abort_during_post_close  # type: ignore[method-assign]
        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent.explorer_lock, "ensure_recovery_armed"), \
                mock.patch.object(agent.toast_guard, "apply", return_value=[]), \
                mock.patch.object(h, "close_current_session_task_manager", return_value=[]), \
                mock.patch.object(agent.input_blocker, "stop"), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.explorer_lock, "restore", return_value=[]), \
                mock.patch.object(agent.toast_guard, "restore", return_value=[]):
            agent.prepare_session()

        self.assertTrue(agent.emergency)
        self.assertFalse(agent.browser_guard.is_running())
        self.assertEqual(backend.terminate_calls, [])


if __name__ == "__main__":
    unittest.main()
