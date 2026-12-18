import json
import socket
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import uvicorn
from app.api import app

class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sock = socket.socket()
        cls.sock.bind(("127.0.0.1", 0))
        cls.base = "http://127.0.0.1:%d" % cls.sock.getsockname()[1]
        cls.server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        cls.thread = threading.Thread(target=cls.server.run, kwargs={"sockets": [cls.sock]}, daemon=True)
        cls.thread.start()
        for _ in range(100):
            if cls.server.started:
                return
            time.sleep(.05)
        raise RuntimeError("API startup timeout")

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(5)
        cls.sock.close()

    def call(self, path="/health"):
        try:
            response = urlopen(Request(self.base + path), timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, response.read()

    def test_readiness(self):
        with patch("app.storage.ready", return_value=True):
            status, _, body = self.call("/health")
            self.assertEqual((status, json.loads(body)), (200, {"status": "ready"}))
        with patch("app.storage.ready", side_effect=ConnectionError):
            self.assertEqual(self.call("/health")[0], 503)

    def test_security_headers_and_no_public_docs(self):
        with patch("app.storage.ready", return_value=True):
            _, headers, _ = self.call("/health")
        self.assertIn("frame-ancestors", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.call("/docs")[0], 404)

    def test_legacy_operator_routes_removed(self):
        for path in ("/api/v1/paper/account", "/api/v1/paper/preview"):
            self.assertIn(self.call(path)[0], (404, 405))
