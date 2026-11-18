import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection

from app import Handler, Server


class WebAssetsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = Server(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(cls.server.server_close)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, path, headers=None):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            conn.request("GET", path, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.headers, response.read()

    def test_console_assets_have_browser_content_types(self):
        assets = {
            "/": "text/html",
            "/index.html": "text/html",
            "/styles.css": "text/css",
            "/app.js": "text/javascript",
            "/cleanup.js": "text/javascript",
            "/i18n.js": "text/javascript",
            "/mapping.js": "text/javascript",
            "/ui.js": "text/javascript",
        }
        for asset, content_type in assets.items():
            with self.subTest(asset=asset):
                status, headers, body = self.request(asset)
                self.assertEqual(status, 200)
                self.assertEqual(headers.get_content_type(), content_type)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertTrue(body)

    def test_assets_are_subject_to_request_guard_and_allowlist(self):
        status, _, _ = self.request("/app.js", {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("/app.py")
        self.assertEqual(status, 404)
