"""격리 런타임 전문 봇 어댑터 — `execution_mode = 'http'` (B-38 실행 경로).

설계: `docs/design/bot-registration.md` §4단계 · `docs/design/specialist-runtime-v2.md`

콘솔에서 등록·배포한 **독립 실행 봇**을 Master 가 부르는 자리다. 전송·계약은 이미 있는
것을 그대로 쓴다.

- 전송: `specialist_http.UnixSocketTransport` — `/run/tybot-subbots/<key>/http.sock`
- 계약: `specialist_wire` v2 — 요청 서명, 응답 서명·형식·버전 검사
- 차단: `specialist_http.CircuitBreaker` — 연속 실패·위반률이면 라우팅만 닫는다

## 무엇을 넘기고 무엇을 안 넘기나

넘기는 것은 **질문과 권한 필터를 끝낸 근거 텍스트**뿐이다(`request_from_authorized`).
파일 경로·채널 ID·사용자 이메일은 없다. 받는 것은 **문장뿐**이고 출처는 Master 가
붙인다(원칙 2). 근거가 없으면 부르지 않는다 — 봇이 자기 기억으로 답하게 된다.

## 실패하면

예외를 낸다. `specialist_contract.execute` 가 그것을 받아 **Master 가 답한다.**
재시도하지 않는다 — 한 질문이 봇에서 두 번 처리된다.
"""
from __future__ import annotations

import logging
import os
import time

from . import specialist_http
from . import specialist_wire as wire

log = logging.getLogger("tybot.specialist_runtime_adapter")

#: 서명 키·승인 버전을 다시 읽기까지. 배포가 바뀌면 이 시간 안에 따라간다.
SETTINGS_TTL_SECONDS = 60

_breakers: dict[str, specialist_http.CircuitBreaker] = {}
_settings: dict[str, tuple[float, bytes, str]] = {}


class RuntimeAdapterError(RuntimeError):
    """`<코드>: <사유>` — 앞의 코드가 콘솔 호출 기록에 남는다."""


def breaker(key: str) -> specialist_http.CircuitBreaker:
    return _breakers.setdefault(key, specialist_http.CircuitBreaker())


def clear_cache() -> None:
    _settings.clear()


def _load_settings(key: str) -> tuple[bytes, str]:
    """`(서명 키, 승인 버전)`. **운영 중인 배포가 없으면 부르지 않는다.**"""
    now = time.monotonic()
    cached = _settings.get(key)
    if cached and cached[0] > now:
        return cached[1], cached[2]
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeAdapterError("runtime-unconfigured: DATABASE_URL 이 없습니다")
    import psycopg

    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.release_ref
              FROM specialist_deployment d
              JOIN specialist_build b ON b.id = d.build_id
              JOIN specialist_source s ON s.id = b.source_id
             WHERE d.specialist = %s AND d.state = 'active' AND d.health = 'ok'
            """,
            (key,),
        )
        deployment = cur.fetchone()
        cur.execute(
            "SELECT ciphertext FROM specialist_runtime_secret"
            " WHERE specialist = %s AND kind = 'hmac' AND enabled",
            (key,),
        )
        secret_row = cur.fetchone()
    if deployment is None:
        raise RuntimeAdapterError("runtime-inactive: 운영 중인 배포가 없습니다")
    if secret_row is None:
        raise RuntimeAdapterError("runtime-secret-missing: 서명 키가 없습니다")
    from .console.workspace_store import _fernet

    secret = _fernet().decrypt(str(secret_row["ciphertext"]).encode("ascii"))
    # 실행기가 「태그 = v + 매니페스트 버전」 을 확인하고 빌드했다. 응답 버전은 이것과 같아야 한다.
    version = str(deployment["release_ref"]).removeprefix("v")
    _settings[key] = (now + SETTINGS_TTL_SECONDS, secret, version)
    return secret, version


class RuntimeSpecialist:
    """`specialist_contract.SpecialistAdapter` 를 만족한다. 문장만 돌려준다."""

    def __init__(self, key: str, *, transport=None, settings=None) -> None:
        self.key = key
        self._transport = transport
        self._settings = settings or _load_settings
        self.last_model = f"runtime:{key}"
        self.last_provider = "tybot-runtime"
        self.last_cost_usd = 0.0
        self.last_stop_reason = ""
        self.last_error_code = ""
        self.input_tokens = 0
        self.output_tokens = 0
        self.phase = "discovery"

    def complete(self, request) -> str:
        if not request.evidence:
            # 근거 없이 부르면 봇이 자기 색인이나 기억으로 답한다.
            raise RuntimeAdapterError("no-evidence: 근거 없는 질문은 보내지 않습니다")
        secret, version = self._settings(self.key)
        deadline = getattr(request, "deadline", None)
        budget_ms = wire.DEADLINE_MS
        if deadline is not None:
            budget_ms = int(min(budget_ms, max(0.0, deadline.call_timeout()) * 1000))
        if budget_ms < 1000:
            raise RuntimeAdapterError("specialist-timeout: 남은 시간이 없습니다")
        try:
            runtime_request = wire.request_from_authorized(
                request.question, request.evidence, deadline_ms=budget_ms,
            )
        except wire.WireViolation as exc:
            raise RuntimeAdapterError(f"bad-request: {exc}") from exc
        transport = self._transport or specialist_http.UnixSocketTransport(
            specialist_http.socket_path(self.key)
        )
        outcome = specialist_http.call(
            transport, request=runtime_request, secret=secret,
            expected_version=version, breaker=breaker(self.key),
        )
        if not outcome.ok:
            self.last_error_code = outcome.error_code
            raise RuntimeAdapterError(f"{outcome.error_code}: 전문 봇 런타임 호출 실패")
        answer = outcome.answer
        self.input_tokens += answer.input_tokens
        self.output_tokens += answer.output_tokens
        return answer.text
