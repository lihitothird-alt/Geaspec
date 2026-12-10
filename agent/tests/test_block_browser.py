"""貸し出し中のブラウザ起動抑止 (BrowserGuard / WindowsBrowserBackend) のテスト。

すべてのテストはモックと一時ディレクトリのみで動作し、
実行 PC の実際のブラウザ・プロセス・レジストリ・設定には一切触れない。
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import host_agent as h  # noqa: E402
import lending_lockdown as ll  # noqa: E402


class FakeProc:
    def __init__(
        self,
        pid: int,
        name: str,
        create_time: float | None = 1000.0,
        *,
        deny_access: bool = False,
        deny_kill: bool = False,
        survive_terminate: bool = False,
        survive_kill: bool = False,
    ) -> None:
        self.pid = pid
        self._name = name
        self._create_time = create_time
        self.deny_access = deny_access
        self.deny_kill = deny_kill
        self.survive_terminate = survive_terminate
        self.survive_kill = survive_kill
        self.terminated = False
        self.killed = False
        self.alive = True
        self.info = {"pid": pid, "name": name, "create_time": create_time}

    def name(self) -> str:
        if self.deny_access:
            raise psutil.AccessDenied(self.pid)
        return self._name

    def create_time(self) -> float:
        if self.deny_access:
            raise psutil.AccessDenied(self.pid)
        if self._create_time is None:
            raise psutil.NoSuchProcess(self.pid)
        return self._create_time

    def terminate(self) -> None:
        if self.deny_access:
            raise psutil.AccessDenied(self.pid)
        if not self.alive:
            raise psutil.NoSuchProcess(self.pid)
        self.terminated = True
        if not self.survive_terminate:
            self.alive = False

    def kill(self) -> None:
        if self.deny_access or self.deny_kill:
            raise psutil.AccessDenied(self.pid)
        if not self.alive:
            raise psutil.NoSuchProcess(self.pid)
        self.killed = True
        if not self.survive_kill:
            self.alive = False


class FakeBrowserBackend:
    """BrowserBackend のモック (実プロセス・Win32 API には一切触れない)。"""

    def __init__(
        self,
        initial: list[tuple[int, str]] | None = None,
        *,
        graceful_close: bool = True,
        access_denied_pids: set[int] | None = None,
        wait_delay: float = 0.0,
        visible_windows: bool = True,
    ) -> None:
        self._lock = threading.Lock()
        self._seq = 1000.0
        self.procs: dict[int, ll.BrowserProcess] = {}
        for pid, name in initial or []:
            self.spawn(pid, name)
        self.graceful_close = graceful_close
        self.access_denied_pids: set[int] = set(access_denied_pids or ())
        self.wait_delay = wait_delay
        self.visible_windows = visible_windows
        self.post_close_calls: list[list[ll.BrowserProcess]] = []
        self.terminate_calls: list[list[ll.BrowserProcess]] = []
        self.events: list[str] = []

    def spawn(self, pid: int, name: str, create_time: float | None = None) -> ll.BrowserProcess:
        with self._lock:
            self._seq += 1.0
            bp = ll.BrowserProcess(pid=pid, name=name, create_time=self._seq if create_time is None else create_time)
            self.procs[pid] = bp
            return bp

    def remove(self, pid: int) -> None:
        with self._lock:
            self.procs.pop(pid, None)

    def find_browsers(self) -> list[ll.BrowserProcess]:
        with self._lock:
            return [
                bp
                for bp in self.procs.values()
                if ll.is_blocked_browser_name(bp.name)
            ]

    def post_close(self, targets: list[ll.BrowserProcess]) -> int:
        with self._lock:
            self.post_close_calls.append(list(targets))
            self.events.append("post_close")
            if not self.visible_windows:
                return 0
            if self.graceful_close:
                for bp in targets:
                    if bp.pid not in self.access_denied_pids and self.procs.get(bp.pid) == bp:
                        self.procs.pop(bp.pid, None)
            return len(targets)

    def wait_exit(self, targets: list[ll.BrowserProcess], timeout: float) -> list[ll.BrowserProcess]:
        if self.wait_delay > 0:
            time.sleep(min(self.wait_delay, max(0.0, timeout)))
        with self._lock:
            return [bp for bp in targets if self.procs.get(bp.pid) == bp]

    def terminate_pids(
        self, targets: list[ll.BrowserProcess], *, kill_timeout: float = 1.0
    ) -> tuple[list[ll.BrowserProcess], list[ll.BrowserProcess], list[str]]:
        with self._lock:
            self.terminate_calls.append(list(targets))
            self.events.append("terminate")
            closed: list[ll.BrowserProcess] = []
            failed: list[ll.BrowserProcess] = []
            errors: list[str] = []
            for bp in targets:
                if bp.pid in self.access_denied_pids:
                    failed.append(bp)
                    errors.append(f"ブラウザ (pid={bp.pid}) を閉じられませんでした (アクセス拒否)")
                elif self.procs.get(bp.pid) == bp:
                    self.procs.pop(bp.pid, None)
                    closed.append(bp)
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

    def test_current_session_browser_procs_ignores_other_sessions_webview2_and_missing_create_time(self):
        procs = [
            FakeProc(101, "chrome.exe", 1001.0),          # 現在セッション (1) -> 対象
            FakeProc(102, "msedge.exe", 1002.0),          # 現在セッション (1) -> 対象
            FakeProc(103, "msedgewebview2.exe", 1003.0),  # 現在セッション (1) -> 除外 (VD 等が使う)
            FakeProc(104, "firefox.exe", 1004.0),         # 別ユーザー (セッション 2) -> 絶対に除外
            FakeProc(105, "VRChat.exe", 1005.0),          # 現在セッション (1) -> 対象外
            FakeProc(106, "brave.exe", None),             # create_time 不明 -> フェイルクローズで除外
        ]
        sessions = {101: 1, 102: 1, 103: 1, 104: 2, 105: 1, 106: 1}
        found = ll.current_session_browser_procs(
            session_id_fn=lambda pid: sessions.get(pid),
            my_session_fn=lambda: 1,
            process_iter_fn=lambda _attrs: list(procs),
        )
        self.assertEqual(
            found,
            [
                ll.BrowserProcess(101, "chrome.exe", 1001.0),
                ll.BrowserProcess(102, "msedge.exe", 1002.0),
            ],
        )

    def test_current_session_browser_procs_returns_empty_when_session_unknown(self):
        procs = [FakeProc(101, "chrome.exe", 1001.0)]
        found = ll.current_session_browser_procs(
            session_id_fn=lambda _pid: 1,
            my_session_fn=lambda: None,
            process_iter_fn=lambda _attrs: list(procs),
        )
        self.assertEqual(found, [])


class WindowsBrowserBackendTest(unittest.TestCase):
    """実バックエンド WindowsBrowserBackend の post_close / wait_exit / terminate_pids・PID 再利用防止テスト。"""

    def _make_backend(
        self,
        proc_map: dict[int, FakeProc],
        sessions: dict[int, int],
        *,
        my_sid: int | None = 1,
        windows: list[tuple[int, int, bool]] | None = None,
        posted: list[int] | None = None,
        wait_hook=None,
    ) -> ll.WindowsBrowserBackend:
        def factory(pid: int) -> FakeProc:
            p = proc_map.get(pid)
            if p is None or not p.alive:
                raise psutil.NoSuchProcess(pid)
            return p

        def wait_procs(procs, timeout=0.0):
            if wait_hook is not None:
                wait_hook(procs, timeout)
            gone = [p for p in procs if not p.alive]
            alive = [p for p in procs if p.alive]
            return gone, alive

        def post_msg(hwnd: int) -> bool:
            if posted is not None:
                posted.append(hwnd)
            return True

        return ll.WindowsBrowserBackend(
            session_id_fn=lambda pid: sessions.get(pid),
            my_session_fn=lambda: my_sid,
            process_iter_fn=lambda _attrs: [p for p in proc_map.values() if p.alive],
            process_factory=factory,
            wait_procs_fn=wait_procs,
            enum_windows_fn=(lambda: list(windows)) if windows is not None else None,
            post_message_fn=post_msg,
        )

    def test_post_close_sends_only_to_visible_current_session_verified_windows(self):
        chrome = FakeProc(11, "chrome.exe", 2000.0)
        edge_hidden = FakeProc(12, "msedge.exe", 2001.0)
        other_session = FakeProc(13, "firefox.exe", 2002.0)
        reused = FakeProc(14, "msedgewebview2.exe", 2999.0)  # 元は chrome.exe (ct=2003.0) だった PID 再利用
        proc_map = {11: chrome, 12: edge_hidden, 13: other_session, 14: reused}
        sessions = {11: 1, 12: 1, 13: 2, 14: 1}
        windows = [
            (0x1001, 11, True),   # 可視 chrome -> 送信対象
            (0x1002, 11, False),  # 非表示 chrome -> スキップ
            (0x1003, 12, False),  # 非表示 Edge Startup Boost -> スキップ (5 秒フル待機を防ぐ)
            (0x1004, 13, True),   # 別セッション firefox -> スキップ
            (0x1005, 14, True),   # PID 再利用された msedgewebview2 -> スキップ
        ]
        posted: list[int] = []
        backend = self._make_backend(proc_map, sessions, windows=windows, posted=posted)
        targets = [
            ll.BrowserProcess(11, "chrome.exe", 2000.0),
            ll.BrowserProcess(12, "msedge.exe", 2001.0),
            ll.BrowserProcess(13, "firefox.exe", 2002.0),
            ll.BrowserProcess(14, "chrome.exe", 2003.0),
        ]
        sent = backend.post_close(targets)
        self.assertEqual(sent, 1)
        self.assertEqual(posted, [0x1001])

    def test_post_close_fails_closed_when_my_session_is_none(self):
        chrome = FakeProc(11, "chrome.exe", 2000.0)
        posted: list[int] = []
        backend = self._make_backend(
            {11: chrome}, {11: 1}, my_sid=None, windows=[(0x1001, 11, True)], posted=posted
        )
        sent = backend.post_close([ll.BrowserProcess(11, "chrome.exe", 2000.0)])
        self.assertEqual(sent, 0)
        self.assertEqual(posted, [])

    def test_wait_exit_immediately_drops_reused_pid_without_waiting(self):
        # 元 chrome.exe (pid=21, ct=3000.0) が終了し、同 PID が msedgewebview2.exe (ct=3005.0) に再利用された
        webview = FakeProc(21, "msedgewebview2.exe", 3005.0)
        # 別ブラウザ (pid=22, ct=3001.0) は他セッション (2) に再利用された
        other_sess = FakeProc(22, "chrome.exe", 3001.0)
        wait_called = []

        def hook(procs, timeout):
            wait_called.append((procs, timeout))

        backend = self._make_backend(
            {21: webview, 22: other_sess}, {21: 1, 22: 2}, wait_hook=hook
        )
        alive = backend.wait_exit(
            [
                ll.BrowserProcess(21, "chrome.exe", 3000.0),
                ll.BrowserProcess(22, "chrome.exe", 3001.0),
            ],
            timeout=5.0,
        )
        self.assertEqual(alive, [])
        self.assertEqual(wait_called, [])  # 待機自体を行わず即終了扱い

    def test_wait_exit_drops_pid_reused_during_wait_procs(self):
        chrome = FakeProc(31, "chrome.exe", 4000.0)
        proc_map = {31: chrome}
        sessions = {31: 1}

        def reuse_during_wait(_procs, _timeout):
            # wait_procs 中に chrome が終わって同 PID が VRChat.exe に再利用された状況を再現
            proc_map[31] = FakeProc(31, "VRChat.exe", 4002.0)

        backend = self._make_backend(proc_map, sessions, wait_hook=reuse_during_wait)
        alive = backend.wait_exit([ll.BrowserProcess(31, "chrome.exe", 4000.0)], timeout=0.2)
        self.assertEqual(alive, [])

    def test_terminate_pids_never_kills_reused_pid_before_terminate_or_before_kill(self):
        # ケース A: terminate() 前に PID が msedgewebview2.exe に再利用された -> terminate も kill も一切呼ばれない
        reused_before = FakeProc(41, "msedgewebview2.exe", 5010.0)
        # ケース B: terminate() 前に PID が別セッションの chrome.exe に再利用された -> 触らない
        other_session = FakeProc(42, "chrome.exe", 5002.0)
        # ケース C: terminate() を無視したあと、kill() 直前に同 PID が VRChat.exe に再利用された -> kill() を呼ばない
        stubborn = FakeProc(43, "chrome.exe", 5003.0, survive_terminate=True)
        vrchat_reused = FakeProc(43, "VRChat.exe", 5099.0)
        proc_map = {41: reused_before, 42: other_session, 43: stubborn}
        sessions = {41: 1, 42: 2, 43: 1}

        def swap_before_kill(procs, _timeout):
            if any(p.pid == 43 for p in procs):
                proc_map[43] = vrchat_reused

        backend = self._make_backend(proc_map, sessions, wait_hook=swap_before_kill)
        closed, failed, errors = backend.terminate_pids(
            [
                ll.BrowserProcess(41, "chrome.exe", 5001.0),
                ll.BrowserProcess(42, "chrome.exe", 5002.0),
                ll.BrowserProcess(43, "chrome.exe", 5003.0),
            ],
            kill_timeout=0.1,
        )
        self.assertFalse(reused_before.terminated)
        self.assertFalse(reused_before.killed)
        self.assertFalse(other_session.terminated)
        self.assertFalse(other_session.killed)
        self.assertTrue(stubborn.terminated)
        self.assertFalse(stubborn.killed)
        self.assertFalse(vrchat_reused.killed)
        self.assertEqual(closed, [ll.BrowserProcess(43, "chrome.exe", 5003.0)])
        self.assertEqual(failed, [])
        self.assertEqual(errors, [])

    def test_terminate_pids_escalates_to_kill_and_handles_access_denied(self):
        fast = FakeProc(51, "chrome.exe", 6001.0)
        slow = FakeProc(52, "firefox.exe", 6002.0, survive_terminate=True)
        elevated = FakeProc(53, "msedge.exe", 6003.0, deny_access=True)
        proc_map = {51: fast, 52: slow, 53: elevated}
        sessions = {51: 1, 52: 1, 53: 1}
        backend = self._make_backend(proc_map, sessions)

        closed, failed, errors = backend.terminate_pids(
            [
                ll.BrowserProcess(51, "chrome.exe", 6001.0),
                ll.BrowserProcess(52, "firefox.exe", 6002.0),
                ll.BrowserProcess(53, "msedge.exe", 6003.0),
            ],
            kill_timeout=0.1,
        )
        self.assertTrue(fast.terminated)
        self.assertFalse(fast.killed)
        self.assertTrue(slow.terminated)
        self.assertTrue(slow.killed)
        self.assertEqual(
            set(closed),
            {ll.BrowserProcess(51, "chrome.exe", 6001.0), ll.BrowserProcess(52, "firefox.exe", 6002.0)},
        )
        self.assertEqual(failed, [ll.BrowserProcess(53, "msedge.exe", 6003.0)])
        self.assertEqual(len(errors), 1)
        self.assertIn("アクセス拒否", errors[0])

    def test_terminate_pids_fails_closed_when_my_session_is_none(self):
        chrome = FakeProc(61, "chrome.exe", 7001.0)
        backend = self._make_backend({61: chrome}, {61: 1}, my_sid=None)
        closed, failed, errors = backend.terminate_pids([ll.BrowserProcess(61, "chrome.exe", 7001.0)])
        self.assertFalse(chrome.terminated)
        self.assertEqual((closed, failed, errors), ([], [], []))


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
        self.assertEqual(set(backend.procs), {202})
        # 準備で閉じた既存ブラウザでは借り手へ通知しない
        self.assertEqual(notified, [])

    def test_close_existing_skips_long_wait_when_only_hidden_windows_exist(self):
        backend = FakeBrowserBackend([(211, "msedge.exe")], graceful_close=False, visible_windows=False)
        guard = ll.BrowserGuard(backend=backend, graceful_timeout=5.0)
        t0 = time.monotonic()
        errors = guard.close_existing()
        elapsed = time.monotonic() - t0
        self.assertEqual(errors, [])
        self.assertLess(elapsed, 1.5)  # 可視ウィンドウ無しなので 5 秒待たずにフォールバック終了
        self.assertEqual(backend.procs, {})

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

        def wait_then_abort(targets, timeout):
            aborted[0] = True
            return orig_wait(targets, timeout)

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
        self.assertEqual(set(backend.procs), {601})
        self.assertEqual(notified, [["chrome.exe"]])

        # クールダウン内に別ブラウザが起動 → 即座に閉じるが通知スパムは抑える
        now[0] = 101.0
        backend.spawn(604, "brave.exe")
        closed2 = guard.check_once()
        self.assertEqual(closed2, ["brave.exe"])
        self.assertEqual(set(backend.procs), {601})
        self.assertEqual(notified, [["chrome.exe"]])

        # クールダウン経過後に起動 → 閉じて再び通知する
        now[0] = 106.0
        backend.spawn(605, "vivaldi.exe")
        closed3 = guard.check_once()
        self.assertEqual(closed3, ["vivaldi.exe"])
        self.assertEqual(notified, [["chrome.exe"], ["vivaldi.exe"]])

    def test_access_denied_pid_is_not_retried_endlessly_and_reused_pid_is_rechecked(self):
        backend = FakeBrowserBackend([(701, "chrome.exe")], access_denied_pids={701})
        notified: list[list[str]] = []
        guard = ll.BrowserGuard(backend=backend, on_blocked=notified.append)

        self.assertEqual(guard.check_once(), [])
        self.assertEqual(len(backend.terminate_calls), 1)
        self.assertEqual(notified, [])

        # 同じ (pid, create_time) は再試行しない
        self.assertEqual(guard.check_once(), [])
        self.assertEqual(len(backend.terminate_calls), 1)

        # 同じ PID 番号でも新しい create_time (非昇格) に変わったら普通に閉じる
        backend.access_denied_pids.discard(701)
        backend.spawn(701, "opera.exe", create_time=9999.0)
        self.assertEqual(guard.check_once(), ["opera.exe"])
        self.assertEqual(notified, [["opera.exe"]])

    def test_mark_released_never_blocks_while_terminate_pids_is_in_flight(self):
        in_terminate = threading.Event()
        release_terminate = threading.Event()
        backend = FakeBrowserBackend([(750, "chrome.exe")])
        orig_term = backend.terminate_pids

        def slow_terminate(targets, *, kill_timeout=1.0):
            in_terminate.set()
            release_terminate.wait(5.0)
            return orig_term(targets, kill_timeout=kill_timeout)

        backend.terminate_pids = slow_terminate  # type: ignore[method-assign]
        guard = ll.BrowserGuard(backend=backend)
        worker = threading.Thread(target=guard.check_once)
        worker.start()
        self.assertTrue(in_terminate.wait(2.0))

        t0 = time.monotonic()
        guard.mark_released()
        self.assertLess(time.monotonic() - t0, 0.1)  # terminate_pids 実行中でも一切ブロックしない

        release_terminate.set()
        worker.join(2.0)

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
        self.assertEqual(set(backend.procs), {801})

        # 停止後は新しいブラウザを絶対に閉じない・ensure_running でも再開しない
        guard.stop()
        self.assertFalse(guard.is_running())
        self.assertFalse(guard.ensure_running())
        backend.spawn(803, "chrome.exe")
        self.assertEqual(guard.check_once(), [])
        self.assertIn(803, backend.procs)


class HostAgentBrowserGuardIntegrationTest(unittest.TestCase):
    """HostAgent の準備〜利用中〜片づけ・非常停止・非同期通知・警告優先度・設定の結合テスト (全モック)。"""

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
            notify_cooldown=0.0,
            on_blocked=agent._on_browser_blocked,
            dry_run=cfg.dry_run,
        )
        self.addCleanup(agent.browser_guard.stop)
        return agent

    def _mark_borrower_active(self, agent: h.HostAgent) -> None:
        agent.started_at = dt.datetime.now()
        agent._vr["headset_seen"] = True

    def test_prepare_closes_preexisting_browser_silently_and_lending_notifies_vr_and_page_then_clears_on_cleanup(self):
        backend = FakeBrowserBackend([(901, "chrome.exe"), (902, "msedgewebview2.exe")], graceful_close=True)
        agent = self._agent(backend)
        problems: list[str] = []
        notified = threading.Event()

        def track_problem(msg: str) -> None:
            problems.append(msg)
            if msg == ll.BROWSER_BLOCKED_MESSAGE:
                notified.set()

        agent.on_problem = track_problem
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

        # 準備で既存 chrome.exe は正規終了され、msedgewebview2.exe は残る。借り手通知は出ない
        self.assertEqual(set(backend.procs), {902})
        self.assertEqual(problems, [])
        fake_timer.show_message.assert_not_called()
        self.assertTrue(agent.browser_guard.is_running())

        # 借り手接続前に Edge Startup Boost 等が再起動しても、静かに閉じるだけで予約ページへは通知しない
        backend.spawn(9021, "msedge.exe")
        deadline = time.monotonic() + 2.0
        while 9021 in backend.procs and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertNotIn(9021, backend.procs)
        self.assertEqual(problems, [])
        fake_timer.show_message.assert_not_called()

        # 借り手接続後: VRChat のプロフィール URL から Chrome が起動 -> 閉じて VR と予約ページへ通知
        self._mark_borrower_active(agent)
        backend.spawn(903, "chrome.exe")
        self.assertTrue(notified.wait(2.0))

        self.assertEqual(set(backend.procs), {902})
        self.assertEqual(problems, [ll.BROWSER_BLOCKED_MESSAGE])
        self.assertEqual(agent.problem, ll.BROWSER_BLOCKED_MESSAGE)
        self.assertEqual(agent._problem_kind, "browser")
        fake_timer.show_message.assert_called_once_with(ll.BROWSER_BLOCKED_MESSAGE, 10.0)
        self.assertTrue(any("chrome.exe" in w for w in agent.warnings))

        # build_report() は一時的な browser お知らせを起動エラー ("problem") として残さない (warnings には残る)
        report_mid = agent.build_report()
        self.assertEqual(report_mid["problem"], "")
        self.assertTrue(any("chrome.exe" in w for w in report_mid["warnings"]))

        # 片づけ後は監視が止まり、problem もクリアされ、貸し手がブラウザを開いても閉じられない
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
        self.assertEqual(agent.problem, "")
        self.assertEqual(agent.build_report()["problem"], "")
        backend.spawn(904, "chrome.exe")
        time.sleep(0.12)
        self.assertIn(904, backend.procs)

    def test_slow_http_problem_callback_does_not_block_browser_monitoring_or_emergency_stop(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)
        self._mark_borrower_active(agent)
        http_started = threading.Event()
        release_http = threading.Event()

        def hanging_http(_msg: str) -> None:
            http_started.set()
            release_http.wait(15.0)

        agent.on_problem = hanging_http
        agent.browser_guard.start()

        # 1 つ目のブラウザ起動で HTTP 送信が始まってハングしても、監視スレッドは止まらず 2 つ目もすぐ閉じる
        backend.spawn(911, "chrome.exe")
        self.assertTrue(http_started.wait(2.0))
        backend.spawn(912, "firefox.exe")
        deadline = time.monotonic() + 2.0
        while 912 in backend.procs and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertNotIn(912, backend.procs)

        # HTTP 送信がハング中であっても非常停止 (Ctrl+Alt+Shift+F12) は一切待たずに即座に完了する
        with mock.patch.object(agent.input_blocker, "stop") as input_stop, \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.explorer_lock, "restore", return_value=[]), \
                mock.patch.object(agent.toast_guard, "restore", return_value=[]), \
                mock.patch.object(agent.cover, "close") as cover_close:
            t0 = time.monotonic()
            agent.emergency_stop()
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 0.5)
        self.assertTrue(agent.emergency)
        input_stop.assert_called_once()
        cover_close.assert_called_once()
        release_http.set()

    def test_browser_notice_never_overwrites_active_tailscale_or_launch_warnings_and_auto_expires(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)
        self._mark_borrower_active(agent)
        fake_timer = mock.Mock()
        agent._vr_timer = fake_timer
        problems: list[str] = []
        agent.on_problem = problems.append

        # 1. Tailscale 警告が出ている間は予約ページの警告を上書きしない (VR 通知は出る)
        agent._tailscale_warned = True
        agent._report_problem(h.TAILSCALE_WARNING, launch=False, kind="tailscale")
        agent._on_browser_blocked(["chrome.exe"])
        self.assertEqual(agent.problem, h.TAILSCALE_WARNING)
        self.assertEqual(agent._problem_kind, "tailscale")
        self.assertEqual(problems, [h.TAILSCALE_WARNING])
        fake_timer.show_message.assert_called_once_with(ll.BROWSER_BLOCKED_MESSAGE, 10.0)

        # 2. VRChat 起動失敗警告が出ている間も上書きしない
        agent._tailscale_warned = False
        agent._report_problem("VR モードで VRChat を起動できませんでした", launch=True, kind="")
        agent._on_browser_blocked(["msedge.exe"])
        self.assertEqual(agent.problem, "VR モードで VRChat を起動できませんでした")

        # 3. 他の警告が無いときだけ予約ページへ表示され、期限経過後に自動で消える
        agent._report_problem("")
        sent = threading.Event()
        orig_on_problem = agent.on_problem

        def wait_browser(msg: str) -> None:
            orig_on_problem(msg)
            if msg == ll.BROWSER_BLOCKED_MESSAGE:
                sent.set()

        agent.on_problem = wait_browser
        agent._on_browser_blocked(["chrome.exe"])
        self.assertTrue(sent.wait(2.0))
        self.assertEqual(agent.problem, ll.BROWSER_BLOCKED_MESSAGE)

        # 期限が過ぎたら _expire_browser_notice でクリアされる
        agent._browser_notice_until = time.monotonic() - 1.0
        agent._expire_browser_notice()
        self.assertEqual(agent.problem, "")
        self.assertEqual(problems[-1], "")

    def test_stale_async_browser_notice_does_not_overwrite_newer_problem_on_server(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)
        self._mark_borrower_active(agent)
        sent_to_server: list[str] = []
        agent.on_problem = sent_to_server.append

        # 先に送信ロックを握った状態でブラウザ遮断を発火し、直後に上位の Tailscale 警告で上書きする
        with agent._problem_send_lock:
            agent._on_browser_blocked(["chrome.exe"])
            # まだ非同期スレッドは送信ロック待ち。ここでシーケンスを進めて上位警告を反映する
            with agent._problem_lock:
                agent.problem = h.TAILSCALE_WARNING
                agent._problem_kind = "tailscale"
                agent._problem_seq += 1
        # ロック解放後、古い browser 通知は seq 不一致でスキップされるためサーバーに届かない
        time.sleep(0.1)
        self.assertEqual(sent_to_server, [])

    def test_block_browser_false_skips_closing_browsers_and_starting_guard(self):
        backend = FakeBrowserBackend([(930, "chrome.exe")])
        agent = self._agent(backend, block_browser=False)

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

        self.assertIn(930, backend.procs)
        self.assertFalse(agent.browser_guard.is_running())
        self.assertEqual(backend.post_close_calls, [])
        self.assertEqual(backend.terminate_calls, [])

    def test_start_session_failure_stops_browser_guard_in_run_session_finally(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent.explorer_lock, "ensure_recovery_armed"), \
                mock.patch.object(agent.toast_guard, "apply", return_value=[]), \
                mock.patch.object(h, "close_current_session_task_manager", return_value=[]), \
                mock.patch.object(agent, "_terminate_all"), \
                mock.patch.object(agent.steamvr_lock, "restore", return_value=[]), \
                mock.patch.object(agent.steamvr_lock, "apply", return_value=["Steam が見つかりません"]), \
                mock.patch.object(agent.audio_guard, "restore", return_value=[]), \
                mock.patch.object(agent, "_recover_vd_steamvr_driver"), \
                mock.patch.object(agent, "_wipe_all"), \
                mock.patch.object(agent, "_write_state"), \
                mock.patch.object(agent, "_save_report"), \
                mock.patch.object(agent, "_launch_first"), \
                mock.patch.object(agent.input_blocker, "stop"), \
                mock.patch.object(h, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(agent.explorer_lock, "restore", return_value=[]), \
                mock.patch.object(agent.toast_guard, "restore", return_value=[]), \
                mock.patch.object(agent.explorer_lock, "finalize_recovery"):
            h.run_session(agent)

        self.assertEqual(agent.end_reason, "start_failed")
        self.assertFalse(agent.browser_guard.is_running())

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

    def test_launch_request_clears_browser_blocked_problem(self):
        backend = FakeBrowserBackend()
        agent = self._agent(backend)
        self._mark_borrower_active(agent)
        problems: list[str] = []
        sent = threading.Event()

        def track(msg: str) -> None:
            problems.append(msg)
            if msg == ll.BROWSER_BLOCKED_MESSAGE:
                sent.set()

        agent.on_problem = track
        agent._on_browser_blocked(["chrome.exe"])
        self.assertTrue(sent.wait(2.0))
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

        def abort_during_post_close(_targets):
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

    def test_booking_template_has_dedicated_browser_notice_branch(self):
        tpl = (Path(__file__).resolve().parents[2] / "server" / "app" / "templates" / "booking.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("ブラウザは開けません", tpl)
        self.assertIn("VRChat はそのまま続けて遊べます", tpl)
        self.assertIn("not is_browser_notice or booking.status in live_states", tpl)


if __name__ == "__main__":
    unittest.main()
