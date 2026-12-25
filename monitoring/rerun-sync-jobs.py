#!/usr/bin/env python3
"""Rerun all mac2016 mirror jobs while preventing automatic sleep."""

import importlib.util
import os
from pathlib import Path
import socket
import subprocess


ROOT = Path(__file__).resolve().parent
SLEEP_SERVICE = "beelink-job-mac2016-sleep.service"
SLEEP_TIMER = "beelink-job-mac2016-sleep.timer"
SYNC_JOBS = ("apache", "gitlab", "owncloud", "mxserver", "matomo")


def load_jobs():
    spec = importlib.util.spec_from_file_location("beelink_jobs", ROOT / "beelink-jobs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def active(unit):
    return subprocess.run(
        ["systemctl", "is-active", "--quiet", unit],
        check=False,
    ).returncode == 0


def systemctl(*args):
    subprocess.run(["systemctl", *args], check=True)


def main():
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")

    jobs = load_jobs()
    print("Checking mac2016 reachability...", flush=True)
    jobs.remote("true", timeout=30)
    print("mac2016 is reachable.", flush=True)
    jobs.guard()

    timer_was_active = active(SLEEP_TIMER)
    service_was_active = active(SLEEP_SERVICE)
    failures = []
    try:
        systemctl("stop", SLEEP_TIMER, SLEEP_SERVICE)
        print("Automatic mac2016 sleep disabled for the rerun.", flush=True)
        for job in SYNC_JOBS:
            print("Running sync job: " + job, flush=True)
            result = subprocess.run(["systemctl", "start", "beelink-job-" + job + ".service"])
            if result.returncode:
                failures.append(job)
                print("FAILED: " + job, flush=True)
    finally:
        if service_was_active:
            systemctl("start", SLEEP_SERVICE)
        if timer_was_active:
            systemctl("start", SLEEP_TIMER)
        print("Automatic mac2016 sleep restored.", flush=True)

    if failures:
        raise RuntimeError("Sync jobs failed: " + ", ".join(failures))
    print("All sync jobs completed successfully.", flush=True)


if __name__ == "__main__":
    main()
