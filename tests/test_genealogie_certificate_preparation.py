import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "genealogy_certificates", Path(__file__).resolve().parents[1] /
    "monitoring/prepare-genealogie-certificates.py")
PREPARE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREPARE)


class GenealogyCertificatePreparationTest(unittest.TestCase):
    def test_issues_independent_lineages_in_private_state_and_restores_http(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            calls = []

            def execute(*args, **kwargs):
                calls.append(args)

            with patch.object(PREPARE, "BOOTSTRAP", root / "new"), \
                    patch.object(PREPARE.CERTS, "PAUSED", root / "paused"), \
                    patch.object(PREPARE.CERTS, "active", return_value=True), \
                    patch.object(PREPARE.CERTS, "run", side_effect=execute), \
                    patch.object(PREPARE.CERTS, "restore_http") as restore, \
                    patch.object(PREPARE, "validate_private_lineages") as validate, \
                    patch.object(PREPARE, "verify_certificate") as verify:
                PREPARE.prepare()
                restore.assert_called_once()
                self.assertEqual(verify.call_count, 2)
                validate.assert_called_once_with(root / "new/etc")
            self.assertEqual(calls[0][:2], ("systemctl", "stop"))
            for domain, command in zip(PREPARE.DOMAINS, calls[1:]):
                self.assertEqual(command[-4:], ("--cert-name", domain, "-d", domain))
                self.assertIn(str(root / "new/etc"), command)
                self.assertIn("--no-directory-hooks", command)
                self.assertNotIn(str(PREPARE.CERTS.CONFIG), command)
            report = json.loads((root / "new/report.json").read_text())
            self.assertFalse(report["deployed"])
            self.assertEqual(report["domains"], list(PREPARE.DOMAINS))

    def test_failure_retains_private_partial_state_and_restores_http(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(PREPARE, "BOOTSTRAP", root / "new"), \
                    patch.object(PREPARE.CERTS, "PAUSED", root / "paused"), \
                    patch.object(PREPARE.CERTS, "active", return_value=True), \
                    patch.object(PREPARE.CERTS, "run", side_effect=[None, RuntimeError("ACME failed")]), \
                    patch.object(PREPARE.CERTS, "restore_http") as restore:
                with self.assertRaisesRegex(RuntimeError, "ACME failed"):
                    PREPARE.prepare()
                restore.assert_called_once()
            self.assertTrue((root / "new").is_dir())
            self.assertFalse((root / "new/report.json").exists())

    def private_state(self, root):
        config = root / "etc"
        renewal = config / "renewal"
        renewal.mkdir(parents=True)
        account = "a" * 32
        account_dir = config / "accounts/acme-v02.api.letsencrypt.org/directory" / account
        account_dir.mkdir(parents=True)
        for name in ("meta.json", "private_key.json", "regr.json"):
            (account_dir / name).write_text('{"fixture": true}')
        for domain in PREPARE.DOMAINS:
            archive = config / "archive" / domain
            live = config / "live" / domain
            text = f"archive_dir = {archive}\n"
            for key, name in (("cert", "cert.pem"), ("privkey", "privkey.pem"),
                              ("chain", "chain.pem"), ("fullchain", "fullchain.pem")):
                text += f"{key} = {live / name}\n"
            text += ("[renewalparams]\nauthenticator = standalone\n"
                     "server = https://acme-v02.api.letsencrypt.org/directory\n"
                     f"account = {account}\n")
            (renewal / (domain + ".conf")).write_text(text)
        return config, account_dir

    def test_private_renewal_validation_checks_both_accounts_and_lineages(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, _ = self.private_state(Path(temporary))
            with patch.object(PREPARE, "verify_certificate") as verify:
                PREPARE.validate_private_lineages(config)
            self.assertEqual(verify.call_count, 2)

    def test_private_renewal_validation_rejects_partial_or_conflicting_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, account = self.private_state(Path(temporary))
            first = config / "renewal" / (PREPARE.DOMAINS[0] + ".conf")
            second = config / "renewal" / (PREPARE.DOMAINS[1] + ".conf")
            original = second.read_text()
            with patch.object(PREPARE, "verify_certificate"):
                second.unlink()
                with self.assertRaisesRegex(RuntimeError, "exactly both"):
                    PREPARE.validate_private_lineages(config)
                second.write_text(original.replace(PREPARE.DOMAINS[1], PREPARE.DOMAINS[0]))
                with self.assertRaisesRegex(RuntimeError, "paths"):
                    PREPARE.validate_private_lineages(config)
                second.write_text(original + "post_hook = dangerous-command\n")
                with self.assertRaisesRegex(RuntimeError, "hook"):
                    PREPARE.validate_private_lineages(config)
                second.write_text(original)
                (account / "private_key.json").unlink()
                (account / "private_key.json").symlink_to("/etc/passwd")
                with self.assertRaisesRegex(RuntimeError, "account file"):
                    PREPARE.validate_private_lineages(config)
                (account / "private_key.json").unlink()
                (account / "private_key.json").write_text('{"fixture": true}')
                first.unlink()
                first.symlink_to(second)
                with self.assertRaisesRegex(RuntimeError, "renewal file"):
                    PREPARE.validate_private_lineages(config)

    def test_private_renewal_validation_rejects_hooks_and_account_directory_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            config, account = self.private_state(Path(temporary))
            with patch.object(PREPARE, "verify_certificate"):
                (config / "cli.ini").symlink_to("/nonexistent")
                with self.assertRaisesRegex(RuntimeError, "configuration or hooks"):
                    PREPARE.validate_private_lineages(config)
                (config / "cli.ini").unlink()
                (config / "renewal-hooks").symlink_to(account)
                with self.assertRaisesRegex(RuntimeError, "configuration or hooks"):
                    PREPARE.validate_private_lineages(config)
                (config / "renewal-hooks").unlink()
                directory = account.parent
                directory.rename(directory.with_name("real-directory"))
                directory.symlink_to(directory.with_name("real-directory"))
                with self.assertRaisesRegex(RuntimeError, "account directory"):
                    PREPARE.validate_private_lineages(config)

    def test_invalid_private_lineages_prevent_success_report_and_restore_http(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(PREPARE, "BOOTSTRAP", root / "new"), \
                    patch.object(PREPARE.CERTS, "PAUSED", root / "paused"), \
                    patch.object(PREPARE.CERTS, "active", return_value=True), \
                    patch.object(PREPARE.CERTS, "run"), \
                    patch.object(PREPARE.CERTS, "restore_http") as restore, \
                    patch.object(PREPARE, "verify_certificate"), \
                    patch.object(PREPARE, "validate_private_lineages",
                                 side_effect=RuntimeError("invalid private state")):
                with self.assertRaisesRegex(RuntimeError, "invalid private state"):
                    PREPARE.prepare()
                restore.assert_called_once()
            self.assertFalse((root / "new/report.json").exists())

    def test_completed_private_state_can_be_rechecked_without_issuing_or_deploying(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config, _ = self.private_state(root)
            (root / "report.json").write_text(json.dumps({
                "status": "private-preparation-only",
                "domains": list(PREPARE.DOMAINS),
                "config_dir": str(config),
                "deployed": False,
            }))
            with patch.object(PREPARE, "BOOTSTRAP", root), \
                    patch.object(PREPARE, "verify_certificate") as verify, \
                    patch.object(PREPARE.CERTS, "run") as run:
                PREPARE.verify_prepared()
                self.assertEqual(verify.call_count, 2)
                run.assert_not_called()
                (config / "renewal" / (PREPARE.DOMAINS[0] + ".conf")).unlink()
                with self.assertRaisesRegex(RuntimeError, "exactly both"):
                    PREPARE.verify_prepared()

    def test_private_renewal_uses_staging_and_restores_http(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            calls = []
            with patch.object(PREPARE, "BOOTSTRAP", root), \
                    patch.object(PREPARE, "verify_prepared") as verify, \
                    patch.object(PREPARE, "validate_private_lineages") as validate, \
                    patch.object(PREPARE.CERTS, "PAUSED", root / "paused"), \
                    patch.object(PREPARE.CERTS, "active", return_value=True), \
                    patch.object(PREPARE.CERTS, "run", side_effect=lambda *args: calls.append(args)), \
                    patch.object(PREPARE.CERTS, "restore_http") as restore:
                PREPARE.test_renewal()
                verify.assert_called_once()
                validate.assert_called_once_with(root / "etc")
                restore.assert_called_once()
            self.assertEqual(calls[0][:2], ("systemctl", "stop"))
            self.assertEqual(calls[1][:2], ("certbot", "renew"))
            self.assertIn("--dry-run", calls[1])
            self.assertIn("--force-renewal", calls[1])
            self.assertIn("--no-directory-hooks", calls[1])
            self.assertIn(str(root / "etc"), calls[1])
            self.assertNotIn(str(PREPARE.CERTS.CONFIG), calls[1])

    def test_private_renewal_failure_restores_http_and_propagates_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(PREPARE, "BOOTSTRAP", root), \
                    patch.object(PREPARE, "verify_prepared"), \
                    patch.object(PREPARE.CERTS, "PAUSED", root / "paused"), \
                    patch.object(PREPARE.CERTS, "active", return_value=True), \
                    patch.object(PREPARE.CERTS, "run",
                                 side_effect=[None, RuntimeError("renewal failed")]), \
                    patch.object(PREPARE.CERTS, "restore_http") as restore:
                with self.assertRaisesRegex(RuntimeError, "renewal failed"):
                    PREPARE.test_renewal()
                restore.assert_called_once()

    def test_private_renewal_refuses_unsafe_http_state_before_stopping(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paused = root / "paused"
            paused.symlink_to(root / "missing")
            with patch.object(PREPARE, "verify_prepared"), \
                    patch.object(PREPARE.CERTS, "PAUSED", paused), \
                    patch.object(PREPARE.CERTS, "active", return_value=True), \
                    patch.object(PREPARE.CERTS, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "pause marker"):
                    PREPARE.test_renewal()
                run.assert_not_called()

    def test_recheck_refuses_missing_symlinked_or_invalid_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(PREPARE, "BOOTSTRAP", root), \
                    patch.object(PREPARE, "validate_private_lineages") as validate:
                with self.assertRaisesRegex(RuntimeError, "no completed report"):
                    PREPARE.verify_prepared()
                report = root / "report.json"
                report.symlink_to("/nonexistent")
                with self.assertRaisesRegex(RuntimeError, "no completed report"):
                    PREPARE.verify_prepared()
                report.unlink()
                report.write_text("[]")
                with self.assertRaisesRegex(RuntimeError, "Unexpected"):
                    PREPARE.verify_prepared()
                validate.assert_not_called()

    def test_completed_private_state_rechecks_real_certificates_and_rejects_wrong_domain(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config, _ = self.private_state(root)
            ca = root / "ca.pem"
            ca_key = root / "ca.key"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-days", "30", "-subj", "/CN=Genealogy Test CA", "-keyout",
                 str(ca_key), "-out", str(ca)], check=True, capture_output=True)
            for domain in PREPARE.DOMAINS:
                archive = config / "archive" / domain
                live = config / "live" / domain
                archive.mkdir(parents=True)
                live.mkdir(parents=True)
                request = root / (domain + ".csr")
                subprocess.run(
                    ["openssl", "req", "-newkey", "rsa:2048", "-nodes",
                     "-subj", "/CN=" + domain, "-keyout", str(archive / "privkey.pem"),
                     "-out", str(request)], check=True, capture_output=True)
                subprocess.run(
                    ["openssl", "x509", "-req", "-in", str(request), "-CA", str(ca),
                     "-CAkey", str(ca_key), "-CAcreateserial", "-days", "30",
                     "-out", str(archive / "cert.pem")], check=True, capture_output=True)
                (archive / "chain.pem").write_bytes(ca.read_bytes())
                (archive / "fullchain.pem").write_bytes(
                    (archive / "cert.pem").read_bytes() + ca.read_bytes())
                for name in PREPARE.CERTS.FILES:
                    (live / name).symlink_to(archive / name)
            (root / "report.json").write_text(json.dumps({
                "status": "private-preparation-only", "domains": list(PREPARE.DOMAINS),
                "config_dir": str(config), "deployed": False,
            }))
            with patch.object(PREPARE, "BOOTSTRAP", root), \
                    patch.dict(os.environ, {"SSL_CERT_FILE": str(ca)}):
                PREPARE.verify_prepared()
                first = config / "archive" / PREPARE.DOMAINS[0]
                second = config / "archive" / PREPARE.DOMAINS[1]
                (second / "cert.pem").write_bytes((first / "cert.pem").read_bytes())
                with self.assertRaises(subprocess.CalledProcessError):
                    PREPARE.verify_prepared()

    def test_existing_or_unsafe_state_fails_before_pausing_http(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "new").mkdir()
            with patch.object(PREPARE, "BOOTSTRAP", root / "new"), \
                    patch.object(PREPARE.CERTS, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "already exists"):
                    PREPARE.prepare()
                run.assert_not_called()

    def test_certificate_path_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "live" / PREPARE.DOMAINS[0]
            directory.mkdir(parents=True)
            for name in PREPARE.CERTS.FILES:
                (directory / name).symlink_to("/etc/passwd")
            with self.assertRaisesRegex(RuntimeError, "escaping"):
                PREPARE.verify_certificate(root, PREPARE.DOMAINS[0])

    def test_certificate_checks_chain_and_rejects_mismatched_fullchain(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            domain = PREPARE.DOMAINS[0]
            directory = root / "live" / domain
            archive = root / "archive" / domain
            directory.mkdir(parents=True)
            archive.mkdir(parents=True)
            for name in PREPARE.CERTS.FILES:
                (archive / name).write_text("fixture")
                (directory / name).symlink_to(archive / name)
            with patch.object(PREPARE.CERTS, "run") as run, \
                    patch.object(PREPARE.CERTS, "capture", return_value="public-key"):
                with self.assertRaisesRegex(RuntimeError, "Full chain"):
                    PREPARE.verify_certificate(root, domain)
                self.assertEqual(run.call_args.args[:2], ("openssl", "verify"))

    def test_certificate_verification_with_real_test_ca(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            domain = PREPARE.DOMAINS[0]
            directory = root / "live" / domain
            archive = root / "archive" / domain
            directory.mkdir(parents=True)
            archive.mkdir(parents=True)
            ca = root / "ca.pem"
            ca_key = root / "ca.key"
            request = root / "request.pem"
            key = archive / "privkey.pem"
            cert = archive / "cert.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-days", "30", "-subj", "/CN=Genealogy Test CA", "-keyout",
                 str(ca_key), "-out", str(ca)], check=True, capture_output=True)
            subprocess.run(
                ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-subj",
                 "/CN=" + domain, "-keyout", str(key), "-out", str(request)],
                check=True, capture_output=True)
            subprocess.run(
                ["openssl", "x509", "-req", "-in", str(request), "-CA", str(ca),
                 "-CAkey", str(ca_key), "-CAcreateserial", "-days", "30", "-out", str(cert)],
                check=True, capture_output=True)
            (archive / "chain.pem").write_bytes(ca.read_bytes())
            (archive / "fullchain.pem").write_bytes(cert.read_bytes() + ca.read_bytes())
            for name in PREPARE.CERTS.FILES:
                (directory / name).symlink_to(archive / name)
            wrong_domain = PREPARE.DOMAINS[1]
            wrong_live = root / "live" / wrong_domain
            wrong_archive = root / "archive" / wrong_domain
            wrong_live.mkdir(parents=True)
            wrong_archive.mkdir(parents=True)
            for name in PREPARE.CERTS.FILES:
                (wrong_archive / name).write_bytes((archive / name).read_bytes())
                (wrong_live / name).symlink_to(wrong_archive / name)
            with patch.dict(os.environ, {"SSL_CERT_FILE": str(ca)}):
                PREPARE.verify_certificate(root, domain)
                with self.assertRaises(subprocess.CalledProcessError):
                    PREPARE.verify_certificate(root, wrong_domain)
            other_ca = root / "other-ca.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-days", "30", "-subj", "/CN=Unrelated Test CA", "-keyout",
                 str(root / "other-ca.key"), "-out", str(other_ca)],
                check=True, capture_output=True)
            with patch.dict(os.environ, {"SSL_CERT_FILE": str(other_ca)}):
                with self.assertRaises(subprocess.CalledProcessError):
                    PREPARE.verify_certificate(root, domain)


if __name__ == "__main__":
    unittest.main()
