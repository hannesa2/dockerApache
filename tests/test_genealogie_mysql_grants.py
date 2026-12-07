import importlib.util
import os
from pathlib import Path
import secrets
import subprocess
import time
import unittest


SPEC = importlib.util.spec_from_file_location(
    "genealogie_sql_integration", Path(__file__).resolve().parents[1] /
    "monitoring/genealogie-seed-sql.py")
SQL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SQL)


@unittest.skipUnless(os.environ.get("GENEALOGIE_MYSQL_TEST") == "1",
                     "Set GENEALOGIE_MYSQL_TEST=1 to run disposable MySQL integration")
class GenealogyMySQLGrantTest(unittest.TestCase):
    def test_account_cannot_access_other_or_wildcard_matching_schema(self):
        image = "mysql:8.0.46"
        subprocess.run(["docker", "image", "inspect", image], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        name = "genealogy-grant-test-" + secrets.token_hex(8)
        root_password = secrets.token_hex(32)
        user, password = SQL.new_credentials()
        env = {**os.environ, "MYSQL_ROOT_PASSWORD": root_password}
        subprocess.run(
            ["docker", "run", "-d", "--name", name, "--network", "none",
             "--tmpfs", "/var/lib/mysql", "--env", "MYSQL_ROOT_PASSWORD", image],
            env=env, check=True, stdout=subprocess.DEVNULL)

        def mysql(username, secret, sql, database=None):
            command = ["docker", "exec", "-i", "--env", "MYSQL_PWD", name,
                       "mysql", "-u", username, "--batch", "--raw", "--skip-column-names"]
            if database:
                command.append(database)
            return subprocess.run(command, input=sql, text=True, capture_output=True,
                                  env={**os.environ, "MYSQL_PWD": secret})

        try:
            for _ in range(90):
                if mysql("root", root_password, "SELECT 1;").returncode == 0:
                    break
                time.sleep(2)
            else:
                self.fail("Disposable MySQL failed to start")
            creation = (SQL.create_database_sql(user, password) +
                        "CREATE DATABASE wordpress;\nCREATE DATABASE wordpressXgenealogie;\n")
            result = mysql("root", root_password, creation)
            self.assertEqual(result.returncode, 0, result.stderr)
            grants = mysql("root", root_password, f"SHOW GRANTS FOR '{user}'@'%';")
            self.assertEqual(grants.returncode, 0, grants.stderr)
            SQL.check_grants(user, grants.stdout.strip())
            result = mysql(user, password, "CREATE TABLE probe (id INT);", SQL.SCHEMA)
            self.assertEqual(result.returncode, 0, result.stderr)
            for schema in ("wordpress", "wordpressXgenealogie"):
                result = mysql(user, password, "CREATE TABLE probe (id INT);", schema)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Access denied", result.stderr)
            result = mysql("root", root_password,
                           f"GRANT SELECT ON wordpress.* TO '{user}'@'%';")
            self.assertEqual(result.returncode, 0, result.stderr)
            grants = mysql("root", root_password, f"SHOW GRANTS FOR '{user}'@'%';")
            self.assertEqual(grants.returncode, 0, grants.stderr)
            with self.assertRaisesRegex(RuntimeError, "unexpected grants"):
                SQL.check_grants(user, grants.stdout.strip())
        finally:
            subprocess.run(["docker", "rm", "-f", name], check=True,
                           stdout=subprocess.DEVNULL)
