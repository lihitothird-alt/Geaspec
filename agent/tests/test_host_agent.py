import io
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
from pathlib import Path
from dataclasses import replace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import host_agent  # noqa: E402
from host_agent import AgentConfig, HostAgent  # noqa: E402

# このファイルは貸し出しの流れを確かめる。Steam を守る処理 (SteamVR のメニューを止める・音を止める) は
# 本物の Steam と音の機器がいるので、ここでは止めておく (test_protection.py で別に確かめる)
_steam_guard = mock.patch.object(HostAgent, "_guards_steam", return_value=False)


def setUpModule():
    _steam_guard.start()


def tearDownModule():
    _steam_guard.stop()


class FakeProc:
    def __init__(self, pid, name, dies_on_terminate=True):
        self.pid = pid
        self.info = {"name": name}
        self.dies_on_terminate = dies_on_terminate
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def fake_wait_procs(procs, timeout):
    gone = [p for p in procs if (p.terminated and p.dies_on_terminate) or p.killed]
    alive = [p for p in procs if p not in gone]
    return gone, alive


class KillProcessesTest(unittest.TestCase):
    def test_terminates_only_matching_names_case_insensitive(self):
        vrchat = FakeProc(1, "vrchat.exe")
        other = FakeProc(2, "explorer.exe")
        with mock.patch.object(host_agent.psutil, "process_iter", return_value=[vrchat, other]), \
             mock.patch.object(host_agent.psutil, "wait_procs", side_effect=fake_wait_procs):
            errors = host_agent.kill_processes(["VRChat.exe"], timeout=0)
        self.assertEqual(errors, [])
        self.assertTrue(vrchat.terminated)
        self.assertFalse(other.terminated)

    def test_kills_when_terminate_is_ignored(self):
        stubborn = FakeProc(3, "ALVR Dashboard.exe", dies_on_terminate=False)
        with mock.patch.object(host_agent.psutil, "process_iter", return_value=[stubborn]), \
             mock.patch.object(host_agent.psutil, "wait_procs", side_effect=fake_wait_procs):
            errors = host_agent.kill_processes(["ALVR Dashboard.exe"], timeout=0)
        self.assertEqual(errors, [])
        self.assertTrue(stubborn.killed)

    def test_access_denied_is_reported_not_raised(self):
        proc = FakeProc(4, "vrserver.exe")
        proc.terminate = mock.Mock(side_effect=host_agent.psutil.AccessDenied(4))
        with mock.patch.object(host_agent.psutil, "process_iter", return_value=[proc]), \
             mock.patch.object(host_agent.psutil, "wait_procs", return_value=([proc], [])):
            errors = host_agent.kill_processes(["vrserver.exe"], timeout=0)
        self.assertEqual(len(errors), 1)

    def test_dry_run_does_not_terminate(self):
        proc = FakeProc(5, "VRChat.exe")
        with mock.patch.object(host_agent.psutil, "process_iter", return_value=[proc]):
            host_agent.kill_processes(["VRChat.exe"], timeout=0, dry_run=True)
        self.assertFalse(proc.terminated)


class SafetyGuardTest(unittest.TestCase):
    def test_rejects_relative_path(self):
        # USERPROFILE が空だった場合に組み立てられうるパス
        self.assertFalse(host_agent.is_safe_wipe_target(Path("AppData/LocalLow/VRChat/VRChat")))

    def test_rejects_non_vrchat_dir(self):
        self.assertFalse(host_agent.is_safe_wipe_target(Path("/home/user/Documents")))

    def test_rejects_shallow_path(self):
        self.assertFalse(host_agent.is_safe_wipe_target(Path("/VRChat")))

    def test_accepts_vrchat_dir(self):
        # OS に合った絶対パスにする (Windows では "/home/..." はドライブがないので絶対パスではない)
        base = Path(tempfile.gettempdir()).resolve()
        self.assertTrue(host_agent.is_safe_wipe_target(base / "AppData" / "LocalLow" / "VRChat" / "VRChat"))

    def test_agent_home_survives_missing_home_directory(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(host_agent.Path, "home", side_effect=RuntimeError("no home")):
            self.assertEqual(host_agent.agent_home(), Path.cwd() / host_agent.AGENT_NAME)


class WipeDirectoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_vrchat_dir(self):
        target = self.root / "LocalLow" / "VRChat" / "VRChat"
        (target / "HTTPCache").mkdir(parents=True)
        (target / "Cookies").write_text("auth=secret")
        (target / "config.json").write_text("{}")
        (target / "output_log_2026.txt").write_text("log")
        readonly = target / "HTTPCache" / "data_0"
        readonly.write_text("x")
        os.chmod(readonly, stat.S_IREAD)
        return target

    def test_removes_everything_including_readonly(self):
        target = self._make_vrchat_dir()
        errors = host_agent.wipe_directory(target)
        self.assertEqual(errors, [])
        self.assertFalse(target.exists())

    def test_missing_dir_is_ok(self):
        self.assertEqual(host_agent.wipe_directory(self.root / "x" / "VRChat"), [])

    def test_dry_run_keeps_files(self):
        target = self._make_vrchat_dir()
        host_agent.wipe_directory(target, dry_run=True)
        self.assertTrue((target / "Cookies").exists())

    def test_unsafe_target_is_refused(self):
        keep = self.root / "Documents"
        keep.mkdir()
        errors = host_agent.wipe_directory(keep)
        self.assertEqual(len(errors), 1)
        self.assertTrue(keep.exists())

    def test_reports_error_when_deletion_keeps_failing(self):
        target = self._make_vrchat_dir()
        with mock.patch.object(host_agent.shutil, "rmtree", side_effect=PermissionError("locked")), \
             mock.patch.object(host_agent.time, "sleep"):
            errors = host_agent.wipe_directory(target, retries=2)
        self.assertEqual(len(errors), 1)


class HostAgentFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.target = self.root / "LocalLow" / "VRChat" / "VRChat"
        self.target.mkdir(parents=True)
        (self.target / "Cookies").write_text("auth=secret")
        patches = [
            mock.patch.object(host_agent, "kill_processes", return_value=[]),
            mock.patch.object(host_agent, "delete_registry_tree", return_value=[]),
            mock.patch.object(host_agent, "is_process_running", return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _agent(self, **kwargs):
        cfg = AgentConfig(duration_min=kwargs.pop("duration_min", 0.001), wipe_targets=[self.target], **kwargs)
        return HostAgent(cfg, home=self.root / "agent")

    def test_cleanup_wipes_and_writes_report(self):
        report_dir = self.root / "cloud"
        agent = self._agent(report_dir=report_dir)
        agent.cleanup_session()
        self.assertFalse(self.target.exists())
        self.assertEqual(len(list((self.root / "agent" / "reports").glob("*.json"))), 1)
        self.assertEqual(len(list((report_dir / "reports").glob("*.json"))), 1)
        self.assertIn('"completed"', (self.root / "agent" / "session_state.json").read_text())

    def test_cleanup_runs_once(self):
        agent = self._agent()
        agent.cleanup_session()
        host_agent.kill_processes.reset_mock()
        agent.cleanup_session()
        host_agent.kill_processes.assert_not_called()

    def test_wait_ends_after_duration(self):
        agent = self._agent(duration_min=0.01)  # 0.6 秒
        start = time.monotonic()
        agent.wait_for_session()
        self.assertGreaterEqual(time.monotonic() - start, 0.5)
        self.assertEqual(agent.end_reason, "duration_elapsed")

    def test_wait_stops_on_request(self):
        agent = self._agent(duration_min=10)
        threading.Timer(0.2, agent.request_stop, args=("test",)).start()
        start = time.monotonic()
        agent.wait_for_session()
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(agent.end_reason, "test")

    # --- VRChat を起動する流れ (Quest がつながる → VR モードの VRChat → ログで確かめる) ---

    HMD_NOT_FOUND = "[OpenVR] Could not initialize OpenVR. Error code: Init_HmdNotFound\n"
    BAD_INSTALL = "Could not initialize OpenVR. Error code: VendorSpecific_OculusRuntimeBadInstall\n"
    VR_OK = ("StartVRSDK: OpenVRLoader\n"
             "[SteamVR] Initialized. Connected to oculus(oculus_virtualdesktop) : Meta Quest 3\n")

    def _flow(self, **kwargs):
        """running: いま動いているプロセス名 (書き換えて使う)。opened: 開いた steam:// の記録。"""
        logs = self.root / "vrchat_logs"
        logs.mkdir(exist_ok=True)
        kwargs.setdefault("steamvr_settle_sec", 0)
        agent = self._agent(launch_delay_sec=0, vrchat_log_dir=logs, **kwargs)
        running, opened = set(), []

        def fake_open(target):
            opened.append(target)
            running.add("VRChat.exe")

        def fake_kill(names, *_args):
            running.difference_update(names)
            return []

        patches = [
            mock.patch.object(host_agent, "_open_target", side_effect=fake_open),
            mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(running & set(names))),
            mock.patch.object(host_agent, "kill_processes", side_effect=fake_kill),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return agent, running, opened, logs

    def _write_log(self, logs, text, name="output_log_2026-12-08_17-34-00.txt"):
        (logs / name).write_text(text, encoding="utf-8")

    def test_steamvr_and_vrchat_are_not_started_before_the_quest_connects(self):
        exe = self.root / "streamer.exe"
        exe.write_text("")
        agent, running, opened, _ = self._flow(streamer_path=exe)
        with mock.patch.object(host_agent, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(host_agent.subprocess, "Popen"):
            agent.start_session()
        agent._check_vrchat()
        self.assertEqual(opened, [])  # SteamVR を別に起動しない・Quest がつながる前は VRChat も起動しない
        self.assertFalse(hasattr(host_agent, "STEAMVR_TARGET"))
        running.add("VirtualDesktop.Server.exe")  # 借り手の Quest が Virtual Desktop でつながった
        agent._check_vrchat()
        self.assertEqual(opened, ["steam://launch/438100/vr"])

    def test_vr_result_is_read_from_the_vrchat_log(self):
        logs = self.root / "l"
        logs.mkdir()
        since = time.time()
        self.assertIsNone(host_agent.vrchat_vr_result(logs, since))
        self._write_log(logs, self.HMD_NOT_FOUND)
        self.assertEqual(host_agent.vrchat_vr_result(logs, since), "fail")
        self._write_log(logs, self.BAD_INSTALL)
        self.assertEqual(host_agent.vrchat_vr_result(logs, since), "fail")
        self._write_log(logs, self.VR_OK)
        self.assertEqual(host_agent.vrchat_vr_result(logs, since), "ok")
        # 実機の VRChat ログは Unity の <b>...</b> タグ付きで出力される
        self._write_log(
            logs,
            "2026.12.08 18:45:55 Debug - <b>[SteamVR]</b> Initialized. Connected to oculus(oculus_virtualdesktop) : Meta Quest 3\n",
        )
        self.assertEqual(host_agent.vrchat_vr_result(logs, since), "ok")
        self._write_log(
            logs,
            "2026.12.08 18:44:52 Error - <b>[OpenVR]</b> Could not initialize OpenVR. Error code: VendorSpecific_OculusRuntimeBadInstall\n",
        )
        self.assertEqual(host_agent.vrchat_vr_result(logs, since), "fail")
        self._write_log(
            logs,
            "2026.12.08 18:44:52 Warning - <b>[SteamVR]</b> Initialization failed.\n",
        )
        self.assertEqual(host_agent.vrchat_vr_result(logs, since), "fail")
        # 前の起動のログ (起動より前に書かれたもの) では判断しない
        self.assertIsNone(host_agent.vrchat_vr_result(logs, time.time() + 60))
        self.assertIsNone(host_agent.vrchat_vr_result(None, since))

    def test_desktop_vrchat_is_restarted_in_vr_after_steamvr_sees_the_quest(self):
        agent, running, opened, logs = self._flow(steamvr_settle_sec=0.3)
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        self._write_log(logs, self.BAD_INSTALL)  # SteamVR の準備中に起動した → デスクトップのウィンドウ
        agent._check_vrchat()
        self.assertEqual(len(opened), 1)  # SteamVR がまだ動いていないので待つ
        running.add("vrserver.exe")
        agent._check_vrchat()
        self.assertEqual(len(opened), 1)  # SteamVR がヘッドセットを認識するまで少し待つ
        time.sleep(0.35)
        agent._check_vrchat()
        self.assertEqual(len(opened), 2)  # 閉じて VR モードで起動し直した
        self._write_log(logs, self.VR_OK, name="output_log_2026-12-08_17-35-00.txt")
        agent._check_vrchat()
        self.assertTrue(agent._vr["ok"])
        agent._check_vrchat()
        self.assertEqual(len(opened), 2)

    def test_repeated_vr_failures_stop_after_the_limit_and_are_reported(self):
        agent, running, opened, logs = self._flow(vr_retry_max=2)
        problems = []
        agent.on_problem = problems.append
        running.update({"VirtualDesktop.Server.exe", "vrserver.exe"})
        agent._check_vrchat()
        for n in range(5):
            self._write_log(logs, self.HMD_NOT_FOUND, name=f"output_log_{n}.txt")  # 起動するたびに新しいログ
            agent._vr["next_try"] = 0
            agent._check_vrchat()
        self.assertEqual(len(opened), 3)  # 最初の 1 回 + やり直し 2 回
        self.assertEqual(len(problems), 1)
        self.assertIn("VR モードで VRChat を起動できませんでした", problems[0])
        self.assertIn("VRChat を起動", problems[0])
        # 借り手が「VRChat を起動」を押すと、もう一度やり直す
        agent.launch_requested.set()
        agent._check_vrchat()
        self.assertEqual(len(opened), 4)

    def test_problem_is_cleared_when_vrchat_runs_in_vr(self):
        agent, running, opened, logs = self._flow()
        problems = []
        agent.on_problem = problems.append
        agent._report_problem("VR モードで VRChat を起動できませんでした")
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        self._write_log(logs, self.VR_OK)
        agent._check_vrchat()
        self.assertEqual(problems, ["VR モードで VRChat を起動できませんでした", ""])

    def test_closed_vrchat_is_started_again_in_vr_within_seconds(self):
        agent, running, opened, logs = self._flow(vrchat_restart_after_sec=0)
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        self._write_log(logs, self.VR_OK)
        agent._check_vrchat()
        running.discard("VRChat.exe")  # 借り手が VRChat を閉じた
        agent._check_vrchat()  # 閉じたことに気づく
        agent._check_vrchat()
        self.assertEqual(opened, ["steam://launch/438100/vr"] * 2)
        self.assertFalse(agent._vr["ok"])  # 起動し直した分も、ログで VR になったか確かめる

    def test_log_left_by_the_closed_vrchat_is_not_read_for_the_new_launch(self):
        """閉じた直後の VRChat が前のログに書き足しても、新しい起動の結果としては読まない。"""
        agent, running, opened, logs = self._flow()
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        self._write_log(logs, self.VR_OK, name="output_log_old.txt")
        agent._check_vrchat()
        self.assertTrue(agent._vr["ok"])
        running.discard("VRChat.exe")
        agent.cfg.vrchat_restart_after_sec = 0
        agent._check_vrchat()
        agent._check_vrchat()  # 起動し直した
        self.assertEqual(len(opened), 2)
        self._write_log(logs, self.VR_OK + "OnApplicationQuit", name="output_log_old.txt")  # 前のログに書き足された
        agent._check_vrchat()
        self.assertFalse(agent._vr["ok"])  # 前のログでは「VR で動いた」としない
        self._write_log(logs, self.VR_OK, name="output_log_new.txt")
        agent._check_vrchat()
        self.assertTrue(agent._vr["ok"])

    def test_waiting_for_steamvr_after_a_vr_failure_has_a_limit(self):
        agent, running, opened, logs = self._flow(vr_fail_wait_sec=0.2)
        problems = []
        agent.on_problem = problems.append
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        self._write_log(logs, self.HMD_NOT_FOUND)
        agent._check_vrchat()  # vrserver が動かない → 待ち始める
        self.assertEqual(len(opened), 1)
        time.sleep(0.25)
        agent._check_vrchat()  # 待ちすぎ → 知らせて起動し直す
        self.assertEqual(len(opened), 2)
        self.assertIn("SteamVR が立ち上がらない", problems[0])

    def test_launch_button_works_during_the_restart_wait(self):
        agent, running, opened, _ = self._flow(vrchat_restart_after_sec=60)
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        agent._check_vrchat()
        running.discard("VRChat.exe")
        agent._check_vrchat()  # 閉じたことに気づく (起動し直すのは 60 秒後)
        self.assertEqual(len(opened), 1)
        agent.launch_requested.set()
        agent._check_vrchat()
        self.assertEqual(len(opened), 2)

    def test_closed_vrchat_waits_while_the_quest_is_disconnected(self):
        agent, running, opened, _ = self._flow(vrchat_restart_after_sec=0)
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        agent._check_vrchat()  # VRChat が動いているのを見る
        running.clear()  # Quest が切れて、VRChat も閉じた
        agent._check_vrchat()
        agent._check_vrchat()
        self.assertEqual(len(opened), 1)
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        self.assertEqual(len(opened), 2)

    def test_launch_button_starts_vrchat_when_the_connection_cannot_be_detected(self):
        agent, running, opened, _ = self._flow()
        agent._check_vrchat()
        self.assertEqual(opened, [])
        agent.launch_requested.set()  # 予約ページの「VRChat を起動」
        agent._check_vrchat()
        self.assertEqual(opened, ["steam://launch/438100/vr"])
        self.assertFalse(agent.launch_requested.is_set())

    def test_vrchat_is_started_again_when_the_borrower_closes_it(self):
        agent = self._agent(duration_min=0.1, vrchat_check_sec=0.1, vrchat_restart_after_sec=0.3)
        running = {"VRChat.exe"}
        threading.Timer(1.5, running.clear).start()
        with mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(running & set(names))), \
                mock.patch.object(agent, "_launch_vrchat") as launch:
            agent.wait_for_session()
        launch.assert_called_once()  # 起動し直したあとは 1 分あけるので、6 秒の間に 1 回だけ

    def test_vrchat_that_never_starts_is_reported_and_tried_again(self):
        agent, running, opened, _ = self._flow(vrchat_start_timeout_sec=0)
        problems = []
        agent.on_problem = problems.append
        running.add("VirtualDesktop.Server.exe")
        agent._vrchat_launched_at = time.monotonic() - 1  # 起動したのに VRChat が動いていない
        agent._check_vrchat()
        self.assertEqual(problems, ["VR モードで VRChat を起動できませんでした"])
        self.assertEqual(opened, ["steam://launch/438100/vr"])

    def test_launch_first_runs_and_waits(self):
        alvr = self.root / "ALVR Dashboard.exe"
        alvr.write_text("")
        running = set()
        agent = self._agent(launch_first=[str(alvr)], launch_first_wait_sec=0)

        def popen(cmd, cwd=None):
            running.add(Path(cmd[0]).name)

        with mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(running & set(names))), \
                mock.patch.object(host_agent.subprocess, "Popen", side_effect=popen) as p:
            agent.prepare_session()
            agent._launch_first()  # もう動いていれば、二重には起動しない
        p.assert_called_once()
        self.assertIn("ALVR Dashboard.exe", running)

    def test_missing_launch_first_is_reported(self):
        agent = self._agent(launch_first=[str(self.root / "missing" / "ALVR Dashboard.exe")])
        problems = []
        agent.on_problem = problems.append
        agent.prepare_session()
        self.assertEqual(problems, ["先に起動するもの（ALVR Dashboard.exe）が見つかりませんでした"])

    def test_slow_restart_does_not_launch_vrchat_twice(self):
        """起動に時間がかかっても、起動し直したあとから数えるので二重に起動しない。"""
        running = {"VRChat.exe"}
        agent = self._agent(duration_min=0.12, vrchat_check_sec=0.1, vrchat_restart_after_sec=0.1)
        threading.Timer(1.5, running.clear).start()
        calls = []

        def slow_start_vr():
            calls.append(time.monotonic())
            time.sleep(3)

        with mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(running & set(names))), \
                mock.patch.object(agent, "_start_vr", side_effect=slow_start_vr):
            agent.wait_for_session()
        self.assertEqual(len(calls), 1)

    def test_vrchat_is_not_started_after_the_session_ends(self):
        agent, running, opened, _ = self._flow()
        agent._deadline = time.monotonic() - 1
        agent._start_vr()
        self.assertEqual(opened, [])

    # --- 分離: VRChat・SteamVR・ALVR・Virtual Desktop 以外は閉じる ---

    def test_apps_started_from_steam_or_steamvr_are_found(self):
        steam = self.root / "Steam"
        lib = self.root / "Lib"
        common = lib / "steamapps" / "common"
        procs = [
            {"pid": 1, "ppid": 0, "create_time": 101, "name": "steam.exe", "exe": str(steam / "steam.exe")},
            {"pid": 2, "ppid": 1, "create_time": 102, "name": "steamwebhelper.exe", "exe": str(steam / "bin" / "cef" / "steamwebhelper.exe")},
            {"pid": 3, "ppid": 1, "create_time": 103, "name": "VRChat.exe", "exe": str(common / "VRChat" / "VRChat.exe")},
            {"pid": 4, "ppid": 1, "create_time": 104, "name": "chrome.exe", "exe": r"C:\Program Files\Google\Chrome\chrome.exe"},
            {"pid": 5, "ppid": 6, "create_time": 200, "name": "Game.exe", "exe": r"D:\Games\Game.exe"},
            {"pid": 6, "ppid": 0, "create_time": 106, "name": "vrdashboard.exe", "exe": str(common / "SteamVR" / "bin" / "vrdashboard.exe")},
            {"pid": 7, "ppid": 1, "create_time": 107, "name": "VirtualDesktop.Server.exe", "exe": r"C:\Program Files\VD\VirtualDesktop.Server.exe"},
            {"pid": 8, "ppid": 1, "create_time": 108, "name": "ALVR Dashboard.exe", "exe": r"C:\ALVR\ALVR Dashboard.exe"},
            {"pid": 9, "ppid": 0, "create_time": 109, "name": "notepad.exe", "exe": r"C:\Tools\notepad.exe"},  # 貸し手が自分で開いたもの
            {"pid": 10, "ppid": 1, "create_time": 110, "name": "BeatSaber.exe", "exe": str(common / "Beat Saber" / "BeatSaber.exe")},
        ]
        found = host_agent.unexpected_apps([steam, lib], steam, [], procs)
        self.assertEqual(sorted(found), [(4, "chrome.exe"), (5, "Game.exe"), (10, "BeatSaber.exe")])

    def test_unrelated_apps_are_never_closed(self):
        """プロセス番号の使い回しで、Discord・ブラウザ・Orca などを誤って閉じない。"""
        steam = self.root / "Steam"
        procs = [
            # 1 番は、Discord より後にできて番号を使い回した steam.exe (Discord の親ではない)
            {"pid": 1, "ppid": 0, "name": "steam.exe", "exe": str(steam / "steam.exe"), "create_time": 500},
            {"pid": 2, "ppid": 1, "name": "Discord.exe", "exe": "C:/Apps/Discord.exe", "create_time": 100},
            # このアプリ自身・Python (テスト環境のサーバー)・Orca は、親が steam.exe でも閉じない
            {"pid": os.getpid(), "ppid": 1, "name": "x.exe", "exe": "C:/Apps/x.exe", "create_time": 600},
            {"pid": 3, "ppid": 1, "name": "python.exe", "exe": "C:/Py/python.exe", "create_time": 600},
            {"pid": 4, "ppid": 1, "name": "Orca.exe", "exe": "C:/Apps/Orca.exe", "create_time": 600},
            # 貸し出しが始まる前からあったもの
            {"pid": 5, "ppid": 1, "name": "chrome.exe", "exe": "C:/Apps/chrome.exe", "create_time": 550},
            {"pid": 6, "ppid": 1, "name": "Game.exe", "exe": "D:/Game.exe", "create_time": 700},
            {"pid": 7, "ppid": 1, "name": "nocreate.exe", "exe": "D:/n.exe"},  # 作られた時刻が分からない
        ]
        found = host_agent.unexpected_apps([steam], steam, [], procs, started_after=580)
        self.assertEqual(found, [(6, "Game.exe")])

    def test_closed_apps_are_reported_and_stay_reported(self):
        agent, running, opened, logs = self._flow()
        problems = []
        agent.on_problem = problems.append
        with mock.patch.object(host_agent, "steam_root", return_value=self.root), \
                mock.patch.object(host_agent, "other_steam_games", return_value=[]), \
                mock.patch.object(host_agent, "unexpected_apps", return_value=[(99, "chrome.exe")]), \
                mock.patch.object(host_agent.psutil, "Process"), \
                mock.patch.object(agent.steamvr_lock, "is_applied", return_value=True):
            agent._close_other_games()
        self.assertEqual(problems, ["VRChat 以外のゲームやアプリ（chrome.exe）が起動されたので閉じました"])
        running.add("VirtualDesktop.Server.exe")
        agent._check_vrchat()
        self._write_log(logs, self.VR_OK)
        agent._check_vrchat()
        self.assertEqual(len(problems), 1)  # VRChat が VR で動いても、閉じた知らせは消さない

    def test_launch_path_rules(self):
        err = host_agent.launch_path_error
        exe = self.root / "ALVR Dashboard.exe"
        exe.write_text("")
        self.assertIsNone(err(str(exe)))
        self.assertIsNone(err(f'"{exe}"'))
        self.assertIn("空", err('""'))
        self.assertIn("ネットワーク", err(r"\\server\share\b.exe"))
        self.assertIn("ネットワーク", err("//server/share/a.exe"))
        self.assertIn("絶対パス", err("a.exe"))
        self.assertIn("絶対パス", err(r"C:a.exe"))
        self.assertIn(".exe", err(str(self.root / "a.bat"), check_exists=False))
        self.assertIn("見つかりません", err(str(self.root / "none.exe")))
        self.assertIsNone(err(str(self.root / "none.exe"), check_exists=False))

    def test_unsafe_launch_first_is_not_started(self):
        agent = self._agent(launch_first=['""', r"\\server\share\ALVR Dashboard.exe"])
        problems = []
        agent.on_problem = problems.append
        with mock.patch.object(host_agent.subprocess, "Popen") as popen:
            agent.prepare_session()
        popen.assert_not_called()
        self.assertEqual(len(problems), 1)  # 空のものは黙って飛ばし、ネットワークの場所だけ知らせる
        self.assertIn("ネットワーク", problems[0])

    def test_stopped_virtual_desktop_streamer_is_started_again(self):
        exe = self.root / "VirtualDesktop.Streamer.exe"
        exe.write_text("")
        running = {"VirtualDesktop.Streamer.exe"}
        agent = self._agent(duration_min=0.08, vrchat_check_sec=0.1, streamer_path=exe)
        threading.Timer(1.5, lambda: running.clear()).start()  # 確認は 1 秒ごと
        with mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(running & set(names))), \
                mock.patch.object(host_agent.subprocess, "Popen") as popen, \
                self.assertLogs(host_agent.log, level="WARNING") as logs:
            agent.wait_for_session()
        popen.assert_called_once()  # 起動し直したあとは 1 分あける
        self.assertTrue(any("Virtual Desktop が止まっていたので起動し直しました" in line for line in logs.output))
        self.assertIn("Virtual Desktop が止まっていたので起動し直しました", agent.warnings)

    def test_task_manager_is_locked_only_during_the_session(self):
        exe = self.root / "streamer.exe"
        exe.write_text("")
        agent = self._agent(streamer_path=exe, launch_delay_sec=0, vrchat_target=str(self.root / "vrchat.exe"))
        with mock.patch.object(host_agent, "set_task_manager_locked", return_value=[]) as lock, \
                mock.patch.object(host_agent.subprocess, "Popen"):
            agent.start_session()
            lock.assert_called_with(True, False)
            agent.cleanup_session()
            lock.assert_called_with(False, False)

    def test_start_fails_when_streamer_missing(self):
        agent = self._agent(streamer_path=self.root / "missing.exe", launch_delay_sec=0)
        with self.assertRaises(host_agent.AgentError):
            agent.start_session()

    def test_prepare_warns_about_unfinished_previous_session(self):
        agent = self._agent()
        agent.home.mkdir(parents=True)
        agent.state_file.write_text('{"session_id": "old", "status": "running"}')
        with self.assertLogs(host_agent.log, level="WARNING") as logs:
            agent.prepare_session()
        self.assertTrue(any("old" in line for line in logs.output))
        self.assertFalse(self.target.exists())


class FakeClient:
    def __init__(self, jobs, statuses=None):
        self.jobs = list(jobs)
        self.statuses = statuses or {}
        self.started_ids = []
        self.reports = {}
        self.base_url = "http://test"

    def poll(self):
        return self.jobs.pop(0) if self.jobs else {"action": "none"}

    def booking_status(self, booking_id):
        return self.statuses.get(booking_id, "active")

    def booking_info(self, booking_id):
        return {"status": self.booking_status(booking_id), "launch_request": self.launch_requests.get(booking_id, "")}

    launch_requests: dict = {}

    def started(self, booking_id):
        self.started_ids.append(booking_id)

    def finished(self, booking_id, report):
        self.reports[booking_id] = report
        return True

    upload_ok = True
    last_upload_too_large = False
    last_upload_append_supported = True
    last_upload_append_rejected = False

    def send_specs(self, specs):
        self.specs = specs

    def upload_screenshots(self, booking_id, data, count, append=False):
        self.uploads = getattr(self, "uploads", [])
        self.upload_appends = getattr(self, "upload_appends", [])
        self.uploads.append((booking_id, data, count))
        self.upload_appends.append(append)
        if callable(self.upload_ok):
            return self.upload_ok(booking_id, data, count, append)
        return self.upload_ok

    def report_problem(self, booking_id, message):
        self.problems = getattr(self, "problems", [])
        self.problems.append((booking_id, message))


class ServerModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.target = self.root / "LocalLow" / "VRChat" / "VRChat"
        self.target.mkdir(parents=True)
        (self.target / "Cookies").write_text("auth=secret")
        self.exe = self.root / "VirtualDesktop.Streamer.exe"
        self.exe.write_text("")
        patches = [
            mock.patch.object(host_agent, "kill_processes", return_value=[]),
            mock.patch.object(host_agent, "delete_registry_tree", return_value=[]),
            mock.patch.object(host_agent, "is_process_running", return_value=False),
            mock.patch.object(host_agent.subprocess, "Popen"),
            mock.patch.object(host_agent.os, "startfile", create=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.cfg = AgentConfig(duration_min=None, streamer_path=self.exe, launch_delay_sec=0,
                               wipe_targets=[self.target])

    def tearDown(self):
        self.tmp.cleanup()

    def test_start_job_runs_session_and_reports(self):
        client = FakeClient([])
        job = {"action": "start", "booking_id": 7, "remaining_seconds": 1, "borrower_meta_username": "quest_taro"}
        interrupted = host_agent.run_server_job(job, self.cfg, client, self.root / "agent")
        self.assertFalse(interrupted)
        self.assertEqual(client.started_ids, [7])
        report = client.reports[7]
        self.assertTrue(report["clean"])
        self.assertEqual(report["session_id"], "booking-7")
        self.assertEqual(report["end_reason"], "duration_elapsed")
        self.assertTrue(any("quest_taro" in w for w in report["warnings"]))
        self.assertFalse(self.target.exists())
        host_agent.subprocess.Popen.assert_called_once()

    def test_start_failure_is_reported_to_the_booking_page(self):
        client = FakeClient([])
        cfg = replace(self.cfg, streamer_path=self.root / "missing.exe")
        host_agent.run_server_job({"action": "start", "booking_id": 9, "remaining_seconds": 60}, cfg, client,
                                  self.root / "agent")
        self.assertEqual(len(client.problems), 1)
        self.assertEqual(client.problems[0][0], 9)
        self.assertIn("貸し出しを始められませんでした", client.problems[0][1])
        self.assertEqual(client.reports[9]["problem"], client.problems[0][1])

    def test_cancellation_on_server_stops_session(self):
        client = FakeClient([], statuses={8: "cancelled"})
        job = {"action": "start", "booking_id": 8, "remaining_seconds": 600}
        start = time.monotonic()
        host_agent.run_server_job(job, self.cfg, client, self.root / "agent", watch_interval=0.1)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(client.reports[8]["end_reason"], "server_cancelled")

    def test_launch_button_on_the_booking_page_reaches_the_agent(self):
        client = FakeClient([])
        client.launch_requests = {}
        agent = HostAgent(self.cfg, self.root / "agent")
        done = threading.Event()
        watcher = threading.Thread(target=host_agent._watch_cancellation, args=(agent, client, 5, done, 0.05))
        watcher.start()
        time.sleep(0.2)
        self.assertFalse(agent.launch_requested.is_set())
        client.launch_requests = {5: "2026-12-08T11:00:00"}  # 借り手が「VRChat を起動」を押した
        time.sleep(0.2)
        self.assertTrue(agent.launch_requested.is_set())
        agent.launch_requested.clear()
        time.sleep(0.2)
        self.assertFalse(agent.launch_requested.is_set())  # 同じ押し方では二度起動しない
        done.set()
        watcher.join()

    def test_cleanup_job_wipes_and_reports(self):
        client = FakeClient([])
        host_agent.run_server_job({"action": "cleanup", "booking_id": 9}, self.cfg, client, self.root / "agent")
        self.assertFalse(self.target.exists())
        self.assertEqual(client.reports[9]["end_reason"], "server_cleanup")
        self.assertEqual(client.started_ids, [])

    def test_serve_processes_jobs_until_stopped(self):
        stop = threading.Event()
        client = FakeClient([{"action": "cleanup", "booking_id": 1}])
        original_poll = client.poll

        def poll():
            job = original_poll()
            if job["action"] == "none":
                stop.set()
            return job

        client.poll = poll
        code = host_agent.serve(self.cfg, client, self.root / "agent", poll_interval=0.01, stop=stop)
        self.assertEqual(code, 0)
        self.assertIn(1, client.reports)
        # 起動したら、借りる人に見せる PC の性能を送る
        self.assertGreater(client.specs["ram_gb"], 0)

    def test_serve_exits_on_invalid_token(self):
        client = FakeClient([])
        client.poll = mock.Mock(side_effect=host_agent.AuthError("bad"))
        self.assertEqual(host_agent.serve(self.cfg, client, self.root / "agent", poll_interval=0.01), 2)


class ConfigFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text):
        self.path.write_text(text, encoding="utf-8-sig")  # インストーラーは BOM 付きで書く

    def test_config_file_starts_server_mode_on_double_click(self):
        self.write('{"server": "https://geaspec.example", "token": "pcvr_abcdefghij", "vpn_interface": "Tailscale"}')
        with mock.patch.dict(os.environ, {}, clear=True):
            args = host_agent.parse_args(["--config", str(self.path)])
        self.assertFalse(args.needs_setup)
        self.assertEqual(args.server, "https://geaspec.example")
        self.assertEqual(args.token, "pcvr_abcdefghij")
        self.assertEqual(args.vpn_interface, "Tailscale")

    def test_priority_cli_then_env_then_file(self):
        self.write('{"server": "https://file", "token": "pcvr_fromfile1", "streamer": "alvr"}')
        with mock.patch.dict(os.environ, {"PCVR_AGENT_TOKEN": "pcvr_fromenv12"}, clear=True):
            args = host_agent.parse_args(["--config", str(self.path), "--streamer", "vd"])
        self.assertEqual(args.token, "pcvr_fromenv12")
        self.assertEqual(args.streamer, "vd")
        self.assertEqual(args.server, "https://file")

    def test_cleanup_only_does_not_connect_to_server(self):
        self.write('{"server": "https://file", "token": "pcvr_fromfile1"}')
        with mock.patch.dict(os.environ, {}, clear=True):
            args = host_agent.parse_args(["--config", str(self.path), "--cleanup-only"])
        self.assertIsNone(args.server)
        self.assertFalse(args.needs_setup)

    def test_broken_or_wrongly_typed_config_is_ignored(self):
        self.write("{not json")
        with mock.patch("sys.stderr"):
            self.assertEqual(host_agent.load_config_file(self.path), {})
        self.write('{"server": 123, "token": "pcvr_ok_token", "unknown": 1}')
        self.assertEqual(host_agent.load_config_file(self.path), {"token": "pcvr_ok_token"})

    def test_the_old_site_address_moves_to_the_new_one(self):
        """前の版で保存した Tailscale のアドレスは、geaspec.com につなぎ直す (サイトの引っ越し)。"""
        self.write('{"server": "https://lg.tail0f59a0.ts.net/", "token": "pcvr_ok_token"}')
        self.assertEqual(host_agent.load_config_file(self.path)["server"], "https://geaspec.com")
        self.write('{"server": "https://other.example.com", "token": "pcvr_ok_token"}')
        self.assertEqual(host_agent.load_config_file(self.path)["server"], "https://other.example.com")
        self.assertEqual(host_agent.builtin_server(), "https://geaspec.com")

    def test_vrchat_is_launched_by_its_real_steam_id(self):
        # VR モードで起動する (rungameid だとデスクトップのまま起動することがある)
        self.assertEqual(host_agent.DEFAULT_VRCHAT_TARGET, "steam://launch/438100/vr")
        # 0.5.5 までの誤った番号や、0.7.56 までの既定値が設定ファイルに残っていても直す
        for old in ("steam://rungameid/438110", "steam://rungameid/438100"):
            self.write('{"vrchat_target": "%s"}' % old)
            self.assertEqual(host_agent.load_config_file(self.path), {"vrchat_target": "steam://launch/438100/vr"})
        self.write('{"vrchat_target": "C:/Games/VRChat/VRChat.exe"}')
        self.assertEqual(host_agent.load_config_file(self.path), {"vrchat_target": "C:/Games/VRChat/VRChat.exe"})

    def test_launch_first_is_read_from_the_config_file(self):
        alvr = r"C:\\Program Files\\ALVR\\ALVR Dashboard.exe"
        self.write('{"launch_first": ["%s", "", 3], "launch_first_wait_sec": 20}' % alvr)
        config = host_agent.load_config_file(self.path)
        self.assertEqual(config["launch_first"], [r"C:\Program Files\ALVR\ALVR Dashboard.exe"])
        cfg = host_agent.config_from_args(host_agent.parse_args(["--config", str(self.path), "--cleanup-only"]))
        self.assertEqual(cfg.launch_first, [r"C:\Program Files\ALVR\ALVR Dashboard.exe"])
        self.assertEqual(cfg.launch_first_wait_sec, 20)
        self.write('{"launch_first": ["relative.exe", "\\\\server\\a.exe", "C:\\x\\run.bat"]}')
        with mock.patch("sys.stderr"):
            self.assertNotIn("launch_first", host_agent.load_config_file(self.path))
        self.write('{"launch_first": []}')
        self.assertNotIn("launch_first", host_agent.load_config_file(self.path))

    def test_setup_wizard_validates_and_saves(self):
        answers = iter([
            "geaspec.example",            # URL でない → 聞き直し
            "https://geaspec.example/",
            "abc",                        # トークンでない → 聞き直し
            "pcvr_0123456789abcdef",
            "",                           # 既定値: VPN は使わない
        ])
        with mock.patch("builtins.print"):
            ok = host_agent.run_setup_wizard(self.path, input_fn=lambda _: next(answers))
        self.assertTrue(ok)
        saved = host_agent.load_config_file(self.path)
        self.assertEqual(saved, {
            "server": "https://geaspec.example",
            "token": "pcvr_0123456789abcdef",
        })

    def test_setup_wizard_can_skip_vpn_check(self):
        answers = iter(["https://x.example", "pcvr_0123456789abcdef", "-"])
        with mock.patch("builtins.print"):
            host_agent.run_setup_wizard(self.path, input_fn=lambda _: next(answers))
        self.assertNotIn("vpn_interface", host_agent.load_config_file(self.path))


class CloudSyncGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_detects_onedrive_by_env_and_by_folder_name(self):
        onedrive = self.root / "OneDrive"
        with mock.patch.dict(os.environ, {"OneDrive": str(onedrive)}):
            self.assertEqual(host_agent.cloud_sync_root_of(onedrive / "画像" / "VRChat"), "OneDrive")
        with mock.patch.dict(os.environ, {}, clear=True):
            # 実機で見えた形: OneDrive - 長野県立大学\そのほか\画像\VRChat
            target = self.root / "OneDrive - 長野県立大学" / "そのほか" / "画像" / "VRChat"
            self.assertEqual(host_agent.cloud_sync_root_of(target), "OneDrive - 長野県立大学")
            self.assertIsNone(host_agent.cloud_sync_root_of(self.root / "Pictures" / "VRChat"))

    def test_existing_synced_folder_is_kept_and_reported(self):
        synced = self.root / "OneDrive - School" / "Pictures" / "VRChat"
        synced.mkdir(parents=True)
        (synced / "shot.png").write_text("x")
        local = self.root / "LocalLow" / "VRChat" / "VRChat"
        local.mkdir(parents=True)
        missing = self.root / "OneDrive - School" / "Temp" / "VRChat"
        cfg = AgentConfig(duration_min=None, wipe_targets=[synced, local, missing])
        with mock.patch.object(host_agent, "kill_processes", return_value=[]), \
             mock.patch.object(host_agent, "delete_registry_tree", return_value=[]), \
             mock.patch.dict(os.environ, {}, clear=True):
            agent = HostAgent(cfg, home=self.root / "agent")
            agent.cleanup_session()
        self.assertTrue((synced / "shot.png").exists())  # クラウドの写真は消さない
        self.assertFalse(local.exists())                  # ふつうのフォルダは消す
        self.assertEqual(len(agent.errors), 1)            # 存在するクラウド側だけ要確認
        self.assertFalse(agent.build_report()["clean"])


class LendingUserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"
        self.targets = [Path(self.tmp.name) / "LocalLow" / "VRChat" / "VRChat"]

    def tearDown(self):
        self.tmp.cleanup()

    def _confirm(self, answer, user="geaspec"):
        with mock.patch.dict(os.environ, {"USERNAME": user}, clear=True), mock.patch("builtins.print"):
            return host_agent.confirm_lending_user(self.path, self.targets, input_fn=lambda _: answer)

    def test_yes_registers_current_user(self):
        self.assertTrue(self._confirm("yes"))
        config = host_agent.load_config_file(self.path)
        self.assertTrue(host_agent.is_confirmed_lending_user(config, "geaspec"))
        self.assertTrue(host_agent.is_confirmed_lending_user(config, "GEASPEC"))
        self.assertFalse(host_agent.is_confirmed_lending_user(config, "LICHT"))

    def test_anything_but_yes_cancels(self):
        self.assertFalse(self._confirm("y"))
        self.assertFalse(self.path.exists())

    def _ensure(self, interactive, dry_run=False, user="LICHT"):
        args = mock.Mock(config_path=self.path)
        cfg = AgentConfig(duration_min=None, dry_run=dry_run, wipe_targets=self.targets)
        with mock.patch.dict(os.environ, {"USERNAME": user}, clear=True), \
             mock.patch.object(host_agent, "_interactive", return_value=interactive), \
             mock.patch.object(host_agent, "confirm_lending_user", return_value=False) as confirm:
            with self.assertLogs(host_agent.log, level="INFO") as logs:
                host_agent.log.info("start")
                ok = host_agent.ensure_lending_user(args, cfg)
        return ok, confirm, logs.output

    def test_unregistered_user_is_refused_when_not_interactive(self):
        ok, confirm, logs = self._ensure(interactive=False)
        self.assertFalse(ok)
        confirm.assert_not_called()
        self.assertTrue(any("削除を行いません" in line for line in logs))

    def test_unregistered_user_is_asked_when_interactive(self):
        ok, confirm, _ = self._ensure(interactive=True)
        self.assertFalse(ok)
        confirm.assert_called_once()

    def test_dry_run_needs_no_registration(self):
        ok, confirm, _ = self._ensure(interactive=False, dry_run=True)
        self.assertTrue(ok)
        confirm.assert_not_called()

    def test_registered_user_passes_but_other_user_does_not(self):
        host_agent.save_config_file(self.path, {"lending_user": "geaspec"})
        self.assertTrue(self._ensure(interactive=False, user="geaspec")[0])
        self.assertFalse(self._ensure(interactive=False, user="LICHT")[0])


class ScreenshotDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.shots = self.root / "Pictures" / "VRChat"
        (self.shots / "2026-10").mkdir(parents=True)
        (self.shots / "2026-10" / "VRChat_1.png").write_bytes(b"png1")
        (self.shots / "2026-10" / "VRChat_2.jpg").write_bytes(b"jpg2")
        (self.shots / "notes.txt").write_text("not an image")
        patches = [
            mock.patch.object(host_agent, "kill_processes", return_value=[]),
            mock.patch.object(host_agent, "close_processes", return_value=([], False)),
            mock.patch.object(host_agent, "delete_registry_tree", return_value=[]),
            mock.patch.object(host_agent.time, "sleep"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def _agent(self, **kw):
        cfg = AgentConfig(duration_min=None, wipe_targets=[self.shots], screenshot_dir=self.shots, **kw)
        agent = HostAgent(cfg, home=self.root / "agent")
        agent.photos_since = time.time() - 60
        return agent

    def _make_old(self, *names):
        for name in names:
            os.utime(self.shots / "2026-10" / name, (time.time() - 86400,) * 2)

    def _deliver_and_wipe(self, agent):
        client = FakeClient([])
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7)
        agent.cleanup_session()
        return getattr(client, "uploads", [])

    def test_no_photos_sends_nothing(self):
        for f in (self.shots / "2026-10").iterdir():
            f.unlink()
        with self.assertLogs(host_agent.log, "INFO") as logs:
            self.assertEqual(self._deliver_and_wipe(self._agent()), [])
        self.assertTrue(any("送信するスクリーンショットはありません" in m for m in logs.output))

    def test_old_photos_only_are_not_sent_or_deleted(self):
        self._make_old("VRChat_1.png", "VRChat_2.jpg")
        self.assertEqual(self._deliver_and_wipe(self._agent()), [])
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())
        self.assertTrue((self.shots / "2026-10" / "VRChat_2.jpg").exists())

    def test_mix_sends_and_deletes_only_new_photos(self):
        self._make_old("VRChat_1.png")
        uploads = self._deliver_and_wipe(self._agent())
        with zipfile.ZipFile(io.BytesIO(uploads[0][1])) as zf:
            self.assertEqual(zf.namelist(), ["2026-10/VRChat_2.jpg"])
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())
        self.assertFalse((self.shots / "2026-10" / "VRChat_2.jpg").exists())

    def test_file_created_before_session_is_not_sent_even_if_modified(self):
        with mock.patch.object(host_agent, "_file_created_at", return_value=0.0):
            self.assertEqual(self._deliver_and_wipe(self._agent()), [])
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())

    def test_session_never_started_sends_and_deletes_nothing(self):
        agent = self._agent()
        agent.photos_since = None
        self.assertEqual(self._deliver_and_wipe(agent), [])
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())

    def test_cleanup_after_crash_uses_saved_window(self):
        self._make_old("VRChat_1.png")
        first = self._agent()
        first.session_id = "booking-7"
        first._write_state("running")
        later = self._agent()
        later.session_id, later.photos_since = "booking-7", None
        self.assertEqual(self._deliver_and_wipe(later)[0][2], 1)
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())

    def test_photos_after_session_end_are_not_collected(self):
        batches, _ = host_agent.collect_screenshot_batches(self.shots, time.time() - 600, time.time() - 300)
        self.assertEqual(batches, [])

    def test_splits_into_multiple_batches_within_zip_limit(self):
        # 各ファイル約 200 バイト + zip ヘッダ約 120 バイト = 約 320 バイト/枚
        for i in range(1, 5):
            (self.shots / "2026-10" / f"VRChat_part_{i}.png").write_bytes(bytes([i]) * 200)
        max_bytes = 500
        batches, warnings = host_agent.collect_screenshot_batches(self.shots, 0, max_bytes=max_bytes)
        self.assertGreaterEqual(len(batches), 3)
        self.assertEqual(warnings, [])
        all_files = {}
        for data, count in batches:
            self.assertLessEqual(len(data), max_bytes)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                self.assertEqual(len(zf.namelist()), count)
                for name in zf.namelist():
                    all_files[name] = zf.read(name)
        expected = {
            "2026-10/VRChat_1.png": b"png1",
            "2026-10/VRChat_2.jpg": b"jpg2",
            "2026-10/VRChat_part_1.png": bytes([1]) * 200,
            "2026-10/VRChat_part_2.png": bytes([2]) * 200,
            "2026-10/VRChat_part_3.png": bytes([3]) * 200,
            "2026-10/VRChat_part_4.png": bytes([4]) * 200,
        }
        self.assertEqual(all_files, expected)

    def test_deliver_uploads_split_batches_with_append_flag(self):
        for i in range(1, 4):
            (self.shots / "2026-10" / f"VRChat_p{i}.png").write_bytes(bytes([i]) * 300)
        agent = self._agent()
        client = FakeClient([])
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7, max_bytes=550)
        agent.cleanup_session()
        self.assertGreaterEqual(len(client.uploads), 3)
        self.assertEqual(client.upload_appends[0], False)
        self.assertTrue(all(client.upload_appends[1:]))
        sent_names = set()
        for booking_id, data, count in client.uploads:
            self.assertEqual(booking_id, 7)
            self.assertLessEqual(len(data), 550)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                self.assertEqual(len(zf.namelist()), count)
                sent_names.update(zf.namelist())
        self.assertEqual(
            sent_names,
            {
                "2026-10/VRChat_1.png",
                "2026-10/VRChat_2.jpg",
                "2026-10/VRChat_p1.png",
                "2026-10/VRChat_p2.png",
                "2026-10/VRChat_p3.png",
            },
        )
        # 送信後は今回の写真をすべて PC から消す
        for name in ("VRChat_1.png", "VRChat_2.jpg", "VRChat_p1.png", "VRChat_p2.png", "VRChat_p3.png"):
            self.assertFalse((self.shots / "2026-10" / name).exists())

    def test_single_oversized_real_png_is_recompressed_and_avoids_case_insensitive_collision(self):
        from PIL import Image

        # 圧縮されていないランダム風 PNG (> 40 KB) と、大文字拡張子違いの同名 .JPG を同時に置く
        big_png = self.shots / "2026-10" / "VRChat_big.PNG"
        same_jpg = self.shots / "2026-10" / "VRChat_big.JPG"
        same_jpg.write_bytes(b"existing-jpg")
        rng_pixels = bytes((i * 73 + (i // 3) * 19) % 256 for i in range(256 * 256 * 3))
        Image.frombytes("RGB", (256, 256), rng_pixels).save(big_png, format="PNG", compress_level=0)
        self.assertGreater(big_png.stat().st_size, 150_000)

        max_bytes = 40_000
        batches, warnings = host_agent.collect_screenshot_batches(self.shots, 0, max_bytes=max_bytes)
        self.assertTrue(batches)
        self.assertTrue(any("画質を調整して再圧縮" in w for w in warnings))
        all_names = []
        for data, _ in batches:
            self.assertLessEqual(len(data), max_bytes)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                all_names.extend(zf.namelist())
        # 既存の VRChat_big.JPG と大文字小文字無視でも衝突せず _compressed.jpg として両方届く
        self.assertIn("2026-10/VRChat_big.JPG", all_names)
        self.assertIn("2026-10/VRChat_big_compressed.jpg", all_names)
        self.assertIn("2026-10/VRChat_1.png", all_names)

        # 送信成功後は再圧縮元の PNG も PC から削除される
        agent = self._agent()
        client = FakeClient([])
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7, max_bytes=max_bytes)
        agent.cleanup_session()
        self.assertFalse(big_png.exists())
        self.assertFalse(same_jpg.exists())

    def test_single_oversized_noisy_png_triggers_resolution_downscale_fallback(self):
        import random
        from PIL import Image

        # 強いランダムノイズ画像で、品質 65 の元解像度 JPEG でも上限を超えるようにする
        rng = random.Random(42)
        noisy_png = self.shots / "2026-10" / "VRChat_noisy.png"
        noise = bytes(rng.getrandbits(8) for _ in range(320 * 320 * 3))
        Image.frombytes("RGB", (320, 320), noise).save(noisy_png, format="PNG", compress_level=0)

        # 元解像度 quality=65 の JPEG サイズより小さい max_bytes を選ぶ
        with Image.open(noisy_png) as img:
            probe = io.BytesIO()
            img.save(probe, format="JPEG", quality=65, optimize=True)
            q65_size = len(probe.getvalue())
        max_bytes = max(4_000, q65_size // 2)

        batches, warnings = host_agent.collect_screenshot_batches(self.shots, 0, max_bytes=max_bytes)
        self.assertTrue(any("解像度を縮小して再圧縮" in w for w in warnings))
        extracted = {}
        for data, _ in batches:
            self.assertLessEqual(len(data), max_bytes)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for n in zf.namelist():
                    extracted[n] = zf.read(n)
        self.assertIn("2026-10/VRChat_noisy.jpg", extracted)
        with Image.open(io.BytesIO(extracted["2026-10/VRChat_noisy.jpg"])) as out_img:
            self.assertLess(out_img.size[0], 320)
            self.assertLess(out_img.size[1], 320)

    def test_single_oversized_transparent_png_is_recompressed_as_webp(self):
        from PIL import Image

        alpha_png = self.shots / "2026-10" / "VRChat_alpha.png"
        rgba = bytes(
            c
            for y in range(200) for x in range(200)
            for c in (x % 256, y % 256, (x + y) % 256, 128 if (x + y) % 2 == 0 else 255)
        )
        Image.frombytes("RGBA", (200, 200), rgba).save(
            alpha_png, format="PNG", compress_level=0
        )
        self.assertGreater(alpha_png.stat().st_size, 100_000)

        max_bytes = 30_000
        batches, warnings = host_agent.collect_screenshot_batches(self.shots, 0, max_bytes=max_bytes)
        self.assertTrue(any("再圧縮" in w for w in warnings))
        all_entries = {}
        for data, _ in batches:
            self.assertLessEqual(len(data), max_bytes)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for n in zf.namelist():
                    all_entries[n] = zf.read(n)
        self.assertIn("2026-10/VRChat_alpha.webp", all_entries)
        with Image.open(io.BytesIO(all_entries["2026-10/VRChat_alpha.webp"])) as out_img:
            self.assertEqual(out_img.mode, "RGBA")

    def test_single_uncompressible_oversized_file_is_skipped_and_kept_on_disk(self):
        # 画像として開けない上限超過ファイルはスキップして PC に残し、他の送れた写真だけ削除する
        corrupt = self.shots / "2026-10" / "VRChat_corrupt.png"
        corrupt.write_bytes(b"x" * 500)
        batches, warnings = host_agent.collect_screenshot_batches(self.shots, 0, max_bytes=350)
        self.assertEqual(len(warnings), 1)
        self.assertIn("送信しませんでした", warnings[0])
        sent = []
        for data, _ in batches:
            self.assertLessEqual(len(data), 350)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                sent.extend(zf.namelist())
        self.assertEqual(sorted(sent), ["2026-10/VRChat_1.png", "2026-10/VRChat_2.jpg"])

        # 実際の deliver + wipe では送れた 2 枚だけ削除され、スキップした corrupt は残る
        agent = self._agent()
        client = FakeClient([])
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7, max_bytes=350)
        agent.cleanup_session()
        self.assertFalse((self.shots / "2026-10" / "VRChat_1.png").exists())
        self.assertFalse((self.shots / "2026-10" / "VRChat_2.jpg").exists())
        self.assertTrue(corrupt.exists())

        # 上限が zip 最小サイズすら下回るときは空を返す
        empty_batches, empty_warnings = host_agent.collect_screenshot_batches(self.shots, 0, max_bytes=50)
        self.assertEqual(empty_batches, [])
        self.assertEqual(len(empty_warnings), 1)

    def test_413_is_not_retried_and_only_upload_treats_413_as_too_large(self):
        client = host_agent.ServerClient("https://example.invalid", "t")
        error = urllib.error.HTTPError("u", 413, "too large", {}, None)
        with mock.patch.object(host_agent.urllib.request, "urlopen", side_effect=error) as urlopen:
            self.assertFalse(client.upload_screenshots(7, b"zip", 1, append=True))
        self.assertEqual(urlopen.call_count, 1)
        self.assertTrue(client.last_upload_too_large)
        req = urlopen.call_args[0][0]
        self.assertTrue(req.full_url.endswith("/api/agent/bookings/7/screenshots?count=1&append=1"))

        # finished() など他の API は 413 を成功扱いしない
        with mock.patch.object(host_agent.urllib.request, "urlopen", side_effect=error):
            self.assertFalse(client.finished(7, {"clean": True}))

    def test_413_stops_remaining_batches_and_deletes_only_sent_photos(self):
        for i in range(1, 4):
            (self.shots / "2026-10" / f"VRChat_p{i}.png").write_bytes(bytes([i]) * 300)
        agent = self._agent()
        client = FakeClient([])
        sent_names: set[str] = set()

        def fail_on_second(booking_id, data, count, append):
            if append:
                client.last_upload_too_large = True
                return False
            client.last_upload_too_large = False
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                sent_names.update(zf.namelist())
            return True

        client.upload_ok = fail_on_second
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7, max_bytes=550)
        agent.cleanup_session()
        # 2 回目で 413 になったので 3 回目以降は送らない
        self.assertEqual(len(client.uploads), 2)
        self.assertTrue(any("サーバーの容量上限" in w and "PC に残しています" in w for w in agent.warnings))
        # 1 回目で送れた写真だけ削除され、413 以降で送れなかった写真は PC に残る
        all_names = {
            "2026-10/VRChat_1.png",
            "2026-10/VRChat_2.jpg",
            "2026-10/VRChat_p1.png",
            "2026-10/VRChat_p2.png",
            "2026-10/VRChat_p3.png",
        }
        unsent_names = all_names - sent_names
        self.assertTrue(sent_names)
        self.assertTrue(unsent_names)
        for rel in sent_names:
            self.assertFalse((self.shots / rel).exists(), f"sent photo should be deleted: {rel}")
        for rel in unsent_names:
            self.assertTrue((self.shots / rel).exists(), f"unsent photo should be kept: {rel}")

    def test_transient_failure_still_attempts_subsequent_batches_and_deletes_only_sent(self):
        for i in range(1, 3):
            (self.shots / "2026-10" / f"VRChat_p{i}.png").write_bytes(bytes([i]) * 300)
        agent = self._agent()
        client = FakeClient([])
        sent_names: set[str] = set()
        failed_names: set[str] = set()

        def fail_first_only(bid, data, count, append):
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
            if not append:
                failed_names.update(names)
                return False
            sent_names.update(names)
            return True

        client.upload_ok = fail_first_only
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7, max_bytes=550)
        agent.cleanup_session()
        self.assertGreaterEqual(len(client.uploads), 2)
        self.assertEqual(client.upload_appends[0], False)
        self.assertTrue(all(client.upload_appends[1:]))
        self.assertTrue(any("送信済み" in w and "PC に残しています" in w for w in agent.warnings))
        # 成功した 2 回目以降のバッチだけ削除され、1 回目の失敗バッチは PC に残る
        for rel in sent_names:
            self.assertFalse((self.shots / rel).exists())
        for rel in failed_names:
            self.assertTrue((self.shots / rel).exists())

    def test_dry_run_does_not_claim_sent_in_warnings(self):
        from PIL import Image

        big_png = self.shots / "2026-10" / "VRChat_big.png"
        pixels = bytes((i * 73) % 256 for i in range(256 * 256 * 3))
        Image.frombytes("RGB", (256, 256), pixels).save(big_png, format="PNG", compress_level=0)
        agent = self._agent(dry_run=True)
        client = FakeClient([])
        host_agent.deliver_screenshots(agent, client, 7, max_bytes=40_000)
        self.assertFalse(hasattr(client, "uploads"))
        self.assertFalse(any("送信しました" in w for w in agent.warnings))

    def test_collect_zips_only_images(self):
        batches, warnings = host_agent.collect_screenshot_batches(self.shots, 0)
        self.assertEqual(len(batches), 1)
        data, count = batches[0]
        self.assertEqual(count, 2)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["2026-10/VRChat_1.png", "2026-10/VRChat_2.jpg"])
        self.assertEqual(warnings, [])

    def test_photos_are_sent_then_deleted(self):
        agent = self._agent()
        client = FakeClient([])
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7)
        agent.cleanup_session()
        self.assertEqual(client.uploads[0][0], 7)
        self.assertEqual(client.uploads[0][2], 2)
        self.assertFalse((self.shots / "2026-10" / "VRChat_1.png").exists())  # 送信のあと PC からは消える

    def test_failed_upload_keeps_unsent_photos_and_warns(self):
        agent = self._agent()
        client = FakeClient([])
        client.upload_ok = False
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7)
        agent.cleanup_session()
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())
        self.assertTrue((self.shots / "2026-10" / "VRChat_2.jpg").exists())
        self.assertTrue(any("送信できませんでした" in w and "PC に残しています" in w for w in agent.warnings))

    def test_crash_in_delivery_keeps_unsent_photos_and_still_wipes_other_targets(self):
        cache_dir = self.root / "LocalLow" / "VRChat" / "VRChat"
        cache_dir.mkdir(parents=True)
        (cache_dir / "Cookies").write_text("secret")
        agent = self._agent()
        agent.cfg.wipe_targets = [self.shots, cache_dir]
        agent.before_wipe = mock.Mock(side_effect=RuntimeError("boom"))
        agent.cleanup_session()
        # 未送信の写真は消さないが、VRChat のキャッシュ等ほかの削除対象は必ず消す
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())
        self.assertFalse(cache_dir.exists())

    def test_keep_screenshots_skips_upload(self):
        agent = self._agent(keep_screenshots=True)
        client = FakeClient([])
        host_agent.deliver_screenshots(agent, client, 7)
        self.assertFalse(hasattr(client, "uploads"))

    def test_old_server_without_append_supported_stops_before_second_batch_and_keeps_all_photos(self):
        for i in range(1, 4):
            (self.shots / "2026-10" / f"VRChat_p{i}.png").write_bytes(bytes([i]) * 300)

        class FakeResp:
            def __init__(self, body: bytes):
                self._body = body

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        # 古いサーバー役: append=1 を知らず {"ok": true, "count": N} のみ返す (append_supported なし)
        urls: list[str] = []

        def old_server_urlopen(req, timeout=None):
            urls.append(req.full_url)
            return FakeResp(b'{"ok": true, "count": 2}')

        client = host_agent.ServerClient("https://example.invalid", "t")
        agent = self._agent()
        with mock.patch.object(host_agent.urllib.request, "urlopen", side_effect=old_server_urlopen):
            agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7, max_bytes=550)
            agent.cleanup_session()

        # 2 回目を送って 1 回目を上書きする前に、1 回目の応答だけで停止する
        self.assertEqual(len(urls), 1)
        self.assertNotIn("append=1", urls[0])
        self.assertTrue(any("分割送信に対応していない" in w for w in agent.warnings))
        # 1 回目分も含め、どの回の写真も PC から消さず未送信記録へ残す
        for name in ("VRChat_1.png", "VRChat_2.jpg", "VRChat_p1.png", "VRChat_p2.png", "VRChat_p3.png"):
            self.assertTrue((self.shots / "2026-10" / name).exists(), f"should keep {name}")
        summary = host_agent.unsent_photos_summary(agent.home)
        self.assertEqual(summary["count"], 5)

    def test_old_server_rejects_direct_append_upload(self):
        class FakeResp:
            def read(self):
                return b'{"ok": true, "count": 1}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        client = host_agent.ServerClient("https://example.invalid", "t")
        with mock.patch.object(host_agent.urllib.request, "urlopen", return_value=FakeResp()):
            self.assertFalse(client.upload_screenshots(7, b"zip", 1, append=True))
        self.assertTrue(client.last_upload_append_rejected)

    def test_failed_finished_is_persisted_and_flushed_after_restart_and_emergency(self):
        home = self.root / "agent_home"
        failing_client = FakeClient([])
        failing_client.base_url = "https://example.invalid"
        failing_client.finished = mock.Mock(return_value=False)
        report = {"session_id": "booking-9", "clean": True, "end_reason": "lender_emergency_stop"}
        self.assertFalse(host_agent.send_or_queue_finished(failing_client, home, 9, report))
        self.assertTrue((home / host_agent.PENDING_FINISHED_FILE).exists())

        # 再起動後 (serve 起動時) にサーバーが復旧していれば poll() のあとに 1 回だけ自動で届く
        stop = threading.Event()
        events: list[str] = []
        delivered: list[tuple[int, dict]] = []

        class RecoveredClient:
            base_url = "https://example.invalid"

            def poll(self):
                events.append("poll")
                stop.set()
                return {"action": "none"}

            def send_specs(self, specs):
                pass

            def finished(self, booking_id, rep):
                events.append("finished")
                delivered.append((booking_id, rep))
                return True

        cfg = AgentConfig(duration_min=None, dry_run=True)
        with mock.patch.object(host_agent, "install_console_handler"), \
             mock.patch.object(host_agent, "recover_lockdown", return_value=[]):
            host_agent.serve(cfg, RecoveredClient(), home, poll_interval=0.01, stop=stop)

        self.assertEqual(delivered, [(9, report)])
        self.assertEqual(events, ["poll", "finished"])
        self.assertFalse((home / host_agent.PENDING_FINISHED_FILE).exists())

    def test_pending_finished_matches_server_url_drops_urlless_and_stores_no_token(self):
        home = self.root / "agent_pending_url"
        secret_token = "pcvr_super_secret_token_999"
        prod_client = host_agent.ServerClient("https://prod.example/", secret_token)
        report = {"session_id": "booking-3", "clean": True}

        with mock.patch.object(host_agent.urllib.request, "urlopen", side_effect=urllib.error.URLError("offline")):
            self.assertFalse(host_agent.send_or_queue_finished(prod_client, home, 3, report))

        raw_text = (home / host_agent.PENDING_FINISHED_FILE).read_text(encoding="utf-8")
        self.assertNotIn(secret_token, raw_text)
        entries = host_agent.load_pending_finished(home)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["server_url"], "https://prod.example")

        # URL のない古い形式の記録も混ぜる
        entries.append({"booking_id": 1, "report": {"old": True}, "saved_at": time.time()})
        (home / host_agent.PENDING_FINISHED_FILE).write_text(host_agent.json.dumps(entries), encoding="utf-8")

        # 別サーバーへ接続している間は 1 件も送らず、URL なしの古い記録は誤送信防止のため破棄する
        staging_client = host_agent.ServerClient("https://staging.example", "pcvr_other")
        with mock.patch.object(host_agent.urllib.request, "urlopen") as urlopen:
            self.assertEqual(host_agent.flush_pending_finished(staging_client, home), 0)
        urlopen.assert_not_called()
        remaining = host_agent.load_pending_finished(home)
        self.assertEqual([(e["booking_id"], e["server_url"]) for e in remaining], [(3, "https://prod.example")])

        # 同じサーバー (大文字・末尾スラッシュ違い) に戻したら届く
        class FakeResp:
            def read(self):
                return b'{"ok": true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        prod_again = host_agent.ServerClient("https://PROD.EXAMPLE/", secret_token)
        with mock.patch.object(host_agent.urllib.request, "urlopen", return_value=FakeResp()) as urlopen:
            self.assertEqual(host_agent.flush_pending_finished(prod_again, home), 1)
        self.assertEqual(urlopen.call_count, 1)
        self.assertFalse((home / host_agent.PENDING_FINISHED_FILE).exists())

    def test_pending_finished_drops_permanent_4xx_backs_off_5xx_and_expires_after_7_days(self):
        home = self.root / "agent_pending_retry"
        client = host_agent.ServerClient("https://prod.example", "pcvr_tok")
        base_now = 1_700_000_000.0

        # send_or_queue_finished は回復しない 4xx (409 等) をキューに入れない
        err409 = urllib.error.HTTPError("u", 409, "conflict", {}, None)
        with mock.patch.object(host_agent.urllib.request, "urlopen", side_effect=err409) as urlopen:
            self.assertFalse(host_agent.send_or_queue_finished(client, home, 10, {"clean": True}))
        self.assertEqual(urlopen.call_count, 1)
        self.assertFalse((home / host_agent.PENDING_FINISHED_FILE).exists())

        # キューに入っている記録が 400 / 403 / 422 になったら破棄される
        for code, bid in ((400, 11), (403, 12), (422, 13)):
            host_agent.save_pending_finished(home, bid, {"clean": True}, "https://prod.example", now=base_now)
            err = urllib.error.HTTPError("u", code, "client error", {}, None)
            with mock.patch.object(host_agent.urllib.request, "urlopen", side_effect=err):
                self.assertEqual(host_agent.flush_pending_finished(client, home, now=base_now), 0)
            self.assertEqual(host_agent.load_pending_finished(home), [])

        # 503 は指数バックオフで間隔を延ばし、待機中は送信せず、7 日で期限切れ破棄される
        host_agent.save_pending_finished(home, 20, {"clean": True}, "https://prod.example", now=base_now)
        err503 = urllib.error.HTTPError("u", 503, "busy", {}, None)
        with mock.patch.object(host_agent.urllib.request, "urlopen", side_effect=err503) as urlopen:
            self.assertEqual(host_agent.flush_pending_finished(client, home, now=base_now), 0)
            self.assertEqual(urlopen.call_count, 1)
            # 10 秒後はバックオフ (30 秒) 内なので送らない
            self.assertEqual(host_agent.flush_pending_finished(client, home, now=base_now + 10), 0)
            self.assertEqual(urlopen.call_count, 1)
            # 31 秒後に 2 回目を試み、次は 60 秒待つ
            self.assertEqual(host_agent.flush_pending_finished(client, home, now=base_now + 31), 0)
            self.assertEqual(urlopen.call_count, 2)
            self.assertEqual(host_agent.flush_pending_finished(client, home, now=base_now + 80), 0)
            self.assertEqual(urlopen.call_count, 2)
            # 7 日過ぎたら送らずに破棄する
            self.assertEqual(host_agent.flush_pending_finished(client, home, now=base_now + 7 * 86400 + 1), 0)
            self.assertEqual(urlopen.call_count, 2)
        self.assertFalse((home / host_agent.PENDING_FINISHED_FILE).exists())

    def test_serve_does_not_delay_poll_or_flush_when_offline(self):
        home = self.root / "agent_poll_order"
        host_agent.save_pending_finished(home, 30, {"clean": True}, "https://example.invalid")
        stop = threading.Event()
        calls: list[str] = []

        class OfflineClient:
            base_url = "https://example.invalid"

            def poll(self):
                calls.append("poll")
                stop.set()
                return None  # サーバー未達

            def finished(self, booking_id, rep):
                calls.append("finished")
                return False

        cfg = AgentConfig(duration_min=None, dry_run=True)
        with mock.patch.object(host_agent, "install_console_handler"), \
             mock.patch.object(host_agent, "recover_lockdown", return_value=[]):
            host_agent.serve(cfg, OfflineClient(), home, poll_interval=0.01, stop=stop)

        # オフライン時は poll() だけ行い、タイムアウトする finished 再送で遅延させない
        self.assertEqual(calls, ["poll"])

    def test_unsent_photos_do_not_mix_into_next_session_and_expire_after_7_days_safely(self):
        lender_photo = self.shots / "2026-10" / "VRChat_lender.png"
        lender_photo.write_bytes(b"lender-own-photo")
        self._make_old("VRChat_lender.png")

        # セッション 1: 送信失敗で VRChat_1.png, VRChat_2.jpg が残り記録される
        agent1 = self._agent()
        agent1.session_id = "booking-1"
        client1 = FakeClient([])
        client1.upload_ok = False
        agent1.before_wipe = lambda: host_agent.deliver_screenshots(agent1, client1, 1)
        agent1.cleanup_session()
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())
        self.assertTrue((self.shots / "2026-10" / "VRChat_2.jpg").exists())
        self.assertTrue(lender_photo.exists())
        self.assertEqual(host_agent.unsent_photos_summary(agent1.home)["count"], 2)

        # セッション 2: 新しく撮った 1 枚だけが送られ、セッション 1 の残りや貸し手の写真は混ざらない
        session2_start = time.time() + 10.0
        s2_photo = self.shots / "2026-10" / "VRChat_s2.png"
        s2_photo.write_bytes(b"session2")
        os.utime(s2_photo, (session2_start + 5, session2_start + 5))
        agent2 = self._agent()
        agent2.session_id = "booking-2"
        agent2.photos_since = session2_start
        client2 = FakeClient([])
        real_created = host_agent._file_created_at
        with mock.patch.object(
            host_agent,
            "_file_created_at",
            side_effect=lambda st: st.st_mtime if st.st_size == len(b"session2") else real_created(st),
        ):
            agent2.before_wipe = lambda: host_agent.deliver_screenshots(agent2, client2, 2)
            agent2.cleanup_session()
        with zipfile.ZipFile(io.BytesIO(client2.uploads[0][1])) as zf:
            self.assertEqual(zf.namelist(), ["2026-10/VRChat_s2.png"])
        self.assertFalse(s2_photo.exists())
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())

        # 6 日後はまだ消えない
        now_ts = time.time()
        self.assertEqual(host_agent.purge_expired_unsent_photos(agent1.home, now=now_ts + 6 * 86400), 0)
        self.assertTrue((self.shots / "2026-10" / "VRChat_1.png").exists())

        # 7 日後にセッション 1 の未送信写真だけ消え、貸し手自身の写真は絶対に消えない
        self.assertEqual(host_agent.purge_expired_unsent_photos(agent1.home, now=now_ts + 7 * 86400 + 10), 2)
        self.assertFalse((self.shots / "2026-10" / "VRChat_1.png").exists())
        self.assertFalse((self.shots / "2026-10" / "VRChat_2.jpg").exists())
        self.assertTrue(lender_photo.exists())
        self.assertEqual(host_agent.unsent_photos_summary(agent1.home)["count"], 0)

    def test_unsent_photo_modified_or_replaced_is_never_deleted_on_expiry(self):
        # 迷う写真 (同じパスだがサイズや更新時刻が変わったファイル) は絶対に消さない
        target = self.shots / "2026-10" / "VRChat_1.png"
        home = self.root / "agent_safe_purge"
        now_ts = time.time()
        self.assertEqual(host_agent.record_unsent_photos(home, [target], "booking-10", now=now_ts), 1)
        # 貸し手が同じパスへ別の写真を保存した想定
        target.write_bytes(b"replaced-by-lender-photo")
        self.assertEqual(host_agent.purge_expired_unsent_photos(home, now=now_ts + 8 * 86400), 0)
        self.assertTrue(target.exists())

    def test_started_retries_on_transient_failure(self):
        class FakeResp:
            def read(self):
                return b'{"ok": true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        client = host_agent.ServerClient("https://example.invalid", "t")
        side_effects = [urllib.error.URLError("temp1"), urllib.error.URLError("temp2"), FakeResp()]
        with mock.patch.object(host_agent.urllib.request, "urlopen", side_effect=side_effects) as urlopen:
            self.assertTrue(client.started(7))
        self.assertEqual(urlopen.call_count, 3)


class CliTest(unittest.TestCase):
    def test_no_mode_and_no_config_needs_setup(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=True):
            args = host_agent.parse_args(["--config", str(Path(tmp) / "none.json")])
        self.assertTrue(args.needs_setup)

    def test_main_without_config_is_not_stuck_when_not_interactive(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(host_agent, "_interactive", return_value=False), mock.patch("sys.stderr"):
            self.assertEqual(host_agent.main(["--config", str(Path(tmp) / "none.json")]), 2)

    def test_rejects_non_positive_duration(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            host_agent.parse_args(["--duration", "0"])

    def test_streamer_path_follows_streamer_choice(self):
        with mock.patch.dict(os.environ, {"ALVR_PATH": r"D:\ALVR\ALVR Dashboard.exe"}):
            alvr = host_agent.config_from_args(host_agent.parse_args(["--duration", "30", "--streamer", "alvr"]))
            vd = host_agent.config_from_args(host_agent.parse_args(["--duration", "30"]))
        self.assertEqual(str(alvr.streamer_path), r"D:\ALVR\ALVR Dashboard.exe")
        self.assertEqual(str(vd.streamer_path), host_agent.DEFAULT_VD_PATH)

    def test_server_mode_requires_token(self):
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"), mock.patch.dict(os.environ, {}, clear=True):
            host_agent.parse_args(["--server", "https://example.com"])

    def test_dry_run_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp, "USERPROFILE": tmp, "TEMP": tmp}), \
             mock.patch.object(host_agent, "kill_processes", return_value=[]):
            code = host_agent.main(["--duration", "0.005", "--dry-run", "--launch-delay", "0"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()


class AIWorkerTest(unittest.TestCase):
    """Geaspec AI の試作: Ollama が動いていれば、サイトの質問に答えて返す。"""

    def test_answers_one_job_with_ollama(self):
        import threading
        stop = threading.Event()
        sent = {}

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def ai_next(self, model):
                self.calls += 1
                if self.calls == 1:
                    return {"job": {"id": 7, "messages": [{"role": "user", "content": "hi"}]}}
                stop.set()
                return {"job": None}

            def ai_result(self, job_id, answer="", error=""):
                sent.update(job_id=job_id, answer=answer, error=error)

        with mock.patch.object(host_agent, "ollama_model", return_value="llama3.2"), \
             mock.patch.object(host_agent, "ollama_chat", return_value="hello") as chat:
            host_agent.ai_worker(FakeClient(), stop, interval=0)
        chat.assert_called_once_with("llama3.2", [{"role": "user", "content": "hi"}])
        self.assertEqual(sent, {"job_id": 7, "answer": "hello", "error": ""})

    def test_waits_when_ollama_is_not_running(self):
        import threading
        stop = threading.Event()
        client = mock.Mock()
        with mock.patch.object(host_agent, "ollama_model", side_effect=lambda *_: stop.set()):
            host_agent.ai_worker(client, stop)
        client.ai_next.assert_not_called()


class AIWorkerDuringVRTest(unittest.TestCase):
    def test_does_not_take_ai_jobs_during_a_vr_session(self):
        import threading
        stop = threading.Event()
        client = mock.Mock()
        waits = []

        def fake_wait(sec):
            waits.append(sec)
            stop.set()
            return True

        stop.wait = fake_wait
        with mock.patch.object(host_agent, "ollama_model", return_value="qwen2.5"), \
             mock.patch.object(host_agent.STATUS, "state", "session"):
            host_agent.ai_worker(client, stop)
        client.ai_next.assert_not_called()
        self.assertEqual(waits, [5])


class AIShareOptInTest(unittest.TestCase):
    """貸す人が設定で選ぶまで、この PC の AI は貸さない。"""

    def _serve_once(self, share):
        import threading
        stop = threading.Event()
        cfg = AgentConfig(None, dry_run=True, ai_share=share)
        client = mock.Mock()
        client.poll.side_effect = lambda: stop.set() or {"action": "none"}
        with mock.patch.object(host_agent, "ai_worker") as worker, \
             mock.patch.object(host_agent, "detect_specs", return_value={}):
            host_agent.serve(cfg, client, Path(tempfile.mkdtemp()), 0.01, stop)
        return worker

    def test_off_by_default(self):
        self.assertFalse(AgentConfig(None).ai_share)
        self._serve_once(False).assert_not_called()

    def test_runs_when_lender_opts_in(self):
        self._serve_once(True).assert_called_once()


class VpnIsOptionalTest(unittest.TestCase):
    """設定に Tailscale が残っていて、つながっていなくても、貸し出しは止めない。"""

    def test_missing_vpn_only_warns(self):
        agent = HostAgent(AgentConfig(None, dry_run=True, vpn_interface="Tailscale"), Path(tempfile.mkdtemp()))
        with mock.patch.object(host_agent, "is_interface_up", return_value=False):
            self.assertTrue(agent.check_vpn())
        self.assertTrue(any("Tailscale" in w for w in agent.warnings))


class VdAuthorizationPolicyTest(unittest.TestCase):
    """Virtual Desktop の設定ファイルやレジストリを書き換えないことを確認する。"""

    def test_authorize_borrower_only_logs_and_checks_vd_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            ready_agent = HostAgent(
                AgentConfig(1, dry_run=True, borrower_meta_username="alice_vr", vd_ready=True),
                Path(tmp),
            )
            ready_agent._authorize_borrower()
            self.assertEqual(ready_agent.warnings, [])

            unready_agent = HostAgent(
                AgentConfig(1, dry_run=True, borrower_meta_username="bob_vr", vd_ready=False),
                Path(tmp),
            )
            unready_agent._authorize_borrower()
            self.assertTrue(any("bob_vr" in w for w in unready_agent.warnings))

    def test_server_client_mark_vd_ready_posts_expected_endpoint(self):
        client = host_agent.ServerClient("https://example.test", "pcvr_secret")
        with mock.patch.object(client, "_request", return_value={"ok": True, "vd_ready": True}) as req:
            resp = client.mark_vd_ready(12, ready=True)
        self.assertEqual(resp, {"ok": True, "vd_ready": True})
        req.assert_called_once_with(
            "POST",
            "/api/agent/bookings/12/vd-ready",
            {"ready": True},
            error_body=True,
        )
