"""서버 왕복 시험 — 실제 HTTP 로 health·complete 를 부른다(127.0.0.1, 임의 포트)."""
from __future__ import annotations

import http.client
import json
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_wire import SECRET, _headers, _request_body  # noqa: E402
from tybot_bot import server, wire  # noqa: E402


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = server.make_handler(SECRET, "1.0.0", wire.NonceCache())
        cls.httpd = server.dev_server(0, handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _call(self, method, path, body=b"", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        reply = conn.getresponse()
        data = reply.read()
        conn.close()
        return reply, data

    def test_health(self):
        reply, data = self._call("GET", wire.HEALTH_PATH)
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(data)["status"], "ok")

    def test_master_health_check_is_a_post(self):
        reply, data = self._call("POST", wire.HEALTH_PATH, b"{}", {"Content-Length": "2"})
        self.assertEqual(reply.status, 200)
        self.assertEqual(json.loads(data)["contract_version"], "v2")

    def test_a_signed_request_gets_a_signed_answer(self):
        body = _request_body()
        reply, data = self._call("POST", wire.COMPLETE_PATH, body, _headers(body, nonce="srv-1"))
        self.assertEqual(reply.status, 200, data)
        expected = wire.response_signature(SECRET, request_id="req-1", body=data)
        self.assertEqual(reply.getheader("X-TYBot-Signature"), expected)

    def test_an_unsigned_request_is_refused_without_details(self):
        body = _request_body()
        reply, data = self._call("POST", wire.COMPLETE_PATH, body, {})
        self.assertEqual(reply.status, 401)
        self.assertEqual(json.loads(data), {"error": {"code": "unauthorized"}})


if __name__ == "__main__":
    unittest.main()
