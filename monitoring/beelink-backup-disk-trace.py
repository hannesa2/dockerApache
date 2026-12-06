#!/usr/bin/env python3
"""Trace block I/O on the verified backup HDD and its encrypted mapping."""

import os
from pathlib import Path
import signal
import stat
import subprocess
import time


DISK = Path("/dev/disk/by-id/ata-WDC_WD20SMZW-11JW8S0_WD-WXG1EA84H743")
MAPPING = Path("/dev/mapper/beelink-backup")
SYS_BLOCK = Path("/sys/dev/block")


def device_number(path):
    info = path.stat()
    if not stat.S_ISBLK(info.st_mode):
        raise RuntimeError(f"Not a block device: {path}")
    return os.major(info.st_rdev), os.minor(info.st_rdev)


def devices():
    disk = device_number(DISK)
    mapping = device_number(MAPPING)
    disk_sys = (SYS_BLOCK / f"{disk[0]}:{disk[1]}").resolve(strict=True)
    mapping_sys = (SYS_BLOCK / f"{mapping[0]}:{mapping[1]}").resolve(strict=True)
    properties = subprocess.run(
        ["udevadm", "info", "--query=property", f"--path={disk_sys}"],
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout.splitlines()
    if "ID_SERIAL_SHORT=WD-WXG1EA84H743" not in properties:
        raise RuntimeError("Backup HDD serial does not match")
    partitions = {child.resolve() for child in disk_sys.iterdir()
                  if (child / "partition").is_file()}
    slaves = {child.resolve() for child in (mapping_sys / "slaves").iterdir()}
    if not slaves or not slaves <= partitions:
        raise RuntimeError("Backup mapping does not use only the verified HDD")
    return disk, mapping


def program(disk, mapping):
    encoded = [(major << 20) | minor for major, minor in (disk, mapping)]
    return f"""
tracepoint:block:block_bio_queue
/args.dev == {encoded[0]} || args.dev == {encoded[1]}/
{{
  if (!@seen[args.dev, pid, comm, str(args.rwbs)]) {{
    @seen[args.dev, pid, comm, str(args.rwbs)] = 1;
    printf("HDDIO\\t%d\\t%d\\t%s\\t%s\\n", args.dev, pid, comm, str(args.rwbs));
  }}
}}
interval:s:60 {{ clear(@seen); }}
"""


def main():
    if os.getuid() != 0:
        raise RuntimeError("Run as root")
    initial = devices()
    print(f"Tracing backup HDD {initial[0]} and encrypted mapping {initial[1]}", flush=True)
    process = subprocess.Popen(
        ["bpftrace", "-q", "-B", "line", "-e", program(*initial)],
        env={**os.environ, "BPFTRACE_MAX_MAP_KEYS": "16384"},
    )
    try:
        while process.poll() is None:
            time.sleep(10)
            if devices() != initial:
                raise RuntimeError("Backup disk or mapping changed; restarting trace")
        raise RuntimeError(f"bpftrace exited with status {process.returncode}")
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    main()
