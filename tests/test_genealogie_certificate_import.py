import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "genealogy_certificate_import", Path(__file__).resolve().parents[1] /
    "monitoring/import-genealogie-certificates.py")
IMPORT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(IMPORT)


def create_lineage(config, name, account):
    archive = config / "archive" / name
    live = config / "live" / name
    renewal = config / "renewal"
    archive.mkdir(parents=True, exist_ok=True)
    live.mkdir(parents=True, exist_ok=True)
    renewal.mkdir(parents=True, exist_ok=True)
    text = f"archive_dir = {archive}\n"
    for key, filename in (("cert", "cert.pem"), ("chain", "chain.pem"),
                          ("fullchain", "fullchain.pem"), ("privkey", "privkey.pem")):
        source = archive / filename
        source.write_text(name + filename)
        link = live / filename
        link.symlink_to(os.path.relpath(source, live))
        text += f"{key} = {link}\n"
    text += ("[renewalparams]\nauthenticator = standalone\n"
             "server = https://acme-v02.api.letsencrypt.org/directory\n"
             f"account = {account}\n")
    (renewal / (name + ".conf")).write_text(text)


class GenealogyCertificateImportTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.config = self.root / "active"
        self.candidate = self.root / "bootstrap/merged-candidate"
        self.private = self.root / "bootstrap/etc"
        self.state = self.root / "genealogy-import"
        for path in (self.config / "renewal",
                     self.config / "accounts/acme-v02.api.letsencrypt.org/directory",
                     self.config / "archive", self.config / "live"):
            path.mkdir(parents=True, exist_ok=True)
        for name in ("site", "mirror"):
            create_lineage(self.config, name, "a" * 32)
        self.new_names = IMPORT.PREPARE.DOMAINS
        account = "b" * 32
        (self.private / "accounts/acme-v02.api.letsencrypt.org/directory" /
         account).mkdir(parents=True)
        self.candidate_config = self.candidate / "etc"
        self.candidate_config.mkdir(parents=True)
        for name in ("site", "mirror", *self.new_names):
            create_lineage(self.candidate_config, name,
                           account if name in self.new_names else "a" * 32)
        account_path = (self.candidate_config /
                        "accounts/acme-v02.api.letsencrypt.org/directory" / account)
        account_path.mkdir(parents=True)
        (account_path / "private_key.json").write_text('{"account":true}')
        self.expected = {"site": "site", "mirror": "mirror",
                         **{name: name for name in self.new_names}}
        self.patches = [
            patch.object(IMPORT, "CONFIG", self.config),
            patch.object(IMPORT, "CANDIDATE", self.candidate),
            patch.object(IMPORT, "STATE", self.state),
            patch.object(IMPORT, "JOURNAL", self.state / "import-journal.json"),
            patch.object(IMPORT.CERTS, "CONFIG", self.config),
            patch.object(IMPORT.CERTS, "LINEAGES", {"site": "site"}),
            patch.object(IMPORT.CERTS, "MIRRORS", ("mirror",)),
            patch.object(IMPORT.CERTS, "validate_certificate"),
            patch.object(IMPORT.CERTS, "validate"),
            patch.object(IMPORT.STAGE, "verify_staged"),
            patch.object(IMPORT.STAGE, "expected_lineages", return_value=self.expected),
            patch.object(IMPORT.STAGE, "account_ids", return_value={account}),
            patch.object(IMPORT.STAGE, "inspect_candidate"),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_imports_only_new_lineages_and_is_idempotent(self):
        original = IMPORT.STAGE.tree_digest(self.config)
        IMPORT.stage_import()
        self.assertEqual(IMPORT.STAGE.tree_digest(self.config), original)
        IMPORT.activate_import()
        self.assertTrue((self.config / "renewal/genealogie.mxtracks.info.conf").is_file())
        self.assertTrue((self.config / "renewal/genealogie16.mxtracks.info.conf").is_file())
        self.assertEqual(IMPORT.existing_names(), set(self.expected))
        self.assertFalse(IMPORT.JOURNAL.exists())
        report = json.loads((self.state / "report.json").read_text())
        self.assertEqual(report["status"], "imported-not-deployed")
        self.assertFalse((IMPORT.CERTS.SERVED / "live/genealogie.mxtracks.info").exists())
        IMPORT.activate_import()

    def test_validation_failure_rolls_back_active_state_and_can_retry(self):
        IMPORT.stage_import()
        original = IMPORT.STAGE.tree_digest(self.config)
        IMPORT.CERTS.validate.side_effect = [RuntimeError("invalid active config"), None]
        with self.assertRaisesRegex(RuntimeError, "invalid active config"):
            IMPORT.activate_import()
        self.assertEqual(IMPORT.STAGE.tree_digest(self.config), original)
        self.assertFalse(IMPORT.JOURNAL.exists())
        self.assertEqual(IMPORT.existing_names(), {"site", "mirror"})
        IMPORT.activate_import()
        self.assertEqual(IMPORT.existing_names(), set(self.expected))

    def test_import_and_rollback_through_known_account_alias(self):
        alias = self.config / IMPORT.STAGE.ACCOUNT_ALIAS
        target = self.config / IMPORT.STAGE.ACCOUNT_TARGET
        target.parent.mkdir(parents=True)
        alias.rename(target)
        alias.symlink_to("../acme-v01.api.letsencrypt.org/directory")
        IMPORT.stage_import()
        original = IMPORT.STAGE.tree_digest(self.config)
        IMPORT.CERTS.validate.side_effect = [RuntimeError("invalid active config"), None]
        with self.assertRaisesRegex(RuntimeError, "invalid active config"):
            IMPORT.activate_import()
        self.assertEqual(IMPORT.STAGE.tree_digest(self.config), original)
        self.assertTrue(alias.is_symlink())
        IMPORT.activate_import()
        self.assertTrue((alias / ("b" * 32) / "private_key.json").is_file())
        self.assertFalse(IMPORT.JOURNAL.exists())

    def test_interrupted_rename_recovers_every_entry(self):
        IMPORT.stage_import()
        original = IMPORT.STAGE.tree_digest(self.config)
        rename = os.rename
        calls = 0

        def interrupted(source, destination):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("simulated interruption")
            return rename(source, destination)

        with patch.object(IMPORT.os, "rename", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "simulated interruption"):
                IMPORT.activate_import()
        self.assertEqual(IMPORT.STAGE.tree_digest(self.config), original)
        self.assertFalse(IMPORT.JOURNAL.exists())
        self.assertTrue((IMPORT.STATE / "incoming").is_dir())

    @unittest.skipUnless(hasattr(os, "fork"), "requires fork")
    def test_process_death_mid_import_is_recovered(self):
        IMPORT.stage_import()
        original = IMPORT.STAGE.tree_digest(self.config)
        pid = os.fork()
        if pid == 0:
            rename = os.rename
            calls = 0

            def die_after_rename(source, destination):
                nonlocal calls
                rename(source, destination)
                calls += 1
                if calls == 3:
                    os._exit(91)

            try:
                with patch.object(IMPORT.os, "rename", side_effect=die_after_rename):
                    IMPORT.activate_import()
            finally:
                os._exit(92)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 91)
        self.assertTrue(IMPORT.JOURNAL.is_file())
        IMPORT.recover_import()
        self.assertFalse(IMPORT.JOURNAL.exists())
        self.assertEqual(IMPORT.STAGE.tree_digest(self.config), original)
        IMPORT.activate_import()
        self.assertEqual(IMPORT.existing_names(), set(self.expected))

    def test_changed_active_baseline_refuses_import(self):
        IMPORT.stage_import()
        (self.config / "renewal/site.conf").write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "baseline changed"):
            IMPORT.activate_import()
        self.assertEqual(IMPORT.existing_names(), {"site", "mirror"})

    def test_journal_recovery_refuses_changed_imported_content(self):
        IMPORT.stage_import()
        IMPORT.JOURNAL.parent.mkdir(exist_ok=True)
        IMPORT.JOURNAL.write_text(json.dumps({
            "status": "in-progress",
            "entries": [{"staged": "archive/genealogie.mxtracks.info",
                         "destination": "archive/genealogie.mxtracks.info",
                         "sha256": "0" * 64}],
        }))
        destination = self.config / "archive/genealogie.mxtracks.info"
        destination.mkdir()
        (destination / "changed").write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "differs from recovery journal"):
            IMPORT.recover_import()
        self.assertTrue(destination.is_dir())
        self.assertTrue(IMPORT.JOURNAL.is_file())


if __name__ == "__main__":
    unittest.main()
