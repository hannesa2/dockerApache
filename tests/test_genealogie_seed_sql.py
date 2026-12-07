import importlib.util
from pathlib import Path
import unittest


SPEC = importlib.util.spec_from_file_location(
    "genealogie_seed_sql",
    Path(__file__).resolve().parents[1] / "monitoring/genealogie-seed-sql.py",
)
SQL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SQL)


class SeedSqlTest(unittest.TestCase):
    def test_only_new_genealogy_database_is_granted(self):
        user, password = SQL.new_credentials()
        statement = SQL.create_database_sql(user, password)
        self.assertIn("CREATE DATABASE `wordpress_genealogie`", statement)
        self.assertIn(r"GRANT ALL PRIVILEGES ON `wordpress\_genealogie`.*", statement)
        self.assertNotIn("IF NOT EXISTS", statement)
        self.assertNotIn("DROP", statement)
        self.assertNotIn("GRANT ALL PRIVILEGES ON *.*", statement)
        self.assertEqual(SQL.existence_query(user).count("COUNT(*)"), 2)

    def test_credentials_cannot_inject_sql(self):
        good_user, good_password = SQL.new_credentials()
        for username, password in (("root", good_password),
                                   ("genealogy_12345678';--", good_password),
                                   (good_user, "short"),
                                   (good_user, "'" * 64)):
            with self.subTest(username=username, password=password), \
                    self.assertRaises(ValueError):
                SQL.create_database_sql(username, password)

    def test_credentials_are_random(self):
        self.assertNotEqual(SQL.new_credentials(), SQL.new_credentials())

    def test_exact_grants_reject_wildcards_extra_privileges_and_roles(self):
        user = "genealogy_12345678"
        account = f"`{user}`@`%`"
        grants = (f"GRANT USAGE ON *.* TO {account}\n"
                  f"GRANT ALL PRIVILEGES ON `wordpress\\_genealogie`.* TO {account}")
        SQL.check_grants(user, grants)
        for invalid in (
                grants.replace(r"wordpress\_genealogie", "wordpress_genealogie"),
                grants + f"\nGRANT SELECT ON `wordpress`.* TO {account}",
                grants + f"\nGRANT `administrator`@`%` TO {account}",
                grants.replace("GRANT USAGE", "GRANT SUPER"),
                grants.splitlines()[0]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "unexpected grants"):
                SQL.check_grants(user, invalid)


if __name__ == "__main__":
    unittest.main()
