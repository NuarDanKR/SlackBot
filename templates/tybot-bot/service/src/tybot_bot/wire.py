"""TYBot Master 와 주고받는 규격(v2) — 서명 확인 · 요청 검사 · 응답 조립.

이 파일은 **고치지 마세요.** Master 쪽 `tybot.specialist_wire` 와 한 글자라도 갈리면
Master 는 응답을 버리고 직접 답합니다(봇이 아무 말도 안 하는 것처럼 보입니다).

## 지켜야 하는 경계

- 들어오는 것: 질문과 **권한 필터를 마친 근거**뿐입니다. 근거 `id` 는 이 요청 안에서만
  유효한 임의 값(`e1`, `e2` …)입니다.
- 나가는 것: **답변 문장뿐**입니다. 출처·링크는 Master 가 붙입니다. 응답에 `출처:`,
  Slack 링크, `file://`, `<script`, `<iframe` 이 있으면 Master 가 버립니다.
- 답변이 기대는 근거를 `evidence_ids` 로 밝혀야 합니다. 받지 않은 근거를 적으면 버립니다.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass

SCHEMA_REQUEST = "tybot.specialist.request/v2"
SCHEMA_RESPONSE = "tybot.specialist.response/v2"
CONTRACT_VERSION = "v2"
HEALTH_PATH = "/v1/health"
COMPLETE_PATH = "/v1/complete"
MAX_REQUEST_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
CLOCK_SKEW_SECONDS = 30
NONCE_TTL_SECONDS = 120

ERROR_CODES = frozenset({
    "bad_request", "unauthorized", "unsupported_contract",
    "overloaded", "internal_error", "upstream_error",
})
FORBIDDEN = ("출처:", "slack.com/archives/", "file://", "<script", "<iframe")
_EVIDENCE_ID_RE = re.compile(r"^e[0-9]{1,4}$")


class WireError(Exception):
    """요청을 받을 수 없다. `code` 는 `ERROR_CODES` 중 하나다."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code if code in ERROR_CODES else "internal_error"


@dataclass(frozen=True)
class Evidence:
    id: str
    text: str


@dataclass(frozen=True)
class Request:
    request_id: str
    workspace: str
    question: str
    evidence: tuple[Evidence, ...]
    max_output_chars: int


# --- 서명 ----------------------------------------------------------------------

def _canonical(*, method: str, path: str, timestamp: int, nonce: str, body: bytes) -> bytes:
    digest = hashlib.sha256(body).hexdigest()
    return "\n".join([method.upper(), path, str(timestamp), nonce, digest]).encode("utf-8")


def _sign(secret: bytes, message: bytes) -> str:
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


class NonceCache:
    """같은 서명을 두 번 받지 않는다(재생 공격). 메모리에만 둔다."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}

    def check_and_remember(self, nonce: str, now: float) -> bool:
        for key, at in list(self._seen.items()):
            if now - at > NONCE_TTL_SECONDS:
                del self._seen[key]
        if nonce in self._seen:
            return False
        self._seen[nonce] = now
        return True


def verify_request(
    secret: bytes, *, method: str, path: str, headers: dict[str, str], body: bytes,
    nonces: NonceCache, now: float | None = None,
) -> None:
    """Master 가 보낸 요청인지 확인한다. 아니면 `WireError('unauthorized')`."""
    lowered = {k.lower(): v for k, v in headers.items()}
    stamp_raw = lowered.get("x-tybot-timestamp", "")
    nonce = lowered.get("x-tybot-nonce", "")
    provided = lowered.get("x-tybot-signature", "")
    if not stamp_raw.isdigit() or not nonce or not provided:
        raise WireError("unauthorized")
    current = time.time() if now is None else now
    if abs(current - int(stamp_raw)) > CLOCK_SKEW_SECONDS:
        raise WireError("unauthorized")
    expected = _sign(secret, _canonical(
        method=method, path=path, timestamp=int(stamp_raw), nonce=nonce, body=body,
    ))
    if not hmac.compare_digest(expected, provided.strip()):
        raise WireError("unauthorized")
    if not nonces.check_and_remember(nonce, current):
        raise WireError("unauthorized")


def response_signature(secret: bytes, *, request_id: str, body: bytes) -> str:
    return _sign(secret, f"{request_id}\n{hashlib.sha256(body).hexdigest()}".encode())


# --- 요청 · 응답 -----------------------------------------------------------------

def parse_request(raw: bytes) -> Request:
    if len(raw) > MAX_REQUEST_BYTES:
        raise WireError("bad_request")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WireError("bad_request") from exc
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA_REQUEST:
        raise WireError("unsupported_contract")
    evidence = payload.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise WireError("bad_request")
    items = []
    for row in evidence:
        if not isinstance(row, dict) or not _EVIDENCE_ID_RE.match(str(row.get("id", ""))):
            raise WireError("bad_request")
        items.append(Evidence(id=str(row["id"]), text=str(row.get("text") or "")))
    limits = payload.get("limits") if isinstance(payload.get("limits"), dict) else {}
    question = str(payload.get("question") or "").strip()
    request_id = str(payload.get("request_id") or "")
    if not question or not request_id:
        raise WireError("bad_request")
    return Request(
        request_id=request_id,
        workspace=str(payload.get("workspace") or ""),
        question=question,
        evidence=tuple(items),
        max_output_chars=int(limits.get("max_output_chars") or 3000),
    )


def build_response(
    request: Request, *, text: str, evidence_ids: list[str], version: str,
    input_tokens: int = 0, output_tokens: int = 0,
) -> bytes:
    """응답 본문. Master 가 버릴 응답은 **보내기 전에** 여기서 막는다."""
    text = text.strip()
    if not text:
        raise WireError("internal_error", "빈 답변")
    if len(text) > request.max_output_chars:
        raise WireError("internal_error", "답변이 길이 상한을 넘습니다")
    lowered = text.lower()
    if any(needle in text or needle in lowered for needle in FORBIDDEN):
        raise WireError("internal_error", "출처·링크·스크립트는 답변에 넣지 않습니다")
    given = {e.id for e in request.evidence}
    if not evidence_ids or set(evidence_ids) - given:
        raise WireError("internal_error", "받은 근거만 evidence_ids 로 밝힙니다")
    body = json.dumps({
        "schema": SCHEMA_RESPONSE,
        "request_id": request.request_id,
        "contract_version": CONTRACT_VERSION,
        "version": version,
        "text": text,
        "evidence_ids": evidence_ids,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(body) > MAX_RESPONSE_BYTES:
        raise WireError("internal_error", "응답이 크기 상한을 넘습니다")
    return body


def error_body(code: str) -> bytes:
    """오류 응답. 정해진 코드만 보낸다 — 내부 메시지를 싣지 않는다."""
    safe = code if code in ERROR_CODES else "internal_error"
    return json.dumps({"error": {"code": safe}}).encode("utf-8")


def health_body(version: str) -> bytes:
    return json.dumps({
        "status": "ok", "contract_version": CONTRACT_VERSION, "version": version,
    }).encode("utf-8")
