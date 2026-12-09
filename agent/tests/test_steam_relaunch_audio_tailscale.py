"""Steam 再起動復旧 (AppError_16)・VRChat 音声消音対策・VD の Tailscale 確認のテスト (すべてモック)。"""

import datetime as dt
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import geaspec_gui as g  # noqa: E402
import host_agent as h  # noqa: E402


# ---------------------------------------------------------------------------
# 1. VRChat 起動失敗 (WaitingPrevProcess -> AppError_16) と Steam -shutdown 再起動
# ---------------------------------------------------------------------------


class SteamLogParseTest(unittest.TestCase):
    def test_detects_app_error_16_and_waiting_prev_for_vrchat(self):
        waiting = '[2026-12-09 23:01:05] GameAction [AppID 438100, ActionID 2] : LaunchApp changed task to WaitingPrevProcess with ""'
        failed = "[2026-12-09 23:01:20] GameAction [AppID 438100, ActionID 2] : LaunchApp failed with AppError_16"
        other_app = "[2026-12-09 23:01:20] GameAction [AppID 250820, ActionID 3] : LaunchApp failed with AppError_16"

        self.assertEqual(h.steam_launch_error_in_log(waiting)[0], "waiting_prev")
        self.assertEqual(h.steam_launch_error_in_log(failed)[0], "app_error_16")
        # 同じチャンクに両方あるときは確定の失敗を優先
        self.assertEqual(h.steam_launch_error_in_log(waiting + "\n" + failed + "\n")[0], "app_error_16")
        # 別のアプリ (SteamVR など) の失敗には反応しない
        self.assertIsNone(h.steam_launch_error_in_log(other_app))

    def test_read_steam_log_from_handles_incremental_and_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "console_log.txt"
            log_path.write_bytes(b"line1\npartial")
            text, offset = h.read_steam_log_from(log_path, 0)
            self.assertEqual(text, "line1\n")
            with log_path.open("ab") as f:
                f.write(b"_end\n")
            text2, offset2 = h.read_steam_log_from(log_path, offset)
            self.assertEqual(text2, "partial_end\n")
            self.assertEqual(offset2, log_path.stat().st_size)

            # Steam 再起動でファイルが新しくなり短くなったら先頭から読み直す
            log_path.write_bytes(b"new\n")
            text3, offset3 = h.read_steam_log_from(log_path, offset2)
            self.assertEqual(text3, "new\n")
            self.assertEqual(offset3, log_path.stat().st_size)

    def test_steam_is_ready_ignores_old_or_dead_pid(self):
        """steam_is_ready は再起動前の古い PID や存在しない PID で True を返さない。"""
        reg_values = {"pid": 100, "ActiveUser": 99999}

        class FakeKey:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        fake_winreg = mock.Mock()
        fake_winreg.HKEY_CURRENT_USER = 1
        fake_winreg.OpenKey.return_value = FakeKey()
        fake_winreg.QueryValueEx.side_effect = lambda _k, name: (reg_values[name], 4)
        live = [SimpleNamespace(pid=200, info={"name": "steam.exe"})]

        with mock.patch.object(h.sys, "platform", "win32"), \
                mock.patch.object(h, "winreg", fake_winreg), \
                mock.patch.object(h, "_find_processes", return_value=live):
            # 再起動前の古い PID (100) は False
            self.assertFalse(h.steam_is_ready(exclude_pids={100}))
            # 実在する steam.exe (200) と一致しない PID (555) は False
            reg_values["pid"] = 555
            self.assertFalse(h.steam_is_ready(exclude_pids={100}))
            # 新しい PID (200) かつ ActiveUser > 0 で初めて True
            reg_values["pid"] = 200
            self.assertTrue(h.steam_is_ready(exclude_pids={100}))
            # ActiveUser == 0 (ログイン前) は False
            reg_values["ActiveUser"] = 0
            self.assertFalse(h.steam_is_ready(exclude_pids={100}))


class SteamRestartRecoveryTest(unittest.TestCase):
    VR_OK = "[SteamVR] Initialized. Connected to oculus(oculus_virtualdesktop) : Meta Quest 3\n"
    LOG_WAITING = '[2026-12-09 23:01:05] GameAction [AppID 438100, ActionID 2] : LaunchApp changed task to WaitingPrevProcess with ""\n'
    LOG_ERR16 = "[2026-12-09 23:01:20] GameAction [AppID 438100, ActionID 2] : LaunchApp failed with AppError_16\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.steam_dir = self.root / "Steam"
        (self.steam_dir / "logs").mkdir(parents=True)
        self.steam_exe = self.steam_dir / "steam.exe"
        self.steam_exe.write_text("", encoding="utf-8")
        self.steam_log = self.steam_dir / "logs" / "console_log.txt"
        self.steam_log.write_text("[2026-12-09 22:00:00] old line\n", encoding="utf-8")
        self.vrchat_logs = self.root / "vrchat_logs"
        self.vrchat_logs.mkdir()

        self.running: set[str] = {"steam.exe", "VirtualDesktop.Server.exe"}
        self.opened: list[str] = []
        self.popen_cmds: list[list[str]] = []
        self.killed: list[tuple[str, ...]] = []
        self.problems: list[str] = []
        self.open_starts_vrchat = False
        self.shutdown_succeeds = True
        self.steam_ready_value: bool | None = True

        def fake_open(target):
            self.opened.append(target)
            if self.open_starts_vrchat:
                self.running.add("VRChat.exe")

        def fake_popen(cmd, cwd=None):
            self.popen_cmds.append(list(cmd))
            if "-shutdown" in cmd:
                if self.shutdown_succeeds:
                    self.running.discard("steam.exe")
            elif "-silent" in cmd:
                self.running.add("steam.exe")
                # Steam 再起動で console_log.txt が新しくなる動きを再現
                self.steam_log.write_text("[2026-12-09 23:02:00] Steam started\n", encoding="utf-8")
            return mock.Mock()

        def fake_kill(names, *_a, **_k):
            self.killed.append(tuple(names))
            self.running.difference_update(names)
            return []

        for p in (
            mock.patch.object(h.HostAgent, "_guards_steam", return_value=False),
            mock.patch.object(h, "_open_target", side_effect=fake_open),
            mock.patch.object(h.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(h, "kill_processes", side_effect=fake_kill),
            mock.patch.object(h, "is_process_running", side_effect=lambda names: bool({n.lower() for n in self.running} & {n.lower() for n in names})),
            mock.patch.object(h, "steam_is_ready", side_effect=lambda *_a, **_k: self.steam_ready_value),
            mock.patch.object(h, "check_vd_tailscale", return_value=(None, [])),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _agent(self, **kw):
        defaults = dict(
            duration_min=10,
            vrchat_log_dir=self.vrchat_logs,
            steam_log_path=self.steam_log,
            steam_restart_max=2,
            steam_shutdown_timeout_sec=0.1,
            steam_restart_settle_sec=0.0,
            steam_start_timeout_sec=0.2,
            steam_ready_wait_sec=0.0,
            steam_post_login_sec=0.0,
            steam_waiting_prev_timeout_sec=0.1,
            steamvr_settle_sec=0.0,
            vrchat_restart_after_sec=0.0,
            vr_timer=False,
            wipe_targets=[self.root / "LocalLow" / "VRChat" / "VRChat"],
        )
        defaults.update(kw)
        agent = h.HostAgent(h.AgentConfig(**defaults), home=self.root / "agent")
        agent.steamvr_lock = h.SteamVRLock(self.root / "agent", root_finder=lambda: self.steam_dir)
        agent.on_problem = self.problems.append
        agent._vr_timer = mock.Mock()
        return agent

    def _append_steam_log(self, text: str) -> None:
        with self.steam_log.open("a", encoding="utf-8") as f:
            f.write(text)

    def test_app_error_16_restarts_steam_safely_without_killing_steamvr_and_relaunches(self):
        agent = self._agent()
        # SteamVR が動いている状態を想定
        self.running.update({"vrmonitor.exe", "vrserver.exe"})

        # 1 回目の起動は AppError_16 で失敗
        agent._check_vrchat()
        self.assertEqual(self.opened, [h.DEFAULT_VRCHAT_TARGET])
        self._append_steam_log(self.LOG_WAITING + self.LOG_ERR16)

        # 次の再起動後の launch では VRChat が起動する
        self.open_starts_vrchat = True
        agent._check_vrchat()

        # steam.exe -shutdown → steam.exe -silent が呼ばれ、SteamVR も Steam も強制終了していない
        self.assertEqual(self.popen_cmds, [
            [str(self.steam_exe), "-shutdown"],
            [str(self.steam_exe), "-silent"],
        ])
        self.assertEqual(self.killed, [])
        self.assertIn("vrserver.exe", self.running)
        self.assertEqual(self.opened, [h.DEFAULT_VRCHAT_TARGET, h.DEFAULT_VRCHAT_TARGET])
        self.assertIn(h.STEAM_RESTARTING_PROBLEM, self.problems)
        # 再起動が完了して VRChat を起動し直した時点で「再起動しています」の案内は消える
        self.assertEqual(self.problems[-1], "")

        # 次の確認でも問題なしのまま
        agent._check_vrchat()
        self.assertEqual(self.problems[-1], "")

    def test_app_error_16_after_vrchat_closed_triggers_steam_restart(self):
        agent = self._agent()
        self.open_starts_vrchat = True
        agent._check_vrchat()  # 1 回目の起動成功
        (self.vrchat_logs / "output_log_1.txt").write_text(self.VR_OK, encoding="utf-8")
        agent._check_vrchat()
        self.assertTrue(agent._vr["ok"])

        # 借り手が VRChat を閉じた
        self.running.discard("VRChat.exe")
        self.open_starts_vrchat = False
        agent._check_vrchat()  # 閉じたことを検知
        agent._check_vrchat()  # 起動し直し (steam://launch/438100/vr) を送信
        self.assertEqual(len(self.opened), 2)

        # 閉じたあとの再起動で AppError_16 が発生
        self._append_steam_log(self.LOG_WAITING + self.LOG_ERR16)
        self.open_starts_vrchat = True
        agent._check_vrchat()

        # 60 秒待たずに即座に Steam -shutdown → 再起動 → 再送信される
        self.assertEqual(self.popen_cmds, [
            [str(self.steam_exe), "-shutdown"],
            [str(self.steam_exe), "-silent"],
        ])
        self.assertEqual(len(self.opened), 3)
        self.assertIn("VRChat.exe", self.running)

    def test_waiting_prev_process_timeout_restarts_steam(self):
        agent = self._agent(steam_waiting_prev_timeout_sec=0.05)
        agent._check_vrchat()
        self._append_steam_log(self.LOG_WAITING)
        agent._check_vrchat()  # WaitingPrevProcess を検知して計測開始 (まだ再起動しない)
        self.assertEqual(self.popen_cmds, [])

        time.sleep(0.08)
        self.open_starts_vrchat = True
        agent._check_vrchat()  # 待ち時間を超えたので Steam 再起動
        self.assertEqual(len(self.popen_cmds), 2)
        self.assertEqual(len(self.opened), 2)

    def test_does_not_restart_steam_while_eac_wrapper_is_running(self):
        agent = self._agent()
        agent._check_vrchat()
        self.running.add("start_protected_game.exe")
        self._append_steam_log(self.LOG_ERR16)
        agent._check_vrchat()
        self.assertEqual(self.popen_cmds, [])

    def test_stops_after_max_restarts_and_notifies_borrower_until_manual_button(self):
        agent = self._agent(steam_restart_max=2)
        agent._check_vrchat()  # 初回起動

        # 1 回目・2 回目の Steam 再起動を試みても毎回 AppError_16
        for _ in range(2):
            self._append_steam_log(self.LOG_ERR16)
            agent._check_vrchat()
        self.assertEqual(len(self.opened), 3)  # 初回 + 再起動後 2 回

        # 3 回目の AppError_16 で上限到達 → 自動再起動を止めて借り手へ案内
        self._append_steam_log(self.LOG_ERR16)
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 3)
        self.assertEqual(self.problems[-1], h.STEAM_LAUNCH_FAILED_PROBLEM)

        # 放置しても自動再起動しない
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 3)

        # 借り手が予約ページの「VRChat を起動」を押すと回数がリセットされて再開
        self.open_starts_vrchat = True
        agent.launch_requested.set()
        agent._check_vrchat()
        self.assertEqual(len(self.opened), 4)
        self.assertIn("VRChat.exe", self.running)

    def test_shutdown_timeout_never_force_kills_steam_or_steamvr(self):
        self.shutdown_succeeds = False
        agent = self._agent(steam_restart_max=1, steam_shutdown_timeout_sec=0.05)
        agent._check_vrchat()
        self._append_steam_log(self.LOG_ERR16)
        agent._check_vrchat()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.problems[-1], h.STEAM_LAUNCH_FAILED_PROBLEM)

    def test_start_timeout_fallback_restarts_steam_when_steam_is_running(self):
        agent = self._agent(vrchat_start_timeout_sec=0.0)
        agent._check_vrchat()
        self.open_starts_vrchat = True
        agent._vrchat_launched_at = time.monotonic() - 1
        agent._check_vrchat()
        self.assertEqual(self.popen_cmds, [
            [str(self.steam_exe), "-shutdown"],
            [str(self.steam_exe), "-silent"],
        ])
        self.assertEqual(len(self.opened), 2)

    def test_direct_exe_target_never_restarts_steam(self):
        agent = self._agent(vrchat_target=r"C:\Games\VRChat\VRChat.exe")
        agent._check_vrchat()
        self._append_steam_log(self.LOG_ERR16)
        agent._check_vrchat()
        self.assertEqual(self.popen_cmds, [])

    def test_default_shutdown_timeout_covers_real_lg_14s_timing(self):
        self.assertGreaterEqual(h.AgentConfig(duration_min=10).steam_shutdown_timeout_sec, 45.0)

    def test_may_launch_re_evaluated_after_steam_restart_when_quest_reconnects_or_disconnects(self):
        # ケース A: 再起動開始時に Quest が切れていて、再起動完了までに再接続したら即起動する
        agent = self._agent()
        agent._check_vrchat()  # 初回起動
        self.running.discard("VirtualDesktop.Server.exe")  # 再起動開始前に一時切断
        self._append_steam_log(self.LOG_ERR16)

        orig_restart = agent._restart_steam

        def restart_and_reconnect():
            ok = orig_restart()
            self.running.add("VirtualDesktop.Server.exe")  # 再起動中に Quest が再接続
            return ok

        self.open_starts_vrchat = True
        with mock.patch.object(agent, "_restart_steam", side_effect=restart_and_reconnect):
            agent._check_vrchat()
        self.assertEqual(len(self.opened), 2)
        self.assertIn("VRChat.exe", self.running)
        self.assertEqual(self.problems[-1], "")

        # ケース B: 再起動中に Quest が切断されたら案内を消して未起動状態に戻し、再接続ですぐ起動する
        self.running = {"steam.exe", "VirtualDesktop.Server.exe"}
        self.opened.clear()
        self.problems.clear()
        self.open_starts_vrchat = False
        agent2 = self._agent(vrchat_start_timeout_sec=180.0)
        agent2._check_vrchat()
        self._append_steam_log(self.LOG_ERR16)

        orig_restart2 = agent2._restart_steam

        def restart_and_disconnect():
            ok = orig_restart2()
            self.running.discard("VirtualDesktop.Server.exe")  # 再起動中に Quest 切断
            return ok

        with mock.patch.object(agent2, "_restart_steam", side_effect=restart_and_disconnect):
            agent2._check_vrchat()
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(self.problems[-1], "")  # 「立ち上げ直しています」は消える
        self.assertIsNone(agent2._vrchat_launched_at)  # 180 秒待ちにならない

        # Quest がつながり直したら即座に VRChat を起動する
        self.running.add("VirtualDesktop.Server.exe")
        self.open_starts_vrchat = True
        agent2._check_vrchat()
        self.assertEqual(len(self.opened), 2)
        self.assertIn("VRChat.exe", self.running)

    def test_steamvr_exiting_during_steam_shutdown_recovers_driver_and_lock(self):
        agent = self._agent()
        agent._vr["steamvr_since"] = 123.0
        self.running.update({"vrmonitor.exe", "vrserver.exe", "vrcompositor.exe"})
        orig_popen = h.subprocess.Popen.side_effect

        def popen_that_also_stops_steamvr(cmd, cwd=None):
            res = orig_popen(cmd, cwd=cwd)
            if "-shutdown" in cmd:
                self.running.difference_update({"vrmonitor.exe", "vrserver.exe", "vrcompositor.exe"})
            return res

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(h.subprocess, "Popen", side_effect=popen_that_also_stops_steamvr), \
                mock.patch.object(agent, "_recover_vd_steamvr_driver") as recover_vd, \
                mock.patch.object(agent.steamvr_lock, "is_applied", return_value=False), \
                mock.patch.object(agent.steamvr_lock, "apply", return_value=[]) as apply_lock:
            self.assertTrue(agent._restart_steam())
        self.assertIsNone(agent._vr["steamvr_since"])
        recover_vd.assert_called_once()
        apply_lock.assert_called_once()


# ---------------------------------------------------------------------------
# 2. VRChat の音声セッション消音解除・AudioGuard の誤消音防止
# ---------------------------------------------------------------------------


class RichFakeAudio:
    """複数デバイス・音量・SessionIdentifier・システム音フラグを持つ偽の音声バックエンド。"""

    def __init__(self):
        self.ep_mute = {"spk": False, "vd": False}
        self.ep_names = {"spk": "スピーカー (Realtek)", "vd": "Virtual Desktop Audio"}
        self.session_list: list[h.AudioSessionInfo] = []
        self.session_mute: dict[str, bool] = {}
        self.session_vol: dict[str, float] = {}

    def add_session(self, key: str, pid: int, name: str, endpoint_name: str,
                    muted: bool = False, volume: float = 1.0,
                    identifier: str = "", display_name: str = "", is_system: bool = False):
        self.session_list.append(h.AudioSessionInfo(
            key=key, pid=pid, name=name, endpoint_name=endpoint_name,
            identifier=identifier, display_name=display_name, is_system=is_system,
        ))
        self.session_mute[key] = muted
        self.session_vol[key] = volume

    def endpoints(self):
        return [h.AudioEndpoint(i, n) for i, n in self.ep_names.items()]

    def get_mute(self, i):
        return self.ep_mute[i]

    def set_mute(self, i, m):
        self.ep_mute[i] = m

    def sessions(self):
        return list(self.session_list)

    def get_session_mute(self, key):
        return self.session_mute[key]

    def set_session_mute(self, key, m):
        self.session_mute[key] = m

    def get_session_volume(self, key):
        return self.session_vol[key]

    def set_session_volume(self, key, v):
        self.session_vol[key] = v


class AudioGuardVrchatFixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.audio = RichFakeAudio()
        self.guard = h.AudioGuard(self.home, backend_factory=lambda: self.audio)

    def test_exe_name_from_session_identifier(self):
        ident = r"{0.0.0.00000000}.{11111111-2222-3333-4444-555555555555}|\Device\HarddiskVolume3\Program Files (x86)\Steam\steamapps\common\VRChat\VRChat.exe%b{00000000-0000-0000-0000-000000000000}"
        self.assertEqual(h.exe_name_from_session_identifier(ident), "VRChat.exe")
        self.assertEqual(h.exe_name_from_session_identifier("{0.0.0.00000000}.{abc}|#%b{000}"), "")
        self.assertEqual(h.exe_name_from_session_identifier(""), "")

    def test_unmutes_and_restores_volume_of_vrchat_on_vd_even_when_name_denied_by_eac(self):
        vrc_ident = r"{0.0.0.00000000}.{dev}|\Device\HarddiskVolume3\Steam\steamapps\common\VRChat\VRChat.exe%b{0}"
        # EAC 等で name が空になっても SessionIdentifier で VRChat と判定し、消音解除＋音量 1.0 に戻す
        self.audio.add_session("vrc_vd", 400, "", "Virtual Desktop Audio", muted=True, volume=0.0, identifier=vrc_ident)
        # 名前も Identifier も取れない非システム PID (EAC 保護など) は誤消音しない
        self.audio.add_session("unknown_eac", 401, "", "Virtual Desktop Audio", muted=False, volume=1.0)
        # VirtualDesktop.Server.exe も消音しない
        self.audio.add_session("vd_srv", 402, "VirtualDesktop.Server.exe", "Virtual Desktop Audio", muted=False, volume=1.0)
        # Chrome と Windows システム音は消音する
        self.audio.add_session("chrome", 500, "chrome.exe", "Virtual Desktop Audio", muted=False, volume=1.0)
        self.audio.add_session("sys", 0, "", "Virtual Desktop Audio", muted=False, volume=1.0, is_system=True)

        self.assertEqual(self.guard.apply(), [])
        self.assertFalse(self.audio.session_mute["vrc_vd"])
        self.assertEqual(self.audio.session_vol["vrc_vd"], 1.0)
        self.assertFalse(self.audio.session_mute["unknown_eac"])
        self.assertFalse(self.audio.session_mute["vd_srv"])
        self.assertTrue(self.audio.session_mute["chrome"])
        self.assertTrue(self.audio.session_mute["sys"])
        self.assertTrue(self.audio.ep_mute["spk"])
        self.assertFalse(self.audio.ep_mute["vd"])

    def test_restore_never_leaves_vrchat_muted(self):
        self.audio.add_session("vrc_vd", 400, "VRChat.exe", "Virtual Desktop Audio", muted=False, volume=1.0)
        self.audio.add_session("chrome", 500, "chrome.exe", "Virtual Desktop Audio", muted=False, volume=1.0)
        self.assertEqual(self.guard.apply(), [])

        # セッション終了直前に何らかの理由で VRChat が消音・音量 0 になっていても、restore で消音解除して戻す
        self.audio.session_mute["vrc_vd"] = True
        self.audio.session_vol["vrc_vd"] = 0.0
        self.assertEqual(self.guard.restore(), [])
        self.assertFalse(self.audio.session_mute["vrc_vd"])
        self.assertEqual(self.audio.session_vol["vrc_vd"], 1.0)
        self.assertFalse(self.audio.session_mute["chrome"])
        self.assertFalse(self.audio.ep_mute["spk"])

    def test_host_agent_unmutes_vrchat_on_start_launch_and_before_terminate(self):
        cfg = h.AgentConfig(duration_min=1, wipe_targets=[self.home / "LocalLow" / "VRChat" / "VRChat"],
                            launch_delay_sec=0, vr_timer=False, block_input=False, cover_screen=False)
        agent = h.HostAgent(cfg, home=self.home)
        agent.audio_guard = self.guard
        calls: list[str] = []

        orig_ensure = self.guard.ensure_vrchat_audio

        def track_ensure(vd_only=True):
            calls.append(f"ensure:{vd_only}")
            return orig_ensure(vd_only=vd_only)

        self.audio.add_session("vrc_vd", 400, "VRChat.exe", "Virtual Desktop Audio", muted=True, volume=0.2)
        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=True), \
                mock.patch.object(agent.audio_guard, "ensure_vrchat_audio", side_effect=track_ensure), \
                mock.patch.object(h, "is_process_running", return_value=True), \
                mock.patch.object(agent, "_launch_vrchat"), \
                mock.patch.object(agent, "_terminate_all", side_effect=lambda: calls.append("terminate")), \
                mock.patch.object(agent, "_wipe_all"), \
                mock.patch.object(agent, "_write_state"), \
                mock.patch.object(agent, "_save_report"), \
                mock.patch.object(agent.steamvr_lock, "restore", return_value=[]):
            agent._start_vr()
            self.assertFalse(self.audio.session_mute["vrc_vd"])
            self.assertEqual(self.audio.session_vol["vrc_vd"], 1.0)

            self.audio.session_mute["vrc_vd"] = True
            agent.cleanup_session()
            # VRChat を終了する (_terminate_all) より前に消音解除されていること
            self.assertLess(calls.index("ensure:False"), calls.index("terminate"))
            self.assertFalse(self.audio.session_mute["vrc_vd"])

    def test_pycaw_audio_sessions_resolves_name_on_eac_access_denied(self):
        """PycawAudio.sessions が複数デバイスのセッションを読み、EAC の AccessDenied でも VRChat を識別できること。"""
        vrc_ident = r"{0.0.0.00000000}.{dev}|\Device\HarddiskVolume3\Steam\steamapps\common\VRChat\VRChat.exe%b{0}"

        class DeniedProcess:
            def name(self):
                raise h.psutil.AccessDenied(400)

        fake_vrc_ctl2 = mock.Mock()
        fake_vrc_ctl2.IsSystemSoundsSession.return_value = 1
        fake_vrc_session = SimpleNamespace(
            ProcessId=400, Identifier=vrc_ident, DisplayName="", Process=DeniedProcess(),
        )
        fake_sys_ctl2 = mock.Mock()
        fake_sys_ctl2.IsSystemSoundsSession.return_value = 0
        fake_sys_session = SimpleNamespace(
            ProcessId=0, Identifier="{0.0.0.00000000}.{dev}|#%b{0}", DisplayName="", Process=None,
        )

        audio = h.PycawAudio.__new__(h.PycawAudio)
        audio._sessions = {}
        with mock.patch.object(audio, "_com"), \
                mock.patch.object(audio, "_pid_name_map", return_value={}), \
                mock.patch.object(audio, "_render_devices_and_sessions", return_value=[
                    ("Virtual Desktop Audio", fake_vrc_ctl2, fake_vrc_session),
                    ("Virtual Desktop Audio", fake_sys_ctl2, fake_sys_session),
                ]):
            sessions = audio.sessions()
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0].name, "VRChat.exe")
        self.assertEqual(sessions[0].endpoint_name, "Virtual Desktop Audio")
        self.assertFalse(sessions[0].is_system)
        self.assertTrue(sessions[1].is_system)

    def test_vrchat_display_name_is_exact_match_and_vd_only_excludes_empty_endpoint(self):
        # DisplayName に "vrchat" を部分一致で含む別アプリは VRChat 扱いせず消音する
        self.audio.add_session("helper", 600, "helper.exe", "Virtual Desktop Audio",
                               muted=False, volume=1.0, display_name="VRChat Helper Tool")
        # 完全一致の "VRChat" は許可＋消音解除
        self.audio.add_session("vrc_exact", 601, "", "Virtual Desktop Audio",
                               muted=True, volume=0.3, display_name="VRChat")
        # endpoint_name が空文字のセッションは vd_only=True の対象外 (誤って非 VD デバイスを触らない)
        self.audio.add_session("vrc_unknown_ep", 602, "VRChat.exe", "",
                               muted=True, volume=0.3)

        self.assertEqual(self.guard.apply(), [])
        self.assertTrue(self.audio.session_mute["helper"])
        self.assertFalse(self.audio.session_mute["vrc_exact"])
        self.assertEqual(self.audio.session_vol["vrc_exact"], 1.0)
        self.assertTrue(self.audio.session_mute["vrc_unknown_ep"])  # vd_only=True では触らない

        # restore (vd_only=False) では消音のまま残さない
        self.assertEqual(self.guard.restore(), [])
        self.assertFalse(self.audio.session_mute["vrc_unknown_ep"])
        self.assertEqual(self.audio.session_vol["vrc_unknown_ep"], 1.0)

    def test_preserves_original_session_mute_state_including_after_crash(self):
        # 貸し出し前から消音だったアプリ・システム音は、終了後も消音のまま戻す
        self.audio.add_session("discord", 501, "discord.exe", "Virtual Desktop Audio", muted=True, volume=1.0)
        self.audio.add_session("chrome", 502, "chrome.exe", "Virtual Desktop Audio", muted=False, volume=1.0)
        self.audio.add_session("sys", 0, "", "Virtual Desktop Audio", muted=True, volume=1.0, is_system=True)

        self.assertEqual(self.guard.apply(), [])
        self.assertTrue(self.audio.session_mute["discord"])
        self.assertTrue(self.audio.session_mute["chrome"])
        self.assertTrue(self.audio.session_mute["sys"])

        # クラッシュ後に別インスタンスで restore しても元の状態に戻る
        recovered = h.AudioGuard(self.home, backend_factory=lambda: self.audio)
        self.assertEqual(recovered.restore(), [])
        self.assertTrue(self.audio.session_mute["discord"])
        self.assertFalse(self.audio.session_mute["chrome"])
        self.assertTrue(self.audio.session_mute["sys"])
        self.assertFalse(recovered.backup.exists())

    def test_single_device_or_session_error_does_not_abort_remaining_audio_guard_work(self):
        self.audio.ep_names["hdmi"] = "壊れた HDMI"
        self.audio.ep_mute["hdmi"] = False
        self.audio.add_session("vrc_broken", 400, "VRChat.exe", "Virtual Desktop Audio", muted=True, volume=0.0)
        self.audio.add_session("vrc_ok", 401, "VRChat.exe", "Virtual Desktop Audio", muted=True, volume=0.2)
        self.audio.add_session("app_broken", 500, "broken.exe", "Virtual Desktop Audio", muted=False, volume=1.0)
        self.audio.add_session("app_ok", 501, "chrome.exe", "Virtual Desktop Audio", muted=False, volume=1.0)

        orig_set_mute = self.audio.set_mute
        orig_set_sess_mute = self.audio.set_session_mute

        def flaky_ep_mute(eid, m):
            if eid == "hdmi":
                raise OSError("COMError device removed")
            orig_set_mute(eid, m)

        def flaky_sess_mute(key, m):
            if key in ("vrc_broken", "app_broken"):
                raise OSError("COMError session expired")
            orig_set_sess_mute(key, m)

        self.audio.set_mute = flaky_ep_mute
        self.audio.set_session_mute = flaky_sess_mute

        # 1 台・1 セッションが失敗しても、残りのスピーカー消音・他アプリ消音・VRChat 消音解除は完了する
        problems = self.guard.apply()
        self.assertTrue(problems)
        self.assertTrue(self.audio.ep_mute["spk"])
        self.assertTrue(self.audio.session_mute["app_ok"])
        self.assertFalse(self.audio.session_mute["vrc_ok"])
        self.assertEqual(self.audio.session_vol["vrc_ok"], 1.0)

        # restore でも 1 件失敗しても残りの機器・アプリ・VRChat が復元される
        self.audio.session_mute["vrc_ok"] = True
        restore_problems = self.guard.restore()
        self.assertTrue(restore_problems)
        self.assertFalse(self.audio.ep_mute["spk"])
        self.assertFalse(self.audio.session_mute["app_ok"])
        self.assertFalse(self.audio.session_mute["vrc_ok"])


# ---------------------------------------------------------------------------
# 3. Virtual Desktop の通信相手が Tailscale (100.64.0.0/10) かの確認と表示
# ---------------------------------------------------------------------------


def _fake_conn(pid: int, lport: int, rip: str, rport: int,
               status: str = "ESTABLISHED", ctype: int = socket.SOCK_STREAM):
    return SimpleNamespace(
        pid=pid,
        laddr=SimpleNamespace(ip="0.0.0.0", port=lport),
        raddr=SimpleNamespace(ip=rip, port=rport) if rip else (),
        status=status,
        type=ctype,
    )


class TailscaleCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        h.STATUS = h.AgentStatus()

    def test_is_tailscale_ip_range(self):
        for ok in ("100.64.0.1", "100.80.12.34", "100.127.255.254", "::ffff:100.64.5.6", "fd7a:115c:a1e0::1"):
            self.assertTrue(h.is_tailscale_ip(ok), ok)
        # MagicDNS (100.100.100.100 / fd7a:115c:a1e0::53) は 100.64.0.0/10 内でも必ず除外
        for ng in (
            "100.100.100.100", "::ffff:100.100.100.100", "fd7a:115c:a1e0::53",
            "100.63.255.255", "100.128.0.0", "192.168.1.50", "203.0.113.10", "127.0.0.1", "", "not-an-ip",
        ):
            self.assertFalse(h.is_tailscale_ip(ng), ng)

    def test_vd_peer_ips_and_check_vd_tailscale(self):
        procs = [
            {"pid": 100, "name": "VirtualDesktop.Server.exe"},
            {"pid": 200, "name": "chrome.exe"},
        ]
        # ループバック・他プロセス・MagicDNS・DNS(53)・HTTPS(443)・STUN 等を除外し、確立済みの VD ポートだけ見る
        conns_ts = [
            _fake_conn(100, 50000, "127.0.0.1", 50001),
            _fake_conn(100, 50001, "100.100.100.100", 53, status="", ctype=socket.SOCK_DGRAM),
            _fake_conn(100, 50002, "52.10.20.30", 443),
            _fake_conn(100, 38810, "100.80.12.34", 54321),
            _fake_conn(200, 50003, "203.0.113.99", 38810),
        ]
        self.assertEqual(h.check_vd_tailscale(conns_ts, procs), (True, ["100.80.12.34"]))

        # Tailscale オフ (グローバル IP 経由) + MagicDNS への DNS 通信があっても偽陰性にならない
        conns_direct = [
            _fake_conn(100, 50000, "127.0.0.1", 50001),
            _fake_conn(100, 50001, "100.100.100.100", 53, status="", ctype=socket.SOCK_DGRAM),
            _fake_conn(100, 38810, "203.0.113.45", 60000),
        ]
        self.assertEqual(h.check_vd_tailscale(conns_direct, procs), (False, ["203.0.113.45"]))

        # VD 接続がまだ確立していない (SYN_RECV / LISTEN) や STUN・DNS・HTTPS だけのときは None (誤警告しない)
        conns_unknown = [
            _fake_conn(100, 50000, "127.0.0.1", 50001),
            _fake_conn(100, 50001, "100.100.100.100", 53, status="", ctype=socket.SOCK_DGRAM),
            _fake_conn(100, 50002, "52.10.20.30", 443),
            _fake_conn(100, 50004, "34.1.2.3", 3478),  # STUN 等の VD ポート以外の通信
            _fake_conn(100, 38810, "203.0.113.45", 60000, status="SYN_RECV"),  # 未確立
            _fake_conn(100, 38810, "", 0, status="LISTEN"),  # 相手が空
        ]
        self.assertEqual(h.check_vd_tailscale(conns_unknown, procs), (None, []))

    def test_host_agent_warns_and_clears_on_tailscale_reconnect(self):
        logs = self.root / "vrchat_logs"
        logs.mkdir()
        cfg = h.AgentConfig(duration_min=10, vrchat_log_dir=logs, vr_timer=False,
                            wipe_targets=[self.root / "LocalLow" / "VRChat" / "VRChat"])
        agent = h.HostAgent(cfg, home=self.root / "agent")
        problems: list[str] = []
        agent.on_problem = problems.append
        agent._vr_timer = mock.Mock()
        running = {"VirtualDesktop.Server.exe"}
        ts_state = [(False, ["203.0.113.45"])]

        def fake_open(_target):
            running.add("VRChat.exe")

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=False), \
                mock.patch.object(h, "_open_target", side_effect=fake_open), \
                mock.patch.object(h, "is_process_running", side_effect=lambda names: bool(running & set(names))), \
                mock.patch.object(h, "check_vd_tailscale", side_effect=lambda: ts_state[0]):
            # Quest が Tailscale オフで接続 → 予約ページ (on_problem) と貸し手 Agent (STATUS) に警告
            agent._check_vrchat()
            self.assertEqual(problems, [h.TAILSCALE_WARNING])
            self.assertEqual(h.STATUS.session_warning, h.TAILSCALE_WARNING)
            agent._vr_timer.show_message.assert_called_with(h.TAILSCALE_WARNING, 30.0)

            # VRChat が VR で起動しても Tailscale 警告は消さない
            (logs / "output_log_1.txt").write_text("[SteamVR] Initialized. Connected\n", encoding="utf-8")
            agent._check_vrchat()
            self.assertTrue(agent._vr["ok"])
            self.assertEqual(problems[-1], h.TAILSCALE_WARNING)
            self.assertEqual(h.STATUS.session_warning, h.TAILSCALE_WARNING)

            # Quest が Tailscale オンでつなぎ直す → 警告が消える
            ts_state[0] = (True, ["100.80.12.34"])
            agent._check_vrchat()
            self.assertEqual(problems[-1], "")
            self.assertEqual(h.STATUS.session_warning, "")

    def test_gui_controller_and_cover_expose_session_warning(self):
        c = g.AgentController(config_path=self.root / "config.json", home=self.root / "home")
        h.STATUS.state = "session"
        h.STATUS.session_warning = h.TAILSCALE_WARNING
        self.assertEqual(c.session_warning(), h.TAILSCALE_WARNING)

        now = dt.datetime(2026, 12, 9, 23, 30, 0)
        ends = now + dt.timedelta(minutes=20)
        content = g.cover_content("session", ends, 1800, now, warning=c.session_warning())
        self.assertEqual(content["warning"], h.TAILSCALE_WARNING)

        # 片づけ中・待機中は出さない
        h.STATUS.state = "cleaning"
        self.assertEqual(c.session_warning(), "")
        self.assertEqual(g.cover_content("cleaning", ends, 1800, now, warning=h.TAILSCALE_WARNING)["warning"], "")

    def test_tailscale_warning_survives_temporary_steam_restart_notice(self):
        """Tailscale 未接続の警告中に Steam 再起動が起きても、VRChat 起動後は Tailscale 警告に戻る。"""
        logs = self.root / "vrchat_logs"
        logs.mkdir()
        steam_dir = self.root / "Steam"
        (steam_dir / "logs").mkdir(parents=True)
        (steam_dir / "steam.exe").write_text("", encoding="utf-8")
        steam_log = steam_dir / "logs" / "console_log.txt"
        steam_log.write_text("", encoding="utf-8")

        cfg = h.AgentConfig(
            duration_min=10, vrchat_log_dir=logs, steam_log_path=steam_log,
            steam_shutdown_timeout_sec=0.1, steam_restart_settle_sec=0.0,
            steam_start_timeout_sec=0.2, steam_ready_wait_sec=0.0, steam_post_login_sec=0.0,
            vr_timer=False, wipe_targets=[self.root / "LocalLow" / "VRChat" / "VRChat"],
        )
        agent = h.HostAgent(cfg, home=self.root / "agent")
        agent.steamvr_lock = h.SteamVRLock(self.root / "agent", root_finder=lambda: steam_dir)
        problems: list[str] = []
        agent.on_problem = problems.append
        running = {"VirtualDesktop.Server.exe", "steam.exe"}
        start_vrc = [False]

        def fake_open(_t):
            if start_vrc[0]:
                running.add("VRChat.exe")

        def fake_popen(cmd, cwd=None):
            if "-shutdown" in cmd:
                running.discard("steam.exe")
            elif "-silent" in cmd:
                running.add("steam.exe")
            return mock.Mock()

        with mock.patch.object(h.HostAgent, "_guards_steam", return_value=False), \
                mock.patch.object(h, "_open_target", side_effect=fake_open), \
                mock.patch.object(h.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(h, "is_process_running", side_effect=lambda names: bool(running & set(names))), \
                mock.patch.object(h, "steam_is_ready", return_value=True), \
                mock.patch.object(h, "check_vd_tailscale", return_value=(False, ["203.0.113.45"])):
            agent._check_vrchat()
            self.assertEqual(problems[-1], h.TAILSCALE_WARNING)

            with steam_log.open("a", encoding="utf-8") as f:
                f.write("[2026-12-09 23:22:00] GameAction [AppID 438100, ActionID 1] : LaunchApp failed with AppError_16\n")
            start_vrc[0] = True
            agent._check_vrchat()
            # 再起動中に STEAM_RESTARTING_PROBLEM が出て、再起動完了で Tailscale 警告に戻る
            self.assertIn(h.STEAM_RESTARTING_PROBLEM, problems)
            self.assertEqual(problems[-1], h.TAILSCALE_WARNING)

            # VRChat が動き出したあとも Tailscale 警告が維持される
            agent._check_vrchat()
            self.assertEqual(problems[-1], h.TAILSCALE_WARNING)
            self.assertEqual(h.STATUS.session_warning, h.TAILSCALE_WARNING)


if __name__ == "__main__":
    unittest.main()
