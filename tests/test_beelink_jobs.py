import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import datetime as dt


SPEC = importlib.util.spec_from_file_location(
    "jobs", Path(__file__).resolve().parents[1] / "monitoring/beelink-jobs.py")
JOBS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(JOBS)


class BeelinkJobsTest(unittest.TestCase):
    def job_process(self, status=0, output=""):
        process = MagicMock()
        process.__enter__.return_value = process
        process.stdout = io.StringIO(output)
        process.wait.return_value = status
        return process

    def test_schedules_preserve_source_times_and_disable_catchup(self):
        definitions = JOBS.units()
        self.assertEqual(len(definitions), 18)
        expected = {"postgresql": "19:15:00", "apache": "03:05:00",
                    "gitlab": "03:15:00", "owncloud": "04:00:00",
                    "gitlab-update-check": "02:50:00", "mxserver": "04:30:00",
                    "matomo": "04:45:00", "monitor": "*:00:00"}
        for job, time in expected.items():
            service = definitions[f"beelink-job-{job}.service"]
            timer = definitions[f"beelink-job-{job}.timer"]
            self.assertIn(f"--run {job}", service)
            self.assertNotIn("Requires=beelink-databases", service)
            self.assertIn(f"OnCalendar=*-*-* {time}", timer)
            self.assertIn("Persistent=false", timer)
        sleep_timer = definitions["beelink-job-mac2016-sleep.timer"]
        self.assertIn("OnCalendar=*-*-* 04:50:00", sleep_timer)
        self.assertIn("OnCalendar=*-*-* 23:55:00", sleep_timer)
        self.assertIn("Unit=beelink-job-mac2016-sleep.service", sleep_timer)
        self.assertIn("--sleep-check", definitions["beelink-job-mac2016-sleep.service"])

    def test_sleep_is_only_requested_after_readiness_checks_pass(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "STATE", Path(temporary)), \
                patch.object(JOBS, "SLEEP_REQUEST", Path(temporary) / "sleep.json"), \
                patch.object(JOBS, "LIFECYCLE_LOCK", Path(temporary) / "lifecycle.lock"), \
                patch.object(JOBS, "guard") as guard, \
                patch.object(JOBS, "sleep_readiness", return_value=["gitlab failed"]), \
                patch.object(JOBS.os, "getuid", return_value=0), \
                patch.object(JOBS.socket, "gethostname", return_value="beelink"), \
                patch.object(JOBS, "remote") as remote:
            JOBS.sleep_check()
            guard.assert_called_once()
            remote.assert_not_called()

    def test_successful_sleep_request_is_recorded_for_health_monitor(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "STATE", Path(temporary)), \
                patch.object(JOBS, "SLEEP_REQUEST", Path(temporary) / "sleep.json"), \
                patch.object(JOBS, "LIFECYCLE_LOCK", Path(temporary) / "lifecycle.lock"), \
                patch.object(JOBS, "guard"), \
                patch.object(JOBS, "sleep_readiness", return_value=[]), \
                patch.object(JOBS.os, "getuid", return_value=0), \
                patch.object(JOBS.socket, "gethostname", return_value="beelink"), \
                patch.object(JOBS, "remote") as remote:
            JOBS.sleep_check()
            remote.assert_called_once()
            self.assertTrue(JOBS.sleep_requested_today())

    def test_sleep_requires_all_jobs_and_standby_checks_today(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "STATE", Path(temporary)), \
                patch.object(JOBS, "systemd_succeeded_today", return_value=True), \
                patch.object(JOBS.subprocess, "run",
                             return_value=subprocess.CompletedProcess([], 1)), \
                patch.object(JOBS, "remote") as remote:
            now = dt.datetime(2026, 11, 22, 5, tzinfo=dt.timezone.utc).astimezone()
            for job in JOBS.NIGHT_JOBS:
                report = {"result": "SUCCESS", "finished": now.isoformat()}
                (Path(temporary) / f"{job}.json").write_text(json.dumps(report))
            self.assertEqual(JOBS.sleep_readiness(now), [])
            remote.assert_called_once()
            (Path(temporary) / "matomo.json").write_text(
                json.dumps({"result": "FAILED", "finished": now.isoformat()}))
            self.assertIn("matomo has not succeeded today", JOBS.sleep_readiness(now))

    def test_health_monitor_accepts_only_recorded_sleep_as_expected_offline(self):
        with patch.object(JOBS, "local_health", return_value=[]), \
                patch.object(JOBS, "remote", side_effect=subprocess.CalledProcessError(255, "ssh")), \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=True):
            JOBS.execute("monitor")

    def test_sleeping_mac_does_not_hide_reachable_docker_failure(self):
        with patch.object(JOBS, "local_health", return_value=[]), \
                patch.object(JOBS, "remote", side_effect=[
                    subprocess.CalledProcessError(1, "docker"),
                    subprocess.CompletedProcess([], 0)]), \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "Docker standby services"):
                JOBS.execute("monitor")

    def test_pre_wake_sleep_and_daytime_sleep_request(self):
        zone = dt.datetime.now().astimezone().tzinfo
        with patch.object(JOBS, "sleep_requested_today", return_value=False):
            self.assertTrue(JOBS.mac2016_sleep_expected(dt.datetime(2026, 11, 27, 0, 0, tzinfo=zone)))
            self.assertTrue(JOBS.mac2016_sleep_expected(dt.datetime(2026, 11, 27, 2, 43, tzinfo=zone)))
            self.assertFalse(JOBS.mac2016_sleep_expected(dt.datetime(2026, 11, 27, 2, 44, tzinfo=zone)))
            self.assertFalse(JOBS.mac2016_sleep_expected(dt.datetime(2026, 11, 27, 12, 0, tzinfo=zone)))
        with patch.object(JOBS, "sleep_requested_today", return_value=True):
            self.assertTrue(JOBS.mac2016_sleep_expected(dt.datetime(2026, 11, 27, 12, 0, tzinfo=zone)))

    def test_unreachable_mac_during_wake_window_is_failure(self):
        with patch.object(JOBS, "local_health", return_value=[]), \
                patch.object(JOBS, "remote", side_effect=subprocess.CalledProcessError(255, "ssh")), \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "mac2016 SSH/Docker"):
                JOBS.execute("monitor")

    def test_local_failures_are_reported_while_mac_is_asleep(self):
        with patch.object(JOBS, "local_health", return_value=["local failure"]), \
                patch.object(JOBS, "remote", side_effect=subprocess.CalledProcessError(255, "ssh")), \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "local failure"):
                JOBS.execute("monitor")

    def test_docker_sources_replace_frozen_native_sources(self):
        environment = JOBS.environment()
        self.assertEqual(environment["BEELINK_PRODUCTION"], "1")
        self.assertEqual(environment["POSTGRES_OWNCLOUD_CONTAINER"], "beelink-databases-owncloud-1")
        self.assertEqual(environment["POSTGRES_OWNCLOUD_USER"], "beelink_restore")
        self.assertIn("beelink-runtime/matomo", environment["MATOMO_SOURCE_DIR"])

    def test_job_failure_is_recorded_and_mailed(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(JOBS, "STATE", Path(temporary)), \
                    patch.object(JOBS.subprocess, "Popen",
                                 return_value=self.job_process(1)), \
                    patch.object(JOBS, "run") as mail:
                with self.assertRaisesRegex(RuntimeError, "status 1"):
                    JOBS.notified_run("owncloud")
            report = json.loads((Path(temporary) / "owncloud.json").read_text())
            self.assertEqual(report["result"], "FAILED")
            self.assertEqual(mail.call_args.args[-1], "hannes.software@gmx.at")
            self.assertIn("FAILED", mail.call_args.args[2])

    def test_success_is_recorded_and_mailed_every_backup_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(JOBS, "STATE", Path(temporary)), \
                    patch.object(JOBS.subprocess, "Popen",
                                 side_effect=lambda *args, **kwargs: self.job_process()), \
                    patch.object(JOBS, "run") as mail:
                JOBS.notified_run("postgresql")
                JOBS.notified_run("postgresql")
                self.assertEqual(mail.call_count, 2)
            report = json.loads((Path(temporary) / "postgresql.json").read_text())
            self.assertEqual(report["result"], "SUCCESS")
            self.assertEqual((Path(temporary) / "postgresql.json").stat().st_mode & 0o777, 0o644)
            self.assertEqual(Path(temporary).stat().st_mode & 0o777, 0o755)

    def test_gitlab_update_check_mails_only_when_update_is_recommended(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "STATE", Path(temporary)), \
                patch.object(JOBS.subprocess, "Popen",
                             side_effect=lambda *args, **kwargs: self.job_process(
                                 output="Update recommended: no\n")), \
                patch.object(JOBS, "run") as mail:
            JOBS.notified_run("gitlab-update-check")
            mail.assert_not_called()
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "STATE", Path(temporary)), \
                patch.object(JOBS.subprocess, "Popen",
                             side_effect=lambda *args, **kwargs: self.job_process(
                                 output="Update recommended: yes\nUpdate command:\n...")), \
                patch.object(JOBS, "run") as mail:
            JOBS.notified_run("gitlab-update-check")
            mail.assert_called_once()
            self.assertEqual(mail.call_args.args[2], "[beelink] Update recommended: GitLab")

    def test_unreadable_status_directory_is_not_reported_as_pending(self):
        with patch.object(JOBS.os, "access", return_value=False), \
                patch("sys.argv", ["jobs", "--report"]):
            with self.assertRaisesRegex(RuntimeError, "missing or unreadable"):
                JOBS.main()

    def test_monitor_mails_initial_status_and_changes_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(JOBS, "STATE", Path(temporary)), \
                    patch.object(JOBS.subprocess, "Popen",
                                 side_effect=lambda *args, **kwargs: self.job_process()), \
                    patch.object(JOBS, "run") as mail:
                JOBS.notified_run("monitor")
                JOBS.notified_run("monitor")
                self.assertEqual(mail.call_count, 1)

    def test_mail_failure_does_not_report_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(JOBS, "STATE", Path(temporary)), \
                    patch.object(JOBS.subprocess, "Popen",
                                 return_value=self.job_process()), \
                    patch.object(JOBS, "run", side_effect=RuntimeError("mail unavailable")):
                with self.assertRaisesRegex(RuntimeError, "mail unavailable"):
                    JOBS.notified_run("gitlab")

    def test_job_output_is_streamed_once_and_included_in_mail(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "STATE", Path(temporary)), \
                patch.object(JOBS.subprocess, "Popen",
                             return_value=self.job_process(output="first\nsecond\n")) as popen, \
                patch.object(JOBS, "run") as mail, \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            popen.return_value.wait.side_effect = lambda: (
                self.assertEqual(stdout.getvalue(), "first\nsecond\n") or 0)
            JOBS.notified_run("gitlab")
            self.assertEqual(stdout.getvalue(), "first\nsecond\n")
            self.assertIn("first\nsecond\n", mail.call_args.kwargs["input"])
            self.assertEqual(popen.call_args.args[0][:2], ["python3", "-u"])

    def test_failed_preflight_does_not_install_timers(self):
        with patch.object(JOBS, "preflight", side_effect=RuntimeError("mirror missing")), \
                patch.object(JOBS, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "mirror missing"):
                JOBS.install()
            run.assert_not_called()

    def test_wrong_host_does_not_modify_source(self):
        with patch.object(JOBS.os, "getuid", return_value=0), \
                patch.object(JOBS.socket, "gethostname", return_value="other-host"):
            with self.assertRaisesRegex(RuntimeError, "directly on beelink"):
                JOBS.guard()

    def test_monitor_guard_runs_when_production_and_storage_are_unavailable(self):
        with patch.object(JOBS.os, "getuid", return_value=0), \
                patch.object(JOBS.socket, "gethostname", return_value="beelink"), \
                patch.object(JOBS.os, "listdir") as listdir, \
                patch.object(JOBS, "capture") as capture, \
                patch.object(JOBS, "run") as run:
            JOBS.guard(require_production=False, require_storage=False)
            listdir.assert_not_called()
            capture.assert_not_called()
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
