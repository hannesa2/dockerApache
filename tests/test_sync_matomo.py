import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "sync_matomo", Path(__file__).resolve().parents[1] / "monitoring/sync-matomo.py")
SYNC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SYNC)


class MatomoSyncTest(unittest.TestCase):
    def test_apply_does_not_create_mirror_backup_on_success_or_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "source"
                (source / "config").mkdir(parents=True)
                (source / "core").mkdir()
                (source / "config/config.ini.php").write_text(
                    '[database]\nhost = "db"\nusername = "user"\n'
                    'password = "secret"\ndbname = "piwik_db"\n[General]\n')
                (source / "config/global.ini.php").write_text("defaults")
                (source / "core/Version.php").write_text("const VERSION = '5.14.2';")
                state = root / "state"
                state.mkdir()
                commands = []

                def remote(command, **kwargs):
                    commands.append(command)
                    if "cat /var/www/html/mxdocs/piwik/config/config.ini.php" in command:
                        return subprocess.CompletedProcess([], 0, stdout=(
                            '[database]\ndbname = "matomo_mirror"\n[General]\n'))
                    if "-w '%{http_code}'" in command:
                        return subprocess.CompletedProcess([], 0, stdout="403")
                    return subprocess.CompletedProcess([], 0, stdout="")

                def run(command, **kwargs):
                    if fail and command[0] == "rsync":
                        raise subprocess.CalledProcessError(1, command)
                    return subprocess.CompletedProcess(command, 0)

                with patch.object(SYNC, "SOURCE", source), patch.object(SYNC, "STATE", state), \
                        patch.object(SYNC, "remote", side_effect=remote), \
                        patch.object(SYNC, "run", side_effect=run), \
                        patch.dict(SYNC.os.environ, {"BEELINK_PRODUCTION": "0"}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    if fail:
                        with self.assertRaises(subprocess.CalledProcessError):
                            SYNC.synchronize(True)
                    else:
                        SYNC.synchronize(True)
                self.assertTrue(any("Require all denied" in command for command in commands))
                self.assertFalse(any("matomo-mirror/pre-sync-" in command or
                                     "mysqldump" in command for command in commands))
                self.assertEqual(list(state.iterdir()), [])
                if fail:
                    self.assertFalse(any("rm " in command and ".htaccess" in command
                                         for command in commands))


if __name__ == "__main__":
    unittest.main()
