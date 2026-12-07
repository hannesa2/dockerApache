import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "genealogy_certificate_merge", Path(__file__).resolve().parents[1] /
    "monitoring/stage-genealogie-certificates.py")
STAGE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STAGE)


def lineage(config, name, account):
    archive = config / "archive" / name
    live = config / "live" / name
    renewal = config / "renewal"
    archive.mkdir(parents=True)
    live.mkdir(parents=True)
    renewal.mkdir(parents=True, exist_ok=True)
    text = f"archive_dir = {archive}\n"
    for key, filename in (("cert", "cert.pem"), ("chain", "chain.pem"),
                          ("fullchain", "fullchain.pem"), ("privkey", "privkey.pem")):
        archive_file = archive / filename.replace(".pem", "1.pem")
        archive_file.write_text(name + filename)
        (live / filename).symlink_to(archive_file)
        text += f"{key} = {live / filename}\n"
    text += ("[renewalparams]\nauthenticator = standalone\n"
             "server = https://acme-v02.api.letsencrypt.org/directory\n"
             f"account = {account}\n")
    (renewal / (name + ".conf")).write_text(text)


def account(config, name):
    path = config / "accounts/acme-v02.api.letsencrypt.org/directory" / name
    path.mkdir(parents=True)
    for filename in ("meta.json", "private_key.json", "regr.json"):
        (path / filename).write_text('{"fixture":true}')


class GenealogyCertificateMergeTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.active = self.root / "active"
        self.bootstrap = self.root / "bootstrap"
        self.source = self.bootstrap / "etc"
        self.candidate = self.bootstrap / "merged-candidate"
        account(self.active, "a" * 32)
        account(self.source, "b" * 32)
        for name in ("site", "mirror"):
            lineage(self.active, name, "a" * 32)
        for name in STAGE.PREPARE.DOMAINS:
            lineage(self.source, name, "b" * 32)
        (self.bootstrap / "report.json").write_text(json.dumps({
            "status": "private-preparation-only", "domains": list(STAGE.PREPARE.DOMAINS),
            "config_dir": str(self.source), "deployed": False,
        }))
        self.patchers = [
            patch.object(STAGE.PREPARE, "BOOTSTRAP", self.bootstrap),
            patch.object(STAGE, "CANDIDATE", self.candidate),
            patch.object(STAGE.CERTS, "CONFIG", self.active),
            patch.object(STAGE.CERTS, "LINEAGES", {"site": "site"}),
            patch.object(STAGE.CERTS, "MIRRORS", ("mirror",)),
            patch.object(STAGE.CERTS, "validate_certificate"),
            patch.object(STAGE, "inspect_candidate"),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_stage_relocates_all_lineages_without_modifying_active_or_private_source(self):
        original = (self.active / "renewal/site.conf").read_bytes()
        source = (self.source / "renewal" / (STAGE.PREPARE.DOMAINS[0] + ".conf")).read_bytes()
        STAGE.stage()
        config = self.candidate / "etc"
        for name in ("site", "mirror", *STAGE.PREPARE.DOMAINS):
            parser = STAGE.parse_renewal(config / "renewal" / (name + ".conf"))
            for key in STAGE.KEYS:
                self.assertTrue(Path(parser["lineage"][key]).resolve().is_relative_to(config.resolve()))
            for filename in STAGE.CERTS.FILES:
                path = config / "live" / name / filename
                self.assertTrue(path.is_symlink())
                self.assertTrue(path.resolve().is_relative_to(config.resolve()))
                self.assertEqual(path.read_text(), name + filename)
        self.assertTrue((config / "accounts/acme-v02.api.letsencrypt.org/directory" /
                         ("b" * 32) / "private_key.json").is_file())
        self.assertEqual((self.active / "renewal/site.conf").read_bytes(), original)
        self.assertEqual((self.source / "renewal" /
                          (STAGE.PREPARE.DOMAINS[0] + ".conf")).read_bytes(), source)
        self.assertFalse(json.loads((self.candidate / "report.json").read_text())["deployed"])
        STAGE.verify_staged()
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            STAGE.stage()

    def test_verify_rejects_stale_active_and_modified_candidate(self):
        STAGE.stage()
        active = self.active / "renewal/site.conf"
        original = active.read_bytes()
        active.write_bytes(original + b"\n# changed\n")
        with self.assertRaisesRegex(RuntimeError, "stale"):
            STAGE.verify_staged()
        active.write_bytes(original)
        candidate = self.candidate / "etc/renewal/site.conf"
        candidate.write_text(candidate.read_text() + "\n# changed\n")
        with self.assertRaisesRegex(RuntimeError, "candidate changed"):
            STAGE.verify_staged()

    def test_stage_refuses_success_when_active_changes_during_copy(self):
        def mutate(*args):
            (self.active / "renewal/site.conf").write_text("changed")

        with patch.object(STAGE, "inspect_candidate", side_effect=mutate):
            with self.assertRaisesRegex(RuntimeError, "changed during staging"):
                STAGE.stage()
        self.assertFalse((self.candidate / "report.json").exists())

    def test_verify_refuses_missing_or_unsafe_report(self):
        self.candidate.mkdir()
        with self.assertRaisesRegex(RuntimeError, "no completed report"):
            STAGE.verify_staged()
        (self.candidate / "report.json").symlink_to("/etc/passwd")
        with self.assertRaisesRegex(RuntimeError, "no completed report"):
            STAGE.verify_staged()

    def test_refuses_external_symlink_without_modifying_active_state(self):
        (self.active / "external").symlink_to("/etc/passwd")
        with self.assertRaisesRegex(RuntimeError, "escapes"):
            STAGE.stage()
        self.assertFalse((self.candidate / "report.json").exists())
        self.assertTrue((self.active / "external").is_symlink())

    def test_existing_acme_v1_alias_is_copied_and_candidate_account_is_added(self):
        account_path = self.active / STAGE.ACCOUNT_ALIAS
        target = self.active / STAGE.ACCOUNT_TARGET
        target.parent.mkdir(parents=True)
        account_path.rename(target)
        account_path.symlink_to("../acme-v01.api.letsencrypt.org/directory")
        original_digest = STAGE.tree_digest(self.active)
        STAGE.stage()
        config = self.candidate / "etc"
        alias = config / STAGE.ACCOUNT_ALIAS
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.resolve(), config / STAGE.ACCOUNT_TARGET)
        self.assertTrue((alias / ("b" * 32) / "private_key.json").is_file())
        self.assertEqual(STAGE.tree_digest(self.active), original_digest)
        STAGE.verify_staged()

    def test_other_directory_aliases_are_rejected(self):
        path = self.active / STAGE.ACCOUNT_ALIAS
        path.rename(self.active / "original-accounts")
        path.symlink_to("../../original-accounts")
        with self.assertRaisesRegex(RuntimeError, "Unsafe Certbot account directory alias"):
            STAGE.check_tree(self.active)

    def test_existing_staging_alias_is_preserved_and_hashed(self):
        alias = self.active / "accounts/acme-staging-v02.api.letsencrypt.org/directory"
        target = self.active / "accounts/acme-staging.api.letsencrypt.org/directory"
        alias.parent.mkdir(parents=True)
        target.mkdir(parents=True)
        (target / "staging-account").write_text("staging fixture")
        alias.symlink_to("../acme-staging.api.letsencrypt.org/directory")
        before = STAGE.tree_digest(self.active)
        STAGE.stage()
        candidate_alias = self.candidate / "etc" / alias.relative_to(self.active)
        self.assertTrue(candidate_alias.is_symlink())
        self.assertEqual((candidate_alias / "staging-account").read_text(), "staging fixture")
        self.assertEqual(STAGE.tree_digest(self.active), before)
        (target / "staging-account").write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "stale"):
            STAGE.verify_staged()

    def test_refuses_conflicting_account_without_writing_success_report(self):
        account(self.active, "b" * 32)
        with self.assertRaisesRegex(RuntimeError, "account collision"):
            STAGE.stage()
        self.assertFalse((self.candidate / "report.json").exists())
        self.assertFalse((self.active / "renewal" /
                          (STAGE.PREPARE.DOMAINS[0] + ".conf")).exists())

    def test_rejects_bad_active_lineage_or_private_target(self):
        (self.active / "renewal/mirror.conf").unlink()
        with self.assertRaisesRegex(RuntimeError, "mirror lineages"):
            STAGE.stage()
        self.assertFalse(self.candidate.exists())

    def test_relocation_rejects_external_paths(self):
        path = self.active / "renewal/site.conf"
        path.write_text(path.read_text().replace(str(self.active / "archive/site"), "/tmp/outside"))
        with self.assertRaisesRegex(RuntimeError, "outside source"):
            STAGE.relocate_renewal(path, self.active, self.candidate)

    def test_certbot_must_enumerate_exact_candidate_set(self):
        # Undo just this test's replacement so the command shape is exercised.
        self.patchers[-1].stop()
        inspector = STAGE.inspect_candidate
        with patch.object(STAGE.subprocess, "run") as run:
            run.return_value = CompletedProcess([], 0, "  Certificate Name: site\n"
                                                "  Certificate Name: mirror\n", "")
            inspector(self.candidate / "etc", {"site", "mirror"})
            self.assertEqual(run.call_args.args[0][:2], ["certbot", "certificates"])
            self.assertTrue(run.call_args.kwargs["check"])
            run.return_value = CompletedProcess([], 0, "  Certificate Name: site\n", "")
            with self.assertRaisesRegex(RuntimeError, "complete candidate"):
                inspector(self.candidate / "etc", {"site", "mirror"})


if __name__ == "__main__":
    unittest.main()
