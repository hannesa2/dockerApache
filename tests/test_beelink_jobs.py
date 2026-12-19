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

    def test_monitor_times_out_hung_mirror_and_reports_failure(self):
        timeout = subprocess.TimeoutExpired("ssh", JOBS.MONITOR_REMOTE_TIMEOUT)
        with patch.object(JOBS, "local_health", return_value=[]), \
                patch.object(JOBS, "remote", side_effect=timeout) as remote, \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "mac2016 SSH/Docker"):
                JOBS.execute("monitor")
            self.assertEqual(remote.call_args.kwargs["timeout"], JOBS.MONITOR_REMOTE_TIMEOUT)

    def test_sleep_period_hung_docker_is_not_hidden_if_ssh_responds(self):
        timeout = subprocess.TimeoutExpired("ssh", JOBS.MONITOR_REMOTE_TIMEOUT)
        with patch.object(JOBS, "local_health", return_value=[]), \
                patch.object(JOBS, "remote", side_effect=[timeout, subprocess.CompletedProcess([], 0)]) as remote, \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "Docker standby services"):
                JOBS.execute("monitor")
            self.assertTrue(all(call.kwargs["timeout"] == JOBS.MONITOR_REMOTE_TIMEOUT
                                for call in remote.call_args_list))

    def test_local_failures_are_reported_while_mac_is_asleep(self):
        with patch.object(JOBS, "local_health", return_value=["local failure"]), \
                patch.object(JOBS, "remote", side_effect=subprocess.CalledProcessError(255, "ssh")), \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "local failure"):
                JOBS.execute("monitor")

    def test_genealogy_monitor_is_opt_in_and_invalid_marker_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "STATE", Path(temporary)), \
                patch.object(JOBS, "GENEALOGY_LEGACY_MONITOR_ENABLED",
                             Path(temporary) / "genealogie-monitor-enabled"), \
                patch.object(JOBS, "GENEALOGY_PRIMARY_MONITOR_ENABLED",
                             Path(temporary) / "genealogie-primary-monitor-enabled"), \
                patch.object(JOBS, "capture") as capture:
            failures = []
            JOBS.genealogy_primary_health(failures)
            self.assertEqual(failures, [])
            capture.assert_not_called()
            marker = Path(temporary) / "genealogie-primary-monitor-enabled"
            marker.symlink_to(Path(temporary) / "missing")
            JOBS.genealogy_primary_health(failures)
            self.assertIn("Genealogy monitor configuration:", failures[0])

    def test_genealogy_mirror_is_opt_in_and_invalid_marker_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "GENEALOGY_MIRROR_ENABLED",
                             Path(temporary) / "genealogie-mirror-enabled"):
            self.assertFalse(JOBS.genealogy_mirror_enabled())
            marker = JOBS.GENEALOGY_MIRROR_ENABLED
            marker.symlink_to(Path(temporary) / "missing")
            with self.assertRaisesRegex(RuntimeError, "Genealogy mirror marker"):
                JOBS.genealogy_mirror_enabled()

    def test_apache_job_runs_only_enabled_isolated_genealogy_sync(self):
        with patch.object(JOBS, "wordpress") as wordpress, \
                patch.object(JOBS, "genealogy_mirror_enabled", return_value=True), \
                patch.object(JOBS, "genealogy_mirror") as mirror:
            JOBS.execute("apache")
            wordpress.assert_called_once()
            mirror.assert_called_once()
        with patch.object(JOBS, "wordpress") as wordpress, \
                patch.object(JOBS, "genealogy_mirror_enabled", return_value=False), \
                patch.object(JOBS, "genealogy_mirror") as mirror:
            JOBS.execute("apache")
            wordpress.assert_called_once()
            mirror.assert_not_called()

    def test_wordpress_mirror_probe_retries_transient_http_errors(self):
        with patch.object(JOBS, "remote") as remote:
            JOBS.verify_wordpress_mirror("www16.mxtracks.info")
        command = remote.call_args.args[0]
        self.assertIn("--retry 5 --retry-delay 5 --retry-max-time 60", command)
        self.assertIn("--max-time 40", command)
        self.assertIn("https://www16.mxtracks.info:8443/wordpress/", command)
        with patch.object(JOBS, "remote",
                          side_effect=subprocess.CalledProcessError(22, "curl")):
            with self.assertRaises(subprocess.CalledProcessError):
                JOBS.verify_wordpress_mirror("www16.mxtracks.info")

    def test_genealogy_sync_uses_only_isolated_mirror_helper(self):
        with patch.object(JOBS, "run") as run, \
                patch.object(JOBS, "remote") as remote:
            JOBS.genealogy_mirror()
        run.assert_not_called()
        remote.assert_called_once_with(
            "/usr/bin/python3 /Users/hannes/bin/sync-genealogie-mirror.py")

    def test_gitlab_backup_checks_standby_before_creating_pending_backup(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(JOBS, "STATE", Path(temporary)), \
                patch.object(JOBS, "capture", return_value="19.6.2"), \
                patch.object(JOBS, "remote",
                             side_effect=subprocess.CalledProcessError(1, "ssh")) as remote, \
                patch.object(JOBS, "run") as run:
            with self.assertRaises(subprocess.CalledProcessError):
                JOBS.gitlab()
            remote.assert_called_once()
            self.assertIn("container gitlab16 is not running", remote.call_args.args[0])
            self.assertFalse((Path(temporary) / "gitlab-pending-id").exists())
            run.assert_not_called()

    def test_genealogy_primary_checks_verified_tls_and_reports_failures(self):
        with patch.object(JOBS, "genealogy_primary_monitor_enabled", return_value=True), \
                patch.object(JOBS, "genealogy_protected_check",
                             side_effect=RuntimeError("HTTP 503")) as probe:
            failures = []
            JOBS.genealogy_primary_health(failures)
            self.assertIn("HTTP 503", failures[0])
            probe.assert_called_once_with("primary")

    def test_genealogy_monitor_reports_missing_probe_as_failure(self):
        with patch.object(JOBS, "GENEALOGY_PROBE", Path("/not-present/probe.py")), \
                patch.object(JOBS, "genealogy_primary_monitor_enabled", return_value=True):
            failures = []
            JOBS.genealogy_primary_health(failures)
            self.assertEqual(len(failures), 1)
            self.assertIn("Protected genealogy primary check failed", failures[0])

    def test_genealogy_mirror_reports_invalid_monitor_configuration(self):
        with patch.object(JOBS, "genealogy_mirror_monitor_enabled",
                          side_effect=RuntimeError("unsafe marker")), \
                patch.object(JOBS, "remote") as remote:
            failures = []
            JOBS.genealogy_mirror_health(failures)
            self.assertEqual(failures, ["Genealogy monitor configuration: unsafe marker"])
            remote.assert_not_called()

    def test_genealogy_mirror_sleep_does_not_hide_reachable_failure(self):
        failure = subprocess.CalledProcessError(1, "curl")
        with patch.object(JOBS, "genealogy_mirror_monitor_enabled", return_value=True), \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=True), \
                patch.object(JOBS, "genealogy_protected_check", side_effect=failure), \
                patch.object(JOBS, "remote", side_effect=failure):
            failures = []
            JOBS.genealogy_mirror_health(failures)
            self.assertEqual(failures, [])
        with patch.object(JOBS, "genealogy_mirror_monitor_enabled", return_value=True), \
                patch.object(JOBS, "mac2016_sleep_expected", return_value=True), \
                patch.object(JOBS, "genealogy_protected_check", side_effect=failure), \
                patch.object(JOBS, "remote", return_value=subprocess.CompletedProcess([], 0)):
            failures = []
            JOBS.genealogy_mirror_health(failures)
            self.assertIn("genealogie16.mxtracks.info:8443", failures[0])

    def test_primary_monitor_does_not_require_mirror_availability(self):
        with patch.object(JOBS, "genealogy_marker_enabled",
                          side_effect=lambda marker, label:
                          marker == JOBS.GENEALOGY_PRIMARY_MONITOR_ENABLED), \
                patch.object(JOBS, "genealogy_protected_check") as probe, \
                patch.object(JOBS, "remote") as remote:
            failures = []
            JOBS.genealogy_primary_health(failures)
            self.assertEqual(failures, [])
            JOBS.genealogy_mirror_health(failures)
            self.assertEqual(failures, [])
            probe.assert_called_once_with("primary")
            remote.assert_not_called()

    def test_docker_sources_replace_frozen_native_sources(self):
        environment = JOBS.environment()
        self.assertEqual(environment["BEELINK_PRODUCTION"], "1")
        self.assertEqual(environment["POSTGRES_OWNCLOUD_CONTAINER"], "beelink-databases-owncloud-1")
        self.assertEqual(environment["POSTGRES_OWNCLOUD_USER"], "beelink_restore")
        self.assertIn("beelink-runtime/matomo", environment["MATOMO_SOURCE_DIR"])

    def test_job_failure_is_recorded_and_mailed(self):
        with tempfile.TemporaryDirectory() as temporary:
            previous = {"result": "SUCCESS", "finished": "2026-12-18T03:05:00+01:00",
                        "last_success": "2026-12-18T03:05:00+01:00"}
            (Path(temporary) / "owncloud.json").write_text(json.dumps(previous))
            with patch.object(JOBS, "STATE", Path(temporary)), \
                    patch.object(JOBS.subprocess, "Popen",
                                 return_value=self.job_process(1)), \
                    patch.object(JOBS, "run") as mail:
                with self.assertRaisesRegex(RuntimeError, "status 1"):
                    JOBS.notified_run("owncloud")
            report = json.loads((Path(temporary) / "owncloud.json").read_text())
            self.assertEqual(report["result"], "FAILED")
            self.assertEqual(report["last_success"], previous["last_success"])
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
            self.assertEqual(report["last_success_duration_seconds"], report["duration_seconds"])
            self.assertRegex(mail.call_args.args[2],
                             r"^\[beelink\] SUCCESS: PostgreSQL backups \[\d+s\]$")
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
            self.assertRegex(mail.call_args.args[2],
                             r"^\[beelink\] Update recommended: GitLab \[\d+s\]$")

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
