"""호출 전 입력 관문 — 모든 `Router.complete()` 가 provider 에 보내기 전에 입력 크기를 잰다.

2026-12-17 VIPBot 「최근 1주일 … top 10」 이 `prompt is too long: 1127030 tokens > 1000000
maximum` 400 으로 실패했다. 요약 경로가 근거를 상한 없이 모았고, 게이트웨이는 `글자 수 // 4`
로 **비용만** 어림했지 모델 문맥 창은 보지 않았다. 그 400 원문(요청 ID 포함)이 사용자 답변에
붙었다.

## 무엇을 재나

시스템 프롬프트 · 사용자 문맥 · 근거(모두 `messages` 안) · 도구 정의 · 출력 예약(`max_tokens`)
을 **함께** 본다. 허용 입력 = `ModelSpec.max_input_tokens − max_tokens − 여유`.

## 어떻게 재나 — 글자 수로 단정하지 않는다

1. **UTF-8 바이트 상한(`utf8_bound`)** — Claude·GPT 토크나이저는 바이트 수준 BPE 라 토큰
   하나가 **적어도 1바이트**를 덮는다. 그래서 「텍스트 바이트 수 ≥ 텍스트 토큰 수」 이고, 역할
   표지 같은 틀 토큰은 메시지당·요청당 여유로 더한다. 한국어는 글자당 3바이트라 실제보다
   2~3배 크게 나온다 — **넘치지 않는 쪽**의 오차다. 이미지·PDF 블록은 base64 길이가 아니라
   블록 상한(이미지 1장 · PDF 쪽 수)으로 센다.
2. 상한이 허용치 안이면 **추가 호출 없이** 통과한다(대부분의 호출 — 지연 0).
3. 넘으면 provider 의 토큰 계산 API(`count_tokens`, Anthropic `messages.count_tokens` — 과금
   없음, 별도 rate limit, 수백 ms)로 정확히 센다. 그 값이 허용치 안이면 통과한다.
4. 계산 API 가 없거나 실패하면 상한을 그대로 믿고 막는다(막는 쪽이 기본값).

막으면 `InputBudgetExceeded` 다. 호출자는 **더 좁은 입력으로만** 다시 계획한다.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

from .base import InputBudgetExceeded, Message, ModelSpec, ToolSpec

logger = logging.getLogger("tybot.gateway")

#: 메시지 하나의 역할 표지·구분 토큰 여유.
MESSAGE_OVERHEAD_TOKENS = 16
#: 요청 하나의 틀(시스템 래퍼·도구 사용 안내 등) 여유.
REQUEST_OVERHEAD_TOKENS = 512
#: 허용치에서 떼어 두는 비율. provider 의 내부 틀이 달라져도 경계에서 400 이 나지 않게.
SAFETY_RATIO = 0.02
#: 이미지 한 장의 토큰 상한. Claude 최대 해상도 ≈ 4.8K, Gemini 타일 258 — 둘 다 덮는다.
IMAGE_TOKEN_CEILING = 6_000
#: PDF 한 쪽의 토큰 상한(쪽 텍스트 + 쪽 이미지). 쪽 수를 못 세면 디코딩 바이트를 쓴다.
PDF_PAGE_TOKEN_CEILING = 6_000

METHOD_BOUND = "utf8_bound"
METHOD_COUNT = "count_tokens"
METHOD_PROVIDER = "provider_rejected"

_PDF_PAGE = re.compile(rb"/Type\s*/Page(?!s)")
# provider 가 같은 이유로 거절한 400 의 문구. 원문은 사용자에게 보내지 않는다(코드만).
_TOO_LONG = re.compile(
    r"prompt is too long|context(?:_| )length|maximum context|too many (?:input )?tokens"
    r"|input (?:is )?too long|exceeds? (?:the )?(?:context|token) (?:window|limit)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class InputEstimate:
    """관문 판정 한 번. `tokens` 는 `method` 로 잰 값이다(상한이거나 provider 계산)."""

    tokens: int
    method: str
    limit: int
    output_reserve: int
    bound: int


def allowed_input(spec: ModelSpec, max_tokens: int) -> int:
    """이 모델·출력 예약에서 보낼 수 있는 입력 토큰 수(여유를 뺀 값). 0 이하일 수 있다."""
    window = int(getattr(spec, "max_input_tokens", 0) or 0)
    usable = window - max(0, int(max_tokens))
    return int(usable - window * SAFETY_RATIO)


def _block_bound(block: dict) -> int:
    kind = str(block.get("type") or "")
    if kind == "image":
        return IMAGE_TOKEN_CEILING
    if kind == "document":
        source = block.get("source") if isinstance(block.get("source"), dict) else {}
        data = source.get("data") if isinstance(source, dict) else None
        if isinstance(data, str) and source.get("type") == "base64":
            try:
                raw = base64.b64decode(data, validate=False)
            except (binascii.Error, ValueError):
                return len(data.encode("utf-8"))
            if str(source.get("media_type") or "") == "application/pdf":
                pages = len(_PDF_PAGE.findall(raw))
                if pages:
                    return pages * PDF_PAGE_TOKEN_CEILING
            return len(raw)
        if isinstance(data, str):  # text document
            return len(data.encode("utf-8"))
        return PDF_PAGE_TOKEN_CEILING
    total = 0
    for key, value in block.items():
        if key == "type":
            continue
        if isinstance(value, str):
            total += len(value.encode("utf-8"))
        elif isinstance(value, dict):
            total += _block_bound(value)
        elif isinstance(value, list):
            total += sum(_block_bound(v) for v in value if isinstance(v, dict))
            total += sum(len(v.encode("utf-8")) for v in value if isinstance(v, str))
    return total


def _content_bound(content: str | list[dict]) -> int:
    if isinstance(content, str):
        return len(content.encode("utf-8"))
    return sum(_block_bound(block) for block in content if isinstance(block, dict))


def utf8_upper_bound(messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> int:
    """입력 토큰의 **상한**. 텍스트는 UTF-8 바이트, 블록은 블록 상한, 틀은 고정 여유."""
    total = REQUEST_OVERHEAD_TOKENS
    for message in messages:
        total += MESSAGE_OVERHEAD_TOKENS + _content_bound(message.content)
    for tool in tools:
        total += MESSAGE_OVERHEAD_TOKENS + len(
            json.dumps(
                {"name": tool.name, "description": tool.description, "schema": tool.input_schema},
                ensure_ascii=False,
            ).encode("utf-8")
        )
    return total


def text_upper_bound(text: str) -> int:
    """근거 블록을 고를 때 쓰는 같은 상한(틀 여유 없이). 호출부 예산 계획용."""
    return len(str(text or "").encode("utf-8"))


def check(
    spec: ModelSpec,
    messages: Sequence[Message],
    *,
    max_tokens: int,
    tools: Sequence[ToolSpec] = (),
    provider=None,
    timeout_seconds: float | None = None,
) -> InputEstimate:
    """허용치 안이면 판정을 돌려주고, 넘으면 `InputBudgetExceeded`. provider 는 부르지 않는다."""
    limit = allowed_input(spec, max_tokens)
    bound = utf8_upper_bound(messages, tools)
    if bound <= limit:
        return InputEstimate(bound, METHOD_BOUND, limit, int(max_tokens), bound)
    counter = getattr(provider, "count_tokens", None) if provider is not None else None
    if callable(counter):
        try:
            kwargs = {"tools": tools} if tools else {}
            if timeout_seconds is not None:
                kwargs["timeout_seconds"] = timeout_seconds
            counted = int(counter(spec, messages, **kwargs))
        except Exception as exc:  # noqa: BLE001 - 계산 실패는 상한으로 막는다
            logger.warning(
                "llm_input_count 실패 model=%s error=%s — 상한(%d)으로 판정",
                spec.model,
                type(exc).__name__,
                bound,
            )
        else:
            # 계산 API 는 틀 토큰을 이미 포함한다. 같은 비율 여유는 `limit` 에 들어 있다.
            if counted <= limit:
                return InputEstimate(counted, METHOD_COUNT, limit, int(max_tokens), bound)
            raise InputBudgetExceeded(
                model=spec.model,
                input_tokens=counted,
                limit=limit,
                method=METHOD_COUNT,
                output_reserve=int(max_tokens),
            )
    raise InputBudgetExceeded(
        model=spec.model,
        input_tokens=bound,
        limit=limit,
        method=METHOD_BOUND,
        output_reserve=int(max_tokens),
    )


def is_too_long_error(exc: BaseException) -> bool:
    """provider 400 이 「입력이 너무 길다」 인가. 관문을 지났는데 provider 가 거절한 경우다."""
    status = getattr(exc, "status_code", None)
    if status not in (None, 400, 413):
        return False
    return bool(_TOO_LONG.search(str(exc)))


def provider_tokens(exc: BaseException) -> int:
    """`prompt is too long: 1127030 tokens > …` 에서 앞 숫자. 못 찾으면 0."""
    match = re.search(r"(\d[\d,]{3,})\s*tokens?\s*>", str(exc))
    return int(match.group(1).replace(",", "")) if match else 0


__all__ = [
    "IMAGE_TOKEN_CEILING",
    "METHOD_BOUND",
    "METHOD_COUNT",
    "METHOD_PROVIDER",
    "InputEstimate",
    "allowed_input",
    "check",
    "is_too_long_error",
    "provider_tokens",
    "text_upper_bound",
    "utf8_upper_bound",
]
