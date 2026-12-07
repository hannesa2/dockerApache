import subprocess
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "monitoring/genealogie-reset-inventory.php"


class ResetInventoryGuardTest(unittest.TestCase):
    def run_php(self, code):
        return subprocess.run(
            ["php", "-r", code], capture_output=True, text=True, check=False
        )

    def test_refuses_execution_without_wp_cli(self):
        result = subprocess.run(["php", str(SCRIPT)], capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must run via WP-CLI", result.stderr)

    def test_refuses_production_database_before_querying(self):
        code = f"""
define('WP_CLI', true);
define('DB_NAME', 'wordpress');
class WP_CLI {{
    public static function error($message) {{ fwrite(STDERR, $message); exit(1); }}
}}
require {str(SCRIPT)!r};
"""
        result = self.run_php(code)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected WordPress instance", result.stderr)

    def test_database_error_fails_instead_of_reporting_an_empty_inventory(self):
        code = f"""
define('WP_CLI', true);
define('DB_NAME', 'wordpress_genealogie');
define('GENEALOGICAL_TREE_DEVELOP', true);
define('WP_HOME', 'https://genealogie.mxtracks.info/wordpress');
define('ARRAY_A', 'ARRAY_A');
function is_multisite() {{ return false; }}
class WP_CLI {{
    public static function error($message) {{ fwrite(STDERR, $message); exit(1); }}
}}
class Database {{
    public $posts = 'wp_posts';
    public $last_error = 'fixture query failure';
    public function get_results($sql, $format) {{ return null; }}
}}
$wpdb = new Database();
require {str(SCRIPT)!r};
"""
        result = self.run_php(code)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Inventory database query failed", result.stderr)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
