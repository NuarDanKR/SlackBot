"""게이트웨이 공통 타입 및 프로바이더 프로토콜."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable


class ProviderTimeout(TimeoutError):
    """Provider 호출이 시간 안에 끝나지 않았다.

    **거절과 구별한다.** 400·401 은 고칠 것이 있고 timeout 은 다시 시도하거나
    예산을 늘릴 일이다 — 한 코드로 뭉치면 둘 다 "Provider 오류" 로만 보인다.
    """


class InputBudgetExceeded(ValueError):
    """모델 입력 한도를 넘는 요청을 **보내기 전에** 막았다(또는 provider 가 같은 이유로 거절했다).

    2026-12-17 VIPBot 「top 10」 이 `prompt is too long: 1127030 tokens > 1000000` 400 으로
    실패했고, 그 원문(요청 ID 포함)이 사용자 답변에 그대로 붙었다. 이 예외는 **고정 코드**와
    숫자만 든다 — 사용자 문구는 `failures.failure_message` 가 코드로 만든다.

    호출자는 이 예외를 받으면 **더 좁은 입력으로만** 다시 계획한다. 같은 입력을 다시 보내면
    같은 400 이고 비용·지연만 는다.
    """

    code = "input-too-large"

    def __init__(
        self,
        *,
        model: str,
        input_tokens: int,
        limit: int,
        method: str,
        output_reserve: int = 0,
    ) -> None:
        self.model = model
        self.input_tokens = int(input_tokens)
        self.limit = int(limit)
        self.method = method
        self.output_reserve = int(output_reserve)
        super().__init__(
            f"{self.code} model={model} input_tokens={self.input_tokens} "
            f"limit={self.limit} method={method}"
        )


class Sensitivity(str, Enum):  # noqa: UP042 - StrEnum 은 3.11+ 이지만 기존 직렬화 호환 유지
    """데이터 민감도. 민감도별로 허용 프로바이더를 제한한다."""

    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"

    def rank(self) -> int:
        return {"public": 0, "internal": 1, "confidential": 2}[self.value]


@dataclass
class Message:
    role: str  # "system" | "user" | "assistant"
    # 기본 답변은 문자열만 사용한다. 일부 게이트웨이 호출자는 콘텐츠 블록도 지원한다.
    content: str | list[dict]


@dataclass
class ModelSpec:
    """모델 레지스트리 항목."""

    model: str
    provider: str
    # 100만 토큰당 USD 단가
    input_price_per_mtok: float
    output_price_per_mtok: float
    # 이 모델로 처리 허용되는 최대 민감도(이하 민감도만 허용)
    max_sensitivity: Sensitivity
    # `temperature`·`top_p`·`top_k` 를 받는가.
    #
    # **모델이 정하는 사실이라 레지스트리가 들고 있어야 한다.** 프로바이더에
    # 모델 이름 목록을 박으면 새 모델이 늘 때마다 그 목록이 썩고, 그 고장은
    # **그 모델을 지정한 전문 봇만** 조용히 폴백하는 모양으로 나타난다.
    # 실제로 그렇게 두 번 걸렸다(`system` 형식 → `temperature`, 2026-09-08).
    #
    # Opus 5·4.8·4.7 과 Sonnet 5 는 샘플링 파라미터를 제거했고 보내면 400 이다.
    # Haiku 4.5·Sonnet 4.6·Opus 4.6 은 받는다.
    supports_sampling: bool = True
    # Anthropic 5분 prompt cache 기본 배율. 다른 provider는 이 값을 쓰지 않는다.
    # 모델별 cache read 할인이 다를 수 있어 레지스트리가 사실을 소유한다.
    cache_write_5m_multiplier: float = 1.25
    cache_read_multiplier: float = 0.10
    # 문맥 창(입력 + 출력 `max_tokens`) 토큰 수. **모델이 정하는 사실**이라 레지스트리가 든다.
    # 호출 전 관문(`gateway.input_budget`)이 「입력 ≤ 이 값 − max_tokens − 여유」 를 본다.
    # 모르는 모델은 작은 값(200K)으로 막는 쪽이 기본이다 — 크게 잡으면 400 을 provider 가 낸다.
    max_input_tokens: int = 200_000

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens / 1_000_000 * self.input_price_per_mtok
            + output_tokens / 1_000_000 * self.output_price_per_mtok
        )

    def cost_with_cache(
        self,
        *,
        input_tokens: int,
        cache_creation_input_tokens: int,
        cache_read_input_tokens: int,
        output_tokens: int,
    ) -> float:
        """Provider가 보고한 cache 구간별 실제 입력 단가를 적용한다."""
        weighted_input = (
            input_tokens
            + cache_creation_input_tokens * self.cache_write_5m_multiplier
            + cache_read_input_tokens * self.cache_read_multiplier
        )
        return (
            weighted_input / 1_000_000 * self.input_price_per_mtok
            + output_tokens / 1_000_000 * self.output_price_per_mtok
        )


@dataclass(frozen=True)
class ToolSpec:
    """모델에게 주는 도구 하나.

    **설명문이 곧 규칙이다.** 「결과가 없다고 낱말을 바꿔 다시 부르지 말 것」 같은
    지시는 시스템 프롬프트가 아니라 여기 적어야 모델이 그 도구를 부르는 순간에 본다.
    """

    name: str
    description: str
    input_schema: dict


@dataclass(frozen=True)
class ToolCall:
    """모델이 부른 도구. `id` 를 그대로 결과에 붙여 돌려줘야 짝이 맞는다."""

    id: str
    name: str
    input: dict


@dataclass
class LLMResponse:
    text: str
    model: str
    provider: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    raw: object | None = None
    # 도구를 준 호출에서만 채워진다. **루프는 호출부가 돈다** — 게이트웨이는
    # 전송이고, 무엇을 몇 번 부를지는 정책이라 여기서 정하지 않는다.
    tool_calls: tuple[ToolCall, ...] = ()
    stop_reason: str = ""
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    # Provider 요청에 실제 cache_control 접두사를 넣었는가. 토큰 수가 0인
    # 첫 요청·최소 길이 미달도 cache miss 분모에는 들어가야 한다.
    prompt_cache_eligible: bool = False
    # B-85 opt-in exact response cache. A hit never represents provider usage;
    # the saved values are audit-only counters for the avoided call.
    response_cache_hit: bool = False
    response_cache_saved_input_tokens: int = 0
    response_cache_saved_output_tokens: int = 0
    response_cache_saved_usd: float = 0.0
    # 호출 전 입력 관문이 잰 값(`gateway.input_budget`). QA 에 그대로 남긴다.
    # method: `utf8_bound`(바이트 상한) · `count_tokens`(provider 계산) · ``(관문을 안 거침: 캐시 적중)
    input_estimate_tokens: int = 0
    input_estimate_method: str = ""
    input_limit_tokens: int = 0

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)


@runtime_checkable
class Provider(Protocol):
    """LLM 프로바이더 어댑터. 실제 SDK 호출은 구현체에서 lazy import."""

    name: str

    def complete(
        self,
        spec: ModelSpec,
        messages: Sequence[Message],
        *,
        max_tokens: int = 1024,
        temperature: float = 0.0,
        tools: Sequence[ToolSpec] = (),
        # **SDK 에 실제로 건다.** 없으면 느린 호출 하나가 바깥 예산을 통째로
        # 먹고, 우리는 취소할 수 없는 스레드만 남긴다(2026-09-16 장애 §2.1).
        timeout_seconds: float | None = None,
    ) -> LLMResponse: ...


# 프로바이더 오류에서 **사람이 조치할 수 있는 만큼**을 뽑는다.
#
# 2026-09-08 실측: 로그에 `error=BadRequestError` 만 남아 있었다. 400 은 요청
# 형태가 틀렸다는 뜻이고 그 이유는 응답 본문에 적혀 있는데, 우리는 예외 **종류**만
# 찍고 본문을 버렸다. 그래서 「모델 이름이 없는 값인가 / 입력이 너무 긴가 /
# 파라미터가 틀렸나」 를 가릴 수 없었다.
#
# 메시지를 자르는 이유: 400 중에는 문제가 된 필드를 되돌려 주는 것이 있고, 그 안에
# 근거 본문 조각이 섞일 수 있다. 구조적 오류(모델 이름·파라미터)는 짧으므로
# 앞부분만으로 충분하고, 긴 것은 잘려 본문이 로그로 흐르지 않는다.
ERROR_REASON_LIMIT = 200


def error_reason(exc: BaseException, *, limit: int = ERROR_REASON_LIMIT) -> str:
    """`BadRequestError status=400 type=invalid_request_error msg=...` 꼴 한 줄."""
    parts = [type(exc).__name__]
    status = getattr(exc, "status_code", None)
    if status is not None:
        parts.append(f"status={status}")
    # SDK 는 오류 본문을 `body` 로 들고 있다. 종류(`type`)만 꺼낸다 — 그것이
    # 조치를 가른다(not_found_error 는 이름, invalid_request_error 는 요청).
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error")
        if isinstance(inner, dict) and inner.get("type"):
            parts.append(f"type={inner['type']}")
    message = str(exc).strip().replace("\n", " ")
    if message:
        parts.append(f"msg={message[:limit]}" + ("…" if len(message) > limit else ""))
    return " ".join(parts)
