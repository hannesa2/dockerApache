#!/usr/bin/env python3
"""Report bounded health checks for the mac2016 OrbStack Docker API."""

import http.client
import json
from pathlib import Path
import socket


DOCKER_SOCKET = Path.home() / ".orbstack/run/docker.sock"
TIMEOUT_SECONDS = 5
CONTAINERS = (
    "apache-apache-1",
    "apache-db-1",
    "apache-github-artifacts-1",
    "apache-owncloud-1",
    "apache-owncloud-db-1",
    "apache-mxserver-1",
    "apache-mxserver-db-1",
    "apache-mxserver-mail-1",
    "nextcloud-nextcloud-1",
    "nextcloud-db-1",
    "nextcloud-redis-1",
    "gitlab16",
    "genealogie-mirror-wordpress-1",
    "genealogie-mirror-database-1",
)


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = str(socket_path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def request(path):
    connection = UnixHTTPConnection(DOCKER_SOCKET, TIMEOUT_SECONDS)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read()
        if response.status != 200:
            raise RuntimeError(f"Docker API returned HTTP {response.status}")
        return body
    finally:
        connection.close()


def collect_checks():
    checks = []
    try:
        if request("/_ping") != b"OK":
            raise RuntimeError("Docker API returned an unexpected ping response")
    except (OSError, http.client.HTTPException, RuntimeError) as error:
        checks.append(("FAIL", "mac2016 OrbStack/Docker", str(error)))
        return checks

    checks.append(("OK", "mac2016 OrbStack/Docker", "Docker API responded"))
    for name in CONTAINERS:
        try:
            container = json.loads(request("/containers/" + name + "/json"))
            state = container["State"]["Status"]
            health = container["State"].get("Health", {}).get("Status", "none")
        except (OSError, http.client.HTTPException, RuntimeError, ValueError,
                KeyError, TypeError) as error:
            checks.append(("FAIL", "mac2016 container " + name,
                           "Docker API check failed: " + str(error)))
            break

        if state == "running" and health in ("healthy", "none"):
            detail = "running" if health == "none" else "running (healthy)"
            checks.append(("OK", "mac2016 container " + name, detail))
        else:
            checks.append(("FAIL", "mac2016 container " + name,
                           f"state={state} health={health}"))
    return checks


def main():
    checks = collect_checks()
    for result, name, detail in checks:
        print("|".join((result, name, detail.replace("|", "/").replace("\n", " "))))
    return 1 if any(result == "FAIL" for result, _, _ in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
