import subprocess
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "monitoring/genealogie-domain-audit.php"


class DomainAuditTest(unittest.TestCase):
    def run_audit(self, columns, count="0", error="", home="https://genealogie.mxtracks.info/wordpress",
                  expect_primary=False):
        code = f"""
define('WP_CLI', true);
define('DB_NAME', 'wordpress_genealogie');
define('GENEALOGICAL_TREE_DEVELOP', true);
define('WP_HOME', {home!r});
define('ARRAY_A', 'ARRAY_A');
function is_multisite() {{ return false; }}
class WP_CLI {{
    public static function error($message) {{ fwrite(STDERR, $message); exit(1); }}
    public static function line($message) {{ echo $message; }}
}}
class Database {{
    public $posts = 'wp_posts';
    public $options = 'wp_options';
    public $last_error = {error!r};
    private $domains = [];
    public function get_results($sql, $format) {{ return {columns}; }}
    public function prepare($sql, $domain) {{ $this->domains[] = $domain; return $sql; }}
    public function get_var($sql) {{
        if ({'true' if expect_primary else 'false'} !== in_array('genealogie.mxtracks.info', $this->domains, true)) {{
            throw new RuntimeException('Unexpected mirror domain audit');
        }}
        return {count!r};
    }}
}}
$wpdb = new Database();
require {str(SCRIPT)!r};
"""
        return subprocess.run(["php", "-r", code], capture_output=True, text=True, check=False)

    def test_refuses_production_or_direct_execution(self):
        result = subprocess.run(["php", str(SCRIPT)], capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected instance", result.stderr)
        code = f"""
define('WP_CLI', true);
define('DB_NAME', 'wordpress');
define('GENEALOGICAL_TREE_DEVELOP', true);
define('WP_HOME', 'https://genealogie.mxtracks.info/wordpress');
function is_multisite() {{ return false; }}
require {str(SCRIPT)!r};
"""
        result = subprocess.run(["php", "-r", code], capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected instance", result.stderr)

    def test_rejects_empty_or_incomplete_column_enumeration(self):
        for columns in ("array()", "array(array('TABLE_NAME'=>'wp_posts','COLUMN_NAME'=>'post_content'))"):
            with self.subTest(columns=columns):
                result = self.run_audit(columns)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Could not", result.stderr)

    def test_reports_counts_not_values(self):
        columns = ("array(array('TABLE_NAME'=>'wp_posts','COLUMN_NAME'=>'post_content'),"
                   "array('TABLE_NAME'=>'wp_options','COLUMN_NAME'=>'option_value'))")
        clean = self.run_audit(columns)
        self.assertEqual(clean.returncode, 0)
        found = self.run_audit(columns, count="2")
        self.assertNotEqual(found.returncode, 0)
        self.assertIn("wp_posts.post_content: 2 row(s)", found.stderr)
        self.assertIn("values not shown", found.stderr)

    def test_query_errors_do_not_report_success(self):
        columns = ("array(array('TABLE_NAME'=>'wp_posts','COLUMN_NAME'=>'post_content'),"
                   "array('TABLE_NAME'=>'wp_options','COLUMN_NAME'=>'option_value'))")
        result = self.run_audit(columns, error="fixture error")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fixture error", result.stderr)

    def test_mirror_audits_primary_and_original_domains(self):
        columns = ("array(array('TABLE_NAME'=>'wp_posts','COLUMN_NAME'=>'post_content'),"
                   "array('TABLE_NAME'=>'wp_options','COLUMN_NAME'=>'option_value'))")
        result = self.run_audit(columns, home="https://genealogie16.mxtracks.info:8443/wordpress",
                                expect_primary=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
