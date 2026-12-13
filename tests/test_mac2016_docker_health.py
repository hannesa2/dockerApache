import importlib.util
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "mac2016_docker_health",
    Path(__file__).resolve().parents[1] / "monitoring/check-mac2016-docker.py")
HEALTH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HEALTH)


class Mac2016DockerHealthTest(unittest.TestCase):
    def test_api_and_containers_report_healthy_states(self):
        responses = {
            "/_ping": b"OK",
            "/containers/apache-apache-1/json": (
                b'{"State":{"Status":"running","Health":{"Status":"healthy"}}}'),
            "/containers/gitlab16/json": b'{"State":{"Status":"running"}}',
        }
        with patch.object(HEALTH, "CONTAINERS", ("apache-apache-1", "gitlab16")), \
                patch.object(HEALTH, "request", side_effect=responses.__getitem__):
            checks = HEALTH.collect_checks()
        self.assertEqual(checks, [
            ("OK", "mac2016 OrbStack/Docker", "Docker API responded"),
            ("OK", "mac2016 container apache-apache-1", "running (healthy)"),
            ("OK", "mac2016 container gitlab16", "running"),
        ])

    def test_unresponsive_api_fails_without_inspecting_containers(self):
        with patch.object(HEALTH, "request", side_effect=TimeoutError("timed out")) as request:
            checks = HEALTH.collect_checks()
        self.assertEqual(checks, [
            ("FAIL", "mac2016 OrbStack/Docker", "timed out"),
        ])
        request.assert_called_once_with("/_ping")

    def test_unhealthy_container_is_reported(self):
        responses = {
            "/_ping": b"OK",
            "/containers/apache-apache-1/json": (
                b'{"State":{"Status":"exited","Health":{"Status":"none"}}}'),
        }
        with patch.object(HEALTH, "CONTAINERS", ("apache-apache-1",)), \
                patch.object(HEALTH, "request", side_effect=responses.__getitem__):
            checks = HEALTH.collect_checks()
        self.assertEqual(checks[-1], (
            "FAIL", "mac2016 container apache-apache-1", "state=exited health=none"))

    def test_unix_socket_response_is_bounded_by_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = str(Path(temporary) / "docker.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen()

            def wait_for_request():
                connection, _ = server.accept()
                try:
                    connection.recv(4096)
                    time.sleep(0.2)
                finally:
                    connection.close()

            worker = threading.Thread(target=wait_for_request)
            worker.start()
            with patch.object(HEALTH, "DOCKER_SOCKET", Path(path)), \
                    patch.object(HEALTH, "TIMEOUT_SECONDS", 0.05):
                started = time.monotonic()
                with self.assertRaises((TimeoutError, socket.timeout)):
                    HEALTH.request("/_ping")
                self.assertLess(time.monotonic() - started, 0.5)
            worker.join(timeout=1)
            server.close()


if __name__ == "__main__":
    unittest.main()
