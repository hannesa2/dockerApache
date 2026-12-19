import importlib.util
import json
import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "intranet_status", Path(__file__).resolve().parents[1] /
    "monitoring/beelink-intranet-status.py")
STATUS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STATUS)


class IntranetStatusTest(unittest.TestCase):
    def test_inventory_contains_java_ports_and_both_hosts(self):
        self.assertEqual({entry[0] for entry in STATUS.CHECKS}, {"beelink", "mac2016"})
        for port in (8080, 8081, 9990, 4848):
            self.assertTrue(any(f":{port}/" in entry[2] for entry in STATUS.CHECKS))
        self.assertIn("OnUnitActiveSec=30s", STATUS.TIMER)
        self.assertNotIn("beelink-production.service", STATUS.SERVICE)

    def test_probe_verifies_tls_and_requires_expected_http_response(self):
        check = STATUS.CHECKS[0]
        with patch.object(STATUS.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, stdout="503")) as run:
            result = STATUS.probe(check)
        self.assertFalse(result["ok"])
        self.assertEqual(result["detail"], "HTTP 503")
        command = run.call_args.args[0]
        self.assertIn("--resolve", command)
        self.assertIn("www.mxtracks.info:443:192.168.178.142", command)
        self.assertNotIn("--insecure", command)

    def test_admin_authentication_response_is_reachable(self):
        check = next(entry for entry in STATUS.CHECKS if entry[1] == "GlassFish Verwaltung")
        with patch.object(STATUS.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, stdout="401")) as run:
            self.assertTrue(STATUS.probe(check)["ok"])
        self.assertIn("--insecure", run.call_args.args[0])

    def test_genealogy_auth_challenge_is_reachable(self):
        check = STATUS.GENEALOGY_PRIMARY_CHECKS[0]
        with patch.object(STATUS.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, stdout="401")) as run:
            self.assertTrue(STATUS.probe(check)["ok"])
        self.assertNotIn("--insecure", run.call_args.args[0])

    def test_unreachable_and_timeout_are_not_success(self):
        with patch.object(STATUS.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 7, stdout="000")):
            self.assertFalse(STATUS.probe(STATUS.CHECKS[0])["ok"])
        with patch.object(STATUS.subprocess, "run", side_effect=subprocess.TimeoutExpired("curl", 8)):
            self.assertEqual(STATUS.probe(STATUS.CHECKS[0])["detail"], "Zeitüberschreitung")

    def test_collection_writes_full_timestamped_json(self):
        all_checks = STATUS.CHECKS + STATUS.GENEALOGY_CHECKS
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(STATUS, "DIRECTORY", Path(temporary)), \
                patch.object(STATUS, "genealogy_primary_monitor_enabled", return_value=False), \
                patch.object(STATUS, "genealogy_mirror_monitor_enabled", return_value=False), \
                patch.object(STATUS, "check_mount") as mount, \
                patch.object(STATUS, "disk_report", return_value={"events": []}), \
                patch.object(STATUS, "probe", side_effect=lambda check: {
                    "host": check[0], "name": check[1], "ok": True, "detail": "HTTP 200"}):
            STATUS.collect()
            report = json.loads((Path(temporary) / "status.json").read_text())
            self.assertEqual(len(report["checks"]), len(all_checks))
            self.assertIn("checked_at", report)
            self.assertTrue(all(check["checked_at"] == check["last_success"]
                                for check in report["checks"]))
            self.assertEqual([check["url"] for check in report["checks"]],
                             [check[2] for check in all_checks])
            self.assertEqual(mount.call_count, 2)
            self.assertEqual((Path(temporary) / "status.json").stat().st_mode & 0o777, 0o644)
            mirror = json.loads((Path(temporary) / "mirror-status.json").read_text())
            self.assertEqual(mirror["checked_at"], report["checked_at"])
            self.assertEqual(len(mirror["jobs"]), len(STATUS.MIRROR_JOBS) + 1)

    def test_mirror_report_reads_results_and_handles_missing_or_invalid_reports(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(STATUS, "JOB_STATE", Path(temporary)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            root = Path(temporary)
            (root / "apache.json").write_text(json.dumps({
                "job": "apache", "result": "FAILED",
                "finished": "2026-12-07T03:05:18+01:00",
                "last_success": "2026-12-06T03:05:18+01:00",
                "last_success_duration_seconds": 125,
                "error": "private details"}))
            (root / "gitlab.json").write_text(json.dumps({
                "job": "gitlab", "result": "SUCCESS",
                "finished": "2026-12-07T03:15:00+01:00"}))
            (root / "owncloud.json").write_text("{invalid")
            (root / "mxserver.json").write_text(json.dumps({
                "job": "mxserver", "result": "SUCCESS",
                "finished": "2026-12-07T04:30:00"}))
            (root / "matomo.json").symlink_to(root / "gitlab.json")
            report = STATUS.mirror_report("2026-12-07T05:00:00+01:00")
            self.assertEqual([job["result"] for job in report["jobs"]],
                             ["FAILED", "SUCCESS", "UNKNOWN", "UNKNOWN", "UNKNOWN", "UNKNOWN"])
            self.assertEqual(report["jobs"][0]["finished"], "2026-12-07T03:05:18+01:00")
            self.assertEqual(report["jobs"][0]["last_success"], "2026-12-06T03:05:18+01:00")
            self.assertEqual(report["jobs"][0]["last_success_duration_seconds"], 125)
            self.assertNotIn("private details", json.dumps(report))
            self.assertIn("Mirror job status unavailable for owncloud", output.getvalue())

    def test_missing_mirror_reports_are_unknown(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(STATUS, "JOB_STATE", Path(temporary)), \
                contextlib.redirect_stdout(io.StringIO()):
            report = STATUS.mirror_report("2026-12-07T05:00:00+01:00")
            self.assertTrue(all(job["result"] == "UNKNOWN" and job["finished"] is None
                                for job in report["jobs"]))

    def test_collection_preserves_last_success_across_failure_and_recovery(self):
        check = STATUS.CHECKS[0]
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(STATUS, "DIRECTORY", Path(temporary)), \
                patch.object(STATUS, "CHECKS", (check,)), \
                patch.object(STATUS, "GENEALOGY_CHECKS", ()), \
                patch.object(STATUS, "genealogy_primary_monitor_enabled", return_value=False), \
                patch.object(STATUS, "genealogy_mirror_monitor_enabled", return_value=False), \
                patch.object(STATUS, "check_mount"), \
                patch.object(STATUS, "disk_report", return_value={"events": []}), \
                patch.object(STATUS, "timestamp", side_effect=[
                    "2026-12-03T08:00:00+00:00", "2026-12-03T08:00:01+00:00",
                    "2026-12-03T08:01:00+00:00", "2026-12-03T08:01:01+00:00",
                    "2026-12-03T08:02:00+00:00", "2026-12-03T08:02:01+00:00"]), \
                patch.object(STATUS, "probe", side_effect=[
                    {"host": check[0], "name": check[1], "ok": ok, "detail": detail}
                    for ok, detail in ((True, "HTTP 200"), (False, "HTTP 503"), (True, "HTTP 200"))]):
            path = Path(temporary) / "status.json"
            STATUS.collect()
            STATUS.collect()
            failed = json.loads(path.read_text())["checks"][0]
            self.assertEqual(failed["checked_at"], "2026-12-03T08:01:00+00:00")
            self.assertEqual(failed["last_success"], "2026-12-03T08:00:00+00:00")
            STATUS.collect()
            recovered = json.loads(path.read_text())["checks"][0]
            self.assertEqual(recovered["last_success"], "2026-12-03T08:02:00+00:00")

    def test_genealogy_monitor_marker_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "enabled"
            with patch.object(STATUS, "GENEALOGY_MARKER", marker), \
                    patch.object(STATUS, "GENEALOGY_PRIMARY_MARKER", Path(temporary) / "primary"), \
                    patch.object(STATUS, "GENEALOGY_MIRROR_MARKER", Path(temporary) / "mirror"):
                self.assertFalse(STATUS.genealogy_monitor_enabled())
                marker.symlink_to("missing")
                with self.assertRaisesRegex(RuntimeError, "root-owned regular"):
                    STATUS.genealogy_monitor_enabled()
                marker.unlink()
                marker.write_text("")
                marker.chmod(0o666)
                with self.assertRaisesRegex(RuntimeError, "root-owned regular"):
                    STATUS.genealogy_monitor_enabled()
                with patch.object(STATUS.stat, "S_ISREG", return_value=True), \
                        patch.object(Path, "lstat") as info:
                    info.return_value.st_uid = 0
                    info.return_value.st_mode = 0o600
                    self.assertTrue(STATUS.genealogy_monitor_enabled())

    def test_genealogy_status_checks_authentication_and_redacts_failure(self):
        check = STATUS.GENEALOGY_PRIMARY_CHECKS[0]
        with patch.object(STATUS.importlib.util, "spec_from_file_location") as spec:
            module = unittest.mock.Mock()
            spec.return_value.loader.exec_module.side_effect = lambda target: (
                setattr(target, "credentials", lambda: ("monitor", "secret")),
                setattr(target, "verify", module.verify))
            result = STATUS.timed_probe(check)
            self.assertTrue(result["ok"])
            module.verify.assert_called_once_with("primary", ("monitor", "secret"))
            module.verify.side_effect = RuntimeError("private diagnostic")
            with contextlib.redirect_stdout(io.StringIO()):
                result = STATUS.timed_probe(check)
            self.assertFalse(result["ok"])
            self.assertNotIn("private diagnostic", json.dumps(result))

    def test_genealogy_status_does_not_accept_missing_probe_as_success(self):
        with patch.object(STATUS, "GENEALOGY_PROBE", Path("/not-present/probe.py")), \
                contextlib.redirect_stdout(io.StringIO()):
            result = STATUS.timed_probe(STATUS.GENEALOGY_MIRROR_CHECKS[0])
        self.assertFalse(result["ok"])

    def test_collection_always_lists_genealogy_and_protects_activated_primary(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(STATUS, "DIRECTORY", Path(temporary)), \
                patch.object(STATUS, "check_mount"), \
                patch.object(STATUS, "disk_report", return_value={"events": []}), \
                patch.object(STATUS, "genealogy_primary_monitor_enabled", return_value=True), \
                patch.object(STATUS, "genealogy_mirror_monitor_enabled", return_value=False), \
                patch.object(STATUS, "probe", side_effect=lambda check: {
                    "host": check[0], "name": check[1], "ok": True, "detail": "HTTP 200"}) as probe, \
                patch.object(STATUS, "protected_genealogy_probe", side_effect=lambda check: {
                    "host": check[0], "name": check[1], "ok": True, "detail": "protected"}) as protected:
            STATUS.collect()
            report = json.loads((Path(temporary) / "status.json").read_text())
            checks = [check for check in report["checks"] if check["name"] == "Genealogie Entwicklung"]
            self.assertEqual({check["host"] for check in checks}, {"beelink", "mac2016"})
            protected.assert_called_once_with(STATUS.GENEALOGY_PRIMARY_CHECKS[0])
            self.assertIn(STATUS.GENEALOGY_MIRROR_CHECKS[0],
                          [call.args[0] for call in probe.call_args_list])

    def test_collection_always_lists_genealogy_and_protects_activated_mirror(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(STATUS, "DIRECTORY", Path(temporary)), \
                patch.object(STATUS, "check_mount"), \
                patch.object(STATUS, "disk_report", return_value={"events": []}), \
                patch.object(STATUS, "genealogy_primary_monitor_enabled", return_value=False), \
                patch.object(STATUS, "genealogy_mirror_monitor_enabled", return_value=True), \
                patch.object(STATUS, "probe", side_effect=lambda check: {
                    "host": check[0], "name": check[1], "ok": True, "detail": "HTTP 200"}) as probe, \
                patch.object(STATUS, "protected_genealogy_probe", side_effect=lambda check: {
                    "host": check[0], "name": check[1], "ok": True, "detail": "protected"}) as protected:
            STATUS.collect()
            report = json.loads((Path(temporary) / "status.json").read_text())
            checks = [check for check in report["checks"] if check["name"] == "Genealogie Entwicklung"]
            self.assertEqual({check["host"] for check in checks}, {"beelink", "mac2016"})
            protected.assert_called_once_with(STATUS.GENEALOGY_MIRROR_CHECKS[0])
            self.assertIn(STATUS.GENEALOGY_PRIMARY_CHECKS[0],
                          [call.args[0] for call in probe.call_args_list])

    def test_invalid_marker_reports_failure_without_losing_existing_checks(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(STATUS, "DIRECTORY", Path(temporary)), \
                patch.object(STATUS, "check_mount"), \
                patch.object(STATUS, "disk_report", return_value={"events": []}), \
                patch.object(STATUS, "genealogy_primary_monitor_enabled",
                             side_effect=RuntimeError("unsafe marker")), \
                patch.object(STATUS, "probe", side_effect=lambda check: {
                    "host": check[0], "name": check[1], "ok": True, "detail": "HTTP 200"}):
            STATUS.collect()
            checks = json.loads((Path(temporary) / "status.json").read_text())["checks"]
            self.assertEqual(len(checks), len(STATUS.CHECKS) + len(STATUS.GENEALOGY_CHECKS) + 1)
            self.assertEqual(checks[-1]["detail"], "unsafe marker")
            self.assertFalse(checks[-1]["ok"])

    def test_previous_report_migration_and_unknown_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "status.json"
            path.write_text(json.dumps({"checked_at": "2026-12-03T08:00:00+00:00", "checks": [
                {"host": "beelink", "name": "a", "ok": True},
                {"host": "mac2016", "name": "b", "ok": False}]}))
            successes = STATUS.previous_successes(path)
            self.assertEqual(successes[("beelink", "a")], "2026-12-03T08:00:00+00:00")
            self.assertIsNone(successes[("mac2016", "b")])

    def test_invalid_previous_report_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "status.json"
            path.write_text('{"checks": "broken"}')
            with self.assertRaisesRegex(RuntimeError, "Invalid previous status report"):
                STATUS.previous_successes(path)

    def test_disk_report_reads_and_parses_journal_and_service_state(self):
        messages = [
            {"MESSAGE": "Disk activity detected after standby request",
             "__REALTIME_TIMESTAMP": "1796288400000000",
             "_SYSTEMD_UNIT": "beelink-backup-disk-idle.service"},
            {"MESSAGE": "HDDIO\t8388640\t123\tworker\tWS",
             "__REALTIME_TIMESTAMP": "1796288401000000",
             "_SYSTEMD_UNIT": "beelink-backup-disk-trace.service"},
            {"MESSAGE": "Monitoring verified backup HDD; idle timeout 300 seconds",
             "__REALTIME_TIMESTAMP": "1796288402000000",
             "_SYSTEMD_UNIT": "beelink-backup-disk-idle.service"},
            {"MESSAGE": "Backup disk standby monitoring failed: OSError",
             "__REALTIME_TIMESTAMP": "1796288403000000",
             "_SYSTEMD_UNIT": "beelink-backup-disk-idle.service"},
        ]
        with patch.object(STATUS.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, stdout="active\n")), \
                patch.object(STATUS, "run",
                             return_value=subprocess.CompletedProcess(
                                 [], 0, stdout="\n".join(map(json.dumps, messages)))) as journal:
            result = STATUS.disk_report()
        self.assertEqual(result["trace_state"], "active")
        self.assertEqual(result["idle_state"], "active")
        self.assertFalse(result["truncated"])
        self.assertEqual([event["kind"] for event in result["events"]],
                         ["activity", "io", "unknown", "unknown"])
        self.assertEqual(result["events"][1]["pid"], 123)
        self.assertEqual(result["events"][1]["process"], "worker")
        self.assertIn("5001", journal.call_args.args)

    def test_collection_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "other"
            target.write_text("unchanged")
            (root / "status.json").symlink_to(target)
            with self.assertRaisesRegex(RuntimeError, "not a regular file"):
                STATUS.atomic_write(root / "status.json", "new")
            self.assertEqual(target.read_text(), "unchanged")

    def test_install_writes_page_units_and_enables_timer(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "intranet"
            units = root / "units"
            directory.mkdir()
            units.mkdir()
            with patch.object(STATUS, "DIRECTORY", directory), \
                    patch.object(STATUS, "LIBEXEC", root / "libexec"), \
                    patch.object(STATUS, "UNIT_DIR", units), \
                    patch.object(STATUS, "check_mount"), \
                    patch.object(STATUS, "collect") as collect, \
                    patch.object(STATUS.subprocess, "run",
                                 return_value=subprocess.CompletedProcess([], 3)), \
                    patch.object(STATUS, "run") as run:
                STATUS.install()
                self.assertEqual((directory / "status.html").read_text(),
                                 (STATUS.ROOT / "beelink-intranet-status.html").read_text())
                installed_probe = root / "libexec" / "genealogie-auth-probe.py"
                self.assertEqual(installed_probe.read_bytes(),
                                 (STATUS.ROOT / "genealogie-auth-probe.py").read_bytes())
                self.assertEqual(installed_probe.stat().st_mode & 0o777, 0o700)
                self.assertEqual((units / "beelink-intranet-status.timer").read_text(), STATUS.TIMER)
                collect.assert_called_once()
                commands = [call.args for call in run.call_args_list]
                self.assertIn(("systemctl", "enable", "--now", "beelink-intranet-status.timer"), commands)
                self.assertIn(("python3", str(STATUS.ROOT / "install-beelink-intranet.py"), "--update"), commands)

    def test_install_restarts_previously_active_timer_when_update_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "intranet").mkdir()
            (root / "units").mkdir()
            with patch.object(STATUS, "DIRECTORY", root / "intranet"), \
                    patch.object(STATUS, "LIBEXEC", root / "libexec"), \
                    patch.object(STATUS, "UNIT_DIR", root / "units"), \
                    patch.object(STATUS, "check_mount"), \
                    patch.object(STATUS.subprocess, "run",
                                 return_value=subprocess.CompletedProcess([], 0)), \
                    patch.object(STATUS, "run") as run, \
                    patch.object(STATUS, "install_files", side_effect=RuntimeError("failed")):
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    STATUS.install()
                commands = [call.args for call in run.call_args_list]
                self.assertEqual(commands[-1], ("systemctl", "start", "beelink-intranet-status.timer"))

    def test_wrong_host_does_not_install(self):
        with patch.object(STATUS.os, "getuid", return_value=0), \
                patch.object(STATUS.socket, "gethostname", return_value="other"), \
                patch("sys.argv", ["status", "--install"]), \
                patch.object(STATUS, "install") as install:
            with self.assertRaisesRegex(RuntimeError, "directly on beelink"):
                STATUS.main()
            install.assert_not_called()


if __name__ == "__main__":
    unittest.main()
