import io
import queue
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from unittest.mock import Mock, patch

from app import Handler, Server


class EventStreamTest(unittest.TestCase):
    def test_queued_voice_events_do_not_each_wait_half_a_second(self):
        handler = Mock(wfile=io.BytesIO())
        handler.connection.recv.return_value = b""
        events = queue.Queue()
        for step in range(3):
            events.put_nowait({"step": step})
        with patch("app_http.BUS") as bus, patch("app_http.select.select") as select:
            bus.subscriber_count.return_value = 0
            bus.MAX_SUBS = 8
            bus.subscribe.return_value = events
            select.side_effect = [([], [], [])] * 3 + [([handler.connection], [], [])]
            Handler._sse(handler)
            bus.unsubscribe.assert_called_once_with(events)
        self.assertEqual([c.args[3] for c in select.call_args_list], [0, 0, 0, 0.5])
        self.assertEqual(handler.wfile.getvalue().splitlines()[2::2],
                         [b'data: {"step": 0}', b'data: {"step": 1}', b'data: {"step": 2}'])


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
