import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "production_alert", Path(__file__).resolve().parents[1] /
    "monitoring/install-beelink-production-alert.py")
ALERT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ALERT)


class ProductionAlertTest(unittest.TestCase):
    def test_install_wires_failure_alert_without_starting_or_restarting_services(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            commands = []

            def run(*args, **kwargs):
                commands.append(args)
                output = ""
                if args[:2] == ("systemctl", "show"):
                    output = ("loaded\n" if "--property=LoadState" in args
                              else ALERT.ALERT + "\n")
                return subprocess.CompletedProcess(args, 0, stdout=output)

            with patch.object(ALERT, "UNIT_DIR", root / "units"), \
                    patch.object(ALERT, "LIBEXEC", root / "libexec"), \
                    patch.object(ALERT.os, "chown"), \
                    patch.object(ALERT, "run", side_effect=run):
                ALERT.install()
                self.assertEqual((root / "units" / (ALERT.PRODUCTION + ".d") /
                                  "failure-alert.conf").read_text(), ALERT.DROP_IN)
                self.assertEqual((root / "units" / ALERT.ALERT).read_text(), ALERT.SERVICE)
                self.assertTrue((root / "libexec" / "send-health-mail.py").is_file())
                self.assertNotIn("beelink-production.service", ALERT.SERVICE)
                self.assertFalse(any("start" in args or "restart" in args for args in commands))
                self.assertIn(("systemctl", "daemon-reload"), commands)

    def test_failure_notification_contains_status_and_journal(self):
        def run(*args, **kwargs):
            output = "Result=exit-code\n" if args[0] == "systemctl" else "failure detail\n"
            return subprocess.CompletedProcess(args, 0, stdout=output)

        with patch.object(ALERT, "run", side_effect=run) as execute:
            ALERT.notify()
        mail = execute.call_args
        self.assertIn("FAILED", mail.args[2])
        self.assertEqual(mail.args[3], ALERT.RECIPIENT)
        self.assertIn("Result=exit-code", mail.kwargs["input"])
        self.assertIn("failure detail", mail.kwargs["input"])

    def test_test_mail_does_not_claim_a_real_failure(self):
        with patch.object(ALERT, "run") as execute:
            ALERT.notify(test=True)
        execute.assert_called_once()
        self.assertIn("Test:", execute.call_args.args[2])
        self.assertIn("no failure is implied", execute.call_args.kwargs["input"])

    def test_mail_failure_is_not_suppressed(self):
        with patch.object(ALERT, "run", side_effect=subprocess.CalledProcessError(1, "sendmail")):
            with self.assertRaises(subprocess.CalledProcessError):
                ALERT.notify(test=True)

    def test_wrong_host_cannot_install_or_send(self):
        with patch.object(ALERT.os, "getuid", return_value=0), \
                patch.object(ALERT.socket, "gethostname", return_value="other-host"), \
                patch("sys.argv", ["alert", "--install"]), \
                patch.object(ALERT, "install") as install:
            with self.assertRaisesRegex(RuntimeError, "directly on beelink"):
                ALERT.main()
            install.assert_not_called()


if __name__ == "__main__":
    unittest.main()
