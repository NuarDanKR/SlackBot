"""공유 런타임 위의 새 profile 봇 (B-105 P0-2, 2026-12-10).

TYBot·VIPBot 이 아닌 봇은 **적용된 DB profile 판**으로만 존재한다. 이 모듈은 그 판을 읽어
TYBot 과 같은 프로세스 안에 `WorkspaceBot` 변형을 만든다. 새 봇이 따로 갖는 것은 없다:

| 공유하는 것 | 어디서 |
|---|---|
| 프로세스·Socket Mode 자리 | `slack/pilot.build_bots` → `WorkspaceBot.connect` (계약 시험이 자리를 고정) |
| 원문 저장소·검색 | TYBot 과 **같은** `ArchiveStore` 객체. 봇은 아카이브에 쓰지 않는다 |
| 권한 판정 | 기존 두 판정기 중 profile 이 고른 하나(`evidence_policy`) — 아래 표 |
| LLM gateway·비용 장부 | TYBot 라우터의 `with_default_model` 보기 — **같은 CostGuard**(일 상한·워크스페이스 상한·`on_spend` 원장) |
| Slack 연결 | `bot_connection` 정본(`console.bot_identity.runtime_workspaces/runtime_tokens`). env 를 읽지 않는다 |
| hook | `bot_profile_hooks` 레지스트리의 순수 함수만 |
| 업무 코드(B-114) | 승인된 판의 격리 컨테이너를 부르는 호출기(`business_code`). 개발자 코드는 이 프로세스에서 돌지 않는다 |

## 근거 정책 — 새로 만들지 않는다

| `evidence_policy` | 판정기 | 근거 범위 |
|---|---|---|
| `requester_acl` | TYBot 과 같음(요청자 Slack 멤버십 · 그 워크스페이스 TYBot 의 교차 열람·root 설정 복사) | 요청자가 볼 수 있는 채널 |
| `vip_access` | `vip_workspace.context_resolver(ws, bot=key)` → `vip_access.authorize` | `bot_access`(사용 권한) + `bot_source_channel`(근거 채널) — **이 봇 key 로** |

`vip_access` 는 `bot_access.BOTS` 에 key 가 있어야 한다. 없으면 판정이 늘 `unknown_bot` 으로
거절되므로 봇을 아예 만들지 않는다(`evidence-policy-unregistered`).

## 한 봇의 실패는 그 봇만

profile 오류·연결 없음·카탈로그 불일치·구성 예외는 그 봇을 만들지 않고
`bot_profile_runtime` 에 고정 낱말을 남긴다. TYBot·VIPBot·다른 profile 봇은 계속 뜬다.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import bot_profile_store as profile_store
from .bot_profile import BotProfile
from .bot_profile_store import Loaded

log = logging.getLogger(__name__)

#: 새 profile 봇의 QA 기록 위치 규칙: `<QA_LOG_DIR>/bots/<key>`. TYBot 기록과 섞지 않는다.
QA_SUBDIR = "bots"


def qa_log_dir(root: str | Path, key: str) -> Path:
    return Path(root) / QA_SUBDIR / key


@dataclass
class BuildResult:
    """한 봇의 기동 결과. `bots` 가 비면 만들지 않은 것이다."""

    key: str
    loaded: Loaded
    code: str = ""
    bots: list = field(default_factory=list)
    workspaces: list[str] = field(default_factory=list)

    @property
    def created(self) -> bool:
        return bool(self.bots)


def _prompt_set(name: str):
    """`prompts.set` → (AnswerPrompts | None, max_output_tokens | None). 등록된 묶음만."""
    if name == "tybot":
        return None, None
    if name == "vip_executive":
        from .vip_profile import MAX_OUTPUT_TOKENS, executive_prompts

        return executive_prompts(), MAX_OUTPUT_TOKENS
    raise ValueError(f"unknown prompt set: {name}")


def engine_options(profile: BotProfile) -> dict:
    """profile → `AnswerEngine` 인자(저장소·라우터·전문가 hook·실시간 제외). 순수 함수.

    근거 폭·마스터 답변 관문은 **근거 정책에 딸린 기존 값**을 그대로 쓴다 — TYBot 과
    VIPBot 이 이미 쓰는 숫자다. 봇마다 새 숫자를 만들지 않는다.
    """
    from .answer import (
        BOT_MAX_HITS,
        BOT_PER_DOCUMENT_HITS,
        VIP_MAX_HITS,
        VIP_PER_DOCUMENT_HITS,
        exhaustive_max_lines,
    )
    from .master_v2_rollout import is_enabled as master_v2_enabled

    prompts, max_output_tokens = _prompt_set(profile.prompt_set)
    cache_namespace = profile.key
    if profile.answer_instructions:
        import hashlib
        from dataclasses import replace

        from .answer import AnswerPrompts

        base = prompts or AnswerPrompts()
        prompts = replace(
            base, answer=base.answer + "\n\n승인된 업무 지침\n" + profile.answer_instructions
        )
        instruction_hash = hashlib.sha256(profile.answer_instructions.encode("utf-8")).hexdigest()
        cache_namespace = f"{profile.key}:{instruction_hash[:16]}"
    options: dict = {
        "prompts": prompts,
        "max_output_tokens": max_output_tokens,
        # 답변 캐시는 봇마다 따로 — 근거 범위가 다른 봇끼리 답을 나눠 쓰면 권한이 샌다.
        "response_cache_namespace": cache_namespace,
        "planner_model": profile.judge_model,
        "summary_engine": profile.summary_engine,
        "summary_model": profile.summary_model,
    }
    if profile.evidence_policy == "requester_acl":
        options.update(
            allow_master_business_answers=lambda ctx: (
                profile.summary_engine == "internal" or master_v2_enabled(ctx.workspace)
            ),
            max_hits=BOT_MAX_HITS,
            per_document_hits=BOT_PER_DOCUMENT_HITS,
            exhaustive_max_lines=exhaustive_max_lines(),
            focus_terms=True,
        )
    elif profile.evidence_policy == "vip_access":
        options.update(
            allow_master_business_answers=lambda ctx: bool(ctx.evidence_sources),
            max_hits=VIP_MAX_HITS,
            exhaustive_search=True,
            per_document_hits=VIP_PER_DOCUMENT_HITS,
        )
    else:  # pragma: no cover - 검증기가 먼저 막는다
        raise ValueError(f"unknown evidence policy: {profile.evidence_policy}")
    return options


def _catalog_ok(row: Mapping | None) -> bool:
    """공유 런타임 봇으로 카탈로그에 있나 — Slack 에 직접 붙는 orchestrator, active."""
    return bool(
        row
        and str(row.get("category") or "") == "orchestrator"
        and row.get("slack_connectable") is True
        and str(row.get("state") or "") == "active"
    )


def _policy_registered(profile: BotProfile) -> bool:
    if profile.evidence_policy != "vip_access":
        return True
    from . import bot_access

    return profile.key in bot_access.BOTS


def _credentials(
    key: str,
    *,
    taken: list,
    allowed: set[str],
    workspaces: Callable[[str], list[str]],
    tokens: Callable[[str, str], tuple[str, str]],
    distinct: Callable[..., None],
) -> tuple[list[tuple[str, str, str]], str]:
    """검증된 연결을 워크스페이스마다 따로 읽는다. 실패 코드는 아무것도 못 읽었을 때만."""
    try:
        found = workspaces(key)
    except Exception as exc:  # noqa: BLE001 - 연결 목록을 못 읽으면 이 봇만 빠진다
        log.error("profile bot connection discovery failed key=%s err=%s", key, type(exc).__name__)
        return [], profile_store.CONNECTION_UNAVAILABLE
    loaded: list[tuple[str, str, str]] = []
    problems: set[str] = set()
    seen_bot: set[str] = set()
    seen_app: set[str] = set()
    for workspace in found:
        if workspace not in allowed:
            log.error(
                "profile bot connection ignored for unmanaged workspace key=%s ws=%s",
                key,
                workspace,
            )
            continue
        try:
            bot_token, app_token = tokens(workspace, key)
        except Exception as exc:  # noqa: BLE001 - 한 워크스페이스 실패가 다른 곳을 막지 않는다
            log.error(
                "profile bot connection unavailable key=%s ws=%s err=%s",
                key,
                workspace,
                type(exc).__name__,
            )
            problems.add(profile_store.CONNECTION_UNAVAILABLE)
            continue
        try:
            distinct(taken, bot_token=bot_token, app_token=app_token, bot=key)
        except Exception:  # noqa: BLE001 - ConfigError: 같은 Slack 앱을 두 번 열지 않는다
            log.error(
                "profile bot credentials duplicate another runtime key=%s ws=%s", key, workspace
            )
            problems.add(profile_store.CONNECTION_DUPLICATE)
            continue
        if bot_token in seen_bot or app_token in seen_app:
            log.error("profile bot duplicate credentials ignored key=%s ws=%s", key, workspace)
            problems.add(profile_store.CONNECTION_DUPLICATE)
            continue
        seen_bot.add(bot_token)
        seen_app.add(app_token)
        loaded.append((workspace, bot_token, app_token))
    if loaded:
        return loaded, ""
    for code in (
        profile_store.CONNECTION_DUPLICATE,
        profile_store.CONNECTION_UNAVAILABLE,
    ):
        if code in problems:
            return [], code
    return [], profile_store.CONNECTION_MISSING


def _keys(read_keys: Callable[[], Iterable[str]]) -> list[str]:
    try:
        return sorted(set(read_keys()))
    except profile_store.StoreUnavailable as exc:
        if exc.reason not in (profile_store.TABLE_MISSING, profile_store.DB_UNCONFIGURED):
            log.error("profile bot discovery failed: %s", exc.reason)
        return []
    except Exception as exc:  # noqa: BLE001 - 새 봇을 못 찾아도 TYBot 은 뜬다
        log.error("profile bot discovery failed: %s", type(exc).__name__)
        return []


def build_profile_bots(
    *,
    taken: list,
    tybot_configs: Mapping[str, object],
    labels: Mapping[str, str],
    store,
    router,
    make_bot: Callable[..., object],
    make_engine: Callable[..., object],
    make_qa_log: Callable[[str], object],
    specialist_factory: Callable[[object, str], object],
    distinct: Callable[..., None],
    archive_dir: str,
    answer_quota=None,
    live_reader=None,
    path_problems=None,
    read_keys: Callable[[], Iterable[str]] | None = None,
    resolve: Callable[[str], Loaded] | None = None,
    record: Callable[[str, Loaded], None] | None = None,
    catalog: Callable[[], list[dict]] | None = None,
    workspaces: Callable[[str], list[str]] | None = None,
    tokens: Callable[[str, str], tuple[str, str]] | None = None,
    make_business: Callable[[BotProfile, int], object] | None = None,
) -> list[BuildResult]:
    """적용된 새 profile 봇을 전부 만든다. 봇마다 결과(`BuildResult`)를 돌려준다.

    `taken` 은 이미 Socket Mode 를 열 연결(TYBot·VIPBot 의 `WorkspaceConfig`)이다. 만든 봇의
    연결도 여기에 더해 — 다음 봇이 같은 토큰을 쓰면 거절된다. **목록을 고친다.**
    """
    from .bot_profile_hooks import question_transform
    from .workspaces import WorkspaceConfig

    read_keys = read_keys or profile_store.profile_bot_keys
    if make_business is None:
        from .business_code import client_for as make_business
    resolve = resolve or (lambda key: profile_store.resolve_generic(key))
    record = record if record is not None else profile_store.record_runtime
    if workspaces is None or tokens is None:
        from .console.bot_identity import runtime_tokens, runtime_workspaces

        workspaces = workspaces or runtime_workspaces
        tokens = tokens or runtime_tokens
    if catalog is None:

        def catalog() -> list[dict]:
            from .console.bot_repo import default_repo

            return default_repo().catalog()

    keys = _keys(read_keys)
    if not keys:
        return []
    catalog_rows: dict[str, Mapping] | None
    try:
        catalog_rows = {str(row.get("key") or ""): row for row in catalog()}
    except Exception as exc:  # noqa: BLE001 - 카탈로그를 못 읽으면 새 봇은 만들지 않는다
        log.error("profile bot catalog unavailable err=%s", type(exc).__name__)
        catalog_rows = None

    results: list[BuildResult] = []
    for key in keys:
        loaded = resolve(key)
        result = BuildResult(key, loaded, loaded.error)
        profile = loaded.profile
        if profile is not None:
            result.code = _build_one(
                result,
                profile,
                catalog_rows=catalog_rows,
                taken=taken,
                tybot_configs=tybot_configs,
                labels=labels,
                store=store,
                router=router,
                make_bot=make_bot,
                make_engine=make_engine,
                make_qa_log=make_qa_log,
                specialist_factory=specialist_factory,
                distinct=distinct,
                archive_dir=archive_dir,
                answer_quota=answer_quota,
                live_reader=live_reader,
                path_problems=path_problems,
                workspaces=workspaces,
                tokens=tokens,
                question_transform=question_transform,
                config_type=WorkspaceConfig,
                make_business=make_business,
                revision=loaded.revision,
            )
            if result.code:
                result.loaded = Loaded(profile, loaded.revision, False, result.code)
        _report(result, record)
        results.append(result)
    return results


def _build_one(
    result: BuildResult,
    profile: BotProfile,
    *,
    catalog_rows,
    taken: list,
    tybot_configs,
    labels,
    store,
    router,
    make_bot,
    make_engine,
    make_qa_log,
    specialist_factory,
    distinct,
    archive_dir,
    answer_quota,
    live_reader,
    path_problems,
    workspaces,
    tokens,
    question_transform,
    config_type,
    make_business=None,
    revision: int = 0,
) -> str:
    key = profile.key
    if catalog_rows is None:
        return profile_store.CONNECTION_UNAVAILABLE
    if not _catalog_ok(catalog_rows.get(key)):
        return profile_store.CATALOG_NOT_SHARED_RUNTIME
    if not _policy_registered(profile):
        return profile_store.EVIDENCE_POLICY_UNREGISTERED
    connections, code = _credentials(
        key,
        taken=taken,
        allowed=set(labels),
        workspaces=workspaces,
        tokens=tokens,
        distinct=distinct,
    )
    if code:
        return code
    try:
        bot_router = router.with_default_model(profile.answer_model)
        extra: dict = {}
        if profile.business is not None and make_business is not None:
            # 기동 때 읽은 판에 묶는다. 되돌리기·끄기 뒤 재시작 전이면 판이 달라 부르지 않는다.
            extra["business_code"] = make_business(profile, revision)
        engine = make_engine(
            store,
            bot_router,
            specialist=specialist_factory(bot_router, profile.summary_model),
            live_reader=live_reader if profile.has("realtime") else None,
            workspace_labels=dict(labels),
            **engine_options(profile),
            **extra,
        )
        qa_log = make_qa_log(key)
        transform = question_transform(profile)
        made = []
        configs = []
        for workspace, bot_token, app_token in connections:
            base = tybot_configs.get(workspace)
            cfg = config_type(
                key=workspace,
                label=f"{labels[workspace]} {profile.display_name}",
                bot_token=bot_token,
                app_token=app_token,
                # requester_acl 은 TYBot 과 같은 판정 — 그 워크스페이스의 교차 열람·root 설정도
                # 같다. vip_access 는 이 값을 쓰지 않는다(근거 채널이 범위다).
                readable=getattr(base, "readable", frozenset())
                if profile.evidence_policy == "requester_acl"
                else frozenset(),
                is_root=bool(getattr(base, "is_root", False))
                if profile.evidence_policy == "requester_acl"
                else False,
            )
            resolver = None
            if profile.evidence_policy == "vip_access":
                from .vip_workspace import context_resolver

                resolver = context_resolver(workspace, bot=key)
            bot = make_bot(
                cfg,
                store=store,
                engine=engine,
                qa_log=qa_log,
                archive_dir=archive_dir,
                request_context_resolver=resolver,
                question_transform=transform,
                answer_quota=answer_quota,
                **profile.workspace_bot_options(),
            )
            bot.path_problems = path_problems
            bot.workspace_labels = dict(labels)
            made.append(bot)
            configs.append(cfg)
    except Exception as exc:  # noqa: BLE001 - 이 봇만 빠지고 기동은 계속
        log.error("profile bot build failed key=%s err=%s", key, type(exc).__name__)
        return profile_store.RUNTIME_BUILD_FAILED
    result.bots = made
    result.workspaces = [cfg.key for cfg in configs]
    taken.extend(configs)
    return ""


def _report(result: BuildResult, record) -> None:
    loaded = result.loaded
    if result.created:
        log.info(
            "profile bot created key=%s revision=%d workspaces=%s policy=%s",
            result.key,
            loaded.revision,
            ",".join(result.workspaces),
            loaded.profile.evidence_policy if loaded.profile else "-",
        )
    elif loaded.profile is None and loaded.ok:
        log.info("profile bot not created key=%s (no active revision)", result.key)
    else:
        log.error(
            "profile bot not created key=%s revision=%d code=%s",
            result.key,
            loaded.revision,
            loaded.status_code or "-",
        )
    try:
        record(result.key, loaded)
    except Exception as exc:  # noqa: BLE001 - 기록 실패가 기동을 막지 않는다
        log.warning("profile bot record failed key=%s: %s", result.key, type(exc).__name__)


__all__ = [
    "QA_SUBDIR",
    "BuildResult",
    "build_profile_bots",
    "engine_options",
    "qa_log_dir",
]
