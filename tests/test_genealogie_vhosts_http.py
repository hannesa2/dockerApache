import http.client
import base64
import hashlib
import importlib.util
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "genealogy_vhost_http", ROOT / "monitoring/genealogie-vhosts.py")
VHOST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VHOST)
PROTECTED_SPEC = importlib.util.spec_from_file_location(
    "genealogy_protected_vhosts", ROOT / "monitoring/genealogie-protected-vhosts.py")
PROTECTED = importlib.util.module_from_spec(PROTECTED_SPEC)
PROTECTED_SPEC.loader.exec_module(PROTECTED)
MODULES = Path("/usr/libexec/apache2")
REQUIRED = (
    "mpm_event", "unixd", "authz_core", "authz_host", "authz_user", "authn_core", "authn_file",
    "auth_basic", "alias", "rewrite", "headers",
    "ssl", "socache_shmcb", "proxy", "proxy_http", "dir", "log_config",
)


@unittest.skipUnless(
    shutil.which("httpd") and shutil.which("openssl")
    and all((MODULES / ("mod_" + name + ".so")).is_file() for name in REQUIRED),
    "macOS Apache modules and openssl are required",
)
class GenealogyVhostHTTPTest(unittest.TestCase):
    def test_absent_readiness_blocks_pages_uploads_and_redirects(self):
        with tempfile.TemporaryDirectory(prefix="genealogy-http-test-") as directory:
            root = Path(directory)
            site = root / "www"
            (site / "wordpress/wp-content/uploads").mkdir(parents=True)
            (site / "wordpress/wp-content/uploads/picture.jpg").write_bytes(b"synthetic-image")
            for name in ("unsafe.php", "unsafe.php.jpg", "unsafe.phtml"):
                (site / "wordpress/wp-content/uploads" / name).write_text("synthetic-content")
            (site / "wordpress/index.html").write_text("synthetic-wordpress")
            cert, key = root / "cert.pem", root / "key.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=genealogie.mxtracks.info", "-keyout", str(key),
                 "-out", str(cert)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            sockets = [socket.socket() for _ in range(5)]
            self.addCleanup(lambda: [sock.close() for sock in sockets])
            for sock in sockets:
                sock.bind(("127.0.0.1", 0))
            port, tls_port, proxy_port, mirror_port, wordpress_port = [
                sock.getsockname()[1] for sock in sockets]
            primary_marker = root / "frontend-marker"
            backend_marker = root / "backend-marker"
            mirror_marker = root / "mirror-marker"
            password = root / "htpasswd"
            password.write_text("test:{SHA}" + base64.b64encode(
                hashlib.sha1(b"password").digest()).decode() + "\n")
            primary = PROTECTED.primary_frontend().replace("*:80", "*:" + str(port)).replace(
                "*:443", "*:" + str(tls_port))
            primary = primary.replace(PROTECTED.PASSWORD_FILE, str(password))
            primary = primary.replace(VHOST.READY_MARKER, str(primary_marker))
            primary = primary.replace("/etc/letsencrypt/live/genealogie.mxtracks.info/fullchain.pem", str(cert))
            primary = primary.replace("/etc/letsencrypt/live/genealogie.mxtracks.info/privkey.pem", str(key))
            primary = primary.replace("http://beelink-wordpress-apache-1/", f"http://127.0.0.1:{proxy_port}/")
            primary = primary.replace("/var/log/apache2/", str(root) + "/")
            backend = VHOST.primary_backend().replace("*:80", "*:" + str(wordpress_port))
            backend = backend.replace(VHOST.READY_MARKER, str(backend_marker))
            backend = backend.replace(VHOST.WEB_ROOT, str(site)).replace("/var/log/apache2/", str(root) + "/")
            mirror = VHOST.mirror_backend().replace("*:443", "*:" + str(mirror_port))
            mirror = mirror.replace(VHOST.READY_MARKER, str(mirror_marker))
            mirror = mirror.replace("/etc/apache2/certs/genealogie16.mxtracks.info-fullchain.pem", str(cert))
            mirror = mirror.replace("/etc/apache2/certs/genealogie16.mxtracks.info-privkey.pem", str(key))
            mirror = mirror.replace(VHOST.WEB_ROOT, str(site)).replace("/var/log/apache2/", str(root) + "/")
            config = root / "httpd.conf"
            config.write_text("\n".join(
                f"LoadModule {name}_module {MODULES}/mod_{name}.so" for name in REQUIRED) + f"""
ServerRoot "{root}"
Listen 127.0.0.1:{port}
Listen 127.0.0.1:{tls_port}
Listen 127.0.0.1:{proxy_port}
Listen 127.0.0.1:{mirror_port}
Listen 127.0.0.1:{wordpress_port}
ServerName localhost
PidFile "{root}/httpd.pid"
Mutex file:{root} default
ErrorLog "{root}/error.log"
LogFormat "%h %l %u %t \\"%r\\" %>s %b" combined
SSLSessionCache shmcb:{root}/ssl-cache(512000)
<VirtualHost *:{proxy_port}>
ServerName localhost
DocumentRoot "{site}"
<Directory "{site}">
Require all granted
</Directory>
</VirtualHost>
{primary}
{backend}
{mirror}
<VirtualHost *:{port}>
ServerName unrelated.example
DocumentRoot "{site}"
<Directory "{site}">
Require all granted
</Directory>
</VirtualHost>
""")
            syntax = subprocess.run(["httpd", "-t", "-f", str(config)], capture_output=True, text=True)
            self.assertEqual(syntax.returncode, 0, syntax.stderr)
            for sock in sockets:
                sock.close()

            def start():
                process = subprocess.Popen(
                    ["httpd", "-X", "-f", str(config)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(50):
                    try:
                        with socket.create_connection(("127.0.0.1", tls_port), timeout=1):
                            return process
                    except OSError:
                        if process.poll() is not None:
                            self.fail("Apache exited: " + (root / "error.log").read_text())
                        time.sleep(0.1)
                process.terminate()
                process.wait(timeout=10)
                self.fail("Apache did not start")

            def request(target_port, host, path, secure, authenticated=True):
                conn = (http.client.HTTPSConnection(
                    "127.0.0.1", target_port, timeout=5,
                    context=ssl._create_unverified_context()) if secure else
                    http.client.HTTPConnection("127.0.0.1", target_port, timeout=5))
                try:
                    headers = {"Host": host}
                    if authenticated:
                        headers["Authorization"] = "Basic " + base64.b64encode(b"test:password").decode()
                    conn.request("GET", path, headers=headers)
                    response = conn.getresponse()
                    return response.status, response.read(), dict(response.getheaders())
                finally:
                    conn.close()

            def check_blocked(result):
                self.assertEqual(result[0], 503)
                self.assertEqual(result[2].get("Cache-Control"), "no-store")
                self.assertEqual(result[2].get("X-Robots-Tag"), "noindex, nofollow")

            image = "/wordpress/wp-content/uploads/picture.jpg"
            process = start()
            try:
                for path in (image, "/wordpress/", "/wordpress/wp-admin/admin-post.php", "/missing"):
                    check_blocked(request(tls_port, VHOST.PRIMARY, path, True))
                check_blocked(request(port, VHOST.PRIMARY, "/", False))
                for target, host, secure in (
                        (wordpress_port, VHOST.PRIMARY, False),
                        (mirror_port, VHOST.MIRROR, True)):
                    check_blocked(request(target, host, image, secure))
                primary_marker.touch()
                redirect_http = request(port, VHOST.PRIMARY, "/", False)
                self.assertEqual(redirect_http[0], 301)
                self.assertEqual(redirect_http[2].get("Location"), "https://genealogie.mxtracks.info/")
                redirect_https = request(tls_port, VHOST.PRIMARY, "/", True, authenticated=False)
                self.assertEqual(redirect_https[0], 301)
                self.assertEqual(redirect_https[2].get("Location"), "https://genealogie.mxtracks.info/wordpress/")
                self.assertEqual(request(tls_port, VHOST.PRIMARY, "/wordpress/", True,
                                         authenticated=False)[0], 401)
                self.assertEqual(request(tls_port, VHOST.PRIMARY, image, True)[:2],
                                 (200, b"synthetic-image"))
                primary_marker.unlink()
                for path in (image, "/wordpress/", "/wordpress/wp-admin/admin-post.php", "/missing"):
                    check_blocked(request(tls_port, VHOST.PRIMARY, path, True))
                check_blocked(request(port, VHOST.PRIMARY, "/", False))
                self.assertEqual(request(port, "unrelated.example", image, False)[:2],
                                 (200, b"synthetic-image"))
                for target, host, secure, marker in (
                        (wordpress_port, VHOST.PRIMARY, False, backend_marker),
                        (mirror_port, VHOST.MIRROR, True, mirror_marker)):
                    marker.touch()
                    self.assertEqual(request(target, host, image, secure)[:2], (200, b"synthetic-image"))
                    for filename in ("unsafe.php", "unsafe.php.jpg", "unsafe.phtml"):
                        denied = request(target, host, "/wordpress/wp-content/uploads/" + filename, secure)
                        self.assertEqual(denied[0], 403)
                        self.assertEqual(denied[2].get("X-Robots-Tag"), "noindex, nofollow")
                    marker.unlink()
                    check_blocked(request(target, host, image, secure))
                process.terminate()
                process.wait(timeout=10)
                process = start()
                check_blocked(request(tls_port, VHOST.PRIMARY, image, True))
                primary_marker.touch()
                self.assertEqual(request(tls_port, VHOST.PRIMARY, image, True)[:2],
                                 (200, b"synthetic-image"))
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
