import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "backup_disk_trace", ROOT / "monitoring/beelink-backup-disk-trace.py")
trace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trace)


class BackupDiskTraceTest(unittest.TestCase):
    def test_program_filters_both_devices_and_limits_repetition(self):
        program = trace.program((8, 32), (253, 3))
        self.assertIn(f"args.dev == {(8 << 20) | 32}", program)
        self.assertIn(f"args.dev == {(253 << 20) | 3}", program)
        self.assertIn("tracepoint:block:block_bio_queue", program)
        self.assertIn("interval:s:60", program)
        self.assertIn('printf("HDDIO\\t%d\\t%d\\t%s\\t%s\\n"', program)

    def test_device_requires_block_device(self):
        with patch.object(trace, "DISK", Path(__file__)):
            with self.assertRaisesRegex(RuntimeError, "Not a block device"):
                trace.device_number(trace.DISK)


if __name__ == "__main__":
    unittest.main()
