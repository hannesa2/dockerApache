import importlib.util
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location(
    "genealogie_config",
    Path(__file__).resolve().parents[1] / "monitoring/genealogie-wordpress-config.py",
)
CONFIG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONFIG)


class GenealogieConfigTest(unittest.TestCase):
    def render(self, **overrides):
        args = {
            "domain": "genealogie.mxtracks.info",
            "db_host": "beelink-databases-native-mysql-1",
            "db_user": "genealogie",
            "db_password": "a" * 64,
            "table_prefix": "wp_",
        }
        args.update(overrides)
        return CONFIG.render(**args)

    def test_isolated_configuration_and_unique_salts(self):
        first = self.render()
        second = self.render()
        self.assertIn("define('DB_NAME', 'wordpress_genealogie');", first)
        self.assertIn("define('WP_HOME', 'https://genealogie.mxtracks.info/wordpress');", first)
        self.assertIn("$table_prefix = 'wp_';", first)
        for constant in ("GENEALOGICAL_TREE_DEVELOP", "DISABLE_WP_CRON",
                         "AUTOMATIC_UPDATER_DISABLED", "DISALLOW_FILE_MODS",
                         "WP_HTTP_BLOCK_EXTERNAL"):
            self.assertIn(f"define('{constant}', true);", first)
        for key in CONFIG.SALTS:
            pattern = rf"define\('{key}', '([0-9a-f]{{64}})'\);"
            self.assertNotEqual(re.search(pattern, first).group(1),
                                re.search(pattern, second).group(1))

    def test_mirror_has_separate_https_url(self):
        text = self.render(domain="genealogie16.mxtracks.info", db_host="apache-db-1")
        self.assertEqual(text.count("https://genealogie16.mxtracks.info:8443/wordpress"), 2)

    def test_rejects_bad_inputs(self):
        for values in ({"domain": "dev.mxtracks.info"},
                       {"db_host": "host';die();"},
                       {"db_user": "prod'user"},
                       {"db_password": "short"},
                       {"table_prefix": "wp_;DROP"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.render(**values)

    def test_generated_php_is_syntactically_valid(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wp-config.php"
            path.write_text(self.render())
            subprocess.run(["php", "-l", str(path)], check=True, capture_output=True)

    def test_direct_cron_stops_before_wordpress_bootstraps(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wp-config.php"
            path.write_text(self.render())
            (path.parent / "wp-settings.php").write_text("<?php echo 'bootstrapped';")
            invocation = "define('DOING_CRON', true); require $argv[1];"
            result = subprocess.run(["php", "-r", invocation, str(path)],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("bootstrapped", result.stdout)
            self.assertIn("cron execution blocked", result.stderr)


if __name__ == "__main__":
    unittest.main()
