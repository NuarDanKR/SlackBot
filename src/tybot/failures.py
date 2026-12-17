"""예외를 사용자에게 보여줄 한 줄로 바꾼다.

왜 필요한가 — 예전에는 요청 처리 중 예외가 나면 👀 반응만 붙고 답이 없었다.
사용자는 봇이 무시했다고 생각하고, 원인은 서버 로그를 보는 사람만 알 수 있었다.
'조용한 고장'을 사용자에게 드러내는 마지막 겹이다.

두 가지 규칙:
1. **시크릿 금지** — 키·토큰 값은 어떤 경로로도 문구에 넣지 않는다.
2. **스택트레이스 금지** — Slack 에 남는 내용은 채널 기록이 되고 검색 대상이 된다.
   상세는 journald 에만 남긴다.
"""
from __future__ import annotations

import re

AUTH = (
    "⚠️ LLM 인증에 실패했습니다(401). 답변을 만들 수 없습니다.\n"
    "서버 관리자: `ANTHROPIC_API_KEY` 를 확인하세요 — 만료·오타이거나 값에 "
    "줄바꿈·공백이 섞였을 수 있습니다. 점검: `scripts/check_env.py`"
)
RATE = "⚠️ 호출 한도에 걸렸습니다. 잠시 뒤 다시 불러주세요."
SCOPE = (
    "⚠️ Slack 권한이 부족해 처리하지 못했습니다.\n"
    "서버 관리자: 앱 스코프(매니페스트)를 확인하세요."
)
WRITE = (
    "⚠️ 저장 경로에 쓸 수 없습니다. 원문이 저장되지 않습니다.\n"
    "서버 관리자: `ARCHIVE_DIR`/`QA_LOG_DIR` 설정과 디렉터리 권한을 확인하세요."
)
#: 입력 한도 초과(2026-12-17 VIPBot top 10). provider 400 원문·요청 ID 는 싣지 않는다.
INPUT_TOO_LARGE = (
    "⚠️ 요청 범위가 너무 넓어 한 번에 처리하지 못했습니다. "
    "기간·채널·주제를 좁혀 다시 요청해 주세요.\n"
    "관리자 확인용 코드: `input-too-large`"
)
# provider HTTP 오류의 흔적. 이런 예외의 문구에는 요청 본문 조각·요청 ID 가 섞이므로
# 사용자 답변에는 **고정 코드**만 싣는다(상세는 journald 의 `error_reason`).
_PROVIDER_ERROR = re.compile(r"Error code: \d{3}|request_id|\breq_[A-Za-z0-9]{6,}")


def failure_message(e: Exception) -> str:
    """예외 → 사용자용 문구. 조치 주체(사용자/관리자)를 문구에 밝힌다."""
    from .intent import PlanningUnavailable

    if isinstance(e, PlanningUnavailable):
        return (
            "⚠️ 지금은 요청을 분류할 수 없어 답변을 만들지 않았습니다. "
            "잠시 뒤 다시 요청해 주세요."
        )
    from .gateway.base import InputBudgetExceeded
    from .gateway.input_budget import is_too_long_error

    if isinstance(e, InputBudgetExceeded):
        return INPUT_TOO_LARGE
    s = f"{e.__class__.__name__}: {e}"
    low = s.lower()
    status = getattr(e, "status_code", None)
    provider_error = isinstance(status, int) or bool(_PROVIDER_ERROR.search(s))
    if provider_error and is_too_long_error(e):
        return INPUT_TOO_LARGE

    # 비용 상한 등 우리가 직접 만든 한국어 메시지는 그대로 보여주는 게 가장 정확하다.
    if "한도" in s or "상한" in s:
        return f"⚠️ {e}"
    if "authentication" in low or "api key" in low or "401" in s:
        return AUTH
    if "rate" in low and "limit" in low:
        return RATE
    if "429" in s:
        return RATE
    if "missing_scope" in low or "not_allowed" in low or "not_authed" in low:
        return SCOPE
    if "read-only" in low or "readonly" in low or "permission denied" in low:
        return WRITE
    if provider_error:
        code = f"llm-provider-{status}" if isinstance(status, int) else "llm-provider-error"
        return (
            "⚠️ LLM 요청이 거절돼 답변을 만들지 못했습니다.\n"
            f"관리자 확인용 코드: `{code}`"
        )
    return (
        "⚠️ 요청을 처리하다 오류가 났습니다. 답변을 만들지 못했습니다.\n"
        f"관리자 확인용: `{s[:200]}`"
    )
