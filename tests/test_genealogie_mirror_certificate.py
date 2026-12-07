import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SPEC = importlib.util.spec_from_file_location(
    "genealogie_mirror_certificate",
    Path(__file__).resolve().parents[1] / "monitoring/enable-genealogie-mirror-certificate.py")
CERTIFICATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CERTIFICATE)


class MirrorCertificateTest(unittest.TestCase):
    def controller(self, root):
        return SimpleNamespace(
            STATE=root, LOCK=root / "lock",
            guard=Mock(), recover_certificate_import=Mock(), validate=Mock(),
            genealogy_enabled=Mock(return_value=True),
            genealogy_deploy_enabled=Mock(return_value=True))

    def test_marker_created_only_after_successful_deployment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            certs = self.controller(root)
            marker = root / "genealogy-mirror-deploy-enabled"
            with patch.object(CERTIFICATE, "deploy") as deploy:
                deploy.side_effect = lambda _: self.assertFalse(marker.exists())
                CERTIFICATE.enable(certs)
            self.assertTrue(marker.is_file())
            self.assertEqual(marker.stat().st_mode & 0o777, 0o644)

    def test_failure_does_not_enable_renewal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            certs = self.controller(root)
            with patch.object(CERTIFICATE, "deploy", side_effect=RuntimeError("TLS")):
                with self.assertRaisesRegex(RuntimeError, "TLS"):
                    CERTIFICATE.enable(certs)
            self.assertFalse((root / "genealogy-mirror-deploy-enabled").exists())

    def test_missing_lineages_stop_before_deployment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            certs = self.controller(root)
            certs.genealogy_enabled.return_value = False
            with patch.object(CERTIFICATE, "deploy") as deploy:
                with self.assertRaisesRegex(RuntimeError, "lineages"):
                    CERTIFICATE.enable(certs)
                deploy.assert_not_called()

    def test_existing_marker_is_checked_before_deployment(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            certs = self.controller(root)
            (root / "genealogy-mirror-deploy-enabled").symlink_to(root / "absent")
            certs.genealogy_deploy_enabled.side_effect = RuntimeError("unsafe marker")
            with patch.object(CERTIFICATE, "deploy") as deploy:
                with self.assertRaisesRegex(RuntimeError, "unsafe marker"):
                    CERTIFICATE.enable(certs)
                deploy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
