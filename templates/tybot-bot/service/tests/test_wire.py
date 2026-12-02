"""규격 시험. **표준 라이브러리만** 씁니다: `python -m unittest discover service/tests`"""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tybot_bot import wire  # noqa: E402
from tybot_bot.answer import answer  # noqa: E402

SECRET = b"test-secret-not-real"


def _request_body(**over) -> bytes:
    payload = {
        "schema": wire.SCHEMA_REQUEST, "request_id": "req-1", "authorization_id": "auth-1",
        "workspace": "mgmt", "question": "현재 상태는?",
        "evidence": [{"id": "e1", "text": "검토 중이다."}],
        "limits": {"deadline_ms": 15000, "max_output_chars": 3000},
    }
    payload.update(over)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _headers(body: bytes, *, stamp: int | None = None, nonce: str = "n1", secret=SECRET) -> dict:
    stamp = int(time.time()) if stamp is None else stamp
    message = "\n".join([
        "POST", wire.COMPLETE_PATH, str(stamp), nonce, hashlib.sha256(body).hexdigest(),
    ]).encode()
    return {
        "X-TYBot-Timestamp": str(stamp), "X-TYBot-Nonce": nonce,
        "X-TYBot-Signature": hmac.new(secret, message, hashlib.sha256).hexdigest(),
    }


def _verify(body: bytes, headers: dict, nonces=None) -> None:
    wire.verify_request(
        SECRET, method="POST", path=wire.COMPLETE_PATH, headers=headers, body=body,
        nonces=nonces or wire.NonceCache(),
    )


class SignatureTest(unittest.TestCase):
    def test_a_signed_request_is_accepted(self):
        body = _request_body()
        _verify(body, _headers(body))

    def test_a_wrong_key_is_refused(self):
        body = _request_body()
        with self.assertRaises(wire.WireError) as caught:
            _verify(body, _headers(body, secret=b"other"))
        self.assertEqual(caught.exception.code, "unauthorized")

    def test_a_changed_body_is_refused(self):
        body = _request_body()
        with self.assertRaises(wire.WireError):
            _verify(_request_body(question="다른 질문"), _headers(body))

    def test_an_old_timestamp_is_refused(self):
        body = _request_body()
        with self.assertRaises(wire.WireError):
            _verify(body, _headers(body, stamp=int(time.time()) - 300))

    def test_a_replayed_nonce_is_refused(self):
        body = _request_body()
        nonces = wire.NonceCache()
        headers = _headers(body)
        _verify(body, headers, nonces)
        with self.assertRaises(wire.WireError):
            _verify(body, headers, nonces)


class ResponseTest(unittest.TestCase):
    def setUp(self):
        self.request = wire.parse_request(_request_body())

    def test_the_example_answer_passes_the_contract(self):
        text, used = answer(self.request.question, self.request.evidence)
        body = json.loads(wire.build_response(self.request, text=text, evidence_ids=used, version="1.0.0"))
        self.assertEqual(body["schema"], wire.SCHEMA_RESPONSE)
        self.assertEqual(body["request_id"], "req-1")
        self.assertEqual(body["evidence_ids"], ["e1"])

    def test_a_source_line_is_refused_before_sending(self):
        with self.assertRaises(wire.WireError):
            wire.build_response(self.request, text="답. 출처: 어딘가", evidence_ids=["e1"], version="1")

    def test_unknown_evidence_is_refused_before_sending(self):
        with self.assertRaises(wire.WireError):
            wire.build_response(self.request, text="답", evidence_ids=["e9"], version="1")

    def test_errors_carry_only_known_codes(self):
        self.assertEqual(json.loads(wire.error_body("something odd"))["error"]["code"], "internal_error")


if __name__ == "__main__":
    unittest.main()
