"""SteamVR・VD Streamer を力ずくではなく正規の方法で閉じるテスト。"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import host_agent as h  # noqa: E402


class FakeProc:
    def __init__(self, pid, name):
        self.pid = pid
        self.info = {"name": name}


class CloseProcessesTest(unittest.TestCase):
    def setUp(self):
        self.procs = []
        self.alive_after_wait = set()
        self.killed = []
        self.kill_timeouts = []
        self.closed = []
        for p in (
            mock.patch.object(h.psutil, "process_iter", side_effect=lambda *_a, **_k: list(self.procs)),
            mock.patch.object(h.psutil, "wait_procs", side_effect=self._wait),
            mock.patch.object(h, "kill_processes", side_effect=self._kill),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _kill(self, names, timeout, *_a):
        self.killed.extend(names)
        self.kill_timeouts.append(timeout)
        return []

    def _wait(self, procs, timeout=None):
        self.wait_timeout = timeout
        alive = [p for p in procs if p.info["name"] in self.alive_after_wait]
        return [p for p in procs if p not in alive], alive

    def _closer(self, pids):
        self.closed.extend(pids)
        return len(list(pids))

    def test_nothing_running_does_nothing(self):
        self.assertEqual(h.close_processes(h.STEAMVR_PROCESSES, 20, closer=self._closer), ([], []))
        self.assertEqual(self.closed, [])

    def test_steamvr_closes_by_itself_without_force(self):
        self.procs = [FakeProc(1, "vrmonitor.exe"), FakeProc(2, "vrserver.exe"), FakeProc(3, "vrcompositor.exe")]
        errors, forced = h.close_processes(h.STEAMVR_PROCESSES, 20, signal_names=(h.STEAMVR_MONITOR,),
                                           closer=self._closer)
        self.assertEqual((errors, forced), ([], []))
        self.assertEqual(self.closed, [1])  # 合図は vrmonitor だけに送る
        self.assertEqual(self.wait_timeout, 20)
        self.assertEqual(self.killed, [])

    def test_falls_back_to_force_only_for_the_ones_left(self):
        self.procs = [FakeProc(1, "vrmonitor.exe"), FakeProc(2, "vrserver.exe")]
        self.alive_after_wait = {"vrserver.exe"}
        errors, forced = h.close_processes(h.STEAMVR_PROCESSES, 20, signal_names=(h.STEAMVR_MONITOR,),
                                           closer=self._closer, kill_timeout=7)
        self.assertEqual(forced, ["vrserver.exe"])
        self.assertEqual(self.killed, ["vrserver.exe"])
        self.assertEqual(self.kill_timeouts, [7])

    def test_closer_failure_still_ends_with_force(self):
        self.procs = [FakeProc(5, "VirtualDesktop.Streamer.exe")]
        self.alive_after_wait = {"VirtualDesktop.Streamer.exe"}

        def broken(_pids):
            raise OSError("no window")

        with self.assertLogs(h.log, level="WARNING") as cm:
            _, forced = h.close_processes(h.VD_PROCESSES, 20, closer=broken)
        self.assertEqual(forced, ["VirtualDesktop.Streamer.exe"])
        self.assertLessEqual(self.wait_timeout, 1.0)  # 合図を送れていないので長くは待たない
        self.assertTrue(any("1 秒待っても" in line for line in cm.output), cm.output)
        self.assertEqual(self.kill_timeouts, [10.0])  # graceful_close_sec(20) ではなく既定の kill_timeout(10)

    def test_dry_run_touches_nothing(self):
        self.procs = [FakeProc(1, "vrmonitor.exe")]
        self.assertEqual(h.close_processes(h.STEAMVR_PROCESSES, 20, dry_run=True, closer=self._closer), ([], []))
        self.assertEqual((self.closed, self.killed), ([], []))

    def test_vd_service_is_never_a_target(self):
        self.assertNotIn("VirtualDesktop.Service.exe", h.VD_PROCESSES)
        self.procs = [FakeProc(9, "VirtualDesktop.Service.exe")]
        self.assertEqual(h.close_processes(h.VD_PROCESSES, 10, closer=self._closer), ([], []))
        self.assertEqual(self.closed, [])


class TerminateAllTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        self.forced = {}
        for p in (
            mock.patch.object(h, "kill_processes",
                              side_effect=lambda names, *_a: self.calls.append(("kill", tuple(names))) or []),
            mock.patch.object(h, "close_processes", side_effect=self._close),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _close(self, names, timeout, dry_run=False, signal_names=None, kill_timeout=10.0, **_k):
        self.calls.append(("close", tuple(names), tuple(signal_names or ()), timeout, kill_timeout))
        return [], self.forced.get(tuple(names), [])

    def _agent(self):
        cfg = h.AgentConfig(10, graceful_close_sec=15, kill_timeout_sec=8)
        return h.HostAgent(cfg, home=Path(self.tmp.name))

    def test_vrchat_forced_then_steamvr_and_streamer_closed_gracefully(self):
        agent = self._agent()
        agent._terminate_all()
        self.assertEqual(self.calls, [
            ("kill", h.VRCHAT_PROCESSES),
            ("close", h.STEAMVR_PROCESSES, (h.STEAMVR_MONITOR,), 15, 8),
            ("close", h.VD_PROCESSES, (), 15, 8),
        ])
        self.assertEqual(agent.warnings, [])

    def test_forced_close_is_recorded(self):
        self.forced = {h.STEAMVR_PROCESSES: ["vrserver.exe"], h.VD_PROCESSES: ["VirtualDesktop.Streamer.exe"]}
        agent = self._agent()
        agent._terminate_all()
        self.assertEqual(len(agent.warnings), 2)
        self.assertIn("SteamVR", agent.warnings[0])
        self.assertIn("Virtual Desktop", agent.warnings[1])


if __name__ == "__main__":
    unittest.main()
