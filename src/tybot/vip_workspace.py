"""VIP policy adapters for the shared TYBot workspace pipeline."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from .access import RequestContext
from .answer import VIP_MAX_HITS, VIP_PER_DOCUMENT_HITS, VIP_PLANNER_MODEL, AnswerEngine
from .archive.store import ArchiveStore
from .db import connect as db_connect
from .gateway.router import Router
from .slack.pilot import RequestAuthorizationDenied
from .vip_access import authorize_slack
from .vip_budget_policy import LiveLimit
from .vip_profile import VipProfile, question_for_engine


def context_resolver(
    workspace: str, *, connect: Callable = db_connect, bot: str = "vipbot"
) -> Callable[[object, str], RequestContext]:
    """Return the only VIP-specific authorization seam in ``WorkspaceBot``.

    ``bot`` selects whose grants and evidence channels are read. Shared-runtime
    profile bots with ``evidence_policy=vip_access`` pass their own key (B-105).
    """

    def resolve(client: object, slack_user: str) -> RequestContext:
        decision = authorize_slack(
            connect=connect,
            client=client,
            workspace=workspace,
            slack_user=slack_user,
            bot=bot,
        )
        if not decision.allowed:
            raise RequestAuthorizationDenied(decision.code)
        try:
            return decision.context()
        except ValueError:
            raise RequestAuthorizationDenied(decision.code) from None

    return resolve


def build_engine(
    *,
    store: ArchiveStore,
    profile: VipProfile,
    specialist=None,
    specialist_factory: Callable[[Router], object] | None = None,
    workspace_labels: Mapping[str, str] | None = None,
    # B-106 P0-1: Hermes 요약 런타임 폐지 — 기본은 공통 엔진. 운영은 profile 값을 넘긴다.
    summary_engine: str = "internal",
    summary_model: str = "",
    on_spend=None,
) -> AnswerEngine:
    """Build the common answer engine with only VIP model/prompt/budget choices."""
    if specialist is not None and specialist_factory is not None:
        raise ValueError("choose specialist or specialist_factory")
    router = Router.from_default_registry(
        default_model=profile.model,
        daily_limit_usd=profile.daily_limit_usd,
        cost_state_path=profile.cost_state_path,
        fallback_models=(),
        on_spend=on_spend,
        total_limit_label="VIPBot",
        total_limit_source="VIPBot 비용 정책(DB, 미설정 시 VIPBOT_DAILY_LIMIT_USD)",
        total_limit_provider=LiveLimit(profile.daily_limit_usd),
    )
    if specialist_factory is not None:
        specialist = specialist_factory(router)
    return AnswerEngine(
        store,
        router,
        specialist=specialist,
        prompts=profile.prompts,
        max_output_tokens=profile.max_output_tokens,
        workspace_labels=workspace_labels,
        allow_master_business_answers=lambda ctx: bool(ctx.evidence_sources),
        response_cache_namespace="vipbot",
        # B-96: 판단(분해·전문 봇 선택)은 Sonnet — TYBot(Haiku)보다 한 단계 위.
        planner_model=VIP_PLANNER_MODEL,
        # B-93: 관리자가 정한 VIP 근거 범위는 모두 훑는다.
        max_hits=VIP_MAX_HITS,
        exhaustive_search=True,
        per_document_hits=VIP_PER_DOCUMENT_HITS,
        # B-106: 요약 경로·모델은 봇 profile 이 정한다.
        summary_engine=summary_engine,
        summary_model=summary_model,
    )


__all__ = [
    "build_engine",
    "context_resolver",
    "question_for_engine",
]
