"""PR #66 (lending lockdown / emergency stop) と PR #67 (Steam relaunch / audio / Tailscale) の結合テスト。"""

from __future__ import annotations

import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

AGENT_DIR = Path(__file__).resolve().parents[1]
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import geaspec_gui as g  # noqa: E402
import host_agent as h  # noqa: E402


class EmergencyStopSteamRelaunchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.orig_state = h.STATUS.state
        self.orig_emergency = h.STATUS.emergency
        self.orig_on_emergency_ui = h.STATUS.on_emergency_ui
        self.orig_session_warning = h.STATUS.session_warning
        h.STATUS.state = "idle"
        h.STATUS.emergency = False
        h.STATUS.on_emergency_ui = None
        h.STATUS.session_warning = ""

    def tearDown(self) -> None:
        h.STATUS.state = self.orig_state
        h.STATUS.emergency = self.orig_emergency
        h.STATUS.on_emergency_ui = self.orig_on_emergency_ui
        h.STATUS.session_warning = self.orig_session_warning
        self.tmp.cleanup()

    def _make_agent(self, steam_dir: Path | None = None, steam_log: Path | None = None) -> h.HostAgent:
        logs = self.root / "vrchat_logs"
        logs.mkdir(exist_ok=True)
        cfg = h.AgentConfig(
            duration_min=10,
            vrchat_log_dir=logs,
            steam_log_path=steam_log,
            steam_shutdown_timeout_sec=0.5,
            steam_restart_settle_sec=0.0,
            steam_start_timeout_sec=0.5,
            steam_ready_wait_sec=0.0,
            steam_post_login_sec=0.0,
            vr_timer=False,
            cover_screen=False,
            wipe_targets=[self.root / "LocalLow" / "VRChat" / "VRChat"],
        )
        agent = h.HostAgent(cfg, home=self.root / "agent")
        if steam_dir is not None:
            agent.steamvr_lock = h.SteamVRLock(self.root / "agent", root_finder=lambda: steam_dir)
        return agent

    def test_emergency_stop_aborts_steam_relaunch_before_any_spawn(self) -> None:
        steam_dir = self.root / "Steam"
        (steam_dir / "logs").mkdir(parents=True)
        (steam_dir / "steam.exe").write_text("", encoding="utf-8")
        steam_log = steam_dir / "logs" / "console_log.txt"
        steam_log.write_text(
            "[2026-12-09 23:22:00] GameAction [AppID 438100, ActionID 1] : LaunchApp failed with AppError_16\n",
            encoding="utf-8",
        )
        agent = self._make_agent(steam_dir=steam_dir, steam_log=steam_log)
        agent._steam_launch["awaiting"] = True
        agent.emergency = True

        with mock.patch.object(h.subprocess, "Popen") as popen, \
                mock.patch.object(h, "_open_target") as open_target, \
                mock.patch.object(agent.steamvr_lock, "apply") as steamvr_apply, \
                mock.patch.object(agent.cover, "show") as cover_show, \
                mock.patch.object(h, "is_process_running", return_value=False):
            self.assertFalse(agent._restart_steam())
            self.assertTrue(agent._handle_steam_launch_stuck("AppError_16", may_launch=True))
            self.assertFalse(agent._check_steam_launch_failure(10.0, may_launch=True))
            agent._start_vr()
            agent._check_vrchat()
            agent._restart_vrchat("test")

        popen.assert_not_called()
        open_target.assert_not_called()
        steamvr_apply.assert_not_called()
        cover_show.assert_not_called()
        self.assertEqual(agent._steam_launch["restarts"], 0)
        self.assertFalse(agent._steam_launch["awaiting"])

    def test_emergency_stop_mid_steam_shutdown_skips_silent_and_vrchat_relaunch(self) -> None:
        steam_dir = self.root / "Steam"
        (steam_dir / "logs").mkdir(parents=True)
        (steam_dir / "steam.exe").write_text("", encoding="utf-8")
        steam_log = steam_dir / "logs" / "console_log.txt"
        steam_log.write_text("", encoding="utf-8")
        agent = self._make_agent(steam_dir=steam_dir, steam_log=steam_log)
        agent._steam_launch["awaiting"] = True
        problems: list[str] = []
        agent.on_problem = problems.append

        popen_cmds: list[list[str]] = []
        running = {"VirtualDesktop.Server.exe", "steam.exe"}

        def fake_popen(cmd, cwd=None):
            popen_cmds.append(list(cmd))
            if "-shutdown" in cmd:
                # -shutdown 直後に非常停止が入った状況を再現 (steam.exe が終了したとしても再開しない)
                running.discard("steam.exe")
                agent.emergency = True
                agent._lockdown_released = True
                agent.stop_event.set()
            return mock.Mock()

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=False), \
                mock.patch.object(h.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(h, "_open_target") as open_target, \
                mock.patch.object(h, "is_process_running", side_effect=lambda names: bool(running & set(names))):
            handled = agent._handle_steam_launch_stuck("AppError_16", may_launch=True)

        self.assertTrue(handled)
        self.assertEqual(len(popen_cmds), 1)
        self.assertIn("-shutdown", popen_cmds[0])
        open_target.assert_not_called()
        self.assertFalse(agent._steam_launch["awaiting"])
        self.assertFalse(agent._steam_launch["failed"])
        self.assertNotIn(h.STEAM_LAUNCH_FAILED_PROBLEM, problems)

    def test_emergency_stop_after_steam_silent_does_not_reapply_steamvr_lock(self) -> None:
        steam_dir = self.root / "Steam"
        steam_dir.mkdir(parents=True)
        (steam_dir / "steam.exe").write_text("", encoding="utf-8")
        agent = self._make_agent(steam_dir=steam_dir)

        running = {"steam.exe"}

        def fake_popen(cmd, cwd=None):
            if "-shutdown" in cmd:
                running.discard("steam.exe")
            elif "-silent" in cmd:
                running.add("steam.exe")
            return mock.Mock()

        def fake_ready(_old_pids):
            # Steam 準備完了と同時に非常停止が入ったケース
            agent.emergency = True
            return True

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(h.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(h, "is_process_running", side_effect=lambda names: bool(running & set(names))), \
                mock.patch.object(h, "steam_is_ready", side_effect=fake_ready), \
                mock.patch.object(agent, "_recover_vd_steamvr_driver") as recover_vd, \
                mock.patch.object(agent.steamvr_lock, "apply") as steamvr_apply:
            ok = agent._restart_steam()

        self.assertFalse(ok)
        recover_vd.assert_not_called()
        steamvr_apply.assert_not_called()

    def test_cleanup_steps_preserves_audio_unmute_and_lockdown_restore(self) -> None:
        agent = self._make_agent()
        agent._recovery_armed = True
        agent._tailscale_warned = True
        h.STATUS.session_warning = h.TAILSCALE_WARNING
        events: list[str] = []

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(h.HostAgent, "_guards_explorer", return_value=True), \
                mock.patch.object(agent, "_ensure_vrchat_audio", side_effect=lambda vd_only=True: events.append(f"audio_unmute:{vd_only}")), \
                mock.patch.object(agent, "_terminate_all", side_effect=lambda: events.append("terminate")), \
                mock.patch.object(agent.input_blocker, "stop", side_effect=lambda: events.append("input:stop")), \
                mock.patch.object(h, "set_task_manager_locked", side_effect=lambda locked, dry: events.append(f"tm:{locked}") or []), \
                mock.patch.object(agent.explorer_lock, "restore", side_effect=lambda clear_runonce=False: events.append("explorer:restore") or []), \
                mock.patch.object(agent.toast_guard, "restore", side_effect=lambda: events.append("toast:restore") or []), \
                mock.patch.object(agent.steamvr_lock, "restore", side_effect=lambda: events.append("steamvr:restore") or []), \
                mock.patch.object(agent.audio_guard, "restore", side_effect=lambda: events.append("audio:restore") or []), \
                mock.patch.object(agent.explorer_lock, "finalize_recovery", side_effect=lambda: events.append("explorer:finalize")), \
                mock.patch.object(agent, "_wipe_all", side_effect=lambda: events.append("wipe")), \
                mock.patch.object(agent, "_write_state"), \
                mock.patch.object(agent, "_save_report"):
            agent._cleanup_steps()

        self.assertFalse(agent._tailscale_warned)
        self.assertEqual(h.STATUS.session_warning, "")
        self.assertEqual(
            events,
            [
                "audio_unmute:False",
                "terminate",
                "input:stop",
                "tm:False",
                "explorer:restore",
                "toast:restore",
                "steamvr:restore",
                "audio:restore",
                "explorer:finalize",
                "wipe",
            ],
        )

    def test_status_and_cover_preserve_emergency_and_session_warning(self) -> None:
        cb_called: list[bool] = []
        h.STATUS.state = "session"
        h.STATUS.session_warning = h.TAILSCALE_WARNING
        h.STATUS.on_emergency_ui = lambda: cb_called.append(True)

        # 通常利用中は覆いに Tailscale 警告が渡り、物理境界も適用される
        cover = g.CoverWindow.__new__(g.CoverWindow)
        cover.window = mock.Mock()
        cover.top = mock.Mock()
        cover.rect = (0, 0, 1920, 1080)
        cover.size = (1920, 1080)
        cover.visible = True
        cover.dots = 0
        drawn: list[dict] = []
        bounds: list[tuple] = []
        cover._draw = drawn.append
        cover._no_activate = mock.Mock()
        cover._apply_physical_bounds = lambda *args: bounds.append(args)

        now = dt.datetime(2026, 12, 9, 23, 30, 0)
        with mock.patch.object(g, "virtual_screen", return_value=(0, 0, 1920, 1080)):
            cover.show("session", now + dt.timedelta(minutes=20), 1800, warning=h.TAILSCALE_WARNING)

        self.assertEqual(drawn[0]["warning"], h.TAILSCALE_WARNING)
        self.assertEqual(bounds, [(0, 0, 1920, 1080)])

        # 非常停止時は session_warning があっても覆いを即座に消す
        h.STATUS.set_emergency(True)
        self.assertTrue(h.STATUS.emergency)
        self.assertEqual(cb_called, [True])
        self.assertFalse(g.should_cover(h.STATUS.state, h.STATUS.emergency))


if __name__ == "__main__":
    unittest.main()
