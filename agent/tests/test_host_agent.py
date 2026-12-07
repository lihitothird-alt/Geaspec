import io
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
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

    def test_vrchat_is_started_again_when_the_borrower_closes_it(self):
        agent = self._agent(duration_min=0.1, vrchat_check_sec=0.1, vrchat_restart_after_sec=0.3)
        running = iter([True, True] + [False] * 1000)
        with mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: next(running)), \
                mock.patch.object(agent, "_launch_vrchat") as launch:
            agent.wait_for_session()
        launch.assert_called_once()  # 1 秒ごとに確認。起動し直したあとは 1 分あけるので、6 秒の間に 1 回だけ

    def _vr_agent(self, running, **kwargs):
        """SteamVR を先に起動する本番の流れ。running は「いま動いているプロセス名」の集合 (書き換えて使う)。"""
        kwargs.setdefault("steamvr_wait_sec", 3)
        agent = self._agent(launch_delay_sec=0, **kwargs)
        agent._launches_vr = lambda: True
        opened = []

        def fake_open(target):
            opened.append(target)
            if target == host_agent.STEAMVR_TARGET:
                running.add("vrserver.exe")

        return agent, opened, fake_open

    def test_steamvr_is_started_and_awaited_before_vrchat_in_vr_mode(self):
        running = set()
        exe = self.root / "streamer.exe"
        exe.write_text("")
        agent, opened, fake_open = self._vr_agent(running, streamer_path=exe)
        with mock.patch.object(host_agent, "_open_target", side_effect=fake_open), \
                mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(running & set(names))), \
                mock.patch.object(host_agent, "set_task_manager_locked", return_value=[]), \
                mock.patch.object(host_agent.subprocess, "Popen"):
            agent.start_session()
        self.assertEqual(opened, [host_agent.STEAMVR_TARGET, "steam://launch/438100/vr"])
        self.assertEqual(agent.problem, "")

    def test_launch_first_runs_and_waits_before_steamvr(self):
        alvr = self.root / "ALVR Dashboard.exe"
        alvr.write_text("")
        running = set()
        agent, _, _ = self._vr_agent(running, launch_first=[str(alvr)], launch_first_wait_sec=0)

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

    def test_steamvr_that_never_starts_is_reported_but_vrchat_is_still_tried(self):
        running = set()
        agent, opened, _ = self._vr_agent(running, steamvr_wait_sec=1)
        problems = []
        agent.on_problem = problems.append
        with mock.patch.object(host_agent, "_open_target", side_effect=opened.append):
            agent._start_vr()
        self.assertEqual(problems, ["SteamVR を起動できませんでした"])
        self.assertEqual(opened, [host_agent.STEAMVR_TARGET, "steam://launch/438100/vr"])
        self.assertEqual(agent.build_report()["problem"], "SteamVR を起動できませんでした")

    def test_vrchat_that_never_starts_is_reported_and_tried_again(self):
        agent = self._agent(duration_min=0.05, vrchat_check_sec=0.1, vrchat_start_timeout_sec=0.5)
        problems = []
        agent.on_problem = problems.append
        agent._vrchat_launched_at = time.monotonic()
        with mock.patch.object(agent, "_start_vr") as start:
            agent.wait_for_session()
        self.assertEqual(problems, ["VR モードで VRChat を起動できませんでした"])
        start.assert_called()

    def test_problem_is_cleared_when_vrchat_runs(self):
        agent = self._agent(duration_min=0.02, vrchat_check_sec=0.1)
        problems = []
        agent.on_problem = problems.append
        agent._report_problem("VR モードで VRChat を起動できませんでした")
        with mock.patch.object(host_agent, "is_process_running", return_value=True):
            agent.wait_for_session()
        self.assertEqual(problems, ["VR モードで VRChat を起動できませんでした", ""])

    def test_restart_after_close_starts_steamvr_first_when_it_is_down(self):
        running = {"VRChat.exe", "vrserver.exe"}
        agent, opened, fake_open = self._vr_agent(running, duration_min=0.1, vrchat_check_sec=0.1,
                                                  vrchat_restart_after_sec=0.2)
        threading.Timer(1.5, lambda: running.clear()).start()  # VRChat も SteamVR も落ちた (確認は 1 秒ごと)
        with mock.patch.object(host_agent, "_open_target", side_effect=fake_open), \
                mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(running & set(names))):
            agent.wait_for_session()
        self.assertEqual(opened[:2], [host_agent.STEAMVR_TARGET, "steam://launch/438100/vr"])

    def test_slow_steamvr_restart_does_not_launch_vrchat_twice(self):
        """SteamVR を待つのに時間がかかっても、起動し直したあとから数えるので二重に起動しない。"""
        running = {"VRChat.exe"}
        agent = self._agent(duration_min=0.12, vrchat_check_sec=0.1, vrchat_restart_after_sec=0.1)
        threading.Timer(1.5, lambda: running.clear()).start()
        calls = []

        def slow_start_vr():
            calls.append(time.monotonic())
            time.sleep(3)  # SteamVR を待っているつもり (1 分の間隔を、ここでは短くして確かめる)

        with mock.patch.object(host_agent, "is_process_running", side_effect=lambda names: bool(running & set(names))),                 mock.patch.object(agent, "_start_vr", side_effect=slow_start_vr):
            agent.wait_for_session()
        self.assertEqual(len(calls), 1)

    def test_steamvr_wait_cut_by_the_end_of_the_session_is_not_a_problem(self):
        running = set()
        agent, opened, _ = self._vr_agent(running, steamvr_wait_sec=30)
        agent._deadline = time.monotonic() + 1
        problems = []
        agent.on_problem = problems.append
        with mock.patch.object(host_agent, "_open_target", side_effect=opened.append):
            agent._start_vr()
        self.assertEqual(problems, [])
        self.assertEqual(opened, [host_agent.STEAMVR_TARGET])  # 時間が終わったので VRChat は起動しない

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

    def started(self, booking_id):
        self.started_ids.append(booking_id)

    def finished(self, booking_id, report):
        self.reports[booking_id] = report
        return True

    upload_ok = True

    def send_specs(self, specs):
        self.specs = specs

    def upload_screenshots(self, booking_id, data, count):
        self.uploads = getattr(self, "uploads", [])
        self.uploads.append((booking_id, data, count))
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
        return HostAgent(cfg, home=self.root / "agent")

    def test_collect_zips_only_images(self):
        data, count, warnings = host_agent.collect_screenshots(self.shots)
        self.assertEqual(count, 2)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["2026-10/VRChat_1.png", "2026-10/VRChat_2.jpg"])
        self.assertEqual(warnings, [])

    def test_collect_respects_size_limit(self):
        data, count, warnings = host_agent.collect_screenshots(self.shots, max_bytes=5)
        self.assertEqual(count, 1)
        self.assertEqual(len(warnings), 1)

    def test_photos_are_sent_then_deleted(self):
        agent = self._agent()
        client = FakeClient([])
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7)
        agent.cleanup_session()
        self.assertEqual(client.uploads[0][0], 7)
        self.assertEqual(client.uploads[0][2], 2)
        self.assertFalse(self.shots.exists())  # 送信のあと PC からは消える

    def test_failed_upload_still_deletes_and_warns(self):
        agent = self._agent()
        client = FakeClient([])
        client.upload_ok = False
        agent.before_wipe = lambda: host_agent.deliver_screenshots(agent, client, 7)
        agent.cleanup_session()
        self.assertFalse(self.shots.exists())
        self.assertTrue(any("送信できませんでした" in w for w in agent.warnings))

    def test_crash_in_delivery_does_not_block_wipe(self):
        agent = self._agent()
        agent.before_wipe = mock.Mock(side_effect=RuntimeError("boom"))
        agent.cleanup_session()
        self.assertFalse(self.shots.exists())

    def test_keep_screenshots_skips_upload(self):
        agent = self._agent(keep_screenshots=True)
        client = FakeClient([])
        host_agent.deliver_screenshots(agent, client, 7)
        self.assertFalse(hasattr(client, "uploads"))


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
