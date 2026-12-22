"""선언형 봇 profile — 공유 `WorkspaceBot` 런타임 위의 봇은 이것으로만 다르다 (B-105).

## 왜 profile 인가 (2026-12-08 오너 결정)

봇마다 프로세스·서비스·Socket Mode 연결·RPC worker·아카이브 writer·LLM gateway 를
따로 두면, 권한 판정·비용 원장·봇 발언 제외가 봇 수만큼 복제되고 하나만 느슨해도
전체가 샌다. VIPBot 이 이미 보여 주듯 **같은 엔진에서 모델·근거 범위·프롬프트·전달
형식만 바꾸면 된다.** 그 「만」 을 코드가 아니라 데이터로 적는 것이 profile 이다.

## profile 이 할 수 없는 것

- 코드를 싣지 못한다. hook 은 **이미 등록된 이름** 중에서 고를 뿐이다(`HOOKS`)
- 실행 단위를 만들지 못한다. entrypoint·command·service·socket·port·token·env 같은
  키는 **모르는 키**로 거절된다 — 거절 코드에 「독립 런타임」 을 따로 적어 이유가 보이게 한다
- 레지스트리에 없는 모델을 고르지 못한다(`gateway/router.py` DEFAULT_REGISTRY)
- 비용 상한 없이 존재하지 못한다

설계: docs/design/shared-runtime-auto-digest.md §A
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass

#: 봇 키. 카탈로그(`bot_catalog.key`)와 같은 규칙이다(`console.bot_admin.BOT_KEY_RE`).
KEY_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")

#: 모든 profile 이 같은 스키마 판을 쓴다. 판이 바뀌면 validator 가 먼저 바뀐다.
SCHEMA = "tybot-bot-profile/v1"

#: Slack 연결 출처. 토큰은 profile 에 없다 — 런타임이 DB 연결 정보에서 읽는다.
#: - `workspace`: 워크스페이스 레지스트리의 TYBot 연결
#: - `bot_connection`: `bot_connection`(카탈로그 key = profile key) 의 검증된 연결
SLACK_CONNECTIONS = ("workspace", "bot_connection")

#: 근거 정책. 권한 판정은 **코드가 소유한다** — profile 은 어느 판정기를 쓸지만 고른다.
#: - `requester_acl`: 요청자가 볼 수 있는 채널(TYBot 기본)
#: - `vip_access`: 관리자가 정한 VIP 근거 범위(`vip_access.authorize_slack`)
EVIDENCE_POLICIES = ("requester_acl", "vip_access")

#: 요약을 누가 쓰나 (B-106). `internal` 은 공통 엔진 한 경로(기본, 2026-12-10 P0-1),
#: `specialist` 는 Hermes 경유 — **퇴역한 옛 값**이다. 검증은 통과시키되(롤백 기록을 읽어야
#: 한다) 런타임이 읽으면 `legacy_specialist_rollout` 으로 표시한다(`bot_profile_store`).
SUMMARY_ENGINES = ("specialist", "internal")

#: 값을 적지 않은 profile 의 요약 경로. Hermes 요약 런타임은 폐지됐다(B-106).
DEFAULT_SUMMARY_ENGINE = "internal"

#: 허용 capability. 여기 없는 것을 적으면 거절한다.
CAPABILITIES = frozenset(
    {
        "answer",  # 질문에 답한다
        "summarize",  # 요약 요청에 답한다
        "realtime",  # 아카이브에 아직 없는 실시간 대화를 근거로 본다
        "autojoin",  # 명명 규칙 채널에 스스로 들어간다
        "operational",  # 운영 소유자 — 상태·운영 명령을 받는다(워크스페이스당 하나)
    }
)

#: 전달 정책 키.
DELIVERY_KEYS = frozenset({"private_answers", "prefer_canvas"})

#: 비용 풀(F 예산 분리). 대화형 질문은 `interactive` 다.
COST_POOLS = ("interactive",)

#: 등록된 hook 이름. 순수 함수만 — 네트워크·파일·DB 를 만지지 않는다.
#: 새 hook 은 여기와 구현(`bot_profile_hooks`)을 **같은 커밋**에서 더한다.
HOOKS = frozenset(
    {
        "strip_model_override",  # 사용자의 --model= 지정을 지운다(VIPBot)
    }
)

#: 조직장 보고 관점(B-109). 사실을 바꾸지 않고 정렬·강조·섹션만 바꾼다.
REPORT_PERSPECTIVES = ("none", "ceo", "cfo", "division_head", "neutral")

#: 독립 런타임을 뜻하는 키. 모르는 키로도 거절되지만, 이유를 사람이 읽게 따로 이름 붙인다.
RUNTIME_KEYS = frozenset(
    {
        "entrypoint",
        "command",
        "cmd",
        "exec",
        "service",
        "unit",
        "timer",
        "schedule",
        "socket",
        "port",
        "listen",
        "url",
        "endpoint",
        "image",
        "container",
        "token",
        "bot_token",
        "app_token",
        "api_key",
        "env",
        "environment",
        "secret",
    }
)

_TOP_KEYS = frozenset(
    {
        "schema",
        "key",
        "display_name",
        "slack_connection",
        "models",
        "evidence_policy",
        "prompts",
        "delivery",
        "capabilities",
        "cost",
        "report_perspective",
        "hooks",
        "summary_engine",
        "source",
        "business",
    }
)
_MODEL_ROLES = frozenset({"judge", "answer", "summary"})
_PROMPT_ROLES = frozenset({"answer", "summary", "advice", "interim_advice", "specialist"})
_COST_KEYS = frozenset({"pool", "daily_limit_usd"})

#: 프롬프트는 문자열이 아니라 **등록된 프롬프트 묶음 이름**을 가리킨다.
#: 문자열을 받으면 profile 이 권한·출처 규칙을 덮어쓰는 통로가 된다.
PROMPT_SETS = frozenset({"tybot", "vip_executive"})

#: B-114 업무 코드. 실행 형태는 **고정**이다 — 개발자는 진입 파일의 `handle(request)` 만
#: 쓰고 명령·이미지·포트·네트워크를 고르지 못한다. 계약: `business_runner`.
BUSINESS_RUNTIMES = ("python312",)
BUSINESS_HANDLER = "business/handler.py"
BUSINESS_CAPABILITIES = frozenset({"question", "requires_employee_id"})
#: 설계(§4.3·§7·§11)에 있으나 이 판에서 열지 않은 것. 적으면 이유가 보이게 따로 거절한다.
BUSINESS_RESERVED = frozenset({"network", "llm", "secrets", "write", "retain_result"})
_BUSINESS_KEYS = frozenset(
    {"runtime", "handler", "timeout_seconds", "max_result_bytes", "capabilities", "sha256"}
)
BUSINESS_TIMEOUT_DEFAULT = 10
BUSINESS_TIMEOUT_MAX = 60
BUSINESS_RESULT_DEFAULT = 16000
BUSINESS_RESULT_MIN = 1024
BUSINESS_RESULT_MAX = 64 * 1024


class BotProfileError(ValueError):
    """profile 이 스키마를 어겼다. `code` 는 사람이 읽을 수 있는 한 단어다."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class BusinessSpec:
    """승인 대상 업무 코드 선언. `sha256` 은 서버가 검역한 `business/` 파일의 해시다."""

    runtime: str
    handler: str
    timeout_seconds: int
    max_result_bytes: int
    capabilities: frozenset[str]
    sha256: str
    #: 승인 대상 태그의 버전(`source.tag` 에서). 업무 코드 요청에 싣는다.
    version: str = ""

    def has(self, capability: str) -> bool:
        return capability in self.capabilities


@dataclass(frozen=True)
class BotProfile:
    key: str
    display_name: str
    slack_connection: str
    judge_model: str
    answer_model: str
    summary_model: str
    evidence_policy: str
    prompt_set: str
    private_answers: bool
    prefer_canvas: bool
    capabilities: frozenset[str]
    cost_pool: str
    daily_limit_usd: float | None
    report_perspective: str
    hooks: tuple[str, ...]
    summary_engine: str
    answer_instructions: str = ""
    business: BusinessSpec | None = None

    def has(self, capability: str) -> bool:
        return capability in self.capabilities

    def workspace_bot_options(self) -> dict:
        """`WorkspaceBot` 생성자에 그대로 넘기는 값. profile 이 정하는 것은 이것뿐이다."""
        return {
            "bot_name": self.key,
            "realtime": self.has("realtime"),
            "autojoin": self.has("autojoin"),
            "operational_owner": self.has("operational"),
            "private_answers": self.private_answers,
            "prefer_canvas": self.prefer_canvas,
        }


def _registered_models() -> frozenset[str]:
    from .gateway.router import DEFAULT_REGISTRY

    return frozenset(DEFAULT_REGISTRY)


def _keys(section: str, value, allowed: frozenset[str]) -> Mapping:
    if not isinstance(value, Mapping):
        raise BotProfileError("invalid-type", section)
    unknown = sorted(set(value) - allowed)
    if unknown:
        runtime = sorted(set(unknown) & RUNTIME_KEYS)
        if runtime:
            raise BotProfileError("independent-runtime-denied", f"{section}: {', '.join(runtime)}")
        raise BotProfileError("unknown-key", f"{section}: {', '.join(unknown)}")
    return value


def _choice(name: str, value, allowed) -> str:
    text = str(value or "")
    if text not in allowed:
        raise BotProfileError("invalid-value", name)
    return text


def _bounded(name: str, value, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise BotProfileError("invalid-value", name)
    return value


def _business(value, version: str) -> BusinessSpec:
    section = _keys("business", value, _BUSINESS_KEYS)
    runtime = _choice("business.runtime", section.get("runtime"), BUSINESS_RUNTIMES)
    if section.get("handler") != BUSINESS_HANDLER:
        raise BotProfileError("business-handler-path")
    caps = section.get("capabilities", [])
    if not isinstance(caps, list | tuple) or not all(isinstance(c, str) for c in caps):
        raise BotProfileError("invalid-type", "business.capabilities")
    reserved = sorted(set(caps) & BUSINESS_RESERVED)
    if reserved:
        raise BotProfileError("business-capability-not-available", ", ".join(reserved))
    unknown = sorted(set(caps) - BUSINESS_CAPABILITIES)
    if unknown:
        raise BotProfileError("unknown-capability", "business: " + ", ".join(unknown))
    sha = str(section.get("sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise BotProfileError("business-source-required")
    return BusinessSpec(
        runtime=runtime,
        handler=BUSINESS_HANDLER,
        timeout_seconds=_bounded(
            "business.timeout_seconds",
            section.get("timeout_seconds", BUSINESS_TIMEOUT_DEFAULT), 1, BUSINESS_TIMEOUT_MAX,
        ),
        max_result_bytes=_bounded(
            "business.max_result_bytes",
            section.get("max_result_bytes", BUSINESS_RESULT_DEFAULT),
            BUSINESS_RESULT_MIN, BUSINESS_RESULT_MAX,
        ),
        capabilities=frozenset(caps),
        sha256=sha,
        version=version,
    )


def validate(raw: Mapping, *, models: frozenset[str] | None = None) -> BotProfile:
    """사전 하나를 검사해 profile 을 만든다. **모르는 것은 통과시키지 않는다.**"""
    data = _keys("profile", raw, _TOP_KEYS)
    if data.get("schema") != SCHEMA:
        raise BotProfileError("schema-mismatch", str(data.get("schema") or ""))
    key = str(data.get("key") or "")
    if not KEY_RE.fullmatch(key):
        raise BotProfileError("invalid-value", "key")
    name = str(data.get("display_name") or "").strip()
    if not name or len(name) > 60:
        raise BotProfileError("invalid-value", "display_name")

    known_models = _registered_models() if models is None else models
    model_map = _keys("models", data.get("models"), _MODEL_ROLES)
    if set(model_map) != _MODEL_ROLES:
        raise BotProfileError("missing-key", "models")
    for role, model in model_map.items():
        if str(model) not in known_models:
            raise BotProfileError("model-not-registered", f"models.{role}")

    prompts = _keys("prompts", data.get("prompts"), frozenset({"set", "answer"}))
    prompt_set = _choice("prompts.set", prompts.get("set"), PROMPT_SETS)
    instructions = prompts.get("answer", "")
    if not isinstance(instructions, str) or len(instructions.encode("utf-8")) > 16000:
        raise BotProfileError("invalid-value", "prompts.answer")
    if instructions or "source" in data or "business" in data:
        from .bot_repository import validate_source

        validate_source(data)
    business = None
    if "business" in data:
        business = _business(data["business"], str(data["source"]["tag"]).removeprefix("v"))

    delivery = _keys("delivery", data.get("delivery", {}), DELIVERY_KEYS)
    for flag, value in delivery.items():
        if not isinstance(value, bool):
            raise BotProfileError("invalid-type", f"delivery.{flag}")

    caps = data.get("capabilities")
    if not isinstance(caps, list | tuple) or not all(isinstance(c, str) for c in caps):
        raise BotProfileError("invalid-type", "capabilities")
    unknown_caps = sorted(set(caps) - CAPABILITIES)
    if unknown_caps:
        raise BotProfileError("unknown-capability", ", ".join(unknown_caps))

    cost = _keys("cost", data.get("cost"), _COST_KEYS)
    pool = _choice("cost.pool", cost.get("pool"), COST_POOLS)
    limit = cost.get("daily_limit_usd")
    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int | float):
            raise BotProfileError("invalid-type", "cost.daily_limit_usd")
        if not math.isfinite(float(limit)) or float(limit) <= 0:
            raise BotProfileError("invalid-value", "cost.daily_limit_usd")

    hooks = data.get("hooks", [])
    if not isinstance(hooks, list | tuple) or not all(isinstance(h, str) for h in hooks):
        raise BotProfileError("invalid-type", "hooks")
    unknown_hooks = sorted(set(hooks) - HOOKS)
    if unknown_hooks:
        raise BotProfileError("hook-not-registered", ", ".join(unknown_hooks))

    return BotProfile(
        key=key,
        display_name=name,
        slack_connection=_choice(
            "slack_connection", data.get("slack_connection"), SLACK_CONNECTIONS
        ),
        judge_model=str(model_map["judge"]),
        answer_model=str(model_map["answer"]),
        summary_model=str(model_map["summary"]),
        evidence_policy=_choice("evidence_policy", data.get("evidence_policy"), EVIDENCE_POLICIES),
        prompt_set=prompt_set,
        private_answers=bool(delivery.get("private_answers", False)),
        prefer_canvas=bool(delivery.get("prefer_canvas", False)),
        capabilities=frozenset(caps),
        cost_pool=pool,
        daily_limit_usd=None if limit is None else float(limit),
        report_perspective=_choice(
            "report_perspective", data.get("report_perspective", "none"), REPORT_PERSPECTIVES
        ),
        hooks=tuple(dict.fromkeys(hooks)),
        summary_engine=_choice(
            "summary_engine", data.get("summary_engine", DEFAULT_SUMMARY_ENGINE), SUMMARY_ENGINES
        ),
        answer_instructions=instructions,
        business=business,
    )


# ---------------------------------------------------------------------------
# 기본 profile — 지금 운영 중인 두 봇. B-105 는 동작을 바꾸지 않았고, B-106 P0-1(2026-12-10)이
# 요약 경로만 `internal` 로 바꿨다 — Hermes 요약 런타임 폐지. DB 판이 없거나 판 0 인 서버도 이 값이다.
# 모델 값은 `answer.py` 의 B-96 등급표와 같아야 한다 — 시험이 고정한다.
# ---------------------------------------------------------------------------

TYBOT = {
    "schema": SCHEMA,
    "key": "tybot",
    "display_name": "TYBot",
    "slack_connection": "workspace",
    "models": {
        "judge": "claude-haiku-4-5-20251001",  # intent.CLASSIFIER_MODEL
        "answer": "claude-sonnet-5",  # pilot DEFAULT_MODEL 기본값
        "summary": "claude-sonnet-5-5",  # answer.TYBOT_SPECIALIST_MODEL
    },
    "evidence_policy": "requester_acl",
    "prompts": {"set": "tybot"},
    "delivery": {"private_answers": False, "prefer_canvas": False},
    "capabilities": ["answer", "summarize", "realtime", "autojoin", "operational"],
    "cost": {"pool": "interactive"},
    "report_perspective": "none",
    "hooks": [],
    "summary_engine": "internal",
}

VIPBOT = {
    "schema": SCHEMA,
    "key": "vipbot",
    "display_name": "VIPBot",
    "slack_connection": "bot_connection",
    "models": {
        "judge": "claude-sonnet-5-5",  # answer.VIP_PLANNER_MODEL
        "answer": "claude-opus-5-5",  # vip_profile.APPROVED_MODEL
        "summary": "claude-opus-5-5",  # answer.VIP_SPECIALIST_MODEL
    },
    "evidence_policy": "vip_access",
    "prompts": {"set": "vip_executive"},
    "delivery": {"private_answers": True, "prefer_canvas": True},
    "capabilities": ["answer", "summarize"],
    # 상한은 VIPBOT_DAILY_LIMIT_USD 로 따로 받는다(vip_profile.load_profile, fail-closed).
    "cost": {"pool": "interactive"},
    "report_perspective": "none",
    "hooks": ["strip_model_override"],
    "summary_engine": "internal",
}

BUILTIN: dict[str, BotProfile] = {p.key: p for p in (validate(TYBOT), validate(VIPBOT))}


def builtin(key: str) -> BotProfile:
    """운영 중인 기본 profile. 없는 key 는 KeyError — 조용히 TYBot 으로 떨어지지 않는다."""
    return BUILTIN[key]


__all__ = [
    "BUILTIN",
    "BUSINESS_CAPABILITIES",
    "CAPABILITIES",
    "DEFAULT_SUMMARY_ENGINE",
    "HOOKS",
    "RUNTIME_KEYS",
    "SCHEMA",
    "TYBOT",
    "VIPBOT",
    "BotProfile",
    "BotProfileError",
    "BusinessSpec",
    "builtin",
    "validate",
]
