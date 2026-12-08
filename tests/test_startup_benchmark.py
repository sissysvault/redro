import json
import subprocess
import unittest
from unittest.mock import patch

from benchmarks import startup


class BootBenchmarkTest(unittest.TestCase):
    def test_reports_stopped_container_without_waiting_for_android(self):
        state = {"Status": "exited", "ExitCode": 129, "OOMKilled": False}
        with (
            patch.object(startup, "docker", side_effect=["created", "", json.dumps(state)]),
            patch.object(startup, "android", side_effect=RuntimeError("container is stopped")) as android,
        ):
            report = startup.measure_boot("guest", timeout=60)
        self.assertIsNone(report["android_boot_completed_ms"])
        self.assertEqual(report["container_exit"],
                         {"status": "exited", "exit_code": 129, "oom_killed": False})
        android.assert_called_once()

    def test_waits_after_a_transient_failure_if_container_is_running(self):
        with (
            patch.object(startup, "docker", side_effect=["exited", "", '{"Status": "running"}']),
            patch.object(startup, "android", side_effect=[RuntimeError("exec failed"), "1"]),
            patch.object(startup, "boot_milestones", return_value={"boot_progress_start": 20}),
            patch.object(startup.time, "sleep"),
        ):
            report = startup.measure_boot("guest", timeout=60)
        self.assertIsNotNone(report["android_boot_completed_ms"])
        self.assertNotIn("container_exit", report)
        self.assertEqual(report["android_init_milestones_ms"], {"boot_progress_start": 20})


class LaunchDiagnosticsTest(unittest.TestCase):
    def test_keeps_window_and_crash_evidence_when_another_query_times_out(self):
        windows = "  mCurrentFocus=Window{example/.Main}\n  unrelated=1\n  mScreenOnFully=true"
        crash = "E AndroidRuntime: FATAL EXCEPTION: main"
        with (
            patch.object(startup, "docker", return_value="running"),
            patch.object(startup, "android", side_effect=[
                "1", subprocess.TimeoutExpired("getprop", 3), windows, crash,
            ]),
        ):
            report = startup.diagnose_launch("guest", timeout=3)
        self.assertEqual(report["docker_status"], "running")
        self.assertEqual(report["boot_completed"], "1")
        self.assertEqual(report["window_state"],
                         ["mCurrentFocus=Window{example/.Main}", "mScreenOnFully=true"])
        self.assertEqual(report["logcat"], crash)
        self.assertEqual(set(report["errors"]), {"model"})
