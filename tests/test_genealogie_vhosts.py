import importlib.util
from pathlib import Path
import unittest


SPEC = importlib.util.spec_from_file_location(
    "genealogie_vhosts", Path(__file__).resolve().parents[1] /
    "monitoring/genealogie-vhosts.py")
VHOST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VHOST)


class GenealogyVhostTest(unittest.TestCase):
    def test_isolated_backends_deny_executable_uploads_and_disable_overrides(self):
        for config in (VHOST.primary_backend(), VHOST.mirror_backend()):
            self.assertIn("DocumentRoot /var/www/html/genealogie\n", config)
            self.assertIn("<Directory /var/www/html/genealogie/wordpress/wp-content/uploads>", config)
            self.assertIn("Options -Indexes -ExecCGI", config)
            self.assertIn("AllowOverride None", config)
            self.assertIn("php[0-9]*|phtml|pht|phar|phps", config)
            self.assertIn("Header always set X-Robots-Tag", config)
            self.assertNotIn("dev.mxtracks", config)

    def test_frontend_preserves_host_and_sets_robots_for_media_and_errors(self):
        config = VHOST.primary_frontend()
        self.assertIn("ServerName genealogie.mxtracks.info", config)
        self.assertIn("ProxyPreserveHost On", config)
        self.assertIn("Header always set X-Robots-Tag", config)
        self.assertIn("RequestHeader unset X-Forwarded-Host", config)
        self.assertIn("/etc/letsencrypt/live/genealogie.mxtracks.info/fullchain.pem", config)

    def test_mirror_has_dedicated_tls_identity(self):
        config = VHOST.mirror_backend()
        self.assertIn("ServerName genealogie16.mxtracks.info", config)
        self.assertIn("/etc/apache2/certs/genealogie16.mxtracks.info-fullchain.pem", config)
        self.assertNotIn("dev16.mxtracks.info", config)

    def test_candidate_vhosts_require_explicit_readiness(self):
        frontend = VHOST.primary_frontend()
        self.assertEqual(frontend.count(VHOST.READY_MARKER), 2)
        for config in (frontend, VHOST.primary_backend(), VHOST.mirror_backend()):
            self.assertIn('RewriteCond "' + VHOST.READY_MARKER + '" !-f', config)
            self.assertIn("RewriteRule ^ - [R=503,L]", config)
            self.assertIn('Header always set Cache-Control "no-store"', config)


if __name__ == "__main__":
    unittest.main()
