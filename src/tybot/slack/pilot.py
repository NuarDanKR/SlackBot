"""워크스페이스 봇 — Socket Mode(아웃바운드 전용). 여러 워크스페이스를 한 프로세스에서 운영한다.

수집 경로 두 가지:
1. **실시간**(기본) — message.channels / message.groups 이벤트로 들어오는 즉시 원문 append.
   Slack 신규 비-마켓플레이스 앱은 conversations.history 가 분당 1요청/15건으로 제한되므로
   이 경로가 본선이다. 비공개 채널은 봇이 초대된 곳만 이벤트가 온다.
2. **백필**(`수집`) — 과거 대화 보충용. rate limit 때문에 느리다.

멀티 워크스페이스: 워크스페이스마다 앱을 따로 만들고(봇 토큰 + 앱 토큰), 각각 Socket Mode 연결을
연다. 아카이브·감사기록·LLM 게이트웨이는 공유하되 **조회 권한은 워크스페이스 경계로 분리**한다
(`docs/multi-workspace.md`).

실행: python -m tybot.slack.pilot
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

from .. import (
    canvas_harness,
    channel_apps,
    channel_context,
    channel_lifecycle,
    daily_review,
    evidence_view,
    heartbeat,
    master_planner,
    ops_facts,
    reviewers,
    schedule_dm,
    specialist_router,
    summary_review,
)
from ..access import RequestContext
from ..answer import (
    BOT_MAX_HITS,
    BOT_PER_DOCUMENT_HITS,
    TYBOT_SPECIALIST_MODEL,
    VIP_SPECIALIST_MODEL,
    Answer,
    AnswerEngine,
    begin_live_trail,
    end_live_memo,
    exhaustive_max_lines,
    live_stats,
    live_used,
)
from ..archive import writer
from ..archive.attachment_writer import raw_lines_for
from ..archive.attachment_writer import write_docs as write_attachment_docs
from ..archive.canvas import canvas_lines
from ..archive.channel_files import ChannelFileScan, referenced_files
from ..archive.channel_files import collect as collect_channel_files
from ..archive.collection_probe import load as load_archiver_channel
from ..archive.files import (
    AttachmentOrigin,
    BoundedFileLines,
    attachment_storage,
    stage_attachments,
)
from ..archive.store import (
    ArchiveDoc,
    ArchiveStore,
    RawLine,
    SearchHit,
    begin_search_trail,
    search_stats,
    search_trail,
    summary_stats,
)
from ..archive.write_owner import OwnerLookup
from ..archive.writer import KST
from ..attachment_trace import confirm_archived
from ..audit import DM_CONTEXT_MINUTES, THREAD_TURNS, QALog, QARecord
from ..autojoin import on_channel_event, sweep
from ..bot_access import DENY_MESSAGE
from ..business_code import BusinessDispatcher
from ..canvas_answer import TABLE_REQUEST_RE
from ..canvas_answer import create as create_answer_canvas
from ..canvas_answer import grant_channel as grant_canvas_channel
from ..canvas_answer import grant_user as grant_canvas_user
from ..canvas_answer import parse_request as parse_canvas_request
from ..channel_health import HealthFacts
from ..channel_health import report as health_report
from ..channel_management import (
    EDIT_CALLBACK,
    ChannelNameError,
    ChannelOwnerStore,
    action_prefix,
    create_modal,
    edit_from_view,
    edit_modal,
    global_review_label,
    request_from_view,
    requests_from_view,
    selected_prefix,
    typed_task,
)
from ..channels import parse, should_collect
from ..collection_status import ChannelFacts
from ..collection_status import report as collection_report
from ..compose import join_sections, truncated_notice, write_from_facts
from ..config import cost_state_path
from ..db import available as db_available
from ..db import connect as db_connect
from ..evidence_lanes import begin_lane_trail, lane_trail, with_file_sources
from ..evidence_refs import (
    MAX_ATTACHMENT_REFS,
    MAX_REFS,
    attachment_refs_to_json,
    refs_from_json,
    refs_to_json,
)
from ..failures import failure_message
from ..feedback import (
    SLASH_HELP,
    FeedbackLog,
    correction_text,
    feedback_modal,
)
from ..feedback import (
    from_view as feedback_from_view,
)
from ..feedback import (
    thanks as feedback_thanks,
)
from ..feedback import (
    validation_errors as feedback_errors,
)
from ..gateway import cost
from ..identity import backfill as identity_backfill
from ..identity import ensure as ensure_identity
from ..intent import (
    ACTION_RE,
    INGEST_ALL_RE,
    INGEST_RE,
    MAX_TASKS,
    SELF_KINDS,
    WRITE_KINDS,
    Intent,
    apply_dm_feedback_context,
    carry_dm_subject_context,
    is_bare_command,
)
from ..lock import AlreadyRunning, LockUnavailable, instance_lock
from ..managed_env import consume_restart_request
from ..master_v2_rollout import is_enabled as master_v2_enabled
from ..orgsearch import NO_MATCH as ORG_NO_MATCH
from ..orgsearch import UNAVAILABLE as ORG_UNAVAILABLE
from ..orgsearch import defaults_by_prefix, my_org_chain, notice_option
from ..orgsearch import options as org_options
from ..orgsearch import search as org_search
from ..paths import check_paths
from ..poll_view import (
    ACTION_CLOSE,
    ACTION_RESULTS,
    ACTION_VOTE,
    private_results,
)
from ..poll_view import (
    MODAL_CALLBACK as POLL_MODAL,
)
from ..poll_view import (
    create_modal as poll_create_modal,
)
from ..poll_view import (
    fallback_text as poll_fallback,
)
from ..poll_view import (
    help_text as poll_help,
)
from ..poll_view import (
    message_blocks as poll_blocks,
)
from ..poll_view import (
    read_modal as read_poll_modal,
)
from ..polls import PollError, apply_vote, close_poll, create_poll
from ..polls import load as load_poll
from ..polls import save as save_poll
from ..question_files import (
    MAX_FILE_BYTES as MAX_QUESTION_FILE_BYTES,
)
from ..question_files import (
    MAX_TOTAL_BYTES as MAX_QUESTION_FILE_TOTAL_BYTES,
)
from ..question_files import (
    QuestionFileEvidence,
    read_question_files,
    refusal_message,
    validate_question_files,
)
from ..schedule import HELP as SCHEDULE_HELP
from ..schedule import (
    UNAVAILABLE as SCHEDULE_UNAVAILABLE,
)
from ..schedule import (
    fetch as schedule_fetch,
)
from ..schedule import (
    format_reply as schedule_reply,
)
from ..schedule import (
    last_sync as schedule_last_sync,
)
from ..schedule import (
    parse_window,
    unknown_window,
)
from ..scope_report import WELCOME, ScopeFacts
from ..scope_report import report as scope_text
from ..status_tree import build_tree, render_tree, totals
from ..workspaces import ConfigError, WorkspaceConfig, load_workspaces

log = logging.getLogger("tybot.slack")

# 응답 문구를 여러 줄로 잇는다. 소스에 `\n` 을 직접 쓰면 이 파일을 다루는
# 스크립트·heredoc 에서 자꾸 망가진다(실제로 여러 번 깨졌다).
NEWLINE = chr(10)

# 슬래시 명령 본문의 사람 멘션. Slack 은 `<@U123>` 또는 `<@U123|이름>` 으로 보낸다.
# **이름으로 받지 않는다** — 동명이인이 있고, 이름은 바뀐다.
#
# 아래 `MENTION_RE` 와 이름을 달리 둔다. 그쪽은 본문에서 봇 멘션을 지우는 용도라
# 캡처 그룹이 없다 — 같은 이름을 쓰면 **나중 정의가 이겨서** 여기서 사용자 ID 대신
# 멘션 전체가 잡히고, 검토자 저장이 조용히 엉뚱한 값을 넣는다. 실제로 그랬다.
SLASH_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")
# `09:00`·`9시`·`0900`. 멘션 안의 숫자를 집지 않도록 멘션을 먼저 지운 뒤 찾는다.
SLASH_TIME_RE = re.compile(r"(?<![\d:])(\d{1,2}:\d{2}|\d{4}|\d{1,2})(?:시)?(?![\d:])")


def _mentioned_users(text: str) -> list[str]:
    """멘션된 사용자 ID. 순서를 지키고 중복은 없앤다."""
    out: list[str] = []
    for uid in SLASH_MENTION_RE.findall(text or ""):
        if uid not in out:
            out.append(uid)
    return out


def _asks_to_clear(text: str) -> bool:
    """검토자를 없애겠다는 뜻인가. 인수 없이 부른 것과 구별해야 한다 —

    인수가 없으면 **현재 상태를 보여주는 것**이 맞고, 해제는 명시해야 한다.
    실수로 `/채널 검토자` 만 쳐서 검토가 멈추면 아무 표시도 없이 요약이 안 된다.
    """
    return (text or "").strip() in {"없음", "해제", "없애", "삭제", "none"}


def _time_token(text: str) -> str:
    """인수에서 시각만 꺼낸다. 멘션 안의 숫자를 시각으로 읽으면 안 된다."""
    stripped = SLASH_MENTION_RE.sub(" ", text or "")
    found = SLASH_TIME_RE.search(stripped)
    return found.group(1) if found else ""


MENTION_RE = re.compile(r"<@[A-Z0-9]+>")
HISTORY_LIMIT = 15  # 신규 앱 conversations.history / replies 요청당 상한
THREAD_FETCH_LIMIT = 5  # 한 번의 수집에서 답글까지 받아올 스레드 수(rate limit 고려)
# 상태 파일 갱신 주기. heartbeat.STALE_AFTER_SECONDS(180초)보다 짧아야 한다.
HEARTBEAT_SECONDS = 60


# 채널 생성 직후 채널에 남기는 안내. 참여자 전원이 보므로 **사실만** 적는다.
#
# 자주 나오는 오해: "TYBot 으로 만든 채널만 수집된다". 사실이 아니다 -
# 수집 여부는 `channels.should_collect()`, 즉 **채널 이름**이 정한다(생성 경로가 아니라).
# 다만 비공개 채널은 봇이 스스로 들어갈 수 없다는 Slack 제약이 있어서,
# 결과적으로 `/채널` 로 만들거나 사람이 초대해야 수집이 시작된다. 그 차이를 그대로 적는다.
CHANNEL_CREATED_NOTICE = (
    "이 채널은 TYBot 수집 대상 표준({visibility})으로 만들어졌습니다. "
    "여기 올라오는 대화·스레드·첨부는 중앙 아카이브에 원문 그대로 쌓이고, "
    "권한이 있는 사람의 질문에 근거로 쓰입니다.\n"
    "• 수집 여부는 **채널 이름**이 정합니다. 규칙 밖 이름으로 바꾸면 그 시점부터 멈춥니다.\n"
    "• 두문자: 본부 > 팀 > 현장, 또는 실 > 팀. "
    "`업무` 는 다른 팀과 협업할 때 쓰는 채널이며 주관 팀의 조직코드를 씁니다.\n"
    "• 비공개 채널은 봇이 스스로 들어갈 수 없습니다. "
    "`/채널` 로 만들었거나 `/invite @{bot}` 한 채널만 수집됩니다.\n"
    "• 개인 인적사항·부동산 등본류·개인이 특정되는 목록은 올리지 마세요. "
    "아카이브에 저장되지 않도록 걸러지지만, "
    "Slack 대화에는 그대로 남습니다."
)


# 여러 채널을 한 번에 만든 뒤에만 붙인다.
#
# **사이드바 섹션은 봇이 만들어 줄 수 없다.** 섹션은 서버에 공유되는 값이 아니라
# 사람마다 자기 사이드바를 정리하는 개인 설정이고, 공개 API 에 그 메서드가 없다.
# 그래서 "생성 시 섹션 지정" 옵션을 두지 않고 방법만 알린다 —
# 동작하지 않는 옵션을 화면에 두는 것보다 한 줄 안내가 실제로 쓸모 있다.
SECTION_TIP = (
    "묶어서 보시려면 사이드바에서 채널을 우클릭 → *섹션으로 이동* → *새 섹션* 으로 "
    "한 번만 정리해 두시면 됩니다. "
    "섹션은 **사람마다 따로**라 각자 해야 하고, 플랜에 따라 메뉴가 없을 수 있습니다. "
    "이름 규칙이 같아 정리하지 않아도 사이드바에서 이웃해 보입니다."
)


BLANK = chr(10) * 2  # 문단 구분

# 처리한 메시지를 기억하는 개수. Slack 재전송은 몇 초 안에 오므로 이 정도면 넉넉하다.
SEEN_EVENTS = 500


def _slack_error(e: Exception) -> str:
    """Slack API 가 돌려준 오류 코드만 뽑는다.

    `SlackApiError` 는 문자열로 만들면 URL 과 응답 전문이 딸려 와 로그 한 줄이
    지저분해진다. 정작 필요한 건 `restricted_action_read_only_channel` 같은
    코드 하나다.
    """
    response = getattr(e, "response", None)
    if response is None:
        return "-"
    try:
        return str(response.get("error") or "-")
    except (AttributeError, TypeError):
        return "-"


def _clean(text: str) -> str:
    return MENTION_RE.sub("", text or "").strip()


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def schedule_blocks(body: str, *, share_payload: str = "") -> list[dict]:
    """일정 응답 블록. 본문 + '채널에 공유' 버튼.

    기본은 ephemeral 이고 공유는 사용자가 누를 때만 일어난다 - 일정 제목·장소가
    채널 대화에 섞이는 것을 기본값으로 두지 않는다.
    """
    out: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": body[:2900]}}]
    if "보여드릴 수 있는 일정이 없습니다" in body or "준비되지 않았습니다" in body:
        return out
    button: dict = {
        "type": "button",
        "action_id": "tybot_schedule_share",
        "text": {"type": "plain_text", "text": "채널에 공유"},
    }
    # **빈 문자열을 넣으면 안 된다.** Slack 은 value 가 빈 버튼을 거부하고
    # 메시지 전체를 버린다. `/일정` 을 인수 없이 치면 share_payload 가 "" 라
    # 그 경우에만 답이 안 오는데, 서버 로그에는 조회 성공만 남아 원인을 찾기 어렵다.
    # 값이 없으면 키 자체를 넣지 않는다 — 받는 쪽은 없으면 기본 기간으로 읽는다.
    if share_payload.strip():
        button["value"] = share_payload[:200]
    out.append({"type": "actions", "elements": [button]})
    return out


def _scope_label(ctx: RequestContext | None) -> str:
    """감사 기록용 권한범위 표기 — 채널명은 남기지 않는다(로그 자체가 유출 경로가 되지 않게)."""
    if ctx is None:
        return "-"
    if ctx.evidence_sources is not None:
        return f"managed sources {len(ctx.evidence_sources)}"
    if ctx.channel_id or ctx.channel:
        return "현재 채널"
    if ctx.role == "exec":
        return "exec(전체)"
    return f"채널 {len(ctx.channels)}개"


def _cache_metric_snapshot(store, engine) -> dict[str, int | float]:
    """요청 전후를 비교할 누적 계수. 질문·경로·본문은 절대 담지 않는다."""
    out: dict[str, int | float] = {}
    with contextlib.suppress(AttributeError, TypeError):
        out.update(store.cache_stats())
    router = getattr(engine, "router", None)
    for prefix, attr in (
        ("response", "response_cache_stats"),
        ("prompt", "prompt_cache_stats"),
    ):
        stats = getattr(router, attr, None)
        if stats is None:
            continue
        for name in getattr(stats, "__dataclass_fields__", {}):
            value = getattr(stats, name, 0)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[f"{prefix}_{name}"] = value
    return out


def _bot_cache_metric_snapshot(bot) -> dict[str, int | float]:
    """시험·복구 경로의 최소 WorkspaceBot에는 store/engine이 없을 수 있다."""
    return _cache_metric_snapshot(
        getattr(bot, "store", None), getattr(bot, "engine", None)
    )


def _cache_metric_delta(
    before: dict[str, int | float], after: dict[str, int | float]
) -> dict[str, int | float]:
    """한 요청이 만든 증가분만 남긴다. 프로세스 재시작으로 줄면 기록하지 않는다."""
    out: dict[str, int | float] = {}
    for key, current in after.items():
        previous = before.get(key, 0)
        if not isinstance(previous, (int, float)) or isinstance(previous, bool):
            continue
        delta = current - previous
        if delta > 0:
            out[key] = round(delta, 6) if isinstance(delta, float) else delta
    return out


CHANNEL_SCOPE_NOTICE = (
    "_조회 범위: 현재 채널만 · 여러 채널 통합 조회는 TYBot 개인 DM에서 요청하세요._"
)
MAX_THREAD_CONTEXT_CHARS = 6000


def display_request(tasks) -> master_planner.ArtifactRequest:
    """여러 작업 중 **표시 요청 하나**를 고른다. 어느 작업이든 Canvas 를 원하면 그것.

    첫 작업만 보면 「위 답변을 참고해서, … Top 5를 canvas와 표로 정리해줘」 처럼
    앞 절이 맥락이고 뒤 절이 지시인 질문에서 Canvas 요청이 사라진다(2026-11-19).
    """
    items = list(tasks or [])
    if not items:
        return master_planner.ArtifactRequest()
    return next(
        (item.artifact for item in items if item.artifact.wants_canvas),
        items[0].artifact,
    )


#: 피드백 처리 중간값. Socket Mode 이벤트는 스레드 풀에서 동시에 돈다 — 인스턴스 속성에
#: 두면 한 사람의 정정 문장이 다른 사람의 답 문장에 섞인다. 스레드마다 따로 둔다.
_FEEDBACK_STATE = threading.local()


def _memory_saved_fact(entry: dict) -> str:
    """피드백 답 문장에 넘기는 사실 — 무엇이 저장됐고 어디에 쓰이는지."""
    if not entry.get("memory_saved"):
        return "개인 기억으로는 저장하지 않았다."
    if entry.get("memory_kind") == "claim":
        return (
            "본인 전용 메모로 저장했다. DM 이나 원문 좌표가 없는 답에서 한 정정은 "
            "다른 사람에게 보이지 않는다."
        )
    if entry.get("memory_kind") == "instruction":
        return (
            "본인 전용 요청으로 저장했다. 다음 답변부터 말투·구성·형식에 반영한다. "
            "근거·출처·권한 규칙과 부딪히는 부분은 따르지 않는다. "
            "`내 기억 보여줘`로 확인하고 `기억 삭제 번호`로 지울 수 있다."
        )
    return "본인 전용 선호로 저장했다. 다음 답변 형식에 반영한다."


#: 정정을 공유하지 못한 이유 → 사람이 할 수 있는 일.
_CORRECTION_REASON_TEXT = {
    "no_evidence": (
        "정정한 답변에 연결된 원문 좌표가 없어 다른 사람에게는 표시하지 않습니다 "
        "(누가 봐도 되는지 정할 수 없습니다)."
    ),
    "corrector_cannot_open": (
        "정정한 답변의 원문을 지금 권한으로 열 수 없어 공유 정정으로 남기지 않았습니다."
    ),
    "dm_private": "DM 에서 한 정정은 본인 기록이라 다른 사람에게 표시하지 않습니다.",
    "private_source": (
        "정정한 답변이 질문 첨부나 실시간 대화를 근거로 써서, 그 근거를 볼 수 없는 분께도 "
        "보일 수 있어 공유 정정으로 남기지 않았습니다."
    ),
    "unavailable": "정정 저장소를 지금 쓸 수 없어 공유 정정으로 남기지 못했습니다. 잠시 후 다시 남겨 주세요.",
}


def _correction_fact(entry: dict) -> str:
    change = entry.get("correction_change") or ""
    if entry.get("correction_saved"):
        return (
            f"사실 정정({change})으로 기록했다. 이 원문을 볼 수 있는 사람이 관련 질문을 하면 "
            "답변 끝에 정정한 사람·날짜·정정 전후 값이 원문 값과 함께 표시된다. "
            "원문 자체는 바뀌지 않는다."
        )
    reason = entry.get("correction_reason") or ""
    if reason in _CORRECTION_REASON_TEXT:
        return f"사실 정정({change})으로 읽었지만 " + _CORRECTION_REASON_TEXT[reason]
    return "사실 정정은 없었다."


def _correction_reply(result) -> str:
    """스레드 `정정:` 의 확인 문장 한 줄. 정정으로 읽히지 않았으면 빈 문자열."""
    if result is None or result.reason == "not_correction":
        return ""
    change = f"{result.before} → {result.after}" if result.before else ""
    if result.saved:
        return (
            f"✏️ 정정({change})을 남겼습니다. 이 원문을 볼 수 있는 분이 관련 질문을 하면 "
            "답변 끝에 정정하신 분·날짜와 함께 표시됩니다. 원문은 바뀌지 않습니다."
        )
    return _CORRECTION_REASON_TEXT.get(result.reason, "")


def _turn_age(stamp, now: datetime) -> str:
    """「방금」·「3시간 전」·「2일 전」. 시각을 못 읽으면 「시점 미상」."""
    try:
        recorded = datetime.fromisoformat(str(stamp or ""))
    except ValueError:
        return "시점 미상"
    if recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=timezone(timedelta(hours=9)))
    minutes = max(0, int((now - recorded).total_seconds() // 60))
    if minutes < 5:
        return "방금"
    if minutes < 60:
        return f"{minutes}분 전"
    if minutes < 24 * 60:
        return f"{minutes // 60}시간 전"
    return f"{minutes // (24 * 60)}일 전"


def _slack_error_code(exc: Exception) -> str:
    """Slack API 오류 코드(`invalid_arguments` 등). 모르면 예외 이름."""
    response = getattr(exc, "response", None)
    try:
        code = response.get("error") if response is not None else ""
    except Exception:
        code = ""
    return str(code or type(exc).__name__)[:60]


#: 부분 답변 끝 「미확인 항목」 줄에 싣는 하위질문 글자 수.
MISSING_TASK_CHARS = 40


def _fold_missing_tasks(sections: list[str], entries: list) -> tuple[list[str], Answer] | None:
    """하위질문 일부만 근거를 찾았으면 못 찾은 것을 **맨 끝 한 줄**로 접는다(B-108 P1-3).

    「A 알려줘. 그리고 B 도」 에서 A 만 찾으면, 전에는 B 의 「원문을 아카이브에서 찾지
    못했습니다 … 열람 가능한 문서: …」 가 A 의 답 옆에 그대로 붙었다. B 가 먼저면 답의
    **첫 줄**이 「찾지 못했습니다」 였고, 기록은 마지막 하위질문의 `no_hits` 로 남았다 —
    A 를 답했는데 지표에서는 실패로 셌다.

    지금은 확인한 답을 그대로 두고, 근거 0건(`no_hits`) 하위질문은 섹션을 빼고 마지막에
    `미확인 항목: 「B」` 한 줄로 밝힌다. 수집·권한 안내(`no_access` 등)는 사람이 할 일이
    달라 접지 않는다. 돌려주는 답은 기록용 기준 답이다(`missing_items` → `answered_partial`).
    답한 하위질문이 없거나 못 찾은 하위질문이 없으면 `None`.
    """
    from ..answer import OUTCOME_ANSWERED, OUTCOME_PARTIAL, PARTIAL_MARK

    answered = [e for e in entries if e[2].outcome in (OUTCOME_ANSWERED, OUTCOME_PARTIAL)]
    missing = [e for e in entries if e[2].reason == "no_hits"]
    if not answered or not missing:
        return None
    drop = {index for index, _q, _ans in missing}
    kept = [text for index, text in enumerate(sections) if index not in drop]
    names = []
    for _index, question, _ans in missing:
        name = " ".join(str(question or "").split())
        if len(name) > MISSING_TASK_CHARS:
            name = name[: MISSING_TASK_CHARS - 1] + "…"
        if name and name not in names:
            names.append(name)
    kept.append(f"{PARTIAL_MARK}: " + ", ".join(f"「{n}」" for n in names) + " — 원문에서 찾지 못함")
    base = answered[-1][2]
    base.missing_items = list(names)
    return kept, base


def _carry_context(answers: list, last):
    """복합 답변이 다음 턴에 물려줄 **좌표를 합친 Answer**.

    예전에는 마지막 하위질문의 답(`last`)으로만 QA 레코드를 썼다. 그래서 근거를
    가진 앞 조각의 좌표가 통째로 사라졌다 — 화면에는 두 답이 다 나갔는데 기록에는
    마지막 것만 남는다.

    운영에서 그대로 터졌다(2026-09-22). 파일 8건을 나열한 답 뒤에 되묻기 한 조각이
    붙었고, 기록에 남은 것은 되묻기였다. 다음 질문에서 사람이 「너가 말해준
    첨부파일들 기준으로」 라고 가리켰지만 로그는 `refs_requested=0` — 열 좌표가
    아예 없었다. 그리고 그 답이 또 좌표 없이 기록돼 **같은 자리를 반복**했다.

    합치는 것은 **좌표와 출처뿐**이다. 답변 문장은 합치지 않는다 — 이어 가는 것은
    문장이 아니라 원문 좌표다(원칙 1).
    """
    rows = [a for a in answers if a is not None]
    if len(rows) <= 1:
        return last
    merged = last if last is not None else rows[-1]
    seen_refs, refs = set(), []
    seen_files, files = set(), []
    seen_cites, cites = set(), []
    terms: list[str] = []
    for ans in rows:
        for ref in getattr(ans, "evidence_refs", ()) or ():
            key = repr(ref)
            if key not in seen_refs:
                seen_refs.add(key)
                refs.append(ref)
        for ref in getattr(ans, "attachment_refs", ()) or ():
            key = repr(ref)
            if key not in seen_files:
                seen_files.add(key)
                files.append(ref)
        for cite in getattr(ans, "citations", ()) or ():
            if cite not in seen_cites:
                seen_cites.add(cite)
                cites.append(cite)
        for term in getattr(ans, "subject_terms", ()) or ():
            if term not in terms:
                terms.append(term)
    merged.evidence_refs = refs[:MAX_REFS]
    merged.attachment_refs = files[:MAX_ATTACHMENT_REFS]
    merged.citations = cites
    merged.subject_terms = terms
    return merged

# 판정은 됐지만 지금 배포가 못 하는 산출물 동작. **조용히 다른 것을 해 주지
# 않는다** — 한 일과 요청이 어긋나면 사람은 봇이 한 일을 믿을 수 없게 된다(§3.2).
UNSUPPORTED_ARTIFACT = {
    "edit_existing_canvas": (
        "_기존 Canvas 수정은 아직 지원하지 않습니다. 위 내용을 새 Canvas로 만들려면 "
        "`캔버스로 답변해줘` 라고 말씀해 주세요._"
    ),
    "create_calendar_events": (
        "_실제 캘린더에 일정을 등록하는 기능은 없습니다. 위 일정을 문서로 정리하려면 "
        "`캔버스로 답변해줘` 라고 말씀해 주세요._"
    ),
}


def _object_phrase(title: str) -> str:
    """`{제목}을` / `{제목}를`. 제목이 없으면 「정식 답변을」.

    받침 유무로만 고른다 — 숫자·영문으로 끝나는 제목은 **조사를 붙이지 않는다.**
    틀린 조사를 붙이느니 없는 편이 읽기 낫다.
    """
    name = (title or "").strip()
    if not name:
        return "정식 답변을"
    last = name[-1]
    if not ("가" <= last <= "힣"):
        return f"{name} 문서를"
    return f"{name}{'을' if (ord(last) - 0xAC00) % 28 else '를'}"


def _response_ts(response) -> str:
    try:
        return str(response.get("ts") or "")
    except (AttributeError, TypeError):
        return ""


class RequestAuthorizationDenied(RuntimeError):
    """A fixed-code denial raised before request-side model work starts."""

    def __init__(self, code: str) -> None:
        self.code = str(code or "check_failed")
        super().__init__(self.code)


PRIVATE_ANSWER_NOTICE = "요청하신 내용은 DM 으로 보냈습니다."


class WorkspaceBot:
    """워크스페이스 1개에 대응하는 Socket Mode 봇.

    아카이브·감사기록·LLM 게이트웨이는 **모든 워크스페이스가 공유**한다.
    (아카이브는 디렉터리로, 조회 권한은 RequestContext 로 분리된다.)
    """

    def __init__(
        self,
        cfg: WorkspaceConfig,
        *,
        store: ArchiveStore,
        engine: AnswerEngine,
        qa_log: QALog,
        archive_dir: str,
        request_context_resolver: Callable[[object, str], RequestContext] | None = None,
        question_transform: Callable[[str], str] | None = None,
        bot_name: str | None = None,
        realtime: bool | None = None,
        autojoin: bool | None = None,
        operational_owner: bool = True,
        private_answers: bool = False,
        answer_quota=None,
        prefer_canvas: bool = False,
    ) -> None:
        from slack_bolt import App

        self.cfg = cfg
        self.workspace = cfg.key
        self.archive_dir = archive_dir
        self.bot_name = bot_name or os.getenv("BOT_NAME", "tybot")
        self.realtime = (
            _truthy(os.getenv("REALTIME_INGEST", "1"))
            if realtime is None
            else realtime
        )
        # 스레드 답글 대신 채널 본문에 답할지. 스레드가 기본인 이유는 채널 소음과
        # 자기 답변 재수집(요약 재귀) 위험을 줄이기 때문이다.
        self.reply_in_thread = _truthy(os.getenv("REPLY_IN_THREAD", "1"))
        # 채널 이름이 규칙에 맞으면 초대 없이 봇이 스스로 참여한다(공개 채널만).
        self.autojoin = (
            _truthy(os.getenv("AUTOJOIN_CHANNELS", "1"))
            if autojoin is None
            else autojoin
        )
        self._request_context_resolver = request_context_resolver
        self._question_transform = question_transform or (lambda question: question)
        self.operational_owner = operational_owner
        self.private_answers = private_answers
        # Canvas 를 기본으로 쓰는 봇(VIPBot). 상세·순위·표 요청이나 조금 긴 답을
        # Canvas 로 보낸다(2026-11-19 오너 결정). 표시 형식만 바꾸고 근거는 같다.
        self.prefer_canvas = prefer_canvas
        self.answer_quota = answer_quota
        # 전 채널·전 워크스페이스 통합조회 허용 사용자. 채널 멤버십과 워크스페이스 경계를 모두 우회한다.
        self.exec_users = {
            u.strip() for u in (os.getenv("EXEC_USERS") or "").split(",") if u.strip()
        }
        # 봇이 가진 채널 관리 권한을 대신 사용할 수 있는 최소 별도 화이트리스트.
        # EXEC_USERS(전 자료 열람)와 섞지 않는다.
        self.channel_admin_users = {
            u.strip()
            for u in (os.getenv("CHANNEL_ADMIN_USERS") or "").split(",")
            if u.strip()
        }
        # 첫 사용 안내를 이미 받은 사람. 프로세스 안에서만 기억한다 -
        # 재시작 후 한 번 더 오는 것이, 파일을 새로 만들어 관리하는 것보다 낫다.
        self._welcomed: set[str] = set()
        self.app = App(token=cfg.bot_token)
        self.store = store
        self.engine = engine
        self.qa_log = qa_log
        self.feedback_log = FeedbackLog(qa_log.root)
        summary_review.register_slack_handlers(
            self.app, workspace=self.workspace, feedback_log=self.feedback_log
        )
        self._started = datetime.now(UTC)
        self._last_ingest_at: datetime | None = None
        self._ingested = 0
        self._user_cache: dict[str, str] = {}
        self._chan_cache: dict[str, str] = {}
        # 사용자 ID → 봇인가. **조회 결과만** 캐시한다 — 실패는 캐시하지 않아야
        # 일시 장애 뒤에 다시 물어볼 수 있다(장애 §6).
        self._bot_users: dict[str, bool] = {}
        self.channel_owners = ChannelOwnerStore(
            heartbeat.state_dir() / "channel-owners.json"
        )
        self.path_problems: dict[str, str] = {}
        # 이 채널의 운영 원문을 지금 내가 써도 되나(`_write_owner`).
        self._owner_lookup: OwnerLookup | None = None
        self._register()

    def _write_owner(self) -> OwnerLookup:
        """이 채널의 운영 원문을 써도 되나를 묻는 자리. **한 봇에 하나.**

        인수한 채널에서는 Archiving Bot 이 쓰므로 Master 는 손을 뗀다 — 둘이 같이
        쓰면 줄이 섞이고 `doc_count` 갱신이 유실된다
        (설계 `docs/design/master-collection-handover.md`).

        처음 물을 때 만든다. 기동 시점에 DB 가 없어도 봇은 떠야 하고, 판정은
        그때그때 표를 읽어 캐시한다.
        """
        # `getattr` 인 이유: 이 봇은 시험에서 `__new__` 로도 만들어진다. 없는
        # 속성으로 터지면 수집 경로가 **판정 전에** 죽고, 그건 이 문지기가 막으려던
        # 것보다 나쁘다.
        if getattr(self, "_owner_lookup", None) is None:
            self._owner_lookup = OwnerLookup(self.workspace)
        return self._owner_lookup

    # --- Slack 조회 헬퍼 ---------------------------------------------------
    def _user_name(self, client, user_id: str) -> str:
        if user_id not in self._user_cache:
            try:
                info = client.users_info(user=user_id)["user"]
                self._user_cache[user_id] = (
                    info.get("profile", {}).get("real_name") or info.get("name") or user_id
                )
            except Exception:
                self._user_cache[user_id] = user_id
        return self._user_cache[user_id]

    def _channel_name(self, client, channel_id: str) -> str:
        if channel_id not in self._chan_cache:
            try:
                self._chan_cache[channel_id] = (
                    "#" + client.conversations_info(channel=channel_id)["channel"]["name"]
                )
            except Exception:
                return channel_id
        return self._chan_cache[channel_id]

    def _context(self, client, user_id: str) -> RequestContext:
        """권한 컨텍스트 — 답변 생성 **이전에** 검색 범위를 좁힌다."""
        resolver = getattr(self, "_request_context_resolver", None)
        if resolver is not None:
            resolved = resolver(client, user_id)
            if not isinstance(resolved, RequestContext):
                raise RequestAuthorizationDenied("check_failed")
            return resolved
        if user_id in self.exec_users:
            log.info("exec 통합조회 user=%s", user_id)
            # `user_id` 는 통합조회에서도 채운다. 이건 권한을 넓히는 값이 아니라
            # **자기 DM 작업공간을 여는 열쇠**다(B-57). exec 라고 남의 DM 이
            # 열리지는 않는다 — `can_access` 의 DM 관문이 본인 여부만 본다.
            return RequestContext(
                workspace=self.workspace, role="exec", user_id=user_id
            )
        channels: set[str] = set()
        unverified = False
        try:
            res = client.users_conversations(
                user=user_id, types="public_channel,private_channel", limit=1000
            )
            channels = {"#" + c["name"] for c in res.get("channels", [])}
        except Exception as e:
            log.warning("users.conversations 실패(%s) — 권한 범위 축소 폴백", e)
            # 범위를 **좁히는** 폴백이라 자료가 새지는 않는다. 다만 이 상태에서
            # 근거가 0건이면 원인이 「자료가 없다」 가 아니라 「우리가 범위를
            # 모른다」 다. 그 사실을 안 들고 가면 답변이 둘을 같은 문장으로 말한다.
            unverified = True
        return RequestContext(
            workspace=self.workspace,
            channels=frozenset(channels),
            readable_workspaces=self.cfg.readable,
            is_root=self.cfg.is_root,
            user_id=user_id,
            permission_unverified=unverified,
        )

    @staticmethod
    def _open_dm_channel(client, user_id: str) -> str:
        try:
            opened = client.conversations_open(users=user_id) or {}
        except Exception as exc:
            log.warning("DM 열기 실패 user=%s err=%s", user_id, type(exc).__name__)
            return ""
        channel_id = str(((opened.get("channel") or {}).get("id")) or "")
        if not channel_id.startswith("D"):
            log.warning("DM 채널 확인 실패 user=%s", user_id)
            return ""
        return channel_id

    def _deliver_denial(self, client, say, user_id: str) -> None:
        if not getattr(self, "private_answers", False):
            say(DENY_MESSAGE)
            return
        self._post_private_text(client, user_id, DENY_MESSAGE)

    def _post_private_text(self, client, user_id: str, text: str):
        dm_channel = self._open_dm_channel(client, user_id)
        if not dm_channel:
            return None
        try:
            return client.chat_postMessage(channel=dm_channel, text=text)
        except Exception as exc:
            log.warning("DM 전송 실패 user=%s err=%s", user_id, type(exc).__name__)
            return None

    def _request_context(
        self,
        client,
        user_id: str,
        *,
        channel_id: str = "",
        in_channel: bool = False,
    ) -> RequestContext:
        """질문 위치까지 포함한 권한 컨텍스트.

        채널 질문은 현재 채널 하나로 고정하고, DM만 사용자가 볼 수 있는 전체 범위를
        유지한다. exec/root도 채널 안에서는 이 제한을 우회하지 않는다.
        """
        base = self._context(client, user_id)
        if not in_channel:
            return base
        channel = self._channel_name(client, channel_id) if channel_id else ""
        return replace(
            base,
            channel_id=channel_id,
            channel=channel,
        )

    def _specialist_roster(self) -> list:
        """분해기에 보여 줄 전문 봇 목록. 못 읽으면 빈 목록이다.

        **여기서 못 읽어도 답변은 진행된다** — 목록이 없으면 분해기가 전문 봇을
        제안하지 못할 뿐이고, 실제 선택은 `specialist_router.serve()` 가 다시
        확인한다. 그쪽에서 읽지 못하면 그때 `registry_error` 로 닫힌다.
        """
        try:
            specialists = (
                specialist_router.available_for_routes(
                    self.workspace, route_modes=frozenset({"active"})
                )
                if master_v2_enabled(self.workspace)
                else specialist_router.available(self.workspace)
            )
            return [item for item in specialists or [] if item.key != "hermes"]
        except Exception as exc:
            log.warning("[%s] 전문 봇 목록을 분해기에 싣지 못했습니다: %s", self.workspace, exc)
            return []

    def _followup_resolver(self):
        """후속 질문 해석기. 스토어 하나를 공유하므로 봇당 하나만 만든다."""
        got = getattr(self, "_followup_resolver_obj", None)
        if got is None:
            from ..thread_followup import ThreadFollowupResolver

            got = ThreadFollowupResolver(self.store, archive_dir=self.archive_dir)
            self._followup_resolver_obj = got
        return got

    def _thread_turns(self, event: dict) -> list[dict]:
        """분해기에 줄 이전 문답 — 같은 스레드, 본인 DM, 또는 일반 채널의 최근 문답."""
        return self._context_turns(event)[0]

    def _context_turns(self, event: dict) -> tuple[list[dict], str]:
        """이전 문답과 그 문맥 종류(`channel_context.SCOPE_*`). 문맥이 없으면 `([], "")`.

        - 스레드 안: 같은 스레드의 문답(`thread`)
        - DM: 본인 DM 창의 문답(`dm`) — 채널 기록을 섞지 않는다
        - 일반 채널의 새 root 메시지: **같은 workspace·같은 채널**의 최근 문답(`channel`,
          운영 사례 A). 예전에는 여기서 무조건 빈 문맥이라 「방금 전 대답 못했던 건들 다시
          찾아줘」 가 무엇을 가리키는지 분해기가 알 수 없었다. DM 기록은 섞지 않는다
        """
        thread_ts = str(event.get("thread_ts") or "")
        channel_id = str(event.get("channel") or "")
        reader = getattr(self.qa_log, "context_for_thread", None)
        if thread_ts and channel_id and callable(reader):
            try:
                return (
                    list(reader(self.workspace, channel_id, thread_ts) or []),
                    channel_context.SCOPE_THREAD,
                )
            except Exception as exc:
                log.warning("[%s] 스레드 문맥 조회 실패: %s", self.workspace, exc)
                return [], channel_context.SCOPE_THREAD
        if not channel_id:
            return [], ""
        if not channel_id.startswith("D"):
            if str(event.get("channel_type") or "") in ("im", "mpim"):
                return [], ""
            return self._channel_turns(event), channel_context.SCOPE_CHANNEL
        return self._dm_turns(event), channel_context.SCOPE_DM

    def _channel_turns(self, event: dict) -> list[dict]:
        """일반 채널 root 질문의 같은 채널 최근 문답(질문·결말·좌표뿐, 봇 답변 문장 없음).

        상세 답변을 요청자 DM 으로만 보내는 봇(`private_answers`)은 **본인 기록만** 싣는다 —
        남의 질문이 어떤 결말로 끝났는지도 그 사람의 비공개 답변에 속한다.
        """
        reader = getattr(self.qa_log, "context_for_channel", None)
        if not callable(reader):
            return []
        try:
            turns = list(
                reader(
                    self.workspace,
                    str(event.get("channel") or ""),
                    user=str(event.get("user") or ""),
                    own_only=bool(getattr(self, "private_answers", False)),
                )
                or []
            )
        except Exception as exc:
            log.warning("[%s] 채널 문맥 조회 실패: %s", self.workspace, exc)
            return []
        # 「오늘·금일 얘기한 것」 은 24시간 창이 아니라 KST 오늘 00:00 부터다(B-113).
        return channel_context.today_turns(turns, str(event.get("text") or ""))

    def _channel_live_lines(self, ctx, event: dict, turns: list[dict]) -> list[str]:
        """채널 문맥의 둘째 층 — 최근 사람 메시지. 실시간 조회기를 **그대로** 쓴다.

        `AnswerEngine.read_live` 가 이 요청에서 처음 읽은 결과를 메모해 두므로, 뒤이은 근거
        후보·요약 조회가 Slack 을 다시 부르지 않는다. 권한(요청자가 볼 수 있는 채널만)과 봇
        발언 제외는 그 아래 `live_channel_messages` 가 한다. 실시간이 꺼진 봇은 빈 목록이다.
        """
        reader = getattr(getattr(self, "engine", None), "read_live", None)
        if ctx is None or not callable(reader):
            return []
        got = reader(ctx)
        if not got:
            return []
        _doc, messages = got
        exclude = {str(event.get("ts") or "")}
        exclude.update(str(turn.get("request_ts") or "") for turn in turns)
        return channel_context.live_lines(messages, exclude_ts=exclude)

    def _channel_planner_context(
        self, event: dict, client, turns: list[dict], *, user_id: str, in_channel: bool
    ) -> str:
        """일반 채널 root 질문의 분해기 문맥 — QA 문답 층 + 최근 사람 메시지 층.

        사람 메시지 층은 요청자 권한 컨텍스트가 있어야 읽는다. 여기서 만든 컨텍스트는
        이 요청의 답변 단계가 그대로 다시 쓴다(`_tybot_request_context`) — 권한 조회를 두 번
        하지 않는다. 실시간이 꺼진 봇은 컨텍스트를 미리 만들지 않는다(QA 층만).
        """
        lines: list[str] = []
        reader = getattr(getattr(self, "engine", None), "read_live", None)
        if in_channel and callable(reader):
            try:
                ctx = event.get("_tybot_request_context") or self._request_context(
                    client,
                    user_id,
                    channel_id=str(event.get("channel") or ""),
                    in_channel=in_channel,
                )
                event["_tybot_request_context"] = ctx
                lines = self._channel_live_lines(ctx, event, turns)
            except RequestAuthorizationDenied:
                raise
            except Exception as exc:
                log.warning(
                    "[%s] 채널 문맥 실시간 층 생략: %s", self.workspace, type(exc).__name__
                )
                lines = []
        return channel_context.planner_block(turns, lines)

    def _dm_turns(self, event: dict) -> list[dict]:
        """본인 DM 창의 최근 문답."""
        channel_id = str(event.get("channel") or "")
        # Slack DM 의 일반 메시지는 매번 새 root 라 thread_ts 가 없다.
        #
        # 예전에는 여기서 지칭어 정규식(`방금|아까|이전…`)에 걸릴 때만 이전 문답을
        # 실었다. 그 자리가 CLAUDE.md 가 금지한 자리다 — **규칙이 LLM 판정을
        # 가로챈다**(B-47). 한국어 활용형은 반드시 새고, 새면 사람은 "어제 한
        # 얘기를 기억 못 한다" 고 느낀다. DM 은 개인 작업공간이라 이어서 묻는 것이
        # 기본이므로, **항상 싣고 이어진 질문인지는 분해기(LLM)가 판단한다**(B-57).
        #
        # 여기서 싣는 것은 질문과 좌표뿐이다. 봇 답변 전문이 아니다(원칙 1).
        dm_reader = getattr(self.qa_log, "context_for_dm", None)
        if not callable(dm_reader):
            return []
        try:
            return list(dm_reader(
                self.workspace, channel_id, str(event.get("user") or "")
            ) or [])
        except Exception as exc:
            log.warning("[%s] DM 문맥 조회 실패: %s", self.workspace, exc)
            return []

    @staticmethod
    def _thread_conversation_context(turns: list[dict]) -> str:
        """planner 에게 줄 **지칭 해석용** 문맥.

        예전에는 이전 봇 답변 전문을 최대 6,000자까지 이어 붙였다. 그 구조는 긴
        답변 하나가 앞선 관련 문답을 밀어내고, 밀려난 것은 **오류 없이** 사라졌다.
        더 나쁘게는 답변 문장이 다음 답의 재료가 됐다 — 요약을 근거로 요약하는
        길이다(원칙 1).

        지금 싣는 것은 질문과 작은 메타데이터다. 실제 근거는 좌표(`evidence_refs`)
        로 잇고, 그 좌표는 `ThreadFollowupResolver` 가 현재 권한으로 다시 연다.
        답변 문장은 좌표가 없는 **구형 레코드**에만 남아 있고, 그 값도 지칭어를
        푸는 데만 쓴다.
        """
        blocks: list[str] = []
        used = 0
        now = datetime.now(UTC)
        for number, turn in reversed(list(enumerate(turns, start=1))):
            if str(turn.get("intent_kind") or "") == "feedback":
                head = "사용자 정정(검색어 해석용, 사실 근거 아님)"
            else:
                head = "이전 질문"
            # 번호는 `reference_turn` 으로 지목할 자리, 시점은 오래된 주제를 새 질문에
            # 잘못 잇지 않게 하는 단서다(2026-11-26 DM 7일 확대).
            label = f"[문답 {number}] ({_turn_age(turn.get('ts'), now)})"
            bits = [f"{label} {head}: {turn.get('question', '')}".strip()]
            topics = [str(t) for t in (turn.get("subject_terms") or []) if str(t).strip()]
            if topics:
                bits.append(f"이전 주제: {', '.join(topics[:6])}")
            refs = turn.get("evidence_refs") or []
            files = turn.get("attachment_refs") or []
            if refs or files:
                bits.append(f"이전 근거: 원문 {len(refs)}줄, 관련 파일 {len(files)}건")
            if turn.get("awaiting_clarification"):
                # B-108 — 봇이 이 질문의 범위를 되물었다. 다음 짧은 답은 새 질문이 아니라
                # 이 질문의 범위 보충이다. 되물음 문장은 봇 출력이라 지칭 해석에만 쓴다.
                bits.append("봇이 범위를 되물음 — 다음 답이 이 질문의 대상·기간 보충일 수 있음")
                asked = str(turn.get("clarification_question") or "").strip()
                if asked:
                    bits.append(f"봇 되물음(지칭 해석 전용): {asked}")
            legacy = str(turn.get("legacy_answer") or "").strip()
            if legacy:
                bits.append(f"이전 봇 답변(지칭 해석 전용): {legacy}")
            block = "\n".join(b for b in bits if b)
            if not block:
                continue
            if used + len(block) > MAX_THREAD_CONTEXT_CHARS:
                break
            blocks.insert(0, block)
            used += len(block)
        return "\n\n".join(blocks)

    def autojoin_sweep(self) -> None:
        """규칙에 맞는 공개 채널에 자동 참여. 기동 시 1회."""
        if not self.autojoin:
            log.info("[%s] 자동 참여 비활성(AUTOJOIN_CHANNELS=0)", self.workspace)
            return
        try:
            r = sweep(self.app.client)
        except Exception as e:
            log.exception("[%s] 자동 참여 스윕 실패: %s", self.workspace, e)
            return
        log.info("[%s] %s", self.workspace, r.summary())

    # --- 핸들러 -----------------------------------------------------------
    def _register(self) -> None:
        @self.app.middleware
        def attribute_cost(next):
            """이 워크스페이스에서 들어온 일의 LLM 비용을 이 워크스페이스에 단다.

            **핸들러마다 걸지 않고 여기 한 곳에 건다.** 핸들러는 서른 개가 넘고
            계속 늘어난다 — 한 군데만 빠지면 그 경로의 비용은 아무에게도 안 달리고,
            그 사실은 화면에 「정상」 으로 보인다.

            `App` 은 워크스페이스마다 하나다. 그래서 여기서 `self.workspace` 가
            곧 이 요청의 주인이다.
            """
            with cost.attribute_to(self.workspace):
                next()

        @self.app.shortcut("create_work_channel")
        def on_create_shortcut(ack, body, client):
            ack()
            self._open_create_modal(
                client, body["trigger_id"], (body.get("user") or {}).get("id", "")
            )

        @self.app.command("/채널")
        @self.app.command("/ty-channel")
        def on_channel_command(ack, command, client, respond):
            ack()
            raw = (command.get("text") or "").strip()
            action = raw.replace(" ", "")
            # 인수를 받는 하위 명령은 **첫 낱말로** 판정한다. 공백을 지운 `action` 으로는
            # `검토자 @홍길동 09:00` 이 `검토자@홍길동09:00` 이 되어 맞지 않는다.
            head, _, args = raw.partition(" ")
            if action in ("", "생성", "만들기"):
                self._open_create_modal(client, command["trigger_id"], command["user_id"])
                return
            if action in ("상태", "점검", "health", "status"):
                self._respond_channel_health(client, command, respond)
                return
            # 이름 변경은 **수정으로 합쳤다.** 이름만 고치려는 사람도, 검토자만
            # 고치려는 사람도 같은 화면에서 한다 — 어디서 무엇을 고치는지 기억하게
            # 만들면 사람은 둘 다 안 고친다.
            if action in ("수정", "설정", "변경", "이름변경", "이름바꾸기", "고치기"):
                self._open_edit_modal(
                    client,
                    command["trigger_id"],
                    command["user_id"],
                    command.get("channel_id", ""),
                    respond,
                )
                return
            if head in ("검토자", "검토자지정", "요약검토자"):
                if summary_review.RETIRED:
                    respond(summary_review.RETIRED_MESSAGE, response_type="ephemeral")
                    return
                self._handle_reviewer_command(command, args, respond)
                return
            if head in ("담당자", "수정담당자", "채널담당자"):
                self._handle_channel_manager_command(command, args, respond)
                return
            respond(
                "사용법: `/채널 상태`, `/채널 수정`, `/채널 생성`, `/채널 담당자`, `/채널 도움말`\n"
                "`상태` 는 이름·봇 참여·수집·첨부를 한 번에 점검합니다.\n"
                "`수정` 에서 이름·검토자·수정 담당자를 함께 고칩니다.\n"
                "`담당자 @사람`은 기존 자동화용 예비 명령입니다.\n"
                "명령어 없이 `/채널`만 입력해도 생성 화면이 열립니다.",
                response_type="ephemeral",
            )

        @self.app.action(evidence_view.ACTION_SHOW)
        def on_show_evidence(ack, body, client, respond):
            """답변이 **그때 읽은** 원문 좌표를 지금 권한으로 다시 연다.

            다시 검색하지 않는다(인계 §6.2). 검색하면 답변이 읽은 것이 아니라
            지금 그 낱말로 나오는 것을 보여 주게 된다.

            권한은 **지금** 판정한다 — 답변 뒤에 채널에서 나간 사람에게는 그 줄이
            보이지 않는다. 저장한 본문을 꺼내는 방식이었다면 그대로 보였을 것이다.

            모달로 연다. 닫으면 원래 스레드가 그대로 남는다 — ephemeral 은 별도
            메시지가 쌓이고 돌아갈 곳이 없었다(인계 §6.3).
            """
            ack()
            record_id = ((body.get("actions") or [{}])[0]).get("value") or ""
            user_id = (body.get("user") or {}).get("id", "")
            channel_id = str((body.get("channel") or {}).get("id") or "")
            text = self._evidence_text(
                client, user_id, record_id, channel_id=channel_id
            )
            trigger = str(body.get("trigger_id") or "")
            if trigger:
                try:
                    client.views_open(
                        trigger_id=trigger, view=evidence_view.modal(text)
                    )
                    return
                except Exception as exc:
                    log.warning("[%s] 근거 모달 열기 실패: %s", self.workspace, exc)
            # 모달을 못 열었을 때만 ephemeral. **닫을 수 있게** 버튼을 준다.
            respond(
                blocks=evidence_view.fallback_blocks(text),
                text=text[:2900],
                response_type="ephemeral",
            )

        @self.app.action(evidence_view.ACTION_DISMISS)
        def on_dismiss_evidence(ack, respond):
            """ephemeral 폴백을 지운다. 남겨 두면 스레드에 쌓인다."""
            ack()
            respond(delete_original=True, text="")

        @self.app.event("app_home_opened")
        def on_home_opened(event, client):
            """봇을 처음 여는 사람에게 예시 셋을 보낸다.

            `도움말` 은 명령 목록이고, 그것만으로는 "내 업무에 왜 쓸모 있나" 가
            답되지 않는다. 처음 만나는 사람에게 필요한 것은 예시다.

            **한 사람에게 한 번만** 보낸다 - 홈 탭은 자주 열리고, 매번 오면 소음이다.

            **홈 탭에서만 보낸다.** 이 이벤트는 `tab` 이 `messages` 일 때도 온다 —
            즉 사람이 봇 DM 을 **읽으려고 열 때도** 발생한다. 그래서 일정 알림 DM 을
            보러 들어간 사람에게 봇 소개가 따라붙었다(2026-09-11 실측). 알림을 읽으러
            온 사람에게 소개를 읽히는 것은 방해다.
            """
            if str(event.get("tab") or "") != "home":
                return
            user_id = str(event.get("user") or "")
            if not user_id or user_id in self._welcomed:
                return
            self._welcomed.add(user_id)
            self._notify_user(client, user_id, WELCOME.format(bot=self.bot_name))

        @self.app.command("/권한")
        @self.app.command("/ty-scope")
        def on_scope_command(ack, command, client, respond):
            """"내가 받는 답은 무엇을 근거로 하나" 를 사용자가 직접 확인한다.

            `/수집상태` 는 채널 하나를 답한다. 이건 사람 기준의 범위다.
            ephemeral 로만 답한다 - 남의 권한 범위가 채널에 보일 이유가 없다.
            """
            ack()
            respond(
                self._scope_report(client, command.get("user_id", "")),
                response_type="ephemeral",
            )

        @self.app.command("/수집상태")
        @self.app.command("/ty-collection")
        def on_collection_command(ack, command, client, respond):
            """이 채널이 수집되는지, 아니면 왜 안 되는지 그 자리에서 답한다.

            ephemeral 로만 답한다 - 채널에 봇 발언을 남기지 않는다(원칙 1과 같은 축).
            """
            ack()
            respond(
                self._collection_status(client, command.get("channel_id", "")),
                response_type="ephemeral",
            )

        @self.app.command("/피드백")
        @self.app.command("/ty-feedback")
        def on_feedback_command(ack, command, client, respond):
            """피드백의 **주 입구**.

            인수 없이 실행하면 선택 화면(모달)을 연다. 답변 메시지에 마우스를 올려
            이모지를 찾는 동작은 번거롭고 모바일에서는 더 그렇다. 리액션·`정정:` 답글도
            계속 동작하며, 셋 다 **같은 로그**에 쌓는다 - 입구마다 저장소가 갈라지면
            품질 검토에서 한쪽을 놓친다.
            """
            ack()
            text = (command.get("text") or "").strip()
            channel_id = command.get("channel_id", "")
            user_id = command.get("user_id", "")

            if text in ("도움말", "help", "?"):
                respond(SLASH_HELP.format(bot=self.bot_name), response_type="ephemeral")
                return
            if text:
                # 이미 적어서 보냈으면 한 번에 접수한다. 모달을 또 띄우지 않는다.
                respond(
                    self._record_slash_feedback(
                        user_id=user_id, channel_id=channel_id, text=text
                    ),
                    response_type="ephemeral",
                )
                return

            row = self.qa_log.last_answer_for_user(self.workspace, channel_id, user_id)
            asked = str((row or {}).get("question") or "").strip()
            metadata = json.dumps(
                {
                    "channel_id": channel_id,
                    "qa_record_id": str((row or {}).get("record_id") or ""),
                    "answer_ts": str((row or {}).get("response_ts") or ""),
                    "question": asked[:80],
                },
                ensure_ascii=False,
            )
            try:
                client.views_open(
                    trigger_id=command["trigger_id"],
                    view=feedback_modal(
                        metadata, target=f"`{asked[:80]}`" if asked else ""
                    ),
                )
            except Exception as e:
                log.warning("[%s] 피드백 모달 열기 실패: %s", self.workspace, e)
                respond(SLASH_HELP.format(bot=self.bot_name), response_type="ephemeral")

        @self.app.view("tybot_feedback")
        def on_feedback_submission(ack, body, client, view):
            kind, detail = feedback_from_view(view)
            # 👎·🔍 는 정정 사항이 있어야 접수한다. 내용 없는 신고는 만족도 숫자만
            # 낮추고 고칠 거리를 남기지 않는다. **ack 전에** 막아야 모달이 닫히지 않는다.
            errors = feedback_errors(kind, detail)
            if errors:
                ack(response_action="errors", errors=errors)
                return
            ack()
            meta = self._modal_metadata(view)
            user_id = (body.get("user") or {}).get("id", "")
            self.feedback_log.write(
                workspace=self.workspace,
                channel_id=str(meta.get("channel_id") or ""),
                qa_record_id=str(meta.get("qa_record_id") or ""),
                answer_ts=str(meta.get("answer_ts") or ""),
                actor=user_id,
                kind=kind,
                action="submitted",
                text=detail,
            )
            asked = str(meta.get("question") or "")
            self._notify_user(
                client,
                user_id,
                feedback_thanks(
                    kind,
                    linked=f"직전 질문(`{asked}`)에 연결했습니다." if asked else "",
                ),
            )

        # --- 일정 (/일정) ----------------------------------------------------
        @self.app.command("/일정")
        @self.app.command("/ty-schedule")
        def on_schedule_command(ack, command, client, respond):
            """그룹웨어 팀 일정 조회.

            ephemeral 로만 답한다. 채널에 뿌리면 일정 제목·장소가 대화에 섞이고,
            그 채널이 수집 대상이면 아카이브 금지 규칙(원칙 1·5)과 충돌한다.
            공유가 필요하면 아래 버튼으로 사용자가 명시적으로 올린다.
            """
            ack()
            text = (command.get("text") or "").strip()
            if text in ("도움말", "help", "?"):
                respond(SCHEDULE_HELP, response_type="ephemeral")
                return
            if text.replace(" ", "") in ("알림", "알림설정", "reminder", "dm"):
                self._schedule_reminder_panel(
                    respond, command.get("user_id", ""), client=client
                )
                return
            self._ensure_identity(client, command.get("user_id", ""))
            body = self._schedule_text(
                text,
                channel_id=command.get("channel_id", ""),
                user_id=command.get("user_id", ""),
            )
            # 블록이 거부되면 Slack 은 메시지를 통째로 버린다. 그러면 사용자에게는
            # "아무 반응 없음" 으로만 보이고 서버에는 조회 성공 로그만 남는다.
            # 최소한 글은 가게 물러선다.
            try:
                respond(
                    text=body,
                    response_type="ephemeral",
                    blocks=schedule_blocks(body, share_payload=text),
                )
            except Exception as e:
                log.warning("[%s] 일정 블록 응답 실패 — 글만 보냅니다: %s", self.workspace, e)
                respond(text=body, response_type="ephemeral")

        @self.app.action(schedule_dm.ACTION_ENABLE)
        def on_schedule_dm_enable(ack, body, respond):
            ack()
            self._set_schedule_dm(body, respond, minutes=None, turn_on=True)

        @self.app.action(schedule_dm.ACTION_OFF)
        def on_schedule_dm_off(ack, body, respond):
            ack()
            self._set_schedule_dm(body, respond, minutes=None, turn_on=False)

        @self.app.action(re.compile(rf"^{schedule_dm.ACTION_MINUTES}:"))
        def on_schedule_dm_minutes(ack, body, respond):
            """분 선택은 곧 '켜기' 다. 고른 뒤 다시 켜라고 시키면 한 동작이 늘어난다."""
            ack()
            raw = ((body.get("actions") or [{}])[0]).get("value") or ""
            picked = [int(x) for x in raw.split("-") if x.isdigit()]
            self._set_schedule_dm(body, respond, minutes=picked, turn_on=True)

        @self.app.options("org")
        def on_org_options(ack, payload, body):
            prefix = selected_prefix((body or {}).get("view") or {})
            ack(options=self._org_options(payload.get("value", ""), prefix=prefix))

        @self.app.action("tybot_schedule_share")
        def on_schedule_share(ack, body, client):
            """사용자가 누른 경우에만 채널에 올린다.

            봇 발언은 수집에서 제외되므로(`writer.ingest` 의 skipped_bot) 아카이브에는
            남지 않는다. 다만 채널 사람들에게는 보이므로 누른 사람을 함께 표기한다.
            """
            ack()
            user_id = (body.get("user") or {}).get("id", "")
            channel_id = ((body.get("channel") or {}).get("id")) or ""
            payload = ((body.get("actions") or [{}])[0]).get("value") or ""
            self._ensure_identity(client, user_id)
            shared = self._schedule_text(payload, channel_id=channel_id, user_id=user_id)
            try:
                client.chat_postMessage(
                    channel=channel_id,
                    text=f"<@{user_id}> 님이 공유한 일정\n{shared}",
                )
            except Exception as e:
                log.warning("[%s] 일정 공유 실패: %s", self.workspace, e)

        @self.app.action("prefix")
        def on_prefix_change(ack, body, client):
            """구분을 고르면 그 층의 **내 조직**으로 조직명·조직코드를 다시 채운다.

            `views_update` 로 화면을 다시 그린다. Slack 모달은 다른 입력을 보고 스스로
            바뀌지 못하므로, 서버가 새 화면을 만들어 보내는 것 말고 방법이 없다.
            이미 입력한 업무명은 그대로 되살린다.
            """
            ack()
            view = body.get("view") or {}
            user_id = (body.get("user") or {}).get("id", "")
            try:
                client.views_update(
                    view_id=view.get("id"),
                    hash=view.get("hash"),
                    view=create_modal(
                        view.get("private_metadata") or "{}",
                        prefix=action_prefix(body),
                        defaults=self._org_defaults(user_id, client=client),
                        task=typed_task(view),
                        # 다시 그릴 때도 기본값을 넘긴다. Slack 은 block_id 가 같으면
                        # 고른 값을 보존하므로 사람이 바꾼 검토자는 그대로 남는다.
                        default_reviewer=user_id,
                    ),
                )
            except Exception as e:
                log.warning("[%s] 구분 변경 반영 실패: %s", self.workspace, e)

        @self.app.action("schedule_kind")
        def on_review_schedule_change(ack, body, client):
            """매일에는 시간만, 주 1회에는 요일과 시간을 차례로 보여 준다."""
            ack()
            try:
                self._update_review_schedule_modal(client, body)
            except Exception as e:
                log.warning("[%s] 검토 주기 화면 갱신 실패: %s", self.workspace, e)

        @self.app.view("tybot_create_channel")
        def on_create_submission(ack, body, client, view):
            user_id = (body.get("user") or {}).get("id", "")
            try:
                # 업무명을 여러 줄 적으면 그만큼 만든다. 조직·공개범위·참여자는 같다.
                requests = requests_from_view(view)
            except ChannelNameError as e:
                ack(response_action="errors", errors={e.block_id: str(e)})
                return
            ack()
            self._create_channels(client, user_id, requests)

        @self.app.view(EDIT_CALLBACK)
        def on_edit_submission(ack, body, client, view):
            """`/채널 수정` 제출. 채운 것만 바꾼다."""
            try:
                edit = edit_from_view(view)
            except ChannelNameError as e:
                ack(response_action="errors", errors={e.block_id: str(e)})
                return
            ack()
            metadata = self._modal_metadata(view)
            self._apply_channel_edit(
                client,
                (body.get("user") or {}).get("id", ""),
                metadata.get("channel_id", ""),
                edit,
            )

        # 이 화면은 더 이상 열리지 않는다 — `/채널 이름변경` 은 수정 모달로 간다.
        # 배포 순간에 이미 떠 있던 옛 모달의 제출만 받는다. 지우면 그 사람은
        # 저장을 눌렀는데 오류만 보게 된다.
        @self.app.view("tybot_rename_channel")
        def on_rename_submission(ack, body, client, view):
            try:
                request = request_from_view(view, include_channel_options=False)
            except ChannelNameError as e:
                ack(response_action="errors", errors={e.block_id: str(e)})
                return
            ack()
            metadata = self._modal_metadata(view)
            user_id = (body.get("user") or {}).get("id", "")
            self._rename_channel(client, user_id, metadata.get("channel_id", ""), request.name)

        # --- 투표 (/투표) ---------------------------------------------------
        @self.app.command("/투표")
        @self.app.command("/ty-poll")
        def on_poll_command(ack, command, client, respond):
            ack()
            text = (command.get("text") or "").strip()
            if text.replace(" ", "") in ("도움말", "help", "?"):
                respond(poll_help(), response_type="ephemeral")
                return
            channel_id = command.get("channel_id", "")
            channel_error = self._ensure_poll_channel(client, channel_id)
            if channel_error:
                respond(channel_error, response_type="ephemeral")
                return
            # 명령 뒤에 적은 문장은 질문 칸에 미리 채워 준다. 두 번 입력하지 않게.
            try:
                client.views_open(
                    trigger_id=command["trigger_id"],
                    view=poll_create_modal(
                        channel_id=channel_id, prefill_question=text
                    ),
                )
            except Exception as e:
                log.warning("[%s] 투표 모달 열기 실패: %s", self.workspace, e)
                respond(
                    "투표 화면을 열지 못했습니다. 잠시 후 다시 시도해 주세요.",
                    response_type="ephemeral",
                )

        @self.app.view(POLL_MODAL)
        def on_poll_submission(ack, body, client, view):
            fields = read_poll_modal(view)
            user_id = (body.get("user") or {}).get("id", "")
            try:
                poll = create_poll(workspace=self.workspace, creator=user_id, **fields)
            except PollError as e:
                # 입력 오류는 모달 안에서 알려 준다. 창이 닫히면 적은 내용이 사라진다.
                ack(response_action="errors", errors={e.block_id or "question": str(e)})
                return
            ack()
            self._publish_poll(client, poll)

        @self.app.action(re.compile(rf"^{ACTION_VOTE}:\d+$"))
        def on_poll_vote(ack, body, client, action):
            ack()
            self._handle_vote(client, body, action)

        @self.app.action(ACTION_RESULTS)
        def on_poll_results(ack, body, client, action):
            ack()
            poll = load_poll(self.workspace, str(action.get("value") or ""))
            user_id = (body.get("user") or {}).get("id", "")
            if poll is None:
                self._poll_notice(client, body, user_id, "투표를 찾을 수 없습니다.")
                return
            self._poll_notice(client, body, user_id, private_results(poll, user_id))

        @self.app.action(ACTION_CLOSE)
        def on_poll_close(ack, body, client, action):
            ack()
            user_id = (body.get("user") or {}).get("id", "")
            poll = load_poll(self.workspace, str(action.get("value") or ""))
            if poll is None:
                self._poll_notice(client, body, user_id, "투표를 찾을 수 없습니다.")
                return
            try:
                close_poll(poll, user_id, is_admin=user_id in self.channel_admin_users)
            except PollError as e:
                self._poll_notice(client, body, user_id, str(e))
                return
            save_poll(poll)
            self._refresh_poll(client, poll)
            self._poll_notice(client, body, user_id, "투표를 마감했습니다.")

        @self.app.event("channel_created")
        def on_channel_created(event, client):
            joined = on_channel_event(
                client, event.get("channel", {}), enabled=self.autojoin
            )
            if joined:
                log.info("[%s] 새 채널 수집 시작: %s", self.workspace, joined)

        # --- 채널 보관·삭제 (B-51) -------------------------------------------
        #
        # 원문은 지우지 않는다(원칙 1). **근거로 쓰는 것만** 멈춘다.
        # 이벤트로 즉시 반영하고, 봇이 꺼져 있던 사이의 변화는 기동 시 대조가 잡는다.
        @self.app.event("channel_archive")
        def on_channel_archived(event, client):
            self._retire_channel(client, event, channel_lifecycle.ARCHIVED)

        @self.app.event("group_archive")
        def on_group_archived(event, client):
            self._retire_channel(client, event, channel_lifecycle.ARCHIVED)

        @self.app.event("channel_deleted")
        def on_channel_deleted(event, client):
            self._retire_channel(client, event, channel_lifecycle.DELETED)

        @self.app.event("group_deleted")
        def on_group_deleted(event, client):
            self._retire_channel(client, event, channel_lifecycle.DELETED)

        @self.app.event("channel_unarchive")
        def on_channel_unarchived(event, client):
            self._restore_channel(client, event)

        @self.app.event("group_unarchive")
        def on_group_unarchived(event, client):
            self._restore_channel(client, event)

        @self.app.event("channel_rename")
        def on_channel_renamed(event, client):
            # 이름을 규칙에 맞게 고친 순간부터 수집 대상이 된다.
            joined = on_channel_event(
                client, event.get("channel", {}), enabled=self.autojoin
            )
            if joined:
                log.info("[%s] 이름 변경으로 수집 시작: %s", self.workspace, joined)

        @self.app.event("app_mention")
        def on_mention(event, client, say):
            if event.get("bot_id"):
                return
            if self._handle_correction(event, say):
                return
            self._handle(event, client, say, in_channel=True)

        @self.app.event("message")
        def on_message(event, client, say):
            # 판정은 **메서드 하나**에 둔다. 클로저 안에 두면 테스트가 이 갈래를
            # 지나갈 수 없고, 배선을 통째로 빼도 아무 테스트가 안 걸린다
            # (되돌리기 실험에서 실제로 그랬다).
            self.route_message(event, client, say)

    def route_message(self, event: dict, client, say) -> str:
        """메시지 하나를 어디로 보낼지. 무엇을 했는지 한 낱말로 돌려준다.

        **사람이 보낸 것인가**를 먼저 본다(2026-09-16 장애 §6).

        예전에는 `bot_id` 와 `subtype` 만 봤다. Slack 이 만든 Canvas 접근 요청
        메시지는 둘 다 비어 있어 일반 질문처럼 `_handle()` 까지 갔고, 읽기 전용
        대화에 답을 보내다 `restricted_action_read_only_channel` 로 죽었다.
        그 본문(`requested access to <Canvas URL>`)은 QA 기록에 질문으로도 남았다.
        """
        if not self._is_human_request(event, client):
            return "ignored"
        ctype = event.get("channel_type")
        if ctype == "im":
            if self._handle_correction(event, say):
                return "correction"
            # 권한과 URL을 먼저 검증한 뒤 한 번만 수집하고, 그 본문으로 답한다.
            if event.get("files"):
                try:
                    event["_tybot_request_context"] = self._request_context(
                        client, str(event.get("user") or ""), in_channel=False
                    )
                except RequestAuthorizationDenied as exc:
                    log.info(
                        "[%s] request denied user=%s code=%s",
                        self.workspace,
                        str(event.get("user") or ""),
                        exc.code,
                    )
                    self._deliver_denial(
                        client, say, str(event.get("user") or "")
                    )
                    return "denied"
                event["_tybot_question_file_preflight_codes"] = (
                    validate_question_files(event["files"], self.cfg.bot_token)
                )
            owns_operations = getattr(self, "operational_owner", True)
            event["_tybot_dm_attachments"] = (
                self._ingest_dm(client, event) if owns_operations else []
            )
            # DM 원문은 Master 가 위 `_ingest_dm` 에서 운영 루트에 쓰는 것 하나뿐이다.
            # Archiver 로 보내던 인계 거울은 B-99 2단계에서 은퇴했다 — 한 경로에 쓰는
            # 프로세스가 둘이 되지 않게 한다.
            self._handle(event, client, say, in_channel=False)
            return "answered"
        if ctype in ("channel", "group") and self.realtime:
            self._ingest_live(client, event)
            return "ingested"
        return "skipped"

    # Slack 이 만든 이벤트의 표식. **`subtype` 만으로는 안 걸린다** — Canvas 접근
    # 요청처럼 사람 메시지와 같은 모양으로 오는 것이 있다.
    SYSTEM_SUBTYPES = frozenset({
        "bot_message", "channel_join", "channel_leave", "channel_topic",
        "channel_purpose", "channel_name", "channel_archive", "channel_unarchive",
        "message_changed", "message_deleted", "thread_broadcast", "tombstone",
        "reminder_add", "slackbot_response", "bot_add", "bot_remove",
        "app_conversation_join", "file_comment", "pinned_item", "unpinned_item",
        "huddle_thread", "channel_canvas_updated", "canvas_access_requested",
    })
    SLACKBOT_USER = "USLACKBOT"

    def _is_human_request(self, event: dict, client) -> bool:
        """사람이 보낸 메시지인가. **모르면 아니라고 한다.**

        막는 쪽이 기본값이다(원칙 3). 시스템 메시지를 사람 질문으로 올리면 읽기
        전용 대화에 답을 보내고, 그 본문이 QA 기록에 질문으로 남는다 — 되돌릴 수
        없다. 반대로 사람 메시지를 한 번 놓치면 사람이 다시 묻는다.

        **문자열 하나를 하드코딩하지 않는다.** `requested access to …` 만 막으면
        다음 시스템 메시지에 또 걸린다.
        """
        if event.get("bot_id") or event.get("app_id"):
            return False
        if event.get("hidden") or event.get("subtype") in self.SYSTEM_SUBTYPES:
            return False
        # 첨부만 올린 메시지는 `file_share` 로 온다 — 이건 사람이 올린 것이다.
        if event.get("subtype") not in (None, "file_share"):
            return False
        user_id = str(event.get("user") or "")
        if not user_id or user_id == self.SLACKBOT_USER:
            # 보낸 사람이 없는 메시지는 사람이 쓴 것이 아니다.
            return False
        return not self._is_bot_user(client, user_id)

    def _is_bot_user(self, client, user_id: str) -> bool:
        """이 사용자가 봇·앱인가. **조회 실패는 답변 경로를 닫는다.**

        `users.info` 가 잠깐 흔들리면 사람 질문도 한 번 놓칠 수 있다. 반대로
        시스템 메시지를 사람으로 잘못 보면 읽기 전용 대화에 답하려다 오류가 나고
        QA 질문 기록까지 오염된다. 실패는 캐시하지 않아 다음 이벤트에서 재확인한다.
        """
        cached = self._bot_users.get(user_id)
        if cached is not None:
            return cached
        try:
            info = (client.users_info(user=user_id) or {}).get("user") or {}
        except Exception as e:
            log.debug("[%s] 사용자 조회 실패 user=%s: %s", self.workspace, user_id, e)
            # 시스템 이벤트를 사람 질문으로 승격해 읽기 전용 대화에 답하는 쪽이
            # 더 위험하다. 조회 실패는 캐시하지 않으므로 다음 이벤트에서 재확인한다.
            return True
        is_bot = bool(info.get("is_bot")) or str(info.get("id") or "") == self.SLACKBOT_USER
        self._bot_users[user_id] = is_bot
        return is_bot

    def _schedule_text(self, text: str, *, channel_id: str, user_id: str) -> str:
        """`/일정` 본문. 제목·장소는 여기서만 다루고 로그에는 남기지 않는다."""
        window = parse_window(text)
        if window is None:
            return unknown_window(text)

        with db_connect() as conn:
            if conn is None:
                return SCHEDULE_UNAVAILABLE
            try:
                rows, scope = schedule_fetch(
                    conn,
                    workspace=self.workspace,
                    channel_id=channel_id,
                    slack_user=user_id,
                    window=window,
                )
                synced_at = schedule_last_sync(conn)
            except Exception as e:
                log.warning("[%s] 일정 조회 실패: %s", self.workspace, e)
                return (
                    "일정을 조회하지 못했습니다. 잠시 뒤 다시 시도해 주세요.\n"
                    "계속되면 관리자에게 알려 주세요."
                )

        # 건수·범위만 남긴다. 제목·장소는 로그에 넣지 않는다(설계 문서 §2).
        log.info(
            "[%s] 일정 조회 scope=%s window=%s rows=%d folders=%s",
            self.workspace,
            scope,
            window.label,
            len(rows),
            sorted({r.source_folder_id for r in rows}),
        )
        return schedule_reply(rows, window=window, scope=scope, synced_at=synced_at)

    def _schedule_reminder_panel(self, respond, user_id: str, *, client=None) -> None:
        """현재 개인 일정 알림 설정을 ephemeral 화면으로 보여준다."""
        self._ensure_identity(client, user_id)
        with db_connect() as conn:
            if conn is None:
                respond(schedule_dm.UNAVAILABLE, response_type="ephemeral")
                return
            try:
                emp_no = schedule_dm.resolve_emp_no(
                    conn, workspace=self.workspace, slack_user=user_id
                )
                if not emp_no:
                    respond(schedule_dm.NEED_IDENTITY, response_type="ephemeral")
                    return
                pref = schedule_dm.get_preference(conn, emp_no)
            except Exception as e:
                log.warning("[%s] 일정 알림 설정 조회 실패: %s", self.workspace, e)
                respond(schedule_dm.UNAVAILABLE, response_type="ephemeral")
                return

        respond(
            text="일정 알림 설정",
            blocks=schedule_dm.settings_blocks(
                pref, workspace_label=pref.workspace if pref and pref.enabled else ""
            ),
            response_type="ephemeral",
        )

    def _set_schedule_dm(self, body: dict, respond, *, minutes, turn_on: bool) -> None:
        """버튼으로 개인 일정 알림 설정을 바꾸고 같은 메시지를 갱신한다."""
        user_id = str((body.get("user") or {}).get("id") or "")
        entitled: int | None = None
        with db_connect() as conn:
            if conn is None:
                respond(text=schedule_dm.UNAVAILABLE, replace_original=True)
                return
            try:
                emp_no = schedule_dm.resolve_emp_no(
                    conn, workspace=self.workspace, slack_user=user_id
                )
                if not emp_no:
                    respond(text=schedule_dm.NEED_IDENTITY, replace_original=True)
                    return

                previous = schedule_dm.get_preference(conn, emp_no)
                if turn_on:
                    selected = minutes or (previous.minutes if previous else schedule_dm.DEFAULT_MINUTES)
                    pref = schedule_dm.enable(
                        conn,
                        emp_no=emp_no,
                        workspace=self.workspace,
                        slack_user=user_id,
                        minutes=selected,
                    )
                else:
                    schedule_dm.disable(conn, emp_no=emp_no, actor=user_id)
                    pref = schedule_dm.get_preference(conn, emp_no)
            except Exception as e:
                log.warning("[%s] 일정 알림 설정 변경 실패: %s", self.workspace, e)
                respond(text=schedule_dm.UNAVAILABLE, replace_original=True)
                return

            # 켰다고 오는 것이 아니다. 승인된 폴더가 없으면 영원히 0건인데, 화면은
            # 켜졌다고만 말한다 — 그 사람은 오지 않는 알림을 기다리고 봇을 안 믿게
            # 된다. 같은 연결 안에서 자격을 확인해 사실을 함께 말한다.
            if turn_on:
                try:
                    entitled = schedule_dm.entitled_folders(conn, emp_no)
                except Exception as e:
                    log.warning("[%s] 일정 폴더 자격 확인 실패: %s", self.workspace, e)
                    entitled = None

        blocks = schedule_dm.settings_blocks(
            pref, workspace_label=pref.workspace if pref and pref.enabled else ""
        )
        if (
            turn_on
            and previous
            and previous.enabled
            and previous.workspace != self.workspace
        ):
            blocks.insert(1, {
                "type": "context",
                "elements": [{
                    "type": "mrkdwn",
                    "text": schedule_dm.moved_notice(previous.workspace),
                }],
            })
        if turn_on and entitled == 0:
            blocks.insert(1, {
                "type": "section",
                "text": {"type": "mrkdwn", "text": schedule_dm.NOT_ENTITLED},
            })
        respond(text="일정 알림 설정", blocks=blocks, replace_original=True)

    def _evidence_text(
        self, client, user_id: str, record_id: str, *, channel_id: str = ""
    ) -> str:
        """`근거 보기` 본문. 원문은 손대지 않고 그대로 보여준다.

        **다시 검색하지 않는다**(인계 §6.2). 답변 당시 저장한 `EvidenceRef` 좌표를
        지금 권한으로 다시 연다 — 권한이 사라진 줄은 그냥 안 나온다.
        """
        key = (record_id or "").strip()
        if not key:
            return evidence_view.NO_EVIDENCE
        row = self.qa_log.by_record_id(self.workspace, key)
        if row is None:
            return evidence_view.NO_RECORD
        record_channel = str(row.get("channel_id") or "")
        channel_type = str(row.get("channel_type") or "")
        is_dm = channel_type in {"im", "mpim"} or record_channel.startswith("D")
        if is_dm:
            # DM 근거는 원 질문자만 연다. DM의 record ID가 전달돼도 타인은 못 본다.
            if str(row.get("user") or "") != user_id:
                return evidence_view.NO_RECORD
        elif not channel_id or channel_id != record_channel:
            # 채널 답변은 질문자 소유가 아니라 채널 구성원의 자료다. 다만 버튼을
            # 다른 채널로 가져가 범위를 넓히는 것은 막고, 아래에서 클릭 사용자의
            # 현재 채널 ACL을 다시 판정한다.
            return evidence_view.NO_RECORD
        refs = refs_from_json(row.get("evidence_refs") or [])
        if not refs:
            return evidence_view.NO_EVIDENCE
        try:
            ctx = self._request_context(
                client, user_id,
                channel_id=channel_id,
                in_channel=bool(channel_id) and not channel_id.startswith("D"),
            )
            hits, dropped = self.store.resolve_refs(refs, ctx)
        except Exception as e:
            log.warning("[%s] 근거 조회 실패: %s", self.workspace, e)
            return "근거를 다시 찾지 못했습니다. 잠시 뒤 다시 시도해 주세요."
        lines = [
            evidence_view.EvidenceLine(
                channel=hit.doc.channel,
                ts=hit.line.ts,
                speaker=hit.line.speaker,
                text=hit.line.text,
                workspace=hit.doc.workspace,
            )
            for hit in hits
        ]
        # 건수와 사유 코드만 남긴다. 원문 줄과 질문은 로그에 넣지 않는다.
        log.info(
            "[%s] 근거 보기 user=%s refs=%d lines=%d dropped=%s",
            self.workspace, user_id, len(refs), len(lines), ",".join(dropped) or "-",
        )
        return evidence_view.stored_report(
            lines, dropped=dropped, own_workspace=self.workspace
        )

    def _scope_report(self, client, user_id: str) -> str:
        """`/권한` 본문. 범위와 건수만 보여주고 채널 이름은 보여주지 않는다.

        채널명에는 조직·업무·현장이 들어 있어 그 자체가 노출이다. 여기서 필요한 것은
        "얼마나 넓은가" 이지 "무엇이 있나" 가 아니다.
        """
        facts = ScopeFacts(
            workspace_label=self.cfg.label,
            workspace_key=self.workspace,
            is_root=bool(self.cfg.is_root),
            is_exec=user_id in self.exec_users,
            readable=sorted(self.cfg.readable or ()),
        )
        try:
            res = client.users_conversations(
                user=user_id, types="public_channel,private_channel", limit=1000
            )
            names = ["#" + c["name"] for c in res.get("channels", [])]
        except Exception as e:
            log.warning("[%s] 권한 범위 조회 실패: %s", self.workspace, e)
            facts.lookup_failed = True
            return scope_text(facts)

        facts.collected_channels = sum(1 for n in names if should_collect(n))
        facts.uncollected_channels = len(names) - facts.collected_channels

        # 실제로 답변 근거가 될 수 있는 양. 권한 필터를 그대로 통과시킨다 -
        # 여기 숫자와 실제 답변의 근거가 다르면 이 화면이 거짓말이 된다.
        ctx = self._context(client, user_id)
        docs = self.store.visible_docs(ctx)
        facts.visible_docs = len(docs)
        facts.visible_lines = sum(len(d.raw_lines) for d in docs)
        log.info(
            "[%s] 권한 범위 조회 user=%s 채널=%d 문서=%d",
            self.workspace, user_id, facts.collected_channels, facts.visible_docs,
        )
        return scope_text(facts)

    def _collection_status(self, client, channel_id: str) -> str:
        """`/수집상태` 가 보여줄 문장. 사실 수집만 하고 판단은 collection_status 가 한다."""
        channel = self._channel_name(client, channel_id)
        info = {}
        try:
            info = (client.conversations_info(channel=channel_id) or {}).get("channel", {})
        except Exception as e:
            log.warning("[%s] 채널 정보 조회 실패 ch=%s: %s", self.workspace, channel_id, e)

        probe = load_archiver_channel(self.workspace, channel_id)
        doc = next(
            (
                d for d in self.store.docs()
                if d.workspace == self.workspace
                and (d.channel_id == channel_id or (not d.channel_id and d.channel == channel))
            ),
            None,
        )
        return collection_report(
            ChannelFacts(
                channel=channel,
                is_private=bool(info.get("is_private")),
                is_member=bool(info.get("is_member")),
                is_dm=bool(info.get("is_im")) or channel_id.startswith("D"),
                autojoin_enabled=self.autojoin,
                realtime_enabled=self.realtime,
                bot_name=self.bot_name,
                raw_lines=len(doc.raw_lines) if doc else 0,
                last_ingested=doc.last_ingested if doc else None,
                write_problems=dict(self.path_problems),
                archiver_checked=probe.checked,
                archiver=probe.channel,
            )
        )

    def _remember_user_feedback(
        self,
        *,
        user_id: str,
        text: str,
        prior: dict | None,
    ) -> bool:
        """Persist bounded personal memory without making feedback evidence.

        ``prior`` is the exact QA row already selected for the feedback log.
        The memory service re-checks workspace/user ownership and fails soft, so
        this hook cannot widen lineage or make feedback availability affect the
        answer path.
        """
        service = self._user_memory_service()
        result = service.remember(
            text,
            workspace=self.workspace,
            user_id=user_id,
            prior=prior,
        )
        _FEEDBACK_STATE.memory_kind = str(result.decision.kind) if result.saved else ""
        if result.saved:
            log.info(
                "[%s] 사용자 피드백 개인 기억 저장 user=%s kind=%s memory_id=%s",
                self.workspace,
                user_id,
                result.decision.kind,
                result.memory_id,
            )
        return bool(result.saved)

    def _fact_correction_service(self):
        service = getattr(self, "_fact_correction_service_obj", None)
        if service is None:
            from ..user_memory_service import FactCorrectionService

            service = FactCorrectionService()
            self._fact_correction_service_obj = service
        return service

    def _record_fact_correction(
        self,
        *,
        user_id: str,
        channel_id: str,
        text: str,
        prior: dict | None,
    ):
        """사실 정정을 원장에 남긴다(2026-11-20 오너 결정).

        정정은 원문 권한자 **모두**에게 보이므로, 정정자도 지금 그 원문 좌표를
        전부 열 수 있어야 한다. 권한 없는 사람이 정정 문장으로 내용을 퍼뜨리는
        길을 막는다(원칙 3). 판정은 답변과 같은 `resolve_refs` 다.
        """
        client = getattr(getattr(self, "app", None), "client", None)

        def can_open(raw_refs: list[dict]) -> bool:
            refs = refs_from_json(list(raw_refs))
            if not refs or len(refs) != len(raw_refs):
                return False
            ctx = self._request_context(
                client,
                user_id,
                channel_id=channel_id,
                in_channel=bool(channel_id) and not channel_id.startswith("D"),
            )
            hits, dropped = self.store.resolve_refs(refs, ctx)
            return not dropped and len(hits) == len(refs)

        try:
            name = self._user_name(client, user_id) if client is not None else user_id
        except Exception:
            name = user_id
        result = self._fact_correction_service().record(
            text,
            workspace=self.workspace,
            corrector_id=user_id,
            corrector_name=name,
            prior=prior,
            can_open=can_open,
        )
        log.info(
            "[%s] 사실 정정 user=%s saved=%s reason=%s id=%s",
            self.workspace,
            user_id,
            result.saved,
            result.reason,
            result.correction_id,
        )
        return result

    def _user_memory_service(self):
        service = getattr(self, "_user_memory_service_obj", None)
        if service is None:
            from ..user_memory_service import UserMemoryService

            service = UserMemoryService()
            self._user_memory_service_obj = service
        return service

    def _with_user_memory_context(
        self,
        ctx: RequestContext,
        *,
        user_id: str,
        question: str,
    ) -> RequestContext:
        """Attach exact-user memory after reopening claim coordinates now."""
        from ..user_memory import claim_matches_evidence

        def claim_is_current(memory) -> bool:
            # Store rows expose an immutable tuple, while the audit JSON parser
            # intentionally accepts only lists. Convert at this boundary rather
            # than weakening the parser used for untrusted log payloads.
            refs = refs_from_json(list(memory.evidence_refs))
            if not refs or len(refs) != len(memory.evidence_refs):
                return False
            hits, dropped = self.store.resolve_refs(refs, ctx)
            if dropped or len(hits) != len(refs):
                return False
            return claim_matches_evidence(
                memory, (hit.line.text for hit in hits)
            )

        memory = self._user_memory_service().context(
            workspace=self.workspace,
            user_id=user_id,
            question=question,
            claim_is_current=claim_is_current,
            include_search_hints=False,
        )

        def correction_visible(item) -> bool:
            # 보는 사람이 정정한 답변의 원문 좌표를 **지금 전부** 열 수 있어야 한다.
            # 채널 질문이면 그 채널로 고정된 ctx 이므로 다른 채널 정정은 안 보인다.
            refs = refs_from_json(list(item.evidence_refs))
            if not refs or len(refs) != len(item.evidence_refs):
                return False
            hits, dropped = self.store.resolve_refs(refs, ctx)
            return not dropped and len(hits) == len(refs)

        corrections = self._fact_correction_service().context(
            workspace=self.workspace,
            question=question,
            visible=correction_visible,
        )
        prompt = "\n\n".join(part for part in (memory.prompt, corrections.prompt) if part)
        if not prompt:
            return ctx
        return replace(
            ctx,
            user_memory_prompt=prompt,
            user_memory_ids=memory.memory_ids,
            user_preferences=tuple(getattr(memory, "preferences", ()) or ()),
            fact_corrections=tuple(corrections.items),
        )

    def _record_slash_feedback(self, *, user_id: str, channel_id: str, text: str) -> str:
        """`/피드백 <내용>` 을 기록하고 사용자에게 확인을 돌려준다."""
        if not text:
            return SLASH_HELP.format(bot=self.bot_name)

        row = self.qa_log.last_answer_for_user(self.workspace, channel_id, user_id)
        record_id = str(row.get("record_id") or "") if row else ""
        self.feedback_log.write(
            workspace=self.workspace,
            channel_id=channel_id,
            qa_record_id=record_id,
            answer_ts=str(row.get("response_ts") or "") if row else "",
            actor=user_id,
            kind="correction",
            action="submitted",
            text=text,
        )
        _FEEDBACK_STATE.memory_kind = ""
        memory_saved = self._remember_user_feedback(user_id=user_id, text=text, prior=row)
        correction = None
        if not memory_saved:
            from ..fact_correction import parse_change

            if parse_change(text) is not None:
                correction = self._record_fact_correction(
                    user_id=user_id, channel_id=channel_id, text=text, prior=row
                )
        # 연결할 답변이 없으면 그 사실을 말한다 - 검토자가 재현하지 못하기 때문이다.
        asked = str(row.get("question") or "").strip() if row else ""
        linked = f"직전 질문(`{asked[:60]}`)에 연결했습니다." if record_id and asked else ""
        _FEEDBACK_STATE.entry = {
            "linked_question": asked[:60] if record_id and asked else "",
            "memory_saved": bool(memory_saved),
            "memory_kind": getattr(_FEEDBACK_STATE, "memory_kind", "") if memory_saved else "",
            "correction_saved": bool(correction and correction.saved),
            "correction_reason": correction.reason if correction else "",
            "correction_change": (
                f"{correction.before} → {correction.after}"
                if correction and correction.before
                else ""
            ),
        }
        return feedback_thanks("correction", linked=linked)

    def _record_natural_feedback(
        self, *, user_id: str, channel_id: str, text: str
    ) -> str:
        """일반 문장으로 준 개선 의견·불만도 `/피드백`과 같은 원장에 남긴다.

        **접수 문구로 닫지 않는다**(2026-11-19 오너). 「피드백으로 판단했습니다」 만
        돌려주면 사람은 왜 그렇게 됐는지도, 다음에 어떻게 하면 되는지도 모른다.
        기록은 코드가 하고, 답 문장은 LLM 이 **코드가 만든 사실만으로** 쓴다 —
        공감하고, 왜 그렇게 동작했는지와 원하는 결과를 얻는 방법을 안내한다.
        """
        _FEEDBACK_STATE.entry = {}
        recorded = self._record_slash_feedback(
            user_id=user_id, channel_id=channel_id, text=text
        )
        entry = dict(getattr(_FEEDBACK_STATE, "entry", {}) or {})
        fallback = f"말씀하신 내용을 {self._display_name()} 답변 품질 피드백으로 기록했습니다.\n" + recorded
        return write_from_facts(
            getattr(getattr(self, "engine", None), "router", None),
            question=text,
            facts=self._feedback_facts(entry),
            fallback=fallback,
        )

    def _display_name(self) -> str:
        from ..canvas_answer import display_name

        return display_name(self.bot_name)

    def _format_facts(self) -> dict:
        """답변 형식(Canvas·표·메시지)이 **실제로** 어떻게 정해지는지. 코드와 같은 값이다."""
        from ..canvas_answer import AUTO_CANVAS_LINES, PREFERRED_CANVAS_LINES

        prefer = bool(getattr(self, "prefer_canvas", False))
        return {
            "Canvas_명시_요청": (
                "'캔버스로 정리해줘', 'canvas와 표로 작성해줘'처럼 말하면 Canvas 문서로 답한다."
            ),
            "표_요청": (
                "표로 정리해 달라고 했고 답에 표가 있으면 Canvas로 보낸다. "
                "Slack 메시지는 표를 그릴 수 없어 목록으로 풀리기 때문이다."
            ),
            "기본_형식": (
                f"상세·순위·보고·비교 요청이나 {PREFERRED_CANVAS_LINES}줄을 넘는 답은 Canvas로 보낸다."
                if prefer
                else f"{AUTO_CANVAS_LINES}줄을 넘는 긴 답은 Canvas로 보낸다."
            ),
            "메시지로_받기": "'메시지로 답해줘'라고 하면 Canvas를 만들지 않는다.",
            "이전_답변_다시_정리": (
                "같은 스레드나 DM에서 '위 답변을 캔버스로 다시 정리해줘'라고 하면 직전 질문의 "
                "원문 근거를 다시 찾아 정리한다. 이전 답변 문장을 그대로 옮기지는 않는다."
            ),
        }

    def _feedback_facts(self, entry: dict) -> dict:
        return {
            "봇": self._display_name(),
            "할_일": (
                "사용자의 불만·개선 의견에 짧게 공감하고, 왜 그렇게 동작했을 수 있는지를 "
                "아래 답변_형식_규칙 안에서만 설명한 뒤, 원하는 결과를 얻는 방법을 한두 개 안내한다. "
                "규칙에 없는 원인을 지어내지 않는다."
            ),
            "피드백_기록": "답변 품질 피드백으로 기록했다. 검토자가 본다.",
            "연결한_직전_질문": entry.get("linked_question") or "없음",
            "개인_선호_저장": _memory_saved_fact(entry),
            "사실_정정": _correction_fact(entry),
            "답변_형식_규칙": self._format_facts(),
            "추가_도움": "`도움말`이라고 보내면 전체 명령을 볼 수 있다.",
        }

    def _handle_correction(self, event: dict, say) -> bool:
        text = correction_text(_clean(event.get("text", "")))
        if text is None:
            return False
        thread_ts = str(event.get("thread_ts") or "")
        if not thread_ts:
            say(text="정정할 TYBot 답변의 스레드에서 `@tybot 정정: 올바른 내용`으로 남겨주세요.")
            return True
        if not text:
            say(text="`정정:` 뒤에 올바른 내용을 적어주세요.", thread_ts=thread_ts)
            return True
        channel_id = str(event.get("channel") or "")
        row = self.qa_log.find_answer(
            self.workspace, channel_id, thread_ts=thread_ts
        )
        if not row or not row.get("record_id"):
            say(text="이 스레드에서 연결할 TYBot 답변 기록을 찾지 못했습니다.", thread_ts=thread_ts)
            return True
        self.feedback_log.write(
            workspace=self.workspace,
            channel_id=channel_id,
            qa_record_id=str(row["record_id"]),
            answer_ts=str(row.get("response_ts") or ""),
            actor=str(event.get("user") or ""),
            kind="correction",
            action="submitted",
            text=text,
        )
        # 「15억이 아니라 12억」 처럼 무엇에서 무엇으로 읽히면 원문 권한자 모두에게
        # 정정자·날짜와 함께 보이는 정정으로 남긴다(2026-11-20 오너 결정).
        shared = None
        from ..fact_correction import parse_change

        if parse_change(text) is not None:
            shared = self._record_fact_correction(
                user_id=str(event.get("user") or ""),
                channel_id=channel_id,
                text=text,
                prior=row,
            )
        shared_note = _correction_reply(shared)
        # **접수하고 끝내지 않는다**(2026-09-18 문제 패킷 QA e8463a7b).
        #
        # 예전에는 기록하고 "반영하겠습니다" 로 닫았다. 틀렸다고 알려준 사람은
        # 그 자리에서 아무것도 얻지 못했고, 다음부터 알려 주지 않게 된다 —
        # 그러면 이 경로가 비어 간다.
        #
        # 정정 문장을 **근거로 쓰지는 않는다**(원칙 7). 사람이 쓴 지시를 질문으로
        # 다시 실행할 뿐이고, 답의 근거는 여전히 아카이브 원문이다.
        note = self._previous_failure_note(row)
        if ACTION_RE.search(text):
            say(
                text="정정 의견을 기록했습니다. 말씀하신 방향으로 다시 찾아보겠습니다."
                + (f"\n{shared_note}" if shared_note else "")
                + (f"\n{note}" if note else ""),
                thread_ts=thread_ts,
            )
            retry = dict(event)
            retry["text"] = text
            retry.pop("_tybot_qa_record_id", None)
            self._handle(retry, self.app.client, say, in_channel=not channel_id.startswith("D"))
            return True
        say(
            text="정정 의견을 기록했습니다. 답변 품질 검토에 반영하겠습니다."
            + (f"\n{shared_note}" if shared_note else "")
            + (f"\n{note}" if note else ""),
            thread_ts=thread_ts,
        )
        return True

    @staticmethod
    def _previous_failure_note(row) -> str:
        """직전 답변이 **왜** 실패했는지와 지금 할 수 있는 일. 모르면 빈 문자열.

        "반영하겠습니다" 만 돌려주면 사람은 무엇이 달라지는지 알 수 없다. 사유를
        아는 경우에는 그 사유와 다음 한 걸음을 같이 준다.
        """
        reason = str((row or {}).get("reason") or "")
        return {
            "no_hits": (
                "직전 답변은 열람 범위에서 근거를 찾지 못한 상태였습니다. "
                "자료가 있는 채널 이름을 함께 적어 주시거나, 그 파일을 저와의 DM 에 "
                "올려 주시면 그것을 근거로 답하겠습니다."
            ),
            "no_access": (
                "직전 질문은 열람 권한 범위에 자료가 없었습니다. "
                "해당 채널에 저를 초대(`/invite`)해 주세요."
            ),
            "channel_no_archive": (
                "직전 질문은 **현재 채널에 아카이브된 원문이 없어** 끝났습니다. "
                "초대 문제가 아닐 수 있습니다 — `수집상태` 로 이 채널의 수집 "
                "여부를 먼저 확인해 주세요."
            ),
            "permission_unverified": (
                "직전 질문은 **열람 범위를 확인하지 못해** 끝났습니다. "
                "자료가 없다는 뜻이 아닙니다. 다시 물어보시면 재시도합니다."
            ),
            "error": "직전 답변은 처리 오류로 끝났습니다. 다시 물어보시면 재시도합니다.",
            "specialist_unavailable": (
                "직전 답변은 전문 봇을 쓰지 못해 끝났습니다. 다시 물어보시면 재시도합니다."
            ),
        }.get(reason, "")

    def _modal_metadata(self, view: dict) -> dict:
        try:
            value = json.loads(view.get("private_metadata") or "{}")
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    def _ensure_identity(self, client, user_id: str) -> str | None:
        """회사 이메일로 Slack 사용자와 사번을 지연 연결한다."""
        if client is None or not user_id:
            return None
        with db_connect() as conn:
            if conn is None:
                return None
            try:
                return ensure_identity(
                    conn, client, workspace=self.workspace, slack_user=user_id
                )
            except Exception as e:
                log.warning("[%s] 이메일 사번 매핑 실패 user=%s: %s", self.workspace, user_id, e)
                return None

    def _org_defaults(self, user_id: str, *, client=None) -> dict:
        """구분 → 그 층의 내 조직. 모달의 조직명·조직코드 **기본값**이다.

        강제하지 않는다. 조직도를 못 읽거나 계정 연결이 없으면 빈 값으로 두고,
        사람이 직접 입력한다 — 채널 생성이 DB 가용성에 묶이면 안 된다.
        """
        if not user_id:
            return {}
        self._ensure_identity(client, user_id)
        with db_connect() as conn:
            if conn is None:
                return {}
            try:
                chain = my_org_chain(
                    conn, workspace=self.workspace, slack_user=user_id
                )
            except Exception as e:
                log.warning("[%s] 소속 조직 조회 실패: %s", self.workspace, e)
                return {}
        if not chain:
            log.info("[%s] 소속 조직을 찾지 못했다 user=%s", self.workspace, user_id)
            return {}
        return defaults_by_prefix(chain)

    def _org_options(self, query: str, *, prefix: str) -> list[dict]:
        """조직 검색 결과를 선택한 구분에 맞게 좁힌다."""
        with db_connect() as conn:
            if conn is None:
                return [notice_option(ORG_UNAVAILABLE)]
            try:
                hits = org_search(conn, query)
            except Exception as e:
                log.warning("[%s] 조직 검색 실패: %s", self.workspace, e)
                return [notice_option(ORG_UNAVAILABLE)]

        if prefix == "업무":
            hits = [hit for hit in hits if hit.prefix in ("본사팀", "현장")]
        elif prefix:
            hits = [hit for hit in hits if hit.prefix == prefix]
        if not hits:
            return [notice_option(ORG_NO_MATCH)]
        return org_options(hits)

    def _open_create_modal(self, client, trigger_id: str, user_id: str) -> None:
        metadata = json.dumps({"user_id": user_id}, ensure_ascii=False)
        try:
            client.views_open(
                trigger_id=trigger_id,
                view=create_modal(
                    metadata,
                    defaults=self._org_defaults(user_id, client=client),
                    # 기본 검토자는 **만든 사람 자신**이다. 빈 칸으로 열면 사람이
                    # 누구를 넣어야 할지 몰라 아무나 넣거나 그냥 닫는다.
                    default_reviewer=user_id,
                ),
            )
        except Exception as e:
            log.warning("[%s] 채널 생성 모달 열기 실패: %s", self.workspace, e)

    def _update_review_schedule_modal(self, client, body: dict) -> None:
        """주기를 고른 뒤에만 주간 요일을 보여 준다.

        Slack 모달은 입력값에 따라 다른 블록을 스스로 숨기지 못한다. 같은 block/action
        ID로 화면을 갱신하면 기존 입력은 보존되므로, 주기와 요일만 단계적으로 바꾼다.
        """
        view = body.get("view") or {}
        actions = body.get("actions") or []
        selected = (actions[0].get("selected_option") or {}) if actions else {}
        schedule_kind = str(selected.get("value") or "")
        if schedule_kind not in {"daily", "weekly"}:
            log.warning("[%s] 알 수 없는 검토 주기 선택: %r", self.workspace, schedule_kind)
            return

        state = (view.get("state") or {}).get("values") or {}

        def users(block_id: str, action_id: str) -> tuple[str, ...]:
            return tuple(
                (state.get(block_id, {}).get(action_id, {}) or {}).get("selected_users")
                or ()
            )

        weekday_action = state.get("schedule_weekday", {}).get(
            "schedule_weekday", {}
        )
        weekday_option = weekday_action.get("selected_option") or {}
        weekday_raw = str(weekday_option.get("value") or "")
        weekday = int(weekday_raw) if weekday_raw.isdigit() else None
        callback_id = str(view.get("callback_id") or "")
        metadata = view.get("private_metadata") or "{}"
        user_id = str((body.get("user") or {}).get("id") or "")

        if callback_id == "tybot_create_channel":
            next_view = create_modal(
                metadata,
                prefix=selected_prefix(view),
                defaults=self._org_defaults(user_id, client=client),
                task=typed_task(view),
                reviewers=users("reviewers", "reviewers"),
                schedule_kind=schedule_kind,
                weekday=weekday,
            )
        elif callback_id == EDIT_CALLBACK:
            channel_id = str(self._modal_metadata(view).get("channel_id") or "")
            current_name = self._channel_name(client, channel_id)
            manager_block = state.get("channel_managers")
            send_at = str(
                state.get("send_at", {}).get("send_at", {}).get("selected_time")
                or "08:00"
            )
            next_view = edit_modal(
                metadata,
                spec=parse(current_name),
                current_name=current_name,
                reviewers=users("reviewers", "reviewers"),
                send_at=send_at,
                schedule_kind=schedule_kind,
                weekday=weekday,
                managers=(
                    users("channel_managers", "channel_managers")
                    if manager_block is not None
                    else None
                ),
            )
        else:
            log.warning("[%s] 검토 주기 변경 대상 모달을 알 수 없다: %r", self.workspace, callback_id)
            return

        client.views_update(
            view_id=view.get("id"),
            hash=view.get("hash"),
            view=next_view,
        )

    # --- 투표 -------------------------------------------------------------
    def _ensure_poll_channel(self, client, channel_id: str) -> str:
        """투표를 게시할 채널에 접근할 수 있게 하고, 불가능하면 사용자 안내를 반환한다."""
        if not channel_id:
            return "현재 채널을 확인하지 못했습니다. 채널에서 다시 실행해 주세요."
        try:
            result = client.conversations_info(channel=channel_id)
            channel = result.get("channel") or {}
            if channel.get("is_member"):
                return ""
            if channel.get("is_private"):
                return (
                    "이 비공개 채널에 TYBot이 참여하지 않았습니다. "
                    f"`/invite @{self.bot_name}` 후 다시 실행해 주세요."
                )
            client.conversations_join(channel=channel_id)
            return ""
        except Exception as e:
            # 비공개 채널의 비멤버에게 conversations.info는 channel_not_found를 돌려준다.
            log.warning(
                "[%s] 투표 대상 채널 접근 실패 channel=%s: %s",
                self.workspace,
                channel_id,
                e,
            )
            return (
                "TYBot이 이 채널에 접근할 수 없습니다. 비공개 채널이면 "
                f"`/invite @{self.bot_name}` 후 다시 실행해 주세요."
            )

    def _publish_poll(self, client, poll) -> None:
        """투표를 채널에 올리고 메시지 위치를 기억한다.

        메시지 위치(ts)를 저장하는 이유: 누가 투표할 때마다 **같은 메시지를 갱신**해야 한다.
        새 메시지를 계속 올리면 채널이 투표 알림으로 도배된다.
        """
        try:
            posted = client.chat_postMessage(
                channel=poll.channel_id,
                text=poll_fallback(poll),
                blocks=poll_blocks(poll),
            )
            poll.message_ts = posted.get("ts")
        except Exception as e:
            log.warning("[%s] 투표 게시 실패: %s", self.workspace, e)
            self._notify_user(
                client,
                poll.creator,
                (
                    "투표를 올리지 못했습니다. 이 채널에 TYBot이 참여 중인지 확인한 뒤 "
                    f"필요하면 `/invite @{self.bot_name}` 해 주세요."
                ),
            )
            return
        try:
            save_poll(poll)
        except PollError as e:
            log.error("[%s] 투표 저장 실패: %s", self.workspace, e)

    def _refresh_poll(self, client, poll) -> None:
        """올려 둔 투표 메시지를 새 결과로 바꿔 그린다."""
        if not poll.message_ts:
            return
        try:
            client.chat_update(
                channel=poll.channel_id,
                ts=poll.message_ts,
                text=poll_fallback(poll),
                blocks=poll_blocks(poll),
            )
        except Exception as e:
            log.warning("[%s] 투표 메시지 갱신 실패: %s", self.workspace, e)

    def _poll_notice(self, client, body, user_id: str, message: str) -> None:
        """누른 사람에게만 보이는 안내. 채널을 어지럽히지 않는다."""
        channel = ((body.get("channel") or {}).get("id")) or ""
        if not channel or not user_id:
            return
        with contextlib.suppress(Exception):
            client.chat_postEphemeral(channel=channel, user=user_id, text=message)

    def _handle_vote(self, client, body, action) -> None:
        user_id = (body.get("user") or {}).get("id", "")
        raw = str(action.get("value") or "")
        poll_id, _, index_text = raw.partition(":")
        poll = load_poll(self.workspace, poll_id)
        if poll is None:
            self._poll_notice(client, body, user_id, "투표를 찾을 수 없습니다. 이미 지워졌을 수 있습니다.")
            return
        try:
            message = apply_vote(poll, user_id, int(index_text))
        except (PollError, ValueError) as e:
            self._poll_notice(client, body, user_id, str(e))
            # 마감된 투표를 눌렀다면 메시지가 낡은 것이므로 다시 그려 준다
            if isinstance(e, PollError) and not poll.is_open():
                self._refresh_poll(client, poll)
            return
        try:
            save_poll(poll)
        except PollError as e:
            self._poll_notice(client, body, user_id, str(e))
            return
        self._refresh_poll(client, poll)
        self._poll_notice(client, body, user_id, message)

    def _can_manage_channel(self, channel_id: str, user_id: str) -> bool:
        """이 채널을 고칠 수 있는가.

        ## Slack 생성자까지 본다 (2026-09-08)

        전에는 **TYBot 이 만든 채널**만 고칠 수 있었다(`channel_owners` 는 우리
        생성 기록이다). 그래서 A 가 Slack 에서 직접 만든 채널을 A 가 고치려 하면
        「TYBot 이 만든 게 아니라서 안 된다」 고 막혔다. 자기가 만든 채널을
        자기가 못 고치는 것은 권한이 아니라 고장이다.

        Slack 이 알려 주는 `channel.creator` 는 우리 JSON 기록보다 더 확실한
        사실이다. 그것을 마지막 근거로 쓴다 — 권한을 넓히는 것이 아니라, 우리가
        기록을 놓친 자리를 Slack 에게 되묻는 것이다.
        """
        if user_id in self.channel_admin_users:
            return True
        if self.channel_owners.is_manager(self.workspace, channel_id, user_id):
            return True
        if bool(user_id) and self._slack_creator(channel_id) == user_id:
            return True
        return self._is_workspace_admin(user_id)

    def _can_delegate_channel_manager(self, channel_id: str, user_id: str) -> bool:
        """이 채널의 TYBot 수정 담당자를 지정할 수 있는가.

        위임받은 담당자에게 재위임 권한까지 주면 권한이 연쇄 확장된다. 채널을
        고칠 권한과 다른 사람에게 그 권한을 줄 권한을 분리한다.
        """
        if user_id in self.channel_admin_users:
            return True
        if self.channel_owners.is_owner(self.workspace, channel_id, user_id):
            return True
        if bool(user_id) and self._slack_creator(channel_id) == user_id:
            return True
        return self._is_workspace_admin(user_id)

    def _is_workspace_admin(self, user_id: str) -> bool:
        """Slack이 공개 API로 확인해 주는 Workspace Admin/Owner인가.

        채널별 Channel Manager 목록은 bot Web API로 조회할 수 없다. 그 역할은
        `/채널 담당자`로 TYBot에 한 번 위임한다. 반면 workspace admin/owner는
        `users.info`의 안정된 필드로 확인할 수 있으므로 별도 환경변수가 필요 없다.
        """
        if not user_id:
            return False
        cache = getattr(self, "_workspace_admin_cache", None)
        if cache is None:
            cache = self._workspace_admin_cache = {}
        if user_id in cache:
            return cache[user_id]
        try:
            user = (self.app.client.users_info(user=user_id) or {}).get("user") or {}
            allowed = bool(
                user.get("is_admin")
                or user.get("is_owner")
                or user.get("is_primary_owner")
            )
        except Exception as e:  # 조회 실패가 권한을 넓히면 안 된다
            log.warning("[%s] 워크스페이스 관리자 조회 실패 user=%s: %s", self.workspace, user_id, e)
            return False
        cache[user_id] = allowed
        return allowed

    def _slack_creator(self, channel_id: str) -> str:
        """Slack 이 기록한 채널 생성자. 못 읽으면 빈 문자열.

        권한 판정마다 API 를 부르지 않게 캐시한다. 생성자는 바뀌지 않는다.
        """
        if not channel_id:
            return ""
        cache = getattr(self, "_creator_cache", None)
        if cache is None:
            cache = self._creator_cache = {}
        if channel_id in cache:
            return cache[channel_id]
        try:
            info = (
                self.app.client.conversations_info(channel=channel_id) or {}
            ).get("channel") or {}
            creator = str(info.get("creator") or "")
        except Exception as e:  # 못 읽으면 권한을 넓히지 않는다
            log.warning("[%s] 채널 생성자 조회 실패 ch=%s: %s", self.workspace, channel_id, e)
            # 실패는 캐시하지 않는다. 일시 오류가 그 채널을 영구히 잠근다.
            return ""
        cache[channel_id] = creator
        return creator

    def _handle_reviewer_command(self, command: dict, args: str, respond) -> None:
        """`/채널 검토자 @사람 [@사람2]`.

        주기·시각은 받지 않는다(B-88). 전역 회차 하나(화·금 17:00 KST)다.
        옛 문법(`매주 수요일 09:00`)으로 쳐도 거절하지 않고, **쓰지 않는다고
        말한다** — 조용히 무시하면 사람은 그 시각에 DM 을 기다린다.

        요약은 봇이 후보만 만들고 이 사람이 확정한다.
        설계: docs/design/summary-review.md

        **채널 소유자만** 바꿀 수 있다. 아무나 자기를 검토자로 넣으면, 요약 반영이
        곧 그 사람 재량이 된다 — 이름변경과 같은 권한선이다.
        """
        channel_id = str(command.get("channel_id") or "")
        user_id = str(command.get("user_id") or "")
        if not channel_id:
            respond("채널 안에서 실행해 주세요.", response_type="ephemeral")
            return

        users = _mentioned_users(args)
        if not users and not _asks_to_clear(args):
            self._show_reviewers(channel_id, respond)
            return

        if not self._can_manage_channel(channel_id, user_id):
            respond(
                "이 채널의 최초 생성 요청자 또는 TYBot 채널 관리자만 검토 승인자를 정할 수 있습니다.",
                response_type="ephemeral",
            )
            return

        # 옛 문법을 썼는지만 본다. 값은 읽지 않는다(B-88).
        typed_schedule = bool(_time_token(args)) or "매일" in args or "매주" in args
        try:
            # DB 컬럼은 호환용으로 남아 있어 무언가는 넣어야 한다. 실행에는 안 쓰인다.
            send_at = reviewers.DEFAULT_SEND_AT
            schedule_kind, weekday = reviewers.DAILY, None
            rows = reviewers.set_reviewers(
                workspace=self.workspace,
                channel_id=channel_id,
                channel_name=str(command.get("channel_name") or ""),
                reviewer_users=users,
                send_at=send_at,
                schedule_kind=schedule_kind,
                weekday=weekday,
                set_by=user_id,
            )
        except reviewers.ReviewerError as e:
            respond(f"검토자를 저장하지 못했습니다: {e}", response_type="ephemeral")
            return

        if not rows:
            respond(
                "검토자를 모두 해제했습니다. **이 채널은 요약을 반영하지 않습니다.**"
                + NEWLINE
                + "원문 수집은 그대로 계속됩니다.",
                response_type="ephemeral",
            )
            return
        names = ", ".join(f"<@{r.reviewer_user}>" for r in rows)
        # 일정은 전역 회차 하나다(B-88). 채널별 시각을 말하면 사람은 그때 DM 이
        # 오는 줄 알고 기다린다. 그리고 「확인한 것만 반영」 은 이제 사실이 아니다 —
        # 기한 안에 검토하지 않은 후보는 자동으로 봇 요약이 된다.
        ignored = (
            NEWLINE + "_입력한 주기·시각은 쓰지 않습니다 — 일정은 모든 채널 공통입니다._"
            if typed_schedule else ""
        )
        respond(
            f"검토자: {names}" + NEWLINE
            + f"{global_review_label()}에 요약 후보를 DM 으로 보냅니다." + NEWLINE
            + "기한 안에 검토하지 않은 후보는 자동으로 봇 요약이 됩니다."
            + ignored,
            response_type="ephemeral",
        )

    def _show_reviewers(self, channel_id: str, respond) -> None:
        """지금 누가 검토자인지. 인수 없이 부르면 이것이 나온다."""
        try:
            rows = reviewers.reviewers_for(self.workspace, channel_id)
        except reviewers.ReviewerError as e:
            respond(f"검토자를 읽지 못했습니다: {e}", response_type="ephemeral")
            return
        if not rows:
            respond(
                "이 채널에는 검토 승인자가 없습니다 — **요약을 반영하지 않습니다.**" + NEWLINE
                + "정하기: `/채널 검토자 @사람` (여러 명도 됩니다)" + NEWLINE
                + f"일정: {global_review_label()} (모든 채널 공통)" + NEWLINE
                + "해제: `/채널 검토자 없음`",
                response_type="ephemeral",
            )
            return
        names = ", ".join(f"<@{r.reviewer_user}>" for r in rows)
        # DB 의 채널별 시각은 보이지 않는다(B-88). 보이면 그것이 먹는 줄 안다.
        respond(
            f"검토자: {names} ({global_review_label()})" + NEWLINE
            + "바꾸기: `/채널 검토자 @사람`",
            response_type="ephemeral",
        )

    def _handle_channel_manager_command(self, command: dict, args: str, respond) -> None:
        """`/채널 담당자 @사람` — TYBot의 채널 수정 권한을 위임한다.

        Slack의 채널별 Channel Manager는 bot token에 권한이 위임되지 않고 그 목록도
        공개 Web API로 조회할 수 없다. 개설자, Workspace Admin/Owner 또는 전역 TYBot
        채널 관리자가 이 명령으로 같은 권한을 명시적으로 연결한다.
        """
        channel_id = str(command.get("channel_id") or "")
        user_id = str(command.get("user_id") or "")
        if not channel_id:
            respond("채널 안에서 실행해 주세요.", response_type="ephemeral")
            return

        users = _mentioned_users(args)
        clearing = _asks_to_clear(args)
        if args.strip() and not users and not clearing:
            respond(
                "사용자를 식별하지 못했습니다. `/채널 수정`을 열어 "
                "`채널 관리자`에서 사용자를 선택해 주세요. "
                "예비 명령을 쓸 때는 Slack 자동완성 목록에서 사람을 선택해야 합니다.",
                response_type="ephemeral",
            )
            return
        if not users and not clearing:
            owner = self.channel_owners.owner_of(self.workspace, channel_id)
            managers = self.channel_owners.managers_of(self.workspace, channel_id)
            lines = [f"개설자: <@{owner}>" if owner else "개설자 기록: 없음"]
            lines.append(
                "채널 관리자: " + " ".join(f"<@{uid}>" for uid in managers)
                if managers
                else "채널 관리자: 없음"
            )
            lines.append("변경: `/채널 수정` · 예비 명령: `/채널 담당자 @사람`")
            respond(NEWLINE.join(lines), response_type="ephemeral")
            return

        if not self._can_delegate_channel_manager(channel_id, user_id):
            respond(
                "이 채널의 개설자 또는 Workspace Admin만 "
                "담당자를 지정할 수 있습니다. Slack의 채널별 Channel Manager 역할은 "
                "봇 API에 전달되지 않으므로 개설자나 Workspace Admin에게 연결을 요청해 주세요.",
                response_type="ephemeral",
            )
            return

        managers = self.channel_owners.set_managers(
            self.workspace,
            channel_id,
            [] if clearing else users,
            set_by=user_id,
        )
        if not managers:
            respond(
                "TYBot 수정 담당자를 모두 해제했습니다. 개설자와 Workspace Admin의 권한은 유지됩니다.",
                response_type="ephemeral",
            )
            return
        respond(
            "TYBot 수정 담당자: " + " ".join(f"<@{uid}>" for uid in managers)
            + NEWLINE
            + "이제 해당 사용자는 `/채널 수정`을 사용할 수 있습니다.",
            response_type="ephemeral",
        )

    # --- `/채널 상태` · `/채널 수정` -------------------------------------
    def _health_facts(self, client, channel_id: str, viewer: str = "") -> HealthFacts:
        """상태 화면이 쓸 사실을 모은다. **판단은 `channel_health` 가 한다.**

        한 조각을 못 읽었다고 화면 전체를 포기하지 않는다 — 못 읽은 것은
        `None` 으로 넘겨 「모른다」 로 표시된다. 「없음」 과 다른 사실이다.
        """
        channel = self._channel_name(client, channel_id)
        info = {}
        try:
            info = (client.conversations_info(channel=channel_id) or {}).get("channel", {})
        except Exception as e:
            log.warning("[%s] 채널 정보 조회 실패 ch=%s: %s", self.workspace, channel_id, e)

        probe = load_archiver_channel(self.workspace, channel_id)
        doc = next(
            (
                d for d in self.store.docs()
                if d.workspace == self.workspace
                and (d.channel_id == channel_id or (not d.channel_id and d.channel == channel))
            ),
            None,
        )

        found = None
        send_at = ""
        review_schedule = ""
        try:
            rows = reviewers.reviewers_for(self.workspace, channel_id)
            found = [r.reviewer_user for r in rows]
            if rows:
                send_at = rows[0].send_at.strftime("%H:%M")
                # 상태 화면은 이 값을 보지 않는다(`channel_health`) — 전역
                # 일정만 말한다. 채워 두는 것은 옛 호출부와의 호환 때문이다.
                review_schedule = global_review_label()
        except reviewers.ReviewerError as e:
            log.warning("[%s] 검토자 조회 실패 ch=%s: %s", self.workspace, channel_id, e)

        # 검토 DM 이 실제로 나가는지. 검토자 지정과 따로 고장나므로 따로 본다.
        last_digest = None
        reviewer_since = None
        if found:
            try:
                with db_connect() as conn:
                    if conn is not None:
                        last_digest = daily_review.last_sent(
                            conn, workspace=self.workspace, channel_id=channel_id
                        )
            except Exception as e:
                log.warning(
                    "[%s] 검토 DM 이력 조회 실패 ch=%s: %s", self.workspace, channel_id, e
                )
            try:
                reviewer_since = reviewers.since(self.workspace, channel_id)
            except Exception as e:
                log.warning(
                    "[%s] 검토자 지정 시각 조회 실패 ch=%s: %s",
                    self.workspace, channel_id, e,
                )

        # 마지막 요약 검토 **회차** 상태. Canvas 가 계속 실패해 폴백만 나가는
        # 상태를 「DM 은 나갔다」 로 덮지 않기 위한 값이다(B-50).
        review_canvas = None
        review_canvas_error = ""
        if found:
            try:
                with db_connect() as conn:
                    if conn is not None:
                        review_canvas, review_canvas_error = summary_review.last_round(
                            conn, workspace=self.workspace, channel_id=channel_id
                        )
            except Exception as e:
                log.warning(
                    "[%s] 요약 회차 조회 실패 ch=%s: %s", self.workspace, channel_id, e
                )

        waiting = None
        if probe.channel is None:
            try:
                waiting = len(daily_review.blocked(
                    self.archive_dir,
                    workspace=self.workspace,
                    channel_id=channel_id,
                    extracted=self._extracted_names(channel_id),
                ))
            except Exception as e:
                log.warning("[%s] 첨부 대기 집계 실패 ch=%s: %s", self.workspace, channel_id, e)

        # 필수 앱 넷의 참여 판정(B-87). **DM 에서는 묻지 않는다** — DM 에 앱을
        # 초대한다는 개념이 없고, 물으면 Slack 이 거절해 「확인 불가」 네 줄이
        # 아무 의미 없이 남는다.
        #
        # 실패해도 `None` 으로 남겨 화면이 「확인하지 못했습니다」 라고 말한다.
        # 여기서 예외를 올리면 멀쩡한 나머지 항목까지 같이 사라진다.
        required_apps = None
        is_dm = bool(info.get("is_im")) or channel_id.startswith("D")
        if not is_dm:
            try:
                from ..channel_app_probe import facts as app_facts

                required_apps = channel_apps.evaluate(
                    app_facts(
                        client,
                        self.workspace,
                        channel_id,
                        is_private=bool(info.get("is_private")),
                    )
                )
            except Exception as e:
                log.warning(
                    "[%s] 필수 앱 참여 조회 실패 ch=%s: %s",
                    self.workspace, channel_id, type(e).__name__,
                )

        return HealthFacts(
            channel=channel,
            channel_id=channel_id,
            is_private=bool(info.get("is_private")),
            is_member=bool(info.get("is_member")),
            is_dm=bool(info.get("is_im")) or channel_id.startswith("D"),
            autojoin_enabled=self.autojoin,
            realtime_enabled=self.realtime,
            bot_name=self.bot_name,
            raw_lines=len(doc.raw_lines) if doc else 0,
            last_ingested=doc.last_ingested if doc else None,
            write_problems=dict(self.path_problems),
            archiver_checked=probe.checked,
            archiver=probe.channel,
            reviewers=found,
            send_at=send_at,
            review_schedule=review_schedule,
            last_digest=last_digest,
            reviewer_since=reviewer_since,
            review_canvas=review_canvas,
            review_canvas_error=review_canvas_error,
            waiting_attachments=waiting,
            required_apps=required_apps,
            # **권한 판정은 `/채널 수정` 과 같은 함수를 쓴다.** 갈리면 수정은
            # 거절되는데 화면은 초록으로 뜬다(2026-09-08 실측). 화면이 자기
            # 모순이면 사람은 화면을 안 믿는다.
            viewer_can_edit=self._can_manage_channel(channel_id, viewer),
            owner=self._human_owner(channel_id),
            admin_exists=bool(self.channel_admin_users),
        )

    def _retire_channel(self, client, event: dict, reason: str) -> None:
        """이 채널을 근거에서 뺀다. **원문은 그대로 둔다.**

        기록에 실패해도 봇은 계속 답한다 — 다음 대조가 다시 시도한다.
        """
        if not getattr(self, "operational_owner", True):
            return
        channel_id = str(event.get("channel") or "")
        if not channel_id:
            return
        name = self._chan_cache.get(channel_id, "")
        if not name:
            with contextlib.suppress(Exception):
                name = self._channel_name(client, channel_id)
        try:
            channel_lifecycle.mark(
                self.workspace, channel_id, channel=name, reason=reason
            )
            log.info("[%s] 채널 %s ch=%s — 근거에서 제외", self.workspace, reason, channel_id)
        except Exception as e:  # 기록 실패가 봇을 멈추면 안 된다
            log.warning("[%s] 보관 채널 기록 실패 ch=%s: %s", self.workspace, channel_id, e)

    def _restore_channel(self, client, event: dict) -> None:
        """보관 해제. 기록을 지워 다시 근거가 되게 한다."""
        if not getattr(self, "operational_owner", True):
            return
        channel_id = str(event.get("channel") or "")
        if not channel_id:
            return
        with contextlib.suppress(Exception):
            if channel_lifecycle.restore(self.workspace, channel_id):
                log.info("[%s] 채널 보관 해제 ch=%s — 근거 복귀", self.workspace, channel_id)

    def retired_sweep(self) -> None:
        """기동 시 한 번. **봇이 꺼져 있던 사이**의 보관·삭제를 따라잡는다.

        이벤트만 쓰면 내려가 있던 동안의 변화를 영영 놓친다 — 그 채널 자료는
        계속 답에 나오고, 아무도 왜 나오는지 모른다.

        아카이브가 아는 채널만 본다. 워크스페이스 전체를 훑어 기록을 만들면 수집
        대상이 아닌 채널까지 쌓인다.
        """
        if not getattr(self, "operational_owner", True):
            return
        known = sorted({
            (str(doc.channel_id or ""), doc.channel)
            for doc in self.store.docs()
            if doc.workspace == self.workspace and doc.channel
        })
        if not known:
            return
        try:
            got = channel_lifecycle.reconcile(
                self.app.client, self.workspace, known=known
            )
        except Exception as e:  # 대조 실패가 기동을 막으면 안 된다
            log.warning("[%s] 보관 채널 대조 실패: %s", self.workspace, e)
            return
        if got["archived"] or got["deleted"] or got["restored"]:
            log.info(
                "[%s] 보관 채널 대조 archived=%d deleted=%d restored=%d checked=%d",
                self.workspace, got["archived"], got["deleted"],
                got["restored"], got["checked"],
            )

    def _human_owner(self, channel_id: str) -> str:
        """이 채널을 고칠 수 있는 **사람**. 없으면 빈 문자열.

        TYBot 이 만든 채널은 Slack 상 생성자가 **봇 자신**이다. 그 값을 개설자로
        보이면 「<@TYBot> 에게 요청하세요」 가 되어 막다른 안내가 된다.
        우리 생성 기록이 먼저고, Slack 생성자는 그것이 사람일 때만 쓴다.
        """
        recorded = self.channel_owners.owner_of(self.workspace, channel_id)
        if recorded:
            return recorded
        creator = self._slack_creator(channel_id)
        return "" if creator == self._bot_user_id() else creator

    def _bot_user_id(self) -> str:
        """봇 자신의 사용자 ID. 못 읽으면 빈 문자열(그때는 아무것도 걸러지지 않는다)."""
        cached = getattr(self, "_bot_uid", None)
        if cached is not None:
            return cached
        try:
            self._bot_uid = str((self.app.client.auth_test() or {}).get("user_id") or "")
        except Exception as e:
            log.warning("[%s] 봇 사용자 ID 조회 실패: %s", self.workspace, e)
            return ""
        return self._bot_uid

    def _extracted_names(self, channel_id: str) -> set[str]:
        """이 채널 문서에 변환본이 들어간 첨부 이름.

        **채널명이 아니라 ID 로 고른다.** 이름은 바뀌고, 바뀌면 이 집계가 조용히
        0건이 되어 이미 읽고 있는 파일까지 「확인 필요」 로 올라온다.
        """
        from ..answer import EXTRACTED_ATTACHMENT_RE as pattern

        return {
            m.group("name")
            for doc in self.store.docs()
            if doc.channel_id == channel_id
            for line in doc.raw_lines
            if (m := pattern.match((line.text or "").strip()))
        }

    def _respond_channel_health(self, client, command: dict, respond) -> None:
        """`/채널 상태` — 넷 다 조용히 고장 나는 것들을 한 화면에 모은다."""
        channel_id = str(command.get("channel_id") or "")
        if not channel_id:
            respond("채널 안에서 실행해 주세요.", response_type="ephemeral")
            return
        try:
            text = health_report(
                self._health_facts(client, channel_id, str(command.get("user_id") or ""))
            )
        except Exception as e:
            log.warning("[%s] 채널 상태 실패 ch=%s: %s", self.workspace, channel_id, e)
            respond("채널 상태를 읽지 못했습니다.", response_type="ephemeral")
            return
        respond(text, response_type="ephemeral")

    def _open_edit_modal(
        self, client, trigger_id: str, user_id: str, channel_id: str, respond
    ) -> None:
        """`/채널 수정` — 이름과 검토자를 한 화면에서.

        **현재 이름이 표준 형식이 아니어도 연다.** 전에는 여기서 막았는데, 그건
        정확히 이름을 고쳐야 하는 채널을 못 고치게 하는 것이었다.
        """
        if not channel_id:
            respond("채널 안에서 실행해 주세요.", response_type="ephemeral")
            return
        if not self._can_manage_channel(channel_id, user_id):
            respond(
                "이 채널의 개설자, TYBot 수정 담당자 또는 Workspace Admin만 수정할 수 있습니다. "
                "Slack 채널별 관리자는 개설자나 Workspace Admin이 `/채널 수정`에서 연결해야 합니다.",
                response_type="ephemeral",
            )
            return
        name = self._channel_name(client, channel_id)
        spec = parse(name)
        current: tuple[str, ...] = ()
        send_at = "08:00"
        schedule_kind = "daily"
        weekday = None
        try:
            rows = reviewers.reviewers_for(self.workspace, channel_id)
            current = tuple(r.reviewer_user for r in rows)
            if rows:
                send_at = rows[0].send_at.strftime("%H:%M")
                schedule_kind = rows[0].schedule_kind
                weekday = rows[0].weekday
        except reviewers.ReviewerError as e:
            # 검토자를 못 읽었다고 이름 수정까지 막지 않는다. 다만 그 상태로
            # 저장하면 기존 검토자를 지울 수 있으므로 화면에서 말한다.
            log.warning("[%s] 검토자 조회 실패 ch=%s: %s", self.workspace, channel_id, e)
        try:
            client.views_open(
                trigger_id=trigger_id,
                view=edit_modal(
                    json.dumps({"channel_id": channel_id}, ensure_ascii=False),
                    spec=spec,
                    current_name=name,
                    reviewers=current,
                    send_at=send_at,
                    schedule_kind=schedule_kind,
                    weekday=weekday,
                    managers=(
                        self.channel_owners.managers_of(self.workspace, channel_id)
                        if self._can_delegate_channel_manager(channel_id, user_id)
                        else None
                    ),
                ),
            )
        except Exception as e:
            log.warning("[%s] 채널 수정 모달 열기 실패: %s", self.workspace, e)
            respond("채널 정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.")

    def _apply_channel_edit(self, client, user_id: str, channel_id: str, edit) -> None:
        """수정 제출을 적용한다. 채운 것만 바꾸고, **무엇을 바꿨는지 되돌려 준다.**

        아무것도 안 바뀌었는데 「저장했습니다」 라고 하면, 사람은 바뀐 줄 알고 나간다.
        """
        if not channel_id or not self._can_manage_channel(channel_id, user_id):
            self._notify_user(client, user_id, "이 채널을 수정할 권한이 없습니다.")
            return

        done: list[str] = []
        failed: list[str] = []

        current = self._channel_name(client, channel_id).lstrip("#")
        if edit.renames and edit.name.lstrip("#").lower() != current.lower():
            try:
                result = client.conversations_rename(
                    channel=channel_id, name=edit.name.lstrip("#").lower()
                )
                actual = (result.get("channel") or {}).get("name") or edit.name
                self._chan_cache[channel_id] = "#" + actual
                done.append(f"이름 → <#{channel_id}>")
                log.info(
                    "[%s] 채널 이름 변경 channel=%s name=%s requester=%s",
                    self.workspace, channel_id, actual, user_id,
                )
            except Exception as e:
                log.warning("[%s] 채널 이름 변경 실패 ch=%s: %s", self.workspace, channel_id, e)
                failed.append(f"이름 변경 실패 (`{edit.name}`)")

        if edit.reviewers or edit.clear_reviewers:
            try:
                rows = reviewers.set_reviewers(
                    workspace=self.workspace,
                    channel_id=channel_id,
                    channel_name=self._channel_name(client, channel_id),
                    reviewer_users=list(edit.reviewers),
                    send_at=reviewers.parse_send_at(edit.send_at),
                    schedule_kind=edit.schedule_kind,
                    weekday=edit.weekday,
                    set_by=user_id,
                )
                if rows:
                    who = " ".join(f"<@{r.reviewer_user}>" for r in rows)
                    done.append(f"검토자 → {who} · {global_review_label()}")
                else:
                    done.append(
                        "검토자 → 전부 해제. **이 채널은 요약 후보를 보내거나 "
                        "반영하지 않습니다.**"
                    )
            except reviewers.ReviewerError as e:
                failed.append(f"검토자 저장 실패 — {e}")

        if edit.managers or edit.clear_managers:
            if not self._can_delegate_channel_manager(channel_id, user_id):
                failed.append("수정 담당자 저장 실패 — 담당자를 지정할 권한이 없습니다.")
            else:
                before = self.channel_owners.managers_of(self.workspace, channel_id)
                if tuple(edit.managers) != before:
                    managers = self.channel_owners.set_managers(
                        self.workspace,
                        channel_id,
                        edit.managers,
                        set_by=user_id,
                    )
                    if managers:
                        who = " ".join(f"<@{uid}>" for uid in managers)
                        done.append(f"수정 담당자 → {who}")
                    else:
                        done.append("수정 담당자 → 전부 해제")

        if not done and not failed:
            self._notify_user(
                client, user_id,
                "바뀐 것이 없습니다. 이름을 바꾸려면 조직과 업무명을 채우고, "
                "검토자를 바꾸려면 사람을 고르세요.",
            )
            return

        lines = [f"✅ {row}" for row in done] + [f"⚠️ {row}" for row in failed]
        lines.append("")
        lines.append("확인: `/채널 상태`")
        self._notify_user(client, user_id, NEWLINE.join(lines))


    def _notify_user(self, client, user_id: str, text: str) -> None:
        if not user_id:
            return
        try:
            opened = client.conversations_open(users=user_id)
            dm_channel = str((opened.get("channel") or {}).get("id") or "")
            if not dm_channel:
                raise RuntimeError("DM channel missing")
            client.chat_postMessage(channel=dm_channel, text=text)
        except Exception as e:
            log.warning("[%s] 채널 관리 결과 DM 실패 user=%s: %s", self.workspace, user_id, e)

    def _create_channel(
        self, client, user_id: str, request, *, notify: bool = True
    ) -> tuple[str, str] | None:
        """채널 하나를 만든다. 성공하면 (channel_id, 실제이름), 실패하면 None.

        `notify=False` 는 여러 개를 만들 때 쓴다. 채널마다 DM 을 보내면 8개를
        만들 때 DM 이 8통 오고, 무엇이 실패했는지가 오히려 묻힌다.
        """
        try:
            # Slack 채널명의 영문은 소문자만 허용한다. 조직코드 입력은 대소문자를 받되
            # 실제 채널명에서는 Slack 규칙에 맞게 소문자로 보낸다.
            api_name = request.name.lower()
            result = client.conversations_create(
                name=api_name,
                is_private=request.visibility == "private",
            )
            channel = result["channel"]
            channel_id = channel["id"]
            actual_name = channel.get("name") or request.name
        except Exception as e:
            log.warning("[%s] 채널 생성 실패 name=%s: %s", self.workspace, request.name, e)
            if notify:
                self._notify_user(
                    client,
                    user_id,
                    f"채널을 만들지 못했습니다: `{request.name}`\n"
                    "Slack 앱 권한과 채널명을 확인해 주세요.",
                )
            return None

        try:
            self.channel_owners.record(self.workspace, channel_id, user_id, actual_name)
        except OSError as e:
            # 소유권을 기록하지 못하면 이름 변경 권한은 막히지만, 만들어진 채널은 유지한다.
            log.error("[%s] 채널 소유권 기록 실패 channel=%s: %s", self.workspace, channel_id, e)

        # 검토자를 **여기서 저장한다.** 나중에 정하게 두면 안 정한 채널이 쌓이고,
        # 그 채널은 요약 후보가 아무에게도 가지 않고 반영되지 않는다.
        # 저장 실패는 삼키지 않는다 - 채널은 만들어졌는데 검토가 안 물린 상태다.
        reviewer_error = ""
        if request.reviewers:
            try:
                reviewers.set_reviewers(
                    workspace=self.workspace,
                    channel_id=channel_id,
                    channel_name="#" + actual_name,
                    reviewer_users=list(request.reviewers),
                    send_at=reviewers.parse_send_at(request.send_at),
                    schedule_kind=request.schedule_kind,
                    weekday=request.weekday,
                    set_by=user_id,
                )
            except reviewers.ReviewerError as e:
                reviewer_error = str(e)
                log.warning(
                    "[%s] 검토자 저장 실패 channel=%s: %s", self.workspace, channel_id, e
                )

        members = sorted({user_id, *request.members} - {""})
        invite_error = False
        if members:
            try:
                client.conversations_invite(channel=channel_id, users=",".join(members))
            except Exception as e:
                invite_error = True
                log.warning("[%s] 채널 참여자 초대 실패 channel=%s: %s", self.workspace, channel_id, e)

        visibility = "비공개" if request.visibility == "private" else "공개"
        suffix = "\n일부 참여자 초대에 실패했습니다. 채널에서 직접 초대해 주세요." if invite_error else ""
        if reviewer_error:
            suffix += (
                "\n⚠️ **검토 승인자를 저장하지 못했습니다** — " + reviewer_error
                + " 지금은 요약 후보를 보내거나 반영하지 않습니다. "
                "`/채널 수정` 으로 다시 지정해 주세요."
            )
        elif request.reviewers:
            who = " ".join(f"<@{u}>" for u in request.reviewers)
            suffix += (
                f"\n검토 승인자 {who} · "
                + reviewers.schedule_label(
                    request.schedule_kind,
                    request.weekday,
                    reviewers.parse_send_at(request.send_at),
                )
                + " DM."
            )
        if notify:
            self._notify_user(
                client,
                user_id,
                f"{visibility} 업무 채널 <#{channel_id}>을 만들었습니다. "
                f"이름이 수집 규칙에 맞아 **이 채널의 대화는 아카이브에 쌓입니다.**"
                "\n`/채널 수정`으로 이름과 검토 승인자를 함께 고칠 수 있고, "
                "`/채널 상태`로 수집·검토자·첨부가 제대로 물렸는지 봅니다. "
                "규칙 밖 이름으로 바꾸면 그 시점부터 수집이 멈춥니다."
                "\nSlack 기본 관리 권한이 필요하면 채널 정보 → 관리자로 지정에서 추가하세요."
                + suffix,
            )
        with contextlib.suppress(Exception):
            client.chat_postMessage(
                channel=channel_id,
                text=CHANNEL_CREATED_NOTICE.format(
                    bot=self.bot_name,
                    visibility="비공개" if request.visibility == "private" else "공개",
                ),
            )
        log.info(
            "[%s] 업무 채널 생성 channel=%s name=%s private=%s requester=%s",
            self.workspace,
            channel_id,
            actual_name,
            request.visibility == "private",
            user_id,
        )
        return channel_id, actual_name

    def _create_channels(self, client, user_id: str, requests: list) -> None:
        """여러 채널을 만들고 **결과를 한 통으로** 알린다.

        한 개면 기존 문구를 그대로 쓴다. 여러 개일 때 채널마다 DM 을 보내면
        성공만 잔뜩 오고 실패가 그 사이에 묻힌다. 무엇이 만들어졌고 무엇이
        빠졌는지는 한눈에 보여야 한다.

        중간에 실패해도 멈추지 않는다. 앞의 몇 개는 이미 만들어졌으므로 멈추면
        되돌릴 수도, 이어서 할 수도 없는 상태가 된다.
        """
        if len(requests) == 1:
            self._create_channel(client, user_id, requests[0])
            return

        made: list[str] = []
        failed: list[str] = []
        for request in requests:
            result = self._create_channel(client, user_id, request, notify=False)
            if result:
                made.append(f"<#{result[0]}>")
            else:
                failed.append(f"`{request.name}`")

        base = requests[0]
        lines = [f"업무 채널 {len(made)}개를 만들었습니다."]
        if made:
            lines.append(" ".join(made))
            lines.append(
                "이름이 수집 규칙에 맞아 **이 채널들의 대화는 아카이브에 쌓입니다.**"
            )
            if base.reviewers:
                who = " ".join(f"<@{u}>" for u in base.reviewers)
                lines.append(
                    f"검토 승인자 {who} · "
                    + reviewers.schedule_label(
                        base.schedule_kind,
                        base.weekday,
                        reviewers.parse_send_at(base.send_at),
                    )
                    + " DM."
                )
            # 검토자 저장은 채널마다 따로 실패할 수 있다. 한 통으로 알릴 때는
            # 확인 경로만 준다 - 어느 채널이 빠졌는지는 상태가 답한다.
            lines.append("검토자가 제대로 물렸는지: 각 채널에서 `/채널 상태`")
            lines.append(SECTION_TIP)
        if failed:
            lines.append(
                f"만들지 못한 것 {len(failed)}개: " + ", ".join(failed)
                + "\n이미 있는 이름이거나 Slack 권한 문제일 수 있습니다. "
                "이름을 바꿔 다시 시도해 주세요."
            )
        self._notify_user(client, user_id, "\n".join(lines))

    def _rename_channel(self, client, user_id: str, channel_id: str, name: str) -> None:
        if not channel_id or not self._can_manage_channel(channel_id, user_id):
            self._notify_user(client, user_id, "이 채널의 이름을 변경할 권한이 없습니다.")
            return
        try:
            result = client.conversations_rename(channel=channel_id, name=name.lower())
            actual_name = result.get("channel", {}).get("name") or name
            self._chan_cache[channel_id] = "#" + actual_name
        except Exception as e:
            log.warning("[%s] 채널 이름 변경 실패 channel=%s: %s", self.workspace, channel_id, e)
            self._notify_user(
                client, user_id, f"채널 이름을 변경하지 못했습니다: `{name}`"
            )
            return
        self._notify_user(client, user_id, f"채널 이름을 <#{channel_id}>으로 변경했습니다.")
        log.info(
            "[%s] 업무 채널 이름 변경 channel=%s name=%s requester=%s",
            self.workspace,
            channel_id,
            actual_name,
            user_id,
        )

    def _already_handled(self, event) -> bool:
        """같은 메시지를 두 번 처리하지 않는다.

        **Slack 은 3초 안에 응답이 없으면 같은 이벤트를 다시 보낸다.** 우리 처리에는
        LLM 호출이 들어가 그보다 오래 걸리는 일이 흔하다. 그러면 한 번의 질문이
        네 번 처리되어 **비용이 네 배 나가고, 답도 네 번 달린다.**
        실제로 그렇게 돌던 기록이 있다(2026-09-02, 재시도마다 LLM 재호출).

        메시지 `ts` 는 채널 안에서 유일하고 재전송에도 같은 값이 온다. 그것으로 거른다.
        """
        key = f"{event.get('channel') or ''}:{event.get('ts') or ''}"
        if key == ":":
            return False
        seen = getattr(self, "_seen_events", None)
        if seen is None:
            seen = self._seen_events = {}
            self._seen_lock = threading.Lock()
        with self._seen_lock:
            if key in seen:
                return True
            seen[key] = None
            # 메모리를 무한정 쓰지 않는다. 재전송은 몇 초 안에 오므로 이 정도면 충분하다.
            while len(seen) > SEEN_EVENTS:
                seen.pop(next(iter(seen)))
        return False

    def _handle(self, event, client, say, *, in_channel: bool) -> None:
        """요청 처리 진입점. 어떤 예외가 나도 **사람에게 무슨 일인지 알린다.**

        예전에는 예외가 여기서 조용히 사라져 👀 만 붙고 답이 없었다. 사용자는 봇이
        무시했다고 생각하고, 원인은 서버 로그를 보는 사람만 알 수 있었다.
        """
        if self._already_handled(event):
            log.info(
                "[%s] 재전송 무시 ch=%s ts=%s",
                self.workspace, event.get("channel"), event.get("ts"),
            )
            return

        quota = getattr(self, "answer_quota", None)
        reservation_id = ""
        if quota is not None and event.get("user"):
            decision = quota.reserve(
                workspace=self.workspace,
                bot_name=self.bot_name,
                slack_user=str(event.get("user") or ""),
                event_key=f"{event.get('channel') or ''}:{event.get('ts') or ''}",
            )
            if decision.duplicate:
                log.info(
                    "[%s] 답변 횟수 원장의 재전송 무시 bot=%s ch=%s ts=%s",
                    self.workspace,
                    self.bot_name,
                    event.get("channel"),
                    event.get("ts"),
                )
                return
            if not decision.allowed:
                from ..answer_quota import limit_message

                notice = limit_message(decision, self.bot_name)
                private_channel_request = bool(
                    getattr(self, "private_answers", False) and in_channel
                )
                if private_channel_request:
                    self._post_private_text(
                        client, str(event.get("user") or ""), notice
                    )
                    with contextlib.suppress(Exception):
                        say(text=PRIVATE_ANSWER_NOTICE)
                else:
                    say(text=notice)
                return
            reservation_id = decision.reservation_id

        from .progress import RequestProgress

        progress = RequestProgress(
            client, say, channel=str(event.get("channel") or ""),
            root_ts=str(event.get("thread_ts") or event.get("ts") or ""),
        )
        private_channel_request = bool(
            getattr(self, "private_answers", False) and in_channel
        )
        started = time.monotonic()
        cache_before = _bot_cache_metric_snapshot(self)
        event["_tybot_cache_before"] = cache_before
        # 이 질문의 검색 경로 메모장을 새로 연다(B-93). 같은 작업 줄이 이전 질문을 처리하며
        # 남긴 값이 이번 기록에 섞이지 않게, 검색이 일어나기 전에 비운다.
        begin_search_trail()
        # 실시간 조회 숫자도 같은 수명이다(B-108 P1-4).
        begin_live_trail()
        # 근거 lane 숫자도 같은 수명이다(B-111).
        begin_lane_trail()
        if not private_channel_request:
            progress.start()
        try:
            self._handle_request(event, client, progress.send, in_channel=in_channel)
        except Exception as e:
            # Slack 이 거부한 이유를 첫 줄에 남긴다. 트레이스백 30줄을 읽어야
            # 'restricted_action_read_only_channel' 을 찾는 상황을 만들지 않는다.
            log.exception(
                "요청 처리 실패 ws=%s ch=%s slack_error=%s",
                self.workspace, event.get("channel"), _slack_error(e),
            )
            reply = failure_message(e)
            response_ts = ""
            if private_channel_request:
                response_ts = _response_ts(
                    self._post_private_text(
                        client, str(event.get("user") or ""), reply
                    )
                )
            else:
                with contextlib.suppress(Exception):
                    ts = event.get("thread_ts") or event.get("ts")
                    if self.reply_in_thread or event.get("thread_ts"):
                        response_ts = _response_ts(progress.send(text=reply, thread_ts=ts))
                    else:
                        response_ts = _response_ts(progress.send(text=reply))
            rec = QARecord.build(
                record_id=str(event.get("_tybot_qa_record_id") or uuid.uuid4().hex),
                workspace=self.workspace,
                channel=self._chan_cache.get(event.get("channel", ""), event.get("channel", "")),
                channel_id=str(event.get("channel") or ""),
                user=str(event.get("user") or ""),
                user_name=self._user_name(client, str(event.get("user") or "")),
                question=_clean(event.get("text", "")),
                intent_kind="error",
                intent_source="runtime",
                reason="error",
                hits=0,
                scope="-",
                elapsed_ms=int((time.monotonic() - started) * 1000),
                answer=reply,
                request_ts=str(event.get("ts") or ""),
                response_ts=response_ts,
                thread_ts=str(event.get("thread_ts") or event.get("ts") or ""),
                channel_type=str(event.get("channel_type") or ("channel" if in_channel else "im")),
                error=type(e).__name__,
                cache_metrics=_cache_metric_delta(
                    cache_before, _bot_cache_metric_snapshot(self)
                ),
                search_path=search_trail(),
                search_stats=search_stats(),
                summary_stats=summary_stats(),
                live_stats=live_stats(),
                lane_stats=lane_trail(),
            )
            self.qa_log.write(rec)
        finally:
            # 이 요청에서 읽은 실시간 결과는 이 요청만 쓴다(운영 사례 A).
            end_live_memo()
            event.pop("_tybot_cache_before", None)
            if quota is not None and reservation_id:
                if event.pop("_tybot_quota_success", False):
                    quota.finalize(reservation_id)
                else:
                    quota.release(reservation_id)
            progress.close()

    def _ingest_notice(self, event: dict, *, in_channel: bool) -> str:
        """이 요청이 **첨부를 달고 왔으면** 그 수집 상태를 한 줄로 말한다.

        ## 왜 답변에 붙이나

        사람은 파일을 올리면서 그 파일에 대해 묻는다. 그때 아무 말도 안 하면,
        답이 그 파일을 읽고 나온 것처럼 읽힌다. 실제로는 변환이 큐를 지나므로
        대개 아직이고, 그 답은 **올리기 전 자료로만** 만든 것이다.

        ## 왜 여기서 판정하지 않나

        문구도 판정도 `ingest_ack` 가 한다. 여기서 「ready 면 검색 가능」 같은
        규칙을 다시 쓰면, 그 규칙이 두 곳에 생기고 한 곳만 고치는 날이 온다.
        특히 **그림자 수집도 `ready` 가 된다** — 운영 검색은 못 찾는데.

        실패해도 답변을 막지 않는다. 상태를 못 봤다고 질문에 못 답하면 사람은
        봇이 죽은 줄 안다.
        """
        if not event.get("files"):
            return ""
        codes = tuple(event.get("_tybot_question_file_codes") or ())
        used = bool(event.get("_tybot_question_file_used"))
        if codes and not used:
            return f"_첨부 상태: 이번 답변에 사용하지 못했습니다 (`{codes[0]}`)._"
        if "file_read_partial" in codes:
            return "_첨부 상태: 확인 가능한 일부만 이번 답변에 사용했습니다._"
        if not in_channel:
            return "_첨부 상태: 이번 답변에 사용했고 DM 밖에는 공개하지 않습니다._"
        channel_id = str(event.get("channel") or "")
        message_ts = str(event.get("ts") or "")
        if not channel_id or not message_ts:
            return ""
        try:
            from ..archive import ingest_ack

            claim = ingest_ack.claim(self.workspace, channel_id, message_ts)
        except Exception as exc:
            log.warning("[%s] 수집 상태 조회 실패: %s", self.workspace, exc)
            return ""
        if used and claim:
            return f"_첨부 상태: 이번 답변에 사용했습니다 · 수집 {claim}_"
        if used:
            return "_첨부 상태: 이번 답변의 임시 근거로 사용했습니다._"
        return f"_첨부 상태: {claim}_" if claim else ""

    def _handle_request(self, event, client, say, *, in_channel: bool) -> None:
        user_id = str(event.get("user") or "")
        if (
            getattr(self, "_request_context_resolver", None) is not None
            and event.get("_tybot_request_context") is None
        ):
            try:
                event["_tybot_request_context"] = self._request_context(
                    client,
                    user_id,
                    channel_id=str(event.get("channel") or ""),
                    in_channel=in_channel,
                )
            except RequestAuthorizationDenied as exc:
                log.info(
                    "[%s] request denied user=%s code=%s",
                    self.workspace,
                    user_id,
                    exc.code,
                )
                self._deliver_denial(client, say, user_id)
                return
        # 처리 시작부터 하나의 ID를 공유해야 분류 호출과 최종 질문·답변 원본을
        # 시간 추정 없이 정확히 연결할 수 있다.
        qa_record_id = uuid.uuid4().hex
        # 이 메서드 뒤의 공통 예외 처리에서도 같은 ID로 오류 QA 기록을 남긴다.
        event["_tybot_qa_record_id"] = qa_record_id
        raw_text = _clean(event.get("text", ""))
        canvas_requested, text = parse_canvas_request(raw_text)
        display_question = raw_text
        transform = getattr(self, "_question_transform", None)
        if transform is not None:
            text = transform(text)
        if canvas_requested and not text:
            text = "최근 업무 내용을 정리해줘"
            display_question = text
        user_id = event.get("user", "")
        channel_id = event.get("channel", "")
        if in_channel and channel_id:
            # 이 이벤트를 받았다는 사실 자체가 채널이 살아 있고 봇이 접근 가능하다는
            # 증거다. 목록 대조의 일시 누락으로 남은 제외 판정을 답변 전에 복구한다.
            with contextlib.suppress(Exception):
                if channel_lifecycle.observe_active(self.workspace, channel_id):
                    log.info(
                        "[%s] 활성 채널 이벤트로 근거 제외 판정 복구 ch=%s",
                        self.workspace,
                        channel_id,
                    )
        # 스레드 안에서 부른 경우에는 설정과 무관하게 그 스레드에 답한다(대화 맥락 유지).
        in_existing_thread = bool(event.get("thread_ts"))
        thread_ts = (
            (event.get("thread_ts") or event.get("ts"))
            if (self.reply_in_thread or in_existing_thread)
            else None
        )
        started = time.monotonic()
        cache_before = event.get("_tybot_cache_before") or _bot_cache_metric_snapshot(self)
        # 이 요청의 판정을 QA 기록·전문 봇 호출과 잇는 값. 본문은 담지 않는다.
        decision_id = master_planner.new_decision_id()
        planner_model = ""
        task_traces: list[dict] = []
        # 분해기에 준 문맥(운영 사례 A). QA 기록에는 고정값과 숫자만 남긴다.
        context_scope = ""
        channel_turn_count = 0
        retried_prior = 0
        prior_outcomes: dict[str, int] = {}

        # 👀 표시는 부가 기능이다. 실패해도 답변은 계속한다.
        with contextlib.suppress(Exception):
            client.reactions_add(channel=channel_id, timestamp=event["ts"], name="eyes")

        # 표시 요청. 판정 전에는 **기본값(메시지)** 이다 — 아직 모르는 것을
        # Canvas 로 만들지 않는다. `decision` 이 나오면 그 값으로 바뀐다.
        artifact = master_planner.ArtifactRequest()

        def finish(reply: str, *, intent: Intent, ans: Answer | None, ctx: RequestContext | None):
            """모든 응답 경로가 여기로 모인다 — 경로마다 로그가 달라지지 않게."""
            from ..canvas_answer import automatic, message

            answer_supports_canvas = ans is not None and ans.reason in ("answered", "advice")
            # 본인이 남긴 형식 선호(B-91). 명시 요청이 없을 때의 기본값만 바꾼다.
            prefs = frozenset(getattr(ctx, "user_preferences", ()) or ()) if ctx else frozenset()
            use_canvas = answer_supports_canvas and (
                artifact.wants_canvas
                or automatic(
                    reply, raw_text,
                    prefer_canvas=(
                        bool(getattr(self, "prefer_canvas", False))
                        or "format.canvas=prefer" in prefs
                    ),
                    avoid_canvas="format.canvas=avoid" in prefs,
                    table_preferred="format.table=prefer" in prefs,
                )
            )
            private_delivery = bool(
                getattr(self, "private_answers", False) and in_channel
            )
            delivery_channel = channel_id
            if private_delivery:
                delivery_channel = self._open_dm_channel(client, str(user_id or ""))
                if not delivery_channel:
                    use_canvas = False
            if artifact.unsupported_operation:
                # **실행한 척하지 않는다.** 판정은 됐지만 지금 못 하는 동작이라
                # 사람에게 그렇게 말한다(설계 §3.2).
                notice = UNSUPPORTED_ARTIFACT.get(artifact.unsupported_operation, "")
                reply = f"{reply}\n\n{notice}".rstrip()
            if (
                ans is not None
                and ctx is not None
                and ctx.evidence_sources is None
                and (ctx.channel_id or ctx.channel)
            ):
                reply = f"{reply}\n\n{CHANNEL_SCOPE_NOTICE}"
            # 첨부를 올리면서 물은 경우, **그 첨부가 지금 근거가 되나**를 같이
            # 말한다. 안 말하면 사람은 방금 올린 파일이 답에 반영됐다고 읽는다 —
            # 변환은 큐를 지나므로 대개 아직이다.
            ingest_notice = self._ingest_notice(event, in_channel=in_channel)
            if ingest_notice:
                reply = f"{reply}\n\n{ingest_notice}"
            # 아카이브 근거로 답한 경우에만 '근거 보기' 를 붙인다. 버튼이 있는데
            # 눌러도 아무것도 안 나오면 없는 것만 못하다.
            fallback_kw = {"text": message(reply)}
            delivery_thread = thread_ts or (
                str(event.get("thread_ts") or event.get("ts") or "") if use_canvas else None
            )
            if delivery_thread and not private_delivery:
                fallback_kw["thread_ts"] = delivery_thread
            kw = dict(fallback_kw)
            canvas = None
            harness = None
            if use_canvas and ans is not None:
                # 표의 **표시 형식**만 결정적으로 통일한다. 사실은 손대지 않고,
                # 확신이 없으면 그 표를 원문 그대로 둔다(설계 §5).
                #
                # 프롬프트로 형식을 맞췄다고 치지 않는다 — 실제로 같은 표 안에서
                # `억`과 `백만원`이 섞여 나왔다.
                try:
                    harness = canvas_harness.apply(reply, target_unit=artifact.target_unit)
                    reply = harness.text
                except Exception as exc:
                    log.warning("[%s] 하네스 적용 실패(원문 유지): %s", self.workspace, exc)
                    harness = None
                try:
                    canvas = create_answer_canvas(
                        client, reply,
                        title=artifact.canvas_title_for(self.bot_name),
                        bot_name=self.bot_name,
                        question=display_question,
                        provenance={
                            "workspace": self.workspace,
                            "channel_id": channel_id,
                            "qa_record_id": qa_record_id,
                        },
                    )
                    # 링크 메시지에 **실제 제목**을 쓴다. "정식 답변" 만 있으면
                    # 스레드에 링크가 여러 개일 때 어느 것이 무엇인지 모른다.
                    kw = {
                        "text": (
                            f"{_object_phrase(artifact.title)} Canvas로 작성했습니다: "
                            f"<{canvas.permalink}|Canvas 열기>"
                        )
                    }
                    if delivery_thread and not private_delivery:
                        kw["thread_ts"] = delivery_thread
                    if delivery_channel and not delivery_channel.startswith("D"):
                        grant_canvas_channel(client, canvas.canvas_id, delivery_channel)
                except Exception as exc:
                    code = _slack_error_code(exc)
                    log.exception(
                        "[%s] Canvas 답변 생성 실패 code=%s chars=%d: %s",
                        self.workspace, code, len(reply), exc,
                    )
                    canvas = None
                    kw = fallback_kw
            elif ans is not None:
                # **성공 + 다시 열 좌표**가 있을 때만 버튼이 붙는다(인계 §6.1).
                # 검색어가 있다는 이유로 붙이면 timeout 답변에도 버튼이 생기고,
                # 눌러 보면 아무것도 안 나온다.
                kw["blocks"] = evidence_view.blocks(
                    message(reply),
                    record_id=qa_record_id,
                    has_evidence=bool(ans.evidence_refs),
                    answered=ans.reason in ("answered", "advice"),
                )
            if private_delivery:
                try:
                    response = (
                        client.chat_postMessage(channel=delivery_channel, **kw)
                        if delivery_channel
                        else None
                    )
                except Exception as exc:
                    log.warning(
                        "[%s] VIP DM 답변 전송 실패 err=%s",
                        self.workspace,
                        type(exc).__name__,
                    )
                    response = None
            else:
                response = say(**kw)
            if (
                canvas is not None
                and response is not None
                and delivery_channel.startswith("D")
            ):
                try:
                    # Slack은 Canvas를 먼저 DM으로 보낸 뒤 사용자 접근을 부여하도록 요구한다.
                    grant_canvas_user(client, canvas.canvas_id, user_id)
                except Exception as exc:
                    log.exception("[%s] Canvas DM 권한 부여 실패: %s", self.workspace, exc)
                    # 접근할 수 없는 링크만 남기지 않고 원래 메시지 답변도 전달한다.
                    if private_delivery:
                        try:
                            response = client.chat_postMessage(
                                channel=delivery_channel, **fallback_kw
                            )
                        except Exception as post_exc:
                            log.warning(
                                "[%s] VIP DM 대체 답변 전송 실패 err=%s",
                                self.workspace,
                                type(post_exc).__name__,
                            )
                            response = None
                    else:
                        response = say(**fallback_kw)
            if private_delivery and response is not None:
                notice_kw = {"text": PRIVATE_ANSWER_NOTICE}
                if thread_ts:
                    notice_kw["thread_ts"] = thread_ts
                with contextlib.suppress(Exception):
                    say(**notice_kw)
            event["_tybot_quota_success"] = bool(
                response is not None
                and ans is not None
                and ans.reason in ("answered", "advice")
            )
            rec = QARecord.build(
                record_id=qa_record_id,
                workspace=self.workspace,
                channel=self._chan_cache.get(channel_id, channel_id),
                channel_id=channel_id,
                user=user_id,
                user_name=self._user_name(client, user_id) if user_id else "unknown",
                question=raw_text,
                intent_kind=intent.kind,
                intent_source=intent.source,
                reason=ans.reason if ans else intent.kind,
                hits=ans.hit_count if ans else 0,
                scope=_scope_label(ctx),
                citations=list(ans.citations) if ans else [],
                model=ans.model if ans else None,
                cost_usd=ans.cost_usd if ans else 0.0,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                answer=reply,
                request_ts=str(event.get("ts") or ""),
                response_ts=_response_ts(response),
                thread_ts=str(event.get("thread_ts") or event.get("ts") or ""),
                channel_type=str(event.get("channel_type") or ("channel" if in_channel else "im")),
                # 다음 질문이 이어 갈 **좌표**. 답변 문장이 아니다 —
                # 문장을 이어 가면 요약을 근거로 요약하게 된다(원칙 1).
                evidence_refs=refs_to_json(ans.evidence_refs) if ans else [],
                attachment_refs=attachment_refs_to_json(ans.attachment_refs) if ans else [],
                subject_terms=(
                    list(ans.subject_terms)
                    if ans
                    else (list(intent.terms) if intent.kind == "feedback" else [])
                ),
                context_parent_ids=list(ans.context_parent_ids) if ans else [],
                context_resolution=(ans.context_resolution if ans else "none"),
                coverage=(ans.coverage if ans else ""),
                awaiting_clarification=bool(ans and ans.awaiting_clarification),
                # 결말(B-108 P1-3) — answered · answered_partial · clarify · no_hits.
                outcome=(ans.outcome if ans else ""),
                decision_id=decision_id,
                required_capability=(ans.required_capability if ans else ""),
                # 업무 답변의 **최종 주체**. 비어 있으면 전문 봇이 답하지 못한 것이다.
                final_responder=(
                    "master-interim"
                    if ans and ans.master_interim
                    else (ans.specialist if ans and ans.specialist else "none")
                ),
                attempted_specialists=(
                    list(ans.attempted_specialists) if ans else []
                ),
                specialist_error_code=(ans.specialist_error_code if ans else ""),
                planner_model=planner_model,
                task_traces=list(task_traces),
                # 산출물 추적. **본문 없이 코드·개수·버전만**(설계 §E).
                delivery_mode="canvas" if canvas is not None else "message",
                artifact_layout=artifact.layout,
                artifact_operation=artifact.unsupported_operation or artifact.operation,
                title_source=artifact.title_source,
                harness_version=(harness.version if harness else 0),
                harness_result=(harness.result if harness else ""),
                target_unit=artifact.target_unit,
                converted_cell_count=(harness.converted_cells if harness else 0),
                format_retry_count=(ans.format_retry_count if ans else 0),
                guardrail_result=(ans.guardrail_result if ans else ""),
                cache_metrics=_cache_metric_delta(
                    cache_before, _bot_cache_metric_snapshot(self)
                ),
                search_path=search_trail(),
                search_stats=search_stats(),
                summary_stats=summary_stats(),
                # 실시간 조회 숫자(B-108 P1-4). 본문 없이 숫자만.
                live_stats=live_stats(),
                lane_stats=with_file_sources(lane_trail(), ans.evidence_refs if ans else ()),
                live_used=live_used(ans.citations if ans else ()),
                live_hit=bool(ans and live_used(ans.citations)),
                context_scope=context_scope,
                channel_context_turns=channel_turn_count,
                retried_prior_questions=retried_prior,
                prior_outcome_counts=dict(prior_outcomes),
            )
            log.info("%s", rec.log_line())
            self.qa_log.write(rec)

        master_v2 = master_v2_enabled(self.workspace)

        # 구형 경로의 명시 명령은 LLM 을 거치지 않는다(비용·지연 절약).
        # master v2에서는 명령을 포함한 모든 의도 선택을 한 번의 LLM 판정으로 한다.
        # 실행 권한과 쓰기 게이트는 아래 결정적 코드가 계속 강제한다.
        # 그 외에는 1차 LLM 이 **하위질문 목록**으로 분해한다 - 사람은 한 번에 여러 가지를
        # 묻는데, 라벨 하나만 고르던 예전 구조에서는 그중 하나만 처리 경로에 도달했다.
        turns: list[dict] = []
        if not master_v2 and INGEST_ALL_RE.search(text):
            tasks = [Intent("ingest_all", source="cmd", question=text)]
        elif not master_v2 and INGEST_RE.search(text):
            tasks = [Intent("ingest", source="cmd", question=text)]
        else:
            turns, context_scope = self._context_turns(event)
            if context_scope == channel_context.SCOPE_CHANNEL:
                conversation_context = self._channel_planner_context(
                    event, client, turns, user_id=user_id, in_channel=in_channel
                )
                channel_turn_count = len(turns)
                prior_outcomes = channel_context.outcome_counts(turns)
            else:
                conversation_context = self._thread_conversation_context(turns)
            plan_kwargs = {
                "conversation_context": conversation_context,
                # 좌표가 있으면 옛 답변 문구를 정규식으로 다시 파싱하지 않는다.
                "thread_has_refs": any(
                    turn.get("evidence_refs") or turn.get("attachment_refs")
                    for turn in turns
                ),
                # **한 번의 판정**으로 분해와 전문 봇 선택을 함께 한다. 예전에는
                # 여기서 분해하고 라우터가 LLM 을 한 번 더 불렀는데, 그 두 번째
                # 판정은 스레드 맥락을 못 봤다(설계 §2).
                "specialists": self._specialist_roster(),
            }
            # 구형 WorkspaceBot/FakeEngine 호출 계약은 그대로 둔다. 새 인자는
            # rollout 워크스페이스에서만 필요하고 그때만 전달한다.
            if master_v2:
                plan_kwargs["allow_rule_fallback"] = False
            tasks = self.engine.plan(text, **plan_kwargs)
        if channel_id.startswith("D"):
            tasks = apply_dm_feedback_context(text, tasks, turns)
            tasks = carry_dm_subject_context(text, tasks, turns)
        if not tasks and master_v2:
            from ..intent import PlanningUnavailable

            raise PlanningUnavailable("LLM planner returned no tasks")
        if not tasks:
            tasks = [Intent("search", source="regex", question=text)]
        if context_scope == channel_context.SCOPE_CHANNEL and turns:
            # 채널 문맥을 가리키는 하위질문은 **코드가** 확정한다 — 다시 찾을 질문은 QA 기록의
            # 원래 사용자 질문으로 되돌리고, 대상이 여럿인데 지목이 없으면 고르지 않고 되묻는다.
            channel_plan = channel_context.resolve_tasks(tasks, turns)
            if channel_plan.needs_clarification:
                finish(
                    channel_context.clarify_text(channel_plan.choices),
                    intent=tasks[0],
                    ans=Answer(
                        channel_context.clarify_text(channel_plan.choices),
                        [],
                        None,
                        0.0,
                        0,
                        "clarify",
                        context_resolution=channel_context.AMBIGUOUS_RESOLUTION,
                    ),
                    ctx=None,
                )
                return
            tasks = channel_plan.tasks

        if turns:
            # 「첨부에 있을 텐데 확인해줘」 — 직전 업무 질문을 그 대상·기준월 그대로 다시 찾는다
            # (B-113). 규칙 폴백·분해기 결과 어느 쪽이든 같은 코드가 확정한다.
            tasks, _rechecked = channel_context.recheck_tasks(tasks, turns, text)
        dropped = len(tasks) - MAX_TASKS if len(tasks) > MAX_TASKS else 0
        tasks = tasks[:MAX_TASKS]
        if context_scope == channel_context.SCOPE_CHANNEL:
            # 실제로 다시 찾은 수 — 상한에 잘린 것은 세지 않는다(안내 문구가 따로 말한다).
            retried_prior = sum(1 for t in tasks if getattr(t, "retry_turn", 0))
        first = tasks[0]

        # 자연어 피드백도 `/피드백`과 같은 append-only 원장으로 보낸다. 사용자가
        # 명령어를 기억하지 못했다는 이유로 아카이브 검색 질문으로 처리하지 않는다.
        if first.kind == "feedback":
            finish(
                self._record_natural_feedback(
                    user_id=user_id, channel_id=channel_id, text=text
                ),
                intent=first,
                ans=None,
                ctx=None,
            )
            return

        # 쓰기 동작은 **단독으로만** 실행한다. 무엇을 실행하는지 모호하면 실행하지 않는다.
        if first.kind in WRITE_KINDS:
            if not getattr(self, "operational_owner", True):
                finish(DENY_MESSAGE, intent=first, ans=None, ctx=None)
                return
            if first.kind == "ingest_all":
                finish(self._ingest_all(client), intent=first, ans=None, ctx=None)
                return
            if not in_channel:
                finish(
                    "수집은 채널에서만 실행할 수 있습니다. 대상 채널에서 `수집` 이라고 불러주세요.",
                    intent=first, ans=None, ctx=None,
                )
                return
            finish(self._ingest_channel(client, channel_id), intent=first, ans=None, ctx=None)
            return

        # 분해 결과를 오케스트레이션 판정으로 옮긴다. **여기서 LLM 을 다시 부르지
        # 않는다** — 남은 것은 검증과 매핑뿐이다(설계 §4).
        decision = master_planner.from_intents(
            tasks, text=text,
            # 채널 문맥은 여러 사람의 질문이다. 지칭이 남은 문장 앞에 「직전 질문」 을 붙이는
            # 폴백(`_standalone`)이 남의 질문을 임의로 고르지 않게 기록 ID 만 넘긴다 — 채널
            # 문맥의 지칭은 위 `resolve_tasks` 가 이미 확정했다.
            turns=(
                [{"record_id": t.get("record_id")} for t in turns]
                if context_scope == channel_context.SCOPE_CHANNEL
                else turns
            ),
            decision_id=decision_id,
            # 「캔버스로 답변해줘」 라는 **명시 요청**은 LLM 판정보다 세다.
            # 분류기가 죽어도 사용자가 말한 것은 살아 있어야 한다(설계 §3.1 B).
            canvas_requested=canvas_requested,
            # 「표로」 는 Canvas 지시와 함께 질문에서 지워질 수 있다 — 원문으로 본다.
            table_requested=bool(TABLE_REQUEST_RE.search(raw_text)),
        )
        planner_model = decision.planner_model
        # 표시 요청은 **첫 작업의 것**을 쓴다. 복합 질문이라도 산출물은 하나이고,
        # 작업마다 다른 형식으로 만들면 한 문서 안에서 형식이 뒤섞인다.
        if decision.tasks:
            # 산출물은 하나다. 다만 **첫 작업만** 보면 「위 답변을 참고해서, … Top 5를
            # canvas와 표로 정리해줘」 처럼 앞 절이 맥락이고 뒤 절이 지시인 질문에서
            # Canvas 요청이 사라진다(2026-11-19 VIPBot). 어느 작업이든 Canvas 를
            # 원하면 그 표시 요청을 쓴다.
            artifact = display_request(decision.tasks)
        sections: list[str] = []
        answers: list = []
        # 엔진이 답한 하위질문 (섹션 번호, 질문, 답) — 일부만 근거를 찾았을 때 접는다(P1-3).
        answer_sections: list[tuple[int, str, Answer]] = []
        ctx: RequestContext | None = None
        last: Answer | None = None
        attached: QuestionFileEvidence | None = None
        question_file_hits: list[SearchHit] = []
        for master_task in decision.tasks:
            task = master_task.intent
            q = master_task.question or task.question or text
            if task.kind in SELF_KINDS:
                sections.append(self._self_reply(
                    task.kind,
                    q,
                    client=client,
                    user_id=user_id,
                    asks_about_our_sources=task.asks_about_our_sources,
                    # 명단 공개는 DM 에서만 — 채널 답은 다른 사람도 본다(원칙 3).
                    private_place=str(channel_id or "").startswith("D"),
                ))
                continue
            # 아카이브 근거 답변은 엔진 출력을 **그대로** 쓴다 - 출처가 붙어 있으므로
            # 문장을 다시 만들면 본문과 출처가 어긋날 수 있다(원칙 2).
            if ctx is None:
                ctx = event.get("_tybot_request_context") or self._request_context(
                    client, user_id, channel_id=channel_id, in_channel=in_channel
                )
                ctx = self._with_user_memory_context(
                    ctx,
                    user_id=str(user_id or ""),
                    question=text,
                )
                # 파일은 권한 경계를 만든 뒤에만 열고 이번 요청의 임시 근거로만 쓴다.
                # 영속 수집과 후속 질문의 좌표 재개방은 별도 경로다.
                attached = self._question_file_evidence(event)
                if attached.lines:
                    question_file_hits = self._question_file_hits(attached, event)
            if event.get("files") and (attached is None or not attached.lines):
                code = (
                    attached.codes[0]
                    if attached is not None and attached.codes
                    else "file_read_empty"
                )
                ans = Answer(
                    refusal_message(code),
                    [],
                    None,
                    0.0,
                    0,
                    "no_hits",
                )
                last = ans
                answers.append(ans)
                sections.append(ans.to_slack(preserve_markdown=True))
                continue
            # 후속 질문이면 **이전 결과의 좌표를 현재 권한으로 되살린 범위**만
            # 쓴다. 되살리지 못하면 못했다고 답한다 — 채널 전체로 넓히지 않는다.
            followup = None
            if task.is_followup and turns:
                try:
                    followup = self._followup_resolver().resolve(
                        task, ctx, turns=turns, channel_id=channel_id if in_channel else ""
                    )
                except Exception as exc:
                    log.exception("[%s] 후속 질문 해석 실패: %s", self.workspace, exc)
                    followup = None
            with specialist_router.bind_qa_record(qa_record_id), \
                    specialist_router.bind_answer_bot(self.bot_name):
                ans = self.engine.respond(
                    q, ctx, task, followup=followup, task=master_task,
                    seed_hits=question_file_hits,
                )
            if attached is not None and attached.lines:
                ans = self._apply_question_file_citations(ans, attached)
            last = ans
            answers.append(ans)
            sections.append(ans.to_slack(preserve_markdown=True))
            answer_sections.append((len(sections) - 1, q, ans))
            trace = {
                    "task_index": master_task.task_index,
                    "task_kind": master_task.kind,
                    "required_capability": master_task.required_capability,
                    "routing_confidence": master_task.routing_confidence,
                    "final_responder": (
                        "master-interim" if ans.master_interim else ans.specialist or "none"
                    ),
                    "attempted_specialists": list(ans.attempted_specialists),
                    "result": ans.reason,
                    "error_code": ans.specialist_error_code,
            }
            if ans.business_call:
                # B-114 승인된 업무 코드 호출 결말(메타데이터만 — 결과 본문·사번 없음).
                trace["business_call"] = dict(ans.business_call)
            task_traces.append(trace)

        folded = _fold_missing_tasks(sections, answer_sections)
        if folded is not None:
            # 하위질문 일부만 근거를 찾았다 — 확인한 답을 앞에 두고, 못 찾은 하위질문은
            # 맨 끝 한 줄로만 밝힌다. 기록은 부분 답변(answered_partial)이다.
            sections, base = folded
            last = base
        if dropped:
            sections.append(truncated_notice(dropped))

        # 사람이 남긴 정정 — 근거를 찾아 답한 경우에만 붙인다. 거절·안내 답변에
        # 붙이면 근거 없이 정정 값만 전하는 꼴이 된다.
        candidates = tuple(getattr(ctx, "fact_corrections", ()) or ()) if ctx else ()
        if candidates:
            from ..fact_correction import overlaps, render_notice

            # 이번 답변이 정정한 답변과 **같은 문서**를 읽었을 때만 붙인다. 낱말만
            # 겹친 답에 붙이면 그 답의 근거와 무관한 정정이 사실처럼 보인다.
            answer_refs = refs_to_json(
                [ref for a in answers for ref in (getattr(a, "evidence_refs", None) or ())],
                limit=10_000,
            )
            shown = [item for item in candidates if overlaps(item, answer_refs)]
            if shown:
                sections.append(render_notice(
                    shown,
                    viewer_channel_id=str(getattr(ctx, "channel_id", "") or "")
                    if in_channel else "",
                ))
                self._fact_correction_service().mark_shown(
                    [item.id for item in shown], workspace=self.workspace
                )

        # 감사기록에는 처리한 의도를 전부 남긴다(예: "memory+summary").
        merged = Intent(
            kind="+".join(dict.fromkeys(x.kind for x in tasks)),
            source=first.source,
            question=raw_text,
        )
        finish(
            join_sections(sections), intent=merged, ans=_carry_context(answers, last), ctx=ctx
        )

    # --- 수집 -------------------------------------------------------------
    def _messages_from(self, client, event: dict) -> list:
        """Slack 메시지 1건 → 원문 라인들(본문 + 첨부).

        첨부는 텍스트 형식만 본문을 넣고, 나머지는 목록만 남긴다(files.py 참조).
        """
        ts = datetime.fromtimestamp(float(event["ts"]), tz=UTC)
        speaker = self._user_name(client, event.get("user", "unknown"))
        # 이전 메시지의 첨부가 남아 있으면 그 상태를 엉뚱한 원문으로 확인하게 된다.
        self._pending_attachments = []
        out = []
        body = (event.get("text") or "").strip()
        # 메시지 하나를 여는 좌표. 첨부에서 뽑은 줄에도 같은 값을 남긴다 —
        # 링크를 누르면 그 파일이 붙은 메시지가 열린다(B-56).
        source_ts = str(event.get("ts") or "")
        if body:
            out.append(writer.IncomingMessage(
                ts=ts, speaker=speaker, text=body, source_ts=source_ts,
            ))
        if event.get("files") and not event.get(
            "_tybot_question_file_preflight_codes"
        ):
            channel_id = event.get("channel", "unknown")
            storage = attachment_storage(self.archive_dir, self.workspace, channel_id)
            stage_limits = {}
            if event.get("channel_type") == "im":
                stage_limits = {
                    "max_file_bytes": MAX_QUESTION_FILE_BYTES,
                    "max_total_bytes": MAX_QUESTION_FILE_TOTAL_BYTES,
                }
            staged = stage_attachments(
                event["files"], self.cfg.bot_token, storage,
                origin=AttachmentOrigin(
                    workspace=self.workspace,
                    channel_id=channel_id,
                    message_ts=str(event.get("ts") or ""),
                    thread_ts=str(event.get("thread_ts") or ""),
                    human_upload_confirmed=bool(
                        event.get("user")
                        and not event.get("bot_id")
                        and not event.get("app_id")
                    ),
                ),
                **stage_limits,
            )
            # 파일↔줄 연결을 들고 있어야 writer 뒤에 반영을 확인할 수 있다.
            self._pending_attachments = staged
            # 첨부 정본을 먼저 쓴다. **원문보다 먼저**여야 한다 — 원문에 참조만
            # 남기고 정본 쓰기가 실패하면 그 첨부 본문은 어디에도 없다.
            self._write_attachment_docs(
                client,
                staged,
                channel_id,
                dm_user=(
                    str(event.get("user") or "")
                    if event.get("channel_type") == "im"
                    else ""
                ),
            )
            for item in staged:
                # 분리가 켜져 있으면 본문은 정본으로 가고 원문에는 참조만 남는다.
                # 고르는 자리를 한 곳에 둔다 — 호출부마다 고르면 한 군데가 빠지고,
                # 그 경로만 옛 모양으로 쓰인다.
                for ln in raw_lines_for(item):
                    out.append(writer.IncomingMessage(
                        ts=ts, speaker=speaker, text=ln, source_ts=source_ts,
                    ))
                for w in item.warnings:
                    log.warning("첨부 처리 경고 ch=%s: %s", channel_id, w)
        return out

    def _write_attachment_docs(
        self, client, staged, channel_id: str, *, dm_user: str = ""
    ) -> None:
        """첨부 정본을 쓴다. **수집을 막지 않는다.**

        못 써도 원본과 staging 은 남아 있으므로 나중에 다시 만들 수 있다. 반대로
        수집이 멈추면 놓친 원본은 되돌릴 수 없다 — Slack 백필은 분당 1요청이라
        사실상 복구가 안 된다.

        분리가 꺼져 있어도 쓴다. 본문은 아직 원문에도 들어가므로 중복이지만,
        **켜기 전에 정본이 쌓여 있어야** 켠 날 과거 첨부가 통째로 안 보이는 일이
        없다. 중복 계수는 `attachment_doc.usable_evidence()` 가 막는다.
        """
        if not staged:
            return
        channel = self._channel_name(client, channel_id) or channel_id
        try:
            # DM 첨부는 그 사람의 DM 배치(`<ws>/dm/<user>/<D…>/archive`)에 둔다 — 원문과 같은
            # 자리다(B-99). 위치를 안 주면 옛 `workspaces/<ws>/channels/<D…>` 로 가고, 운영
            # 루트에서는 writer 가 거절한다(2026-11-25 tyit Archiver 기동 거부의 원인).
            # 채널 첨부는 Archiver 몫이다. Master 가 운영 루트에 채널 정본을 쓸 자리는 없다.
            channel_archive = None
            if dm_user:
                from ..archive.shadow_paths import dm_archive_dir

                channel_archive = dm_archive_dir(
                    self.archive_dir, self.workspace, dm_user, channel_id
                )
            write_attachment_docs(
                self.archive_dir,
                staged,
                workspace=self.workspace,
                channel_id=channel_id,
                channel=channel,
                # **`public`·`private` 만 값이다.** 전에는 `"공개"` 를 적었는데,
                # `can_access` 는 `"public"` 이 아닌 값을 전부 비공개로 읽으므로
                # 권한은 같았지만 **정본 검증이 그 문서를 통째로 거절한다**
                # (`attachment_reader.validate`) — 자료가 조용히 사라진다.
                # 같은 채널 원문(`writer.ingest` 기본값)과 같은 값을 쓴다.
                visibility="private",
                acl=frozenset({channel}),
                channel_archive=channel_archive,
            )
        except Exception as exc:
            log.warning(
                "첨부 정본 쓰기 실패 ch=%s: %s", channel_id, type(exc).__name__
            )

    def _stage_referenced_files(
        self, client, channel_id: str, file_ids, *, speaker: str
    ) -> tuple[list, list[str], list]:
        """파일 ID 목록 → 격리·변환된 원문 줄.

        **`files.info` 로 실물을 확인하고 나서** 수집한다. ID 만 믿고 내려받으면
        캔버스에 적힌 남의 워크스페이스 파일까지 따라갈 수 있다.

        기존 `stage_attachments` 를 그대로 쓴다 — 중복 방지·PII 검사·변환이 전부
        그 경로에 있고, 새 입구를 만들면서 검사를 새로 짜면 **그 입구만
        헐거워진다.** 평면 `stage_files` 가 아니라 이쪽인 이유는 파일↔줄 연결이
        남아야 원문 반영을 확인할 수 있기 때문이다(§6).

        돌려주는 세 번째 값은 그 staged 목록이다. `self._pending_attachments` 에
        얹지 않는다 — 그 칸은 **메시지 한 건**의 첨부 자리이고, 캔버스는 메시지가
        아니다. 섞으면 엉뚱한 원문에 대고 반영을 확인하게 된다.
        """
        out: list = []
        warnings: list[str] = []
        events, warnings = referenced_files(client, channel_id, file_ids)
        if not events:
            return out, warnings, []

        storage = attachment_storage(self.archive_dir, self.workspace, channel_id)
        staged = collect_channel_files(
            ChannelFileScan(channel_id=channel_id, candidates=events),
            self.cfg.bot_token,
            storage,
            workspace=self.workspace,
        )
        self._write_attachment_docs(client, staged, channel_id)
        now = datetime.now(UTC)
        for item in staged:
            warnings.extend(item.warnings)
            out.extend(
                writer.IncomingMessage(ts=now, speaker=speaker, text=line)
                for line in raw_lines_for(item)
            )
        return out, warnings, staged

    def _uploaded_now(self, ctx, event) -> list:
        """**이 메시지로 방금 올라온** 원문 줄. 좌표(`message_ts`)로 고른다.

        수집을 먼저 했으므로 그 줄은 이미 아카이브에 있다. 그래도 검색에 맡기지
        않는다 — 사람이 방금 올린 파일은 「찾아야 하는 자료」가 아니라 「이 질문의
        입력」이고, 검색어가 파일 내용과 어긋나면 바로 옆에 둔 파일을 못 찾는다
        (2026-09-18 문제 패킷 `4d98bb66`).

        **권한은 여기서도 `visible_docs` 가 쥔다.** 방금 올린 사람이라고 따로
        열어 주지 않는다 — 열쇠는 그 문서의 `dm_user` 하나뿐이다.
        """
        message_ts = str(event.get("ts") or "")
        if not message_ts or not event.get("_tybot_dm_attachments"):
            return []
        from ..archive.store import SearchHit

        rows: list = []
        try:
            for doc in self.store.visible_docs(ctx):
                if not doc.dm_user:
                    continue
                rows.extend(
                    SearchHit(doc=doc, line=line, score=1)
                    for line in doc.raw_lines
                    if line.message_ts == message_ts
                )
        except Exception as exc:
            log.warning("[%s] 방금 올린 원문을 찾지 못했습니다: %s", self.workspace, exc)
            return []
        if rows:
            log.info("[%s] 이번 질문의 첨부 원문 %d줄을 근거로 싣는다", self.workspace, len(rows))
        return rows

    def _question_file_evidence(self, event: dict) -> QuestionFileEvidence:
        """Apply the common one-question attachment boundary after access checks.

        DM attachments have already been converted by ``_ingest_dm``. Reusing
        those lines avoids a second download. Channel mentions have no such
        guarantee (the Archiver may own the writer), so the common reader opens
        only the files attached to this validated event.
        """
        files = event.get("files")
        if not files:
            return QuestionFileEvidence()
        preflight_codes = tuple(
            event.get("_tybot_question_file_preflight_codes") or ()
        )
        if preflight_codes:
            result = QuestionFileEvidence(codes=preflight_codes)
            event["_tybot_question_file_codes"] = result.codes
            event["_tybot_question_file_used"] = False
            return result
        staged = tuple(event.get("_tybot_dm_attachments") or ())
        loader = None
        if staged:
            def staged_lines(_files, _token):
                successful = [item for item in staged if getattr(item, "body_lines", ())]
                lines = [
                    line
                    for item in successful
                    for line in getattr(item, "body_lines", ())
                ]
                warnings = [
                    warning
                    for item in staged
                    for warning in getattr(item, "warnings", ())
                ]
                return BoundedFileLines(
                    lines=tuple(lines),
                    warnings=tuple(warnings),
                    file_ids=tuple(str(item.file_id) for item in successful),
                )

            loader = staged_lines
        kwargs = {"loader": loader} if loader is not None else {}
        result = read_question_files(files, self.cfg.bot_token, **kwargs)
        event["_tybot_question_file_codes"] = result.codes
        event["_tybot_question_file_used"] = bool(result.lines)
        return result

    def _question_file_hits(
        self, attached: QuestionFileEvidence, event: dict
    ) -> list[SearchHit]:
        """Turn transient file text into non-reopenable evidence hits.

        ``channel_id=None`` is deliberate: ``refs_from_hits`` then refuses to
        persist these coordinates. The next question must reopen a durable
        archive coordinate, never an in-memory copy of file text.
        """
        if not attached.lines:
            return []
        try:
            shown_at = datetime.fromtimestamp(float(event.get("ts") or 0), tz=KST)
            stamp = shown_at.strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OSError):
            stamp = ""
        source = self.store.root / "__question_attachment__.txt"
        lines = [
            RawLine(
                ts=stamp,
                speaker="질문 첨부",
                text=text,
                lineno=index,
                source_path=source,
                message_ts=str(event.get("ts") or ""),
            )
            for index, text in enumerate(attached.lines, start=1)
        ]
        doc = ArchiveDoc(
            path=source,
            workspace=self.workspace,
            channel="질문 첨부",
            visibility="private",
            acl=frozenset(),
            share_with=frozenset(),
            last_ingested=None,
            channel_id=None,
            raw_lines=lines,
        )
        return [SearchHit(doc=doc, line=line, score=1) for line in lines]

    @staticmethod
    def _apply_question_file_citations(
        answer: Answer, attached: QuestionFileEvidence
    ) -> Answer:
        """Expose Slack permalinks, never the synthetic in-memory document."""
        evidence_reasons = {
            "answered",
            "summary",
            "advice",
            "interim_advice",
            "specialist",
        }
        if answer.reason not in evidence_reasons or answer.hit_count < 1:
            answer.citations = []
            return answer
        existing = [
            citation
            for citation in answer.citations
            if "__question_attachment__.txt" not in citation
            and "[질문 첨부]" not in citation
        ]
        answer.citations = list(dict.fromkeys([*attached.citations, *existing]))
        if "file_read_partial" in attached.codes:
            answer.text = (
                f"{answer.text.rstrip()}\n\n"
                "_첨부 일부를 읽지 못했습니다. 확인한 범위만 답변에 사용했습니다._"
            )
        return answer

    def _ingest_dm(self, client, event) -> list:
        """봇과의 DM 원문을 **그 사람의 작업공간**에 쌓는다(B-57).

        답변보다 **먼저** 부른다. 질문에 붙여 올린 파일이 이번 답변의 근거가
        되려면 그때 이미 변환돼 있어야 한다. 예전에는 DM 에서 수집 자체를 하지
        않아서, 사람이 파일을 붙여 물어도 봇은 그 파일을 열어 볼 방법이 없었다
        (2026-09-18 문제 패킷 `98fa5853`·`4d98bb66`).

        **봇 발언은 들어오지 않는다.** 이 메서드는 `_is_human_request` 를 통과한
        사람 메시지 이벤트로만 불리고, `writer.ingest` 가 `is_bot` 을 한 번 더
        거른다(원칙 1).

        돌려주는 것은 이번 메시지에서 격리·변환된 첨부 목록이다. 실패해도 답변은
        계속한다 — 수집이 막혔다고 질문에 답하지 못하면 사람은 봇이 죽은 줄 안다.
        """
        user_id = str(event.get("user") or "")
        if not user_id:
            return []
        staged: list = []
        try:
            msgs = self._messages_from(client, event)
            staged = list(getattr(self, "_pending_attachments", None) or [])
            if not msgs:
                return staged
            channel = writer.dm_channel(user_id)
            dm_channel_id = str(event.get("channel") or "")
            # 운영 루트의 **개인별 DM 배치**(`<ws>/dm/<user>/archive`)에 쓴다(B-99).
            # 옛 `workspaces/<ws>/dm/<user>` 에 쓰면 Archiver 가 그 디렉터리를 보고 기동을
            # 거부한다 — 2026-11-20 DM 한 건으로 tyit 수집이 멈췄다. 검색은 이 배치를 읽는다.
            from ..archive.shadow_paths import dm_archive_dir

            r = writer.ingest(
                self.archive_dir,
                workspace=self.workspace,
                channel=channel,
                channel_id=dm_channel_id,
                messages=msgs,
                # 채널 멤버십으로는 열리지 않는다. 여는 열쇠는 `dm_user` 하나다.
                acl=[],
                dm_user=user_id,
                dm_directory=dm_archive_dir(
                    self.archive_dir, self.workspace, user_id, dm_channel_id
                ),
            )
        except Exception as e:
            log.exception("[%s] DM 수집 실패 user=%s: %s", self.workspace, user_id, e)
            return staged
        if r.written:
            self._ingested += r.written
            self._last_ingest_at = datetime.now(UTC)
        if r.refused:
            # 개인 자료라 채널 경고로 흘리지 않는다. 사유만 남긴다(원칙 5).
            log.warning("DM 제외 대상으로 미저장 user=%s 사유=%s", user_id, r.refused[0][1])
        self._confirm_attachments(str(event.get("channel") or ""), staged)
        return staged

    def _ingest_live(self, client, event) -> None:
        """실시간 원문 append. 실패해도 봇은 계속 살아 있어야 한다."""
        channel_id = event.get("channel", "")
        channel = self._channel_name(client, channel_id)
        if not should_collect(channel):
            log.debug("채널 규칙 밖이라 실시간 수집 생략 ch=%s", channel)
            return
        verdict = self._write_owner().master_may_write(channel_id)
        if not verdict:
            # **인수된 채널이다.** 여기서 계속 쓰면 같은 대화가 두 봇의 손으로
            # 두 번 들어간다. 답변·실시간 조회는 그대로다 — 막는 것은 쓰기뿐이다.
            log.info("인수된 채널이라 Master 는 쓰지 않는다 ch=%s: %s",
                     channel, verdict.reason)
            return
        msgs = self._messages_from(client, event)
        if not msgs:
            return
        try:
            r = writer.ingest(
                self.archive_dir,
                workspace=self.workspace,
                channel=channel,
                channel_id=event.get("channel", ""),
                messages=msgs,
                acl=[channel],
            )
        except Exception as e:
            log.exception("실시간 수집 실패 ch=%s: %s", channel, e)
            return
        if r.written:
            self._ingested += r.written
            self._last_ingest_at = datetime.now(UTC)
        if r.refused:
            log.warning("제외 대상으로 미저장 ch=%s 사유=%s", channel, r.refused[0][1])
        self._confirm_attachments(event.get("channel", ""))

    def _confirm_attachments(self, channel_id: str, staged: list | None = None) -> None:
        """첨부 줄이 **원문에 실제로 들어갔는지** 확인해 metadata 에 남긴다.

        `r.written` 을 근거로 쓰지 않는다 — 이미 같은 줄이 있으면 0 이고, 그건 멱등
        성공이다(설계 §6). 원문에 줄이 있는지가 유일한 근거다.

        실패해도 수집을 막지 않는다. 원문이 진실이고 metadata 는 그 사본이다. 기록에
        실패하면 진단에서 `pending` 으로 남아 「모른다」 로 보이는데, 그게 사실이다.
        """
        if staged is None:
            staged = getattr(self, "_pending_attachments", None)
            self._pending_attachments = []
        if not staged:
            return
        try:
            confirm_archived(
                self.store, staged,
                workspace=self.workspace, channel_id=channel_id,
            )
        except Exception as e:
            log.warning("첨부 원문 반영 확인 실패 ch=%s: %s", channel_id, e)

    def _ingest_channel(self, client, channel_id: str) -> str:
        channel = self._channel_name(client, channel_id)
        if not should_collect(channel):
            return f"{channel}: 채널 이름이 수집 규칙과 달라 건너뛰었습니다."
        verdict = self._write_owner().master_may_write(channel_id)
        if not verdict:
            # 사람이 직접 시킨 취합이라 **조용히 넘어가지 않는다.** 왜 안 했는지
            # 말해 주지 않으면 사람은 봇이 고장난 줄 안다.
            return (
                f"{channel}: 이 채널의 운영 원문은 Archiving Bot 이 씁니다."
                f" Master 취합은 하지 않습니다 — {verdict.reason}"
            )
        try:
            res = client.conversations_history(channel=channel_id, limit=HISTORY_LIMIT)
        except Exception as e:
            return (
                f"채널 히스토리를 읽지 못했습니다: {e}\n"
                f"`/invite @{self.bot_name}` 와 `channels:history` 권한을 확인하세요."
            )

        msgs = []
        thread_parents = []
        for m in reversed(res.get("messages", [])):
            if m.get("bot_id") or m.get("subtype") not in (None, "file_share"):
                continue
            msgs.extend(self._messages_from(client, m))
            # conversations.history 는 스레드 답글을 주지 않는다. 답글이 있으면 따로 받는다.
            if int(m.get("reply_count") or 0) > 0:
                thread_parents.append(m["ts"])

        replies = 0
        for parent in thread_parents[:THREAD_FETCH_LIMIT]:
            try:
                rr = client.conversations_replies(
                    channel=channel_id, ts=parent, limit=HISTORY_LIMIT
                )
            except Exception as e:
                log.warning("스레드 답글 조회 실패 ch=%s ts=%s: %s", channel, parent, e)
                continue
            for m in rr.get("messages", [])[1:]:  # 첫 건은 부모 메시지
                if m.get("bot_id") or m.get("subtype") not in (None, "file_share"):
                    continue
                got = self._messages_from(client, m)
                msgs.extend(got)
                replies += len(got)

        # 채널 캔버스 스냅샷. 없으면 조용히 넘어간다(정상).
        canvas_note = ""
        canvas = canvas_lines(client, channel_id, self.cfg.bot_token)
        if canvas.lines:
            now = datetime.now(UTC)
            msgs.extend(
                writer.IncomingMessage(
                    ts=now,
                    speaker="캔버스",
                    text=ln,
                    dedupe_key=canvas.dedupe_key,
                )
                for ln in canvas.lines
            )
            canvas_note = f"캔버스 {len(canvas.lines)}줄 포함"
        # 캔버스 **안에 걸린 파일**도 같은 격리·변환·PII 검사 경로로 넣는다(B-46).
        #
        # 예전에는 본문 글자만 읽어서, 캔버스에 정리해 둔 표·정산서가 근거에
        # 들어가지 않았다. 이름은 본문에 남으므로 **검색은 걸리고 내용은 없는**
        # 상태였고, 그게 가장 헷갈리는 모양이다.
        canvas_staged: list = []
        if canvas.file_ids:
            got, warns, canvas_staged = self._stage_referenced_files(
                client, channel_id, canvas.file_ids, speaker="캔버스 첨부"
            )
            msgs.extend(got)
            for w in warns:
                log.warning("[%s] 캔버스 첨부 %s", self.workspace, w)
            if got:
                canvas_note = f"{canvas_note} · 캔버스 첨부 {len(canvas.file_ids)}건".strip(" ·")
        for w in canvas.warnings:
            log.warning("[%s] %s", self.workspace, w)
            canvas_note = f"캔버스 처리 경고: {w}"

        try:
            r = writer.ingest(
                self.archive_dir,
                workspace=self.workspace,
                channel=channel,
                channel_id=channel_id,
                messages=msgs,
                acl=[channel],
            )
        except Exception as e:
            return f"형식 검사 실패로 이번 취합을 롤백했습니다: {e}"

        # 캔버스 첨부만 반영을 확인한다. 메시지 첨부는 `_messages_from` 이 한 건씩
        # 덮어써서 마지막 것만 남고, 그 하나를 확인하면 **나머지가 확인된 것처럼
        # 보인다** — 백필 경로의 별도 문제라 여기서 손대지 않는다.
        if canvas_staged:
            self._confirm_attachments(channel_id, staged=canvas_staged)

        out = [f"{channel}: 원문 {r.written}건 저장 (봇 발언 {r.skipped_bot}건 제외)"]
        if canvas_note:
            out.append(canvas_note)
        if thread_parents:
            out.append(
                f"스레드 {min(len(thread_parents), THREAD_FETCH_LIMIT)}개의 답글 {replies}건 포함"
                + (f" (답글 있는 스레드 {len(thread_parents)}개 중)" if len(thread_parents) > THREAD_FETCH_LIMIT else "")
            )
        if r.refused:
            out.append(f"제외 대상 {len(r.refused)}건(개인정보/등기부 등)은 아카이브하지 않았습니다.")
        out.append(
            f"백필은 신규 앱 제한으로 회당 {HISTORY_LIMIT}건까지입니다. "
            "이후 대화는 실시간으로 자동 수집됩니다."
        )
        return "\n".join(out)

    def _ingest_all(self, client) -> str:
        """봇이 볼 수 있는 채널 중 이름 규칙에 맞는 채널만 백필."""
        try:
            channels = []
            cursor = None
            while True:
                res = client.conversations_list(
                    types="public_channel,private_channel",
                    exclude_archived=True,
                    limit=200,
                    cursor=cursor,
                )
                channels.extend(res.get("channels", []))
                cursor = (res.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
        except Exception as e:
            return f"채널 목록 조회 실패: {e} (`channels:read`, `groups:read` 확인)"

        joined, done, skipped_rule, skipped_disabled, skipped_private, failed = (
            [],
            0,
            [],
            [],
            [],
            [],
        )
        for ch in channels:
            name = "#" + ch["name"]
            if not should_collect(name):
                skipped_rule.append(name)
                continue
            if not ch.get("is_member"):
                if ch.get("is_private"):
                    skipped_private.append(name)  # 봇은 비공개 채널에 자가참여 불가
                    continue
                if not self.autojoin:
                    skipped_disabled.append(name)
                    continue
                try:
                    client.conversations_join(channel=ch["id"])
                    joined.append(name)
                except Exception as e:
                    failed.append(f"{name}(참여실패: {e})")
                    continue
            self._chan_cache[ch["id"]] = name
            msg = self._ingest_channel(client, ch["id"])
            if "저장" in msg:
                done += 1
            else:
                failed.append(f"{name}({msg.splitlines()[0]})")

        lines = [f"백필 완료: {done}개 채널"]
        if joined:
            lines.append(f"자가참여: {', '.join(joined)}")
        if skipped_rule:
            lines.append(f"채널 규칙 밖이라 생략: {len(skipped_rule)}개")
        if skipped_disabled:
            lines.append(f"자동 참여가 꺼져 있어 미가입 채널 생략: {len(skipped_disabled)}개")
        if skipped_private:
            lines.append(
                f"⚠️ 비공개 채널 {len(skipped_private)}개는 봇이 스스로 들어갈 수 없습니다 — "
                f"해당 채널에서 `/invite @{self.bot_name}` 필요: {', '.join(skipped_private)}"
            )
        if failed:
            lines.append(f"실패 {len(failed)}건: {'; '.join(failed[:5])}")
        lines.append(
            f"각 채널 과거 대화는 회당 {HISTORY_LIMIT}건 제한(Slack 신규 앱). "
            "앞으로의 대화는 실시간 수집됩니다."
        )
        return "\n".join(lines)

    # --- 봇 자신에 대한 답변 -------------------------------------------------
    def _memory_facts(self, user_id: str) -> dict:
        """기억 정책을 '사실'로 넘긴다. 문장은 LLM 이 질문에 맞춰 쓴다.

        예전에는 이 내용이 고정 문단이어서, 같은 메시지에 붙은 다른 질문을 반영할 수
        없었다. 정책 자체는 코드가 정한다 - 모델이 기억 여부를 창작하면 안 된다.
        """
        recent = self.qa_log.recent_for_user(self.workspace, user_id)
        return {
            "이전_봇_답변_지속_기억": False,
            "구조화된_개인_기억": (
                "사용자가 직전 답변에 준 일부 선호·용어·정정은 본인 전용으로 저장될 수 있다. "
                "답변 선호는 형식에만 쓰고, 사실 정정은 현재 권한으로 원문 좌표를 다시 "
                "확인한 경우에만 사용한다."
            ),
            "같은_스레드_맥락": (
                f"같은 스레드에서는 최근 {THREAD_TURNS}개 문답의 질문과 원문 근거 좌표를 이어 받는다. "
                "'그 문서', '위 답변' 같은 지칭을 이해하고, 실제 답은 권한 내 원문에서 다시 찾는다."
            ),
            "DM_맥락": (
                f"봇과의 DM에서는 스레드가 아니어도 최근 {DM_CONTEXT_MINUTES // 60}시간의 "
                f"본인 문답(최대 {THREAD_TURNS}개)을 이어 받는다. 이어진 질문인지는 매번 판단한다."
            ),
            "맥락_요약": (
                "대화 맥락(무엇을 물었는지·어떤 근거였는지)은 이어진다. "
                "다만 이전 답변 문장 자체를 사실 근거로 다시 쓰지는 않는다."
            ),
            "이유": [
                "봇 답변을 다시 근거로 쓰면 틀린 내용이 사실처럼 굳는다(요약 재귀).",
                "근거는 사람이 쓴 원문이어야 출처를 붙이고 검증할 수 있다.",
            ],
            "매_질문마다": "아카이브 원문에서 처음부터 다시 찾는다.",
            "본인_최근_질문": [
                {"시각": ts[5:16].replace("T", " "), "질문": q} for ts, q in recent
            ],
            "최근_질문_주의": "감사 기록이며 답변 생성에는 쓰이지 않는다. 본인 질문만 보인다.",
        }

    def _personal_memory_command(self, question: str, user_id: str) -> str | None:
        """Handle exact-user memory inspection and revocation without an LLM."""
        revoke_correction = re.search(r"정정\s*(?:삭제|철회)\s*#?(\d+)\b", question)
        if revoke_correction:
            correction_id = int(revoke_correction.group(1))
            outcome = self._fact_correction_service().revoke_own(
                correction_id, workspace=self.workspace, corrector_id=user_id
            )
            if outcome.unavailable:
                return "정정 저장소를 지금 확인할 수 없어 철회하지 못했습니다. 잠시 후 다시 시도해 주세요."
            if outcome.revoked:
                return f"정정 #{correction_id}을 철회했습니다. 다음 답변부터 표시하지 않습니다."
            return f"철회할 수 있는 본인의 활성 정정 #{correction_id}이 없습니다."
        revoke = re.search(r"기억\s*(?:삭제|철회)\s*#?(\d+)\b", question)
        service = self._user_memory_service()
        if revoke:
            memory_id = int(revoke.group(1))
            result = service.revoke_result(
                memory_id,
                workspace=self.workspace,
                user_id=user_id,
                actor=user_id,
            )
            if result.unavailable:
                return "개인 기억 저장소를 지금 확인할 수 없어 철회하지 못했습니다. 잠시 후 다시 시도해 주세요."
            if result.revoked:
                return f"개인 기억 #{memory_id}을 철회했습니다. 다음 답변부터 사용하지 않습니다."
            return f"철회할 수 있는 본인 소유의 활성 기억 #{memory_id}이 없습니다."

        wants_list = bool(
            re.search(
                r"(?:내|개인|저장된)\s*(?:선호\s*)?기억|기억\s*(?:목록|보여)|"
                r"(?:내가\s*(?:남긴|한)|내)\s*정정|정정\s*목록",
                question,
            )
        )
        if not wants_list:
            return None
        result = service.list_active(workspace=self.workspace, user_id=user_id)
        if result.unavailable:
            return "개인 기억 저장소를 지금 확인할 수 없습니다. 기억이 없다는 뜻은 아닙니다."
        own = self._fact_correction_service().list_own(
            workspace=self.workspace, corrector_id=user_id
        )
        from ..fact_correction import slack_escape

        correction_lines: list[str] = []
        if own.corrections:
            correction_lines.append(
                "*내가 남긴 정정* — 원문을 볼 수 있는 모든 분의 관련 답변에 이름과 함께 표시됩니다."
            )
            for item in own.corrections:
                expires = item.expires_at.date().isoformat() if item.expires_at else "만료일 없음"
                subject = f"「{slack_escape(item.subject)}」 " if item.subject else ""
                correction_lines.append(
                    f"• `#{item.id}` {subject}{slack_escape(item.before)} → "
                    f"{slack_escape(item.after)} "
                    f"(표시 {item.show_count}회, 만료 {expires})"
                )
            correction_lines.append("지우려면 `정정 삭제 번호`라고 입력하세요.")
        if not result.memories:
            if correction_lines:
                return "\n".join(["현재 저장된 개인 기억이 없습니다.", *correction_lines])
            return "현재 저장된 개인 기억이 없습니다."

        from ..user_memory import INSTRUCTION, PREFERENCE, PREFERENCE_TEXT, TERM

        lines = ["*저장된 개인 기억* — 본인에게만 적용됩니다."]
        for memory in result.memories:
            if memory.kind == PREFERENCE:
                label = "답변 선호"
                body = PREFERENCE_TEXT.get(memory.body, memory.body)
            elif memory.kind == TERM:
                label = "용어"
                body = memory.body.replace("=", " → ", 1)
            elif memory.kind == INSTRUCTION:
                label = "답변 요청"
                body = slack_escape(memory.body)
            else:
                label = "정정 힌트"
                body = slack_escape(memory.body)
            expires = memory.expires_at.date().isoformat() if memory.expires_at else "만료일 없음"
            lines.append(f"• `#{memory.id}` [{label}] {body} (만료 {expires})")
        lines.append("지우려면 `기억 삭제 번호`라고 입력하세요. 예: `기억 삭제 17`")
        return "\n".join([*lines, *correction_lines])

    def _visible_workspaces(self) -> frozenset[str]:
        """상태에 보여줄 워크스페이스. 자기 것 + 크로스 열람 허용분.

        예전에는 아카이브 전체 문서를 나열해서, 자기 워크스페이스만 볼 수 있는 봇도
        다른 워크스페이스의 채널명을 보여줬다. 채널명에는 조직·업무가 들어 있어
        그 자체가 노출이다(원칙 3).
        """
        return frozenset({self.workspace, *(self.cfg.readable or ())})

    def _status_tree(self):
        return build_tree(
            self.store.docs(),
            visible=self._visible_workspaces(),
            labels=getattr(self, "workspace_labels", None) or {self.workspace: self.cfg.label},
            own=self.workspace,
        )

    def _status_facts(self, client=None, *, nodes=None, broken=None) -> dict:
        """상태 요약을 사실로 넘긴다. 상세 목록은 코드가 만든 블록을 그대로 붙인다."""
        tree_totals = totals(self._status_tree() if nodes is None else nodes)
        up = datetime.now(UTC) - self._started
        hours, rem = divmod(int(up.total_seconds()), 3600)
        return {
            "워크스페이스": f"{self.cfg.label} ({self.workspace})",
            "등급": "상위(root)" if self.cfg.is_root else "일반",
            "크로스_열람_허용": sorted(self.cfg.readable) or "없음",
            "가동시간": f"{hours}시간 {rem // 60}분",
            "실시간_수집": self.realtime,
            "자동참여": self.autojoin,
            "모델": self.engine.model_info(),
            "오늘_사용액_USD": round(self.engine.spent_today(), 4),
            "아카이브_문서수": tree_totals["문서수"],
            "아카이브_원문줄수": tree_totals["원문줄수"],
            "워크스페이스별_수집": tree_totals["워크스페이스별"],
            "형식위반_건수": len(self.store.broken() if broken is None else broken),
            "쓰기_불가_경로": self.path_problems or "없음",
        }

    def _self_reply(
        self,
        kind: str,
        question: str,
        *,
        client,
        user_id: str,
        asks_about_our_sources: bool = False,
        private_place: bool = False,
    ) -> str:
        """봇 자신에 대한 답변. 사실은 코드가, 문장은 LLM 이 만든다.

        데이터가 촘촘한 답변(status/help)은 결정적 블록을 유지한다 - 모델이 다시 쓰면
        채널별 줄 수나 명령어 목록이 조용히 빠지거나 없는 명령이 생길 수 있다.
        LLM 은 '질문에 대한 첫 문장'만 쓴다.
        """
        router = getattr(self.engine, "router", None)
        if kind == ops_facts.KIND:
            # 운영 사실(누가 봇을 쓸 수 있나·봇 연결)은 **정본 DB 고정 질의**로만 답한다.
            # LLM 이 문장을 다시 쓰지 않는다 — 판정 코드·인원 수가 조용히 바뀔 수 있다.
            # TYBot·VIPBot 이 같은 함수를 부른다(봇별 런타임 없음, B-105).
            return ops_facts.answer(
                question,
                connect=db_connect,
                workspace=self.workspace,
                slack_user=str(user_id or ""),
                current_bot=str(getattr(self, "bot_name", "") or ""),
                private_place=private_place,
            )
        if kind == "memory":
            command_reply = self._personal_memory_command(question, user_id)
            if command_reply is not None:
                return command_reply
            return write_from_facts(
                router,
                question=question,
                facts=self._memory_facts(user_id),
                fallback=self._memory(user_id),
            )
        if kind == "status":
            # 아카이브를 **한 번만** 훑는다. 예전에는 블록과 사실이 각자 `docs()`·
            # `broken()` 을 불러 상태 한 번에 전체 문서 목록을 네 번 만들었다 —
            # 「상태」 답이 17~25초 걸린 이유다(2026-12-10 문제 패킷).
            nodes = self._status_tree()
            broken = self.store.broken()
            block = self._status(client, nodes=nodes, broken=broken)
            lead = write_from_facts(
                router,
                question=question,
                facts=self._status_facts(client, nodes=nodes, broken=broken),
                fallback="",
                max_tokens=300,
            )
            return lead + BLANK + block if lead else block
        if kind == "help":
            if asks_about_our_sources:
                return SOURCE_SCOPE_ANSWER
            # 「도움말」·「명령어」 처럼 짧게 부르면 전체 목록이다. 문장으로 물으면
            # **그 질문에 맞춰** LLM 이 답한다(2026-11-19 오너). 전체 목록을 덤프하면
            # 「캔버스로 받으려면?」 같은 질문에 답이 없다.
            if is_bare_command(question):
                return self._help()
            return write_from_facts(
                router,
                question=question,
                facts=self._help_facts(),
                fallback=self._help(),
            )
        if kind == "smalltalk":
            return write_from_facts(
                router,
                question=question,
                facts={
                    "역할": "사내 Slack 아카이브 봇. 수집된 원문만 근거로 답한다.",
                    "할_수_있는_것": ["기간 요약", "원문 검색", "판단·권고", "수집", "상태 확인"],
                    "도움말_명령": "도움말",
                },
                fallback="네, 대기 중입니다. `도움말` 로 사용법을 볼 수 있습니다.",
                max_tokens=200,
            )
        return (
            "사내 아카이브에 쌓인 원문만 근거로 답하는 봇입니다. "
            "그 범위를 벗어난 질문에는 답하지 않습니다. `도움말` 을 참고하세요."
        )

    def _memory(self, user_id: str) -> str:
        """Explain the boundary between answer history and structured memory."""
        lines = [
            "*이전 봇 답변 문장은 스레드 밖의 사실 근거로 기억하지 않습니다.* "
            "질문마다 아카이브 원문을 다시 확인합니다.",
            "",
            "그렇게 만든 이유:",
            "• 제 답변을 다시 근거로 쓰면 틀린 내용이 사실처럼 굳습니다(요약 재귀).",
            "• 근거는 사람이 쓴 원문뿐이어야 출처를 붙이고 검증할 수 있습니다.",
            "",
            "같은 스레드에서 이어 물으면 이전 문답으로 `그 문서` 같은 지칭어를 "
            "해석합니다. 이전 봇 답변 자체를 근거로 쓰지는 않고 원문에서 다시 검증합니다.",
            "",
            "다만 직전 답변에 주신 일부 답변 선호·조직 용어·정정은 구조화된 개인 기억으로 "
            "저장될 수 있습니다. 이는 본인에게만 적용되며, 정정 내용은 현재 권한으로 원문을 "
            "다시 확인한 경우에만 답변에 사용합니다. `내 기억 보여줘`로 확인하고 "
            "`기억 삭제 번호`로 철회할 수 있습니다.",
        ]
        recent = self.qa_log.recent_for_user(self.workspace, user_id)
        if recent:
            lines += ["", "*참고 — 감사 기록에 남은 회원님의 최근 질문*"]
            lines += [f"• {ts[5:16].replace('T', ' ')}  {q}" for ts, q in recent]
            lines.append("(기록용이며 답변 생성에는 쓰이지 않습니다. 본인 질문만 표시됩니다.)")
        return "\n".join(lines)

    def _help_facts(self) -> dict:
        """도움말 질문에 줄 사실. 명령 목록은 `_help()` 와 **같은 문자열**을 쓴다."""
        return {
            "봇": self._display_name(),
            "역할": "사내 Slack 아카이브 원문만 근거로 답하고, 근거가 없으면 추측하지 않는다.",
            "명령_목록": [
                line.removeprefix("• ") for line in self._help().splitlines()[1:]
                if line.startswith("• ")
            ],
            "답변_형식_규칙": self._format_facts(),
            "추가_도움": "`도움말`이라고 보내면 전체 명령을 볼 수 있다.",
        }

    def _help(self) -> str:
        return "\n".join(
            [
                f"*@{self.bot_name} 사용법* — 아카이브에 쌓인 원문만 근거로 답합니다.",
                "• `요약` / `이번주 진행상황` / `30일 요약` — 기간별 정리",
                "• `<키워드> 얼마야?` 같은 구체 질문 — 원문 검색 + 출처",
                "• `어느 방향이 나을까?` 같은 판단·권고 요청 — 원문이 있으면 근거로, 없으면 일반 판단으로 답합니다",
                "• `수집` — 이 채널 과거 대화 백필 / `전체수집` — 규칙에 맞는 전 채널",
                "• `상태` — 연결·수집 상태 / `도움말` — 이 안내",
                "• `/일정` — 그룹웨어 팀 일정 (본인에게만 표시)",
                "• `/수집상태` — 지금 이 채널이 수집되는지, 아니면 왜 아닌지",
                "• `/권한` — 내 질문이 근거로 삼는 범위",
                "• `/피드백` — 답변 품질 신고. 선택 화면이 열립니다 "
                "(`/피드백 <내용>` 으로 바로 보내거나, 답변에 :+1:/:-1: 도 가능)",
                "• `이전 답변 기억나?` — 답변 이력과 개인 기억의 경계를 안내",
                "• `내 기억 보여줘` / `기억 삭제 17` — 본인 개인 기억 확인·철회",
                "• `--model=claude-opus-4-8 질문` — 모델 지정",
                "*사실*은 아카이브 원문만 근거로 답합니다. 근거가 없으면 추측하지 않습니다.",
            ]
        )

    def _status(self, client=None, *, nodes=None, broken=None) -> str:
        """봇 자체 상태 — 아카이브 질의가 아니므로 LLM 을 호출하지 않는다(비용 0)."""
        if nodes is None:
            nodes = self._status_tree()
        if broken is None:
            broken = self.store.broken()
        up = datetime.now(UTC) - self._started
        hours, rem = divmod(int(up.total_seconds()), 3600)
        conn = "Socket Mode 연결됨"
        who = ""
        if client is not None:
            try:
                a = client.auth_test()
                who = f" · 봇 {a.get('user')} / 워크스페이스 {a.get('team')}"
            except Exception as e:
                conn = f"Slack API 응답 이상: {e}"
        last = (
            self._last_ingest_at.astimezone(KST).strftime("%m-%d %H:%M")
            if self._last_ingest_at
            else "없음"
        )
        cross = (
            ", ".join(sorted(self.cfg.readable)) if self.cfg.readable else "없음(자기 워크스페이스만)"
        )
        role = "상위(root) - 산하 자료 전량 열람" if self.cfg.is_root else "일반 - 소속 채널만"
        lines = [
            f"*워크스페이스*: {self.cfg.label} (`{self.workspace}`) · 등급: {role}",
            f"*크로스 열람 허용*: {cross}",
            f"*연결*: {conn}{who}",
            f"*가동*: {hours}시간 {rem // 60}분 · 실시간 수집 {'ON' if self.realtime else 'OFF'}"
            f" · 답변 위치 {'스레드' if self.reply_in_thread else '채널'}"
            f" · 자동참여 {'ON' if self.autojoin else 'OFF'}"
            f" · 이번 세션 수집 {self._ingested} 건 (마지막 {last})",
            f"*모델*: {self.engine.model_info()} · 오늘 사용액 ${self.engine.spent_today():.3f}",
            f"*감사기록*: `{self.qa_log.root}`",
            f"*아카이브*: `{self.archive_dir}` — 문서 {sum(n.docs for n in nodes)}건, "
            f"원문 {sum(n.lines for n in nodes)}줄 · 워크스페이스 {len(nodes)}개",
        ]
        # 워크스페이스 → 채널 트리. 평평한 목록은 어느 조직의 채널인지 알 수 없다.
        lines.extend(render_tree(nodes))
        if broken:
            lines.append(f"⚠️ 형식 위반 {len(broken)}건: " + ", ".join(p.name for p, _ in broken))
        for label, why in self.path_problems.items():
            lines.append(f"🛑 *{label} 쓰기 불가* — {why}. 수집이 저장되지 않습니다.")
        if not any(n.docs for n in nodes) and not self.path_problems:
            lines.append("ℹ️ 아직 수집된 원문이 없습니다. 채널에서 `수집` 또는 대화가 쌓이길 기다리세요.")
        return "\n".join(lines)

    def recent_messages(self, channel_id: str, limit: int = 20) -> list[dict]:
        """아직 아카이브에 없는 최근 대화. **권한 판정은 하지 않는다.**

        실시간 대화를 근거로 쓰는 자리는 모두 `specialist_tools.live_channel_messages`
        를 거친다 — 그 함수가 `visible_docs` 로 채널을 고르고 봇 발언을 뺀다(B-108).
        여기서 또 판정하면 규칙이 두 곳에 생긴다.

        **봇 발언에 표시를 붙여 보낸다.** 거르는 것은 도구가 하지만, 여기서
        `is_bot` 을 안 실으면 도구가 거를 근거가 없다 — 우리 답이 다음 답의
        근거가 되고 잘못 말한 숫자가 굳는다(원칙 1).
        """
        if not channel_id:
            return []
        try:
            got = self.app.client.conversations_history(
                channel=channel_id, limit=max(1, min(limit, 100))
            )
        except Exception as e:
            log.warning("[%s] 실시간 조회 실패 ch=%s: %s", self.workspace, channel_id, e)
            return []
        out: list[dict] = []
        # Slack 은 최신부터 준다. 읽는 순서는 시간 순이 자연스럽다.
        for message in reversed(got.get("messages") or []):
            ts = str(message.get("ts") or "")
            is_bot = bool(message.get("bot_id")) or message.get("subtype") == "bot_message"
            out.append({
                "ts": _kst_stamp(ts),
                # 메시지 좌표. 실시간 근거를 다음 요청에서 현재 권한으로 다시 열 때 쓴다.
                "message_ts": ts,
                "speaker": self._user_name(self.app.client, str(message.get("user") or "")),
                "text": str(message.get("text") or ""),
                "is_bot": is_bot,
                # permalink 를 따로 부르면 메시지마다 API 호출이 하나씩 는다.
                # 링크 모양은 안정적이라 우리가 만든다.
                "permalink": (
                    f"https://slack.com/archives/{channel_id}/p{ts.replace('.', '')}"
                    if ts else ""
                ),
            })
        # 질문 시점의 채널 Canvas를 실시간 근거로 제공한다. 답변 중 아카이브에
        # 쓰지는 않으며, TYBot이 만든 답변 Canvas는 canvas_lines가 제외한다.
        canvas = canvas_lines(self.app.client, channel_id, self.cfg.bot_token)
        if canvas.lines and canvas.lines[0].startswith("[캔버스:수집]"):
            out.append({
                "ts": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
                "speaker": "채널 Canvas",
                "text": "\n".join(canvas.lines),
                "is_bot": False,
                "permalink": canvas.permalink,
            })
        for warning in canvas.warnings:
            log.warning("[%s] 실시간 Canvas 조회 실패 ch=%s: %s", self.workspace, channel_id, warning)
        return out

    def connect(self) -> None:
        """Socket Mode 연결을 비동기로 연다(블로킹하지 않는다).

        워크스페이스마다 연결이 하나씩이므로, 여러 개를 띄우려면 블로킹하면 안 된다.
        """
        from slack_bolt.adapter.socket_mode import SocketModeHandler

        self._handler = SocketModeHandler(self.app, self.cfg.app_token)
        if getattr(self, "operational_owner", True):
            self._backfill_channel_owners()
        self._handler.connect()
        if getattr(self, "operational_owner", True):
            self.autojoin_sweep()
            self.identity_sweep()
        # 봇이 꺼져 있던 사이의 보관·삭제를 따라잡는다(B-51). 이벤트만 쓰면
        # 그 동안의 변화를 영영 놓치고, 없앤 채널 자료가 계속 답에 나온다.
        self.retired_sweep()
        log.info(
            "워크스페이스 연결 — %s / 실시간수집=%s / 크로스열람=%s",
            self.cfg.masked(),
            self.realtime,
            sorted(self.cfg.readable) or "없음",
        )
        self.publish_status(connected=True)

    def identity_sweep(self) -> None:
        """워크스페이스 멤버를 이메일로 사번에 이어 둔다. 기동 시 1회.

        `ensure` 는 **사람이 봇을 쓸 때** 불린다. 그래서 봇을 써 볼 이유가 없던 사람은
        매핑이 없고, 매핑이 없으면 일정 DM 같은 자동 발송에서 조용히 빠진다 — 이메일이
        맞아도 그렇다. 실제로 8명 팀에서 4명만 잡혀 있었다(2026-09-11).

        기동을 막지 않는다. Slack 이 느리거나 권한이 없어도 봇은 떠야 한다 — 매핑이
        없으면 그 사람만 알림을 못 받고, 그건 다음 기동이나 첫 명령에서 이어진다.
        """
        with db_connect() as conn:
            if conn is None:
                log.info("[%s] DB 가 없어 사번 매핑 훑기를 건너뛴다", self.workspace)
                return
            try:
                result = identity_backfill(
                    conn, self.app.client, workspace=self.workspace
                )
            except Exception as e:
                log.warning("[%s] 사번 매핑 훑기 실패: %s", self.workspace, e)
                return
        log.info("[%s] %s", self.workspace, result.summary())
        if result.unmatched:
            # 사람이 손으로 확인할 목록. 이메일·이름은 남기지 않는다.
            log.warning(
                "[%s] 사번을 못 찾은 멤버 %d명 — Slack 프로필 이메일과 인사 이메일이"
                " 같은지 확인하라: %s",
                self.workspace, len(result.unmatched),
                ", ".join(result.unmatched[:20]),
            )

    def _backfill_channel_owners(self) -> None:
        """내부 기록이 없는 봇 가시 채널에 Slack 개설자를 보충한다.

        공개 채널과 봇이 초대된 비공개 채널만 bot token으로 볼 수 있다. Slack상
        creator가 봇 자신이면 실제 생성 요청자를 알 수 없으므로 기록하지 않는다.
        조회나 파일 기록 하나가 실패해도 봇 연결은 유지한다.
        """
        client = self.app.client
        bot_user_id = self._bot_user_id()
        cursor = None
        found = added = skipped_bot = skipped_missing = 0
        try:
            while True:
                response = client.conversations_list(
                    types="public_channel,private_channel",
                    exclude_archived=True,
                    limit=200,
                    cursor=cursor,
                )
                for channel in response.get("channels", []):
                    found += 1
                    channel_id = str(channel.get("id") or "")
                    creator = str(channel.get("creator") or "")
                    if not channel_id or not creator:
                        skipped_missing += 1
                        continue
                    if creator == bot_user_id:
                        skipped_bot += 1
                        continue
                    if self.channel_owners.record_if_missing(
                        self.workspace,
                        channel_id,
                        creator,
                        str(channel.get("name") or ""),
                    ):
                        added += 1
                cursor = str(
                    (response.get("response_metadata") or {}).get("next_cursor") or ""
                )
                if not cursor:
                    break
        except Exception as exc:
            log.warning("[%s] 채널 개설자 역채움 실패: %s", self.workspace, exc)
            return
        log.info(
            "[%s] 채널 개설자 역채움 visible=%d added=%d bot_creator=%d missing=%d",
            self.workspace,
            found,
            added,
            skipped_bot,
            skipped_missing,
        )

    def close(self) -> None:
        """재시작·종료 전에 Socket Mode 연결과 작업 스레드를 정리한다."""
        handler = getattr(self, "_handler", None)
        if handler is not None:
            with contextlib.suppress(Exception):
                handler.close()

    def publish_status(self, *, connected: bool) -> None:
        """관리 콘솔이 읽을 상태 파일을 남긴다.

        연결 상태·채널 수처럼 **Slack 만 아는 것**은 봇이 적어 둔다. 콘솔이 직접 Slack 을
        호출하면 콘솔에도 토큰이 필요해지고 rate limit 을 나눠 쓰게 된다.
        """
        if not getattr(self, "operational_owner", True):
            return
        channels = uninvited = 0
        channel_rows: list[dict[str, str | bool]] = []
        try:
            client = self.app.client
            res = client.conversations_list(
                types="public_channel,private_channel", exclude_archived=True, limit=1000
            )
            found = res.get("channels", [])
            channels = sum(1 for c in found if c.get("is_member"))
            uninvited = len(found) - channels
            channel_rows = [
                {
                    "id": str(channel.get("id") or ""),
                    "name": "#" + str(channel.get("name") or ""),
                    "is_private": bool(channel.get("is_private")),
                }
                for channel in found
                if channel.get("is_member")
                and channel.get("id")
                and should_collect("#" + str(channel.get("name") or ""))
            ]
        except Exception as e:
            log.debug("채널 수를 세지 못했습니다(상태 파일): %s", e)

        heartbeat.write(
            heartbeat.BotStatus(
                workspace=self.workspace,
                connected=connected,
                realtime=self.realtime,
                channels=channels,
                uninvited_channels=uninvited,
                # **이 워크스페이스의 값이어야 한다.** 전에는 전체 누적과 전체
                # 환경변수를 워크스페이스 칸에 그대로 넣었다 — 화면은 "경영본부
                # $4.92 / $10" 처럼 보였지만 $4.92 는 전 워크스페이스 합계였고
                # $10 은 아무도 안 보는 숫자였다(2026-09-15).
                spend_today_usd=round(self.engine.spent_today_for(self.workspace), 6),
                limit_usd=(
                    self.engine.limit_for(self.workspace)
                    # 워크스페이스 상한이 없으면 걸리는 것은 전체 상한이다.
                    # 그걸 그대로 보여 준다 — 빈 칸으로 두면 "상한 없음" 으로 읽힌다.
                    or float(os.getenv("DAILY_COST_LIMIT_USD", "50"))
                ),
                started_at=self._started.astimezone(KST).isoformat(timespec="seconds"),
                updated_at=heartbeat.now_iso(),
                write_problem="; ".join(
                    f"{label}: {why}" for label, why in self.path_problems.items()
                )
                or None,
                channel_rows=channel_rows,
            )
        )


# 「이런 자료도 근거로 읽느냐」 에 대한 **결정적** 답. LLM 을 부르지 않는다.
#
# 자료 종류마다 문장을 따로 두면 반드시 샌다 — 캔버스만 적어 두었더니 "그럼
# 채널에 있는 폴더는?" 이 전체 사용법으로 빠졌다(2026-09-14). 읽는 것과
# **안 읽는 것**을 한자리에 적는다.
#
# 안 읽는 것을 적는 이유가 더 크다. "못 찾았습니다" 만 나가면 사용자는 자료가
# 없다고 읽는데, 실제로는 우리가 그 자리를 보지 않는 것이다. 둘은 사람이 할
# 일이 완전히 다르다 — 하나는 자료를 올리는 것이고 하나는 우리에게 말하는 것이다.
SOURCE_SCOPE_ANSWER = (
    "*근거로 읽는 것*\n"
    "• 채널에 쌓인 **대화 원문** — 사람이 쓴 메시지와 스레드 답글\n"
    "• **첨부 본문** — 사람이 올린 PDF·Office 파일을 수집 시점에 자동 변환한 것. "
    "이미지는 글자 인식(OCR)·승인된 AI 전사로 읽습니다. 변환에 실패했거나 대기 중이면 "
    "「자료 없음」 이 아니라 그 상태를 밝힙니다\n"
    "• **HWP/HWPX** — 직접 받거나 변환하지 않습니다. 승인된 변환 앱(rhwp)이 채널에 올린 "
    "PDF 를 근거로 읽습니다\n"
    "• **채널 Canvas 본문** — 현재 내용과 수집된 스냅샷. 다만 Canvas 안에 "
    "걸어 둔 파일과 링크는 따라가지 않습니다 — 이름만 보이고 내용은 없습니다\n"
    "• **최근 실시간 대화** — 아직 아카이브에 안 들어온 오늘치. 답변에 `[실시간]` 으로 구분합니다\n"
    "• **채널 파일 목록(폴더)의 미수집 파일** — 상시 조회는 아닙니다. 관리 콘솔에서 그 채널 "
    "소급(백필)을 돌리면 파일 탭을 끝까지 확인해, 메시지 기록에 없던 사람 업로드 파일을 "
    "수집합니다(봇·앱이 만든 파일과 HWP 는 제외)\n"
    "\n*읽지 않는 것*\n"
    "• 소급을 돌리기 전의 파일 탭 — 봇이 **초대되기 전**에 올라온 파일은 그 채널 `수집`·소급 "
    "작업이 돌기 전까지 모릅니다\n"
    "• **Canvas 안에 걸린 첨부 파일과 링크 대상** — 본문 글자만 읽습니다\n"
    "• 외부 링크 안의 내용, 다른 워크스페이스 자료(화이트리스트 제외)\n"
    "• TYBot 이 만든 답변 Canvas — 답을 다시 근거로 쓰지 않습니다\n"
    "\n*범위*\n"
    "본인이 접근 가능한 채널만 조회합니다. 봇이 볼 수 있는 파일이라도 묻는 사람이 그 채널을 "
    "볼 수 없으면 쓰지 않습니다. DM 에서는 현재 채널이 없으므로 채널 이름을 함께 적어 주세요. "
    "조회 권한이나 다운로드가 실패하면 읽었다고 가장하지 않고 근거를 확보하지 못했다고 답합니다."
)


def enforce_archive_writable(problems: dict[str, str]) -> None:
    """아카이브에 못 쓰면 기동을 막는다.

    답은 하면서 원문을 버리는 상태가 가장 위험하다 — 사람은 봇이 정상이라 믿고,
    Slack 백필은 분당 1요청 제한이라 그 기간 원문은 사실상 복구가 안 된다.
    락(`_resolve_lock_path`)과 달리 이건 봇의 존재 이유라서 경고로 넘기지 않는다.

    감사기록(qa-log)은 경고만 한다 — 없어도 원문 자산이 사라지지는 않는다.
    """
    if "아카이브" not in problems:
        return
    if _truthy(os.getenv("ALLOW_READONLY_ARCHIVE", "0")):
        log.warning(
            "아카이브 쓰기 불가 상태로 기동합니다(ALLOW_READONLY_ARCHIVE=1) — %s. "
            "수집은 되지 않고 조회만 됩니다.",
            problems["아카이브"],
        )
        return
    raise ConfigError(
        f"아카이브에 쓸 수 없어 기동하지 않습니다 - {problems['아카이브']}. "
        "tybot.env 의 ARCHIVE_DIR 을 쓰기 가능한 경로(예: /var/lib/tybot/archive)로 "
        "지정하세요. 조회 전용으로 띄우려면 ALLOW_READONLY_ARCHIVE=1."
    )


def _kst_stamp(ts: str) -> str:
    """Slack ts → `2026-09-11 14:03` (KST). 못 읽으면 원값.

    아카이브 줄과 **같은 모양**이어야 한다. 모양이 다르면 모델이 두 근거를
    서로 다른 종류로 읽는다.
    """
    try:
        return datetime.fromtimestamp(float(ts), tz=UTC).astimezone(KST).strftime(
            "%Y-%m-%d %H:%M"
        )
    except (TypeError, ValueError):
        return ts


def _bind_request_live_fetch(ctx, live_fetch):
    """Bind live Slack reads to the request's current evidence coordinates."""
    if live_fetch is None:
        return None
    managed_sources = getattr(ctx, "evidence_sources", None)
    if managed_sources is None:
        workspace = str(getattr(ctx, "workspace", "") or "")
        return lambda channel_id, limit: live_fetch(workspace, channel_id, limit)
    if not managed_sources:
        return None

    workspaces_by_channel: dict[str, set[str]] = {}
    for workspace, channel_id in managed_sources:
        workspaces_by_channel.setdefault(str(channel_id), set()).add(str(workspace))

    def fetch(channel_id: str, limit: int) -> list[dict]:
        workspaces = workspaces_by_channel.get(str(channel_id), set())
        if len(workspaces) != 1:
            return []
        return live_fetch(next(iter(workspaces)), str(channel_id), limit)

    return fetch


def specialist_hook(
    router, store=None, live_fetch=None, external_v3_factory=None,
    specialist_model: str = "", internal_document_answers: bool = False,
):
    """엔진이 근거를 모은 뒤 부를 훅. **전문 봇 호출의 결말**을 돌려준다.

    예전에는 여기서 `route()` 가 LLM 을 **한 번 더** 불러 전문 봇을 골랐다. 그
    두 번째 판정은 스레드 맥락을 못 봐서, 근거는 미수금 문서로 복원됐는데 라우터는
    "이전에 요청했던 내용" 이라는 문장만 보고 골랐다(2026-09-13 검증). 지금은
    분해 단계에서 한 번 판정하고, 여기서는 **코드가 후보를 확정**한다.

    실패를 `None` 으로 접지 않는다. `None` 은 「마스터가 답하라」 로 읽혔고, 그
    해석이 모든 고장을 정상 답으로 보이게 만들었다.

    워크스페이스는 `ctx` 에서 읽는다 — 엔진은 워크스페이스마다 하나가 아니라
    **전체에 하나**라, 봇 인스턴스에 매어 두면 마지막 봇의 것만 남는다.
    """

    def hook(task, ctx, evidence: str, *, visual: tuple = ()):
        workspace = getattr(ctx, "workspace", "") or ""
        if not workspace:
            return specialist_router.SpecialistOutcome(
                specialist_router.UNAVAILABLE, error_code="no-workspace"
            )
        # 훅은 `MasterTask` 를 받는다. 옛 호출부는 질문 문자열을 준다 —
        # 그때는 사내 기록 질의응답으로 본다(가장 좁은 기본값).
        if isinstance(task, str):
            from ..master_planner import INTERNAL_QA, MasterTask

            task = MasterTask(
                kind="factual",
                original_fragment=task,
                standalone_question=task,
                required_capability=INTERNAL_QA,
            )

        from ..master_planner import INTERNAL_QA, INTERNAL_SUMMARY

        if internal_document_answers and task.required_capability in (
            INTERNAL_QA, INTERNAL_SUMMARY
        ):
            # Shared TYBot/VIPBot profiles answer from their own grounded engine.
            # No retired Hermes RPC (or another specialist) is needed for these tasks.
            return specialist_router.SpecialistOutcome(
                specialist_router.NO_CAPABILITY,
                error_code=f"no-specialist-for:{task.required_capability}",
            )

        managed_sources = getattr(ctx, "evidence_sources", None)

        def make_toolbox():
            """도구를 쓰는 전문가에게 줄 **요청마다 새로운** 묶음.

            `ctx` 를 안에 가둬야 도구가 누구 권한으로 읽는지를 바꿀 수 없다.
            스토어가 없으면 만들지 않는다 — 그러면 `build()` 가
            `toolbox-unavailable` 로 닫는다. 조용히 프롬프트로 내려가지 않는다.
            """
            if store is None:
                return None
            from ..specialist_tools import ToolBox

            # `live_fetch` 는 워크스페이스를 받아야 한다 — 엔진은 전체에 하나지만
            # Slack 클라이언트는 워크스페이스마다 다르다.
            # VIP의 근거 채널은 여러 workspace에 걸칠 수 있다. 기존 live_fetch는
            # 현재 요청 workspace에만 결속되므로, 그 좌표로 다른 workspace 채널을
            # 물으면 잘못된 Slack 조직에서 조회한다. workspace를 인자로 받는 계약이
            # 생기기 전에는 관리형 근거 컨텍스트의 실시간 조회를 닫고 아카이브만 쓴다.
            bound = _bind_request_live_fetch(ctx, live_fetch)
            return ToolBox(
                store=store, ctx=ctx, live_fetch=bound,
                here=getattr(ctx, "channel", "") or "",
            )

        try:
            outcome = specialist_router.serve(
                task,
                workspace=workspace,
                evidence=[evidence] if evidence and evidence.strip() else [],
                router=router,
                toolbox_factory=make_toolbox,
                live=bool(live_fetch) and (
                    managed_sources is None or bool(managed_sources)
                ),
                visual=visual,
                authorization_id=f"{workspace}:{getattr(ctx, 'role', '-') or '-'}",
                decision_id=str(getattr(task, "decision_id", "") or ""),
                active_routes_only=master_v2_enabled(workspace),
                external_v3_factory=(
                    external_v3_factory if master_v2_enabled(workspace) else None
                ),
                specialist_model=specialist_model,
                excluded_specialists=frozenset({"hermes"}),
            )
        except Exception as exc:
            log.exception("[%s] 전문가 호출 실패: %s", workspace, exc)
            return specialist_router.SpecialistOutcome(
                specialist_router.UNAVAILABLE, error_code="hook-error"
            )
        # Keep the router's precise "no specialist" outcome.  AnswerEngine
        # allows the shared bot to answer from its ACL-filtered evidence when a
        # capable specialist is absent.  Transport, registry and source-policy
        # failures retain their failure codes and do not take that fallback.
        log.info("[%s] %s", workspace, outcome.log_line())
        return outcome

    return hook


def _require_distinct_runtime_tokens(
    configs: list[WorkspaceConfig],
    *,
    bot_token: str,
    app_token: str,
    bot: str = "VIPBot",
) -> None:
    """Refuse a second Socket Mode session for credentials already in use.

    ``configs`` is every connection this process will open before this one —
    TYBot first, then VIPBot, then shared-runtime profile bots (B-105 P0-2).
    """
    if any(
        bot_token == config.bot_token or app_token == config.app_token
        for config in configs
    ):
        raise ConfigError(
            f"{bot} Slack credentials duplicate a connection already in this runtime"
        )


def _vip_runtime_credentials(
    configs: list[WorkspaceConfig],
    *,
    allowed_workspaces: set[str] | None = None,
) -> list[tuple[str, str, str]]:
    """Load each verified VIPBot connection without coupling their failures."""
    from ..console.bot_identity import runtime_tokens, runtime_workspaces

    try:
        workspaces = runtime_workspaces("vipbot")
    except Exception as exc:
        log.error("VIPBot connection discovery failed err=%s", type(exc).__name__)
        return []

    loaded: list[tuple[str, str, str]] = []
    seen_bot_tokens: set[str] = set()
    seen_app_tokens: set[str] = set()
    for workspace in workspaces:
        if allowed_workspaces is not None and workspace not in allowed_workspaces:
            log.error(
                "VIPBot connection ignored for unmanaged workspace ws=%s", workspace
            )
            continue
        try:
            bot_token, app_token = runtime_tokens(workspace, "vipbot")
            _require_distinct_runtime_tokens(
                configs, bot_token=bot_token, app_token=app_token
            )
        except Exception as exc:
            log.error(
                "VIPBot connection unavailable ws=%s err=%s",
                workspace,
                type(exc).__name__,
            )
            continue
        if bot_token in seen_bot_tokens or app_token in seen_app_tokens:
            log.error("VIPBot duplicate credentials ignored ws=%s", workspace)
            continue
        seen_bot_tokens.add(bot_token)
        seen_app_tokens.add(app_token)
        loaded.append((workspace, bot_token, app_token))
    return loaded


_external_v3_tool_server = None


def _start_external_v3(configs):
    """Start the external-specialist bridge only for rollout workspaces."""
    from ..specialist_v3_endpoints import EndpointPolicy

    endpoints = EndpointPolicy.from_env()
    enabled = {cfg.key for cfg in configs if master_v2_enabled(cfg.key)}
    if not enabled:
        return None
    credential_dir = os.getenv("TYBOT_SPECIALIST_V3_HMAC_DIR", "").strip()
    if not credential_dir:
        raise RuntimeError(
            "TYBOT_MASTER_V2_WORKSPACES is enabled but "
            "TYBOT_SPECIALIST_V3_HMAC_DIR is missing"
        )

    from ..specialist_http import UnixSocketTransport
    from ..specialist_v3_broker import ToolSessionRegistry
    from ..specialist_v3_client import ExternalV3Adapter
    from ..specialist_v3_secrets import CredentialStore
    from ..specialist_v3_tool_server import ToolServer

    registry = ToolSessionRegistry()
    credentials = CredentialStore(credential_dir)
    server = ToolServer(registry)
    server.start()
    global _external_v3_tool_server
    _external_v3_tool_server = server

    def factory(chosen, *, workspace, authorization_id, toolbox, model=""):
        endpoint = endpoints.for_request(chosen.key, workspace)
        identity, secret = credentials.get(chosen.key, endpoint.credential_workspace)
        server.register_credential(identity, secret)
        return ExternalV3Adapter(
            chosen.key,
            workspace=workspace,
            authorization_id=authorization_id,
            toolbox=toolbox,
            secret=secret,
            credential_id=identity,
            registry=registry,
            transport=UnixSocketTransport(endpoint.socket),
            model=model,
        )

    log.info(
        "외부 전문봇 v3 브리지 시작 workspaces=%s shared_hermes=%s",
        ",".join(sorted(enabled)),
        ",".join(sorted(endpoints.shared_workspaces)) or "-",
    )
    return factory


def build_bots() -> list[WorkspaceBot]:
    """설정을 읽어 워크스페이스별 봇을 만든다. 공유 자원은 한 번만 생성한다."""
    from ..answer_quota import AnswerQuota
    from ..bot_profile_store import load as load_bot_profile
    from ..gateway.budget import WorkspaceLimits
    from ..gateway.router import Router

    configs = load_workspaces()
    external_v3_factory = _start_external_v3(configs)
    # B-105 2단계: 콘솔에서 적용한 판을 기동 때 한 번 읽는다. 못 읽으면 기본 profile.
    tybot_profile = load_bot_profile("tybot").profile
    archive_dir = os.getenv("ARCHIVE_DIR", "./archive")
    qa_log = QALog(
        os.getenv("QA_LOG_DIR", "./qa-log"), write_md=_truthy(os.getenv("QA_LOG_MD", "1"))
    )
    problems = check_paths(archive_dir, str(qa_log.root))
    enforce_archive_writable(problems)

    store = ArchiveStore(archive_dir)
    # 대화형 지출을 예산 원장 `interactive` 풀에 적는다(B-107). DB 가 없으면 적지 않는다.
    spend_recorder = None
    if db_available():
        from ..budget_ledger import SpendRecorder

        spend_recorder = SpendRecorder(db_connect).start()
    router = Router.from_default_registry(
        on_spend=spend_recorder,
        daily_limit_usd=float(os.getenv("DAILY_COST_LIMIT_USD", "50")),
        default_model=os.getenv("DEFAULT_MODEL", "claude-sonnet-5"),
        # 재시작해도 당일 누적이 유지되어야 상한이 실제로 상한 역할을 한다.
        cost_state_path=cost_state_path(str(qa_log.root)),
        # 워크스페이스별 상한. **콘솔에서 바꾸면 재시작 없이 먹어야 한다** —
        # 안 그러면 사람은 화면에서 올린 숫자가 먹었다고 믿고 계속 막힌다.
        workspace_limits=WorkspaceLimits(),
    )
    # 실시간 조회는 워크스페이스별 클라이언트가 필요한데 엔진은 전체에 하나다.
    # 등록부를 먼저 만들고 봇이 생긴 뒤 채운다 — 훅이 만들어질 때는 아직 봇이 없다.
    live_bots: dict[str, WorkspaceBot] = {}

    def live_fetch(workspace: str, channel_id: str, limit: int) -> list[dict]:
        bot = live_bots.get(workspace)
        return bot.recent_messages(channel_id, limit) if bot else []

    def live_reader(ctx, limit: int):
        """채널 질문의 실시간 후보(B-108). 권한·봇 발언 제외는 `live_channel_messages` 가 한다."""
        from ..specialist_tools import live_channel_messages

        bound = _bind_request_live_fetch(ctx, live_fetch)
        return live_channel_messages(
            store, ctx, bound, ctx.channel_id or ctx.channel, limit
        )

    engine = AnswerEngine(
        store, router,
        live_reader=live_reader,
        specialist=specialist_hook(
            router,
            store=store,
            live_fetch=live_fetch,
            external_v3_factory=external_v3_factory,
            # 남은 전문 기능(법률·세무 등)에 쓰는 TYBot 모델.
            specialist_model=TYBOT_SPECIALIST_MODEL,
            internal_document_answers=tybot_profile.summary_engine == "internal",
        ),
        allow_master_business_answers=lambda ctx: (
            tybot_profile.summary_engine == "internal" or master_v2_enabled(ctx.workspace)
        ),
        # B-93: 근거 폭. 문서당 상한·검색어 정리·근거 40줄. 보이는 범위가 작으면 전수 탐색.
        max_hits=BOT_MAX_HITS,
        per_document_hits=BOT_PER_DOCUMENT_HITS,
        exhaustive_max_lines=exhaustive_max_lines(),
        focus_terms=True,
        # B-106: 요약 경로·모델은 봇 profile 이 정한다.
        summary_engine=tybot_profile.summary_engine,
        summary_model=tybot_profile.summary_model,
        business_code=BusinessDispatcher(),  # B-114 콘솔에서 TYBot 에 연결한 승인된 업무 코드
    )
    answer_quota = AnswerQuota.from_env()

    # 상태 트리가 다른 워크스페이스 이름을 표시하려면 키만으로는 부족하다.
    # 각 봇은 자기 cfg 만 알기 때문에 여기서 지도를 만들어 넘긴다.
    labels = {c.key: c.label for c in configs}

    bots = []
    for cfg in configs:
        bot = WorkspaceBot(
            cfg,
            store=store,
            engine=engine,
            qa_log=qa_log,
            archive_dir=archive_dir,
            answer_quota=answer_quota,
        )
        bot.path_problems = problems
        bot.workspace_labels = labels
        live_bots[cfg.key] = bot
        bots.append(bot)

    from ..bot_profile_hooks import question_transform as profile_question_transform
    from ..console.workspace_store import list_workspaces
    from ..vip_profile import load_profile
    from ..vip_workspace import build_engine as build_vip_engine
    from ..vip_workspace import context_resolver

    managed_labels = dict(labels)
    try:
        managed_labels.update(
            {
                str(row["key"]): str(row.get("label") or row["key"])
                for row in list_workspaces()
                if row.get("state") != "disabled"
            }
        )
    except Exception as exc:
        log.warning(
            "VIPBot workspace labels unavailable; active runtime labels only err=%s",
            type(exc).__name__,
        )
    vip_connections = _vip_runtime_credentials(
        configs, allowed_workspaces=set(managed_labels)
    )
    # 이 프로세스가 열 Slack 연결. 뒤에 붙는 봇은 앞의 것과 같은 토큰을 쓸 수 없다.
    taken: list[WorkspaceConfig] = list(configs)
    if vip_connections:
        vip_bot_profile = load_bot_profile("vipbot").profile
        vip_profile = load_profile()
        vip_qa_log = QALog(
            os.getenv("VIPBOT_QA_LOG_DIR", "/var/lib/tybot-vipbot/qa"),
            write_md=_truthy(os.getenv("QA_LOG_MD", "1")),
        )
        vip_engine = build_vip_engine(
            store=store,
            profile=vip_profile,
            workspace_labels=managed_labels,
            summary_engine=vip_bot_profile.summary_engine,
            summary_model=vip_bot_profile.summary_model,
            on_spend=spend_recorder,
            specialist_factory=lambda vip_router: specialist_hook(
                vip_router,
                store=store,
                live_fetch=live_fetch,
                external_v3_factory=external_v3_factory,
                # 남은 전문 기능(법률·세무 등)에 쓰는 VIPBot 모델.
                specialist_model=VIP_SPECIALIST_MODEL,
                internal_document_answers=vip_bot_profile.summary_engine == "internal",
            ),
        )
        for vip_workspace, vip_bot_token, vip_app_token in vip_connections:
            vip_cfg = WorkspaceConfig(
                key=vip_workspace,
                label=f"{managed_labels[vip_workspace]} VIPBot",
                bot_token=vip_bot_token,
                app_token=vip_app_token,
            )
            # B-105: 봇마다 다른 것은 선언형 profile 이 정한다. 같은 런타임·같은 엔진 코드.
            vip_bot = WorkspaceBot(
                vip_cfg,
                store=store,
                engine=vip_engine,
                qa_log=vip_qa_log,
                archive_dir=archive_dir,
                request_context_resolver=context_resolver(vip_workspace),
                question_transform=profile_question_transform(vip_bot_profile),
                answer_quota=answer_quota,
                **vip_bot_profile.workspace_bot_options(),
            )
            vip_bot.path_problems = problems
            vip_bot.workspace_labels = managed_labels
            bots.append(vip_bot)
            taken.append(vip_cfg)

    # B-105 P0-2: 기본 profile 이 없는 새 봇. 적용된 DB 판으로만 존재하고, 같은 프로세스·
    # 같은 저장소·같은 gateway 비용 장부·같은 권한 판정기 위에 선다. 한 봇이 실패하면 그 봇만
    # 빠지고 사유는 `bot_profile_runtime` 에 남는다.
    from ..profile_bots import build_profile_bots
    from ..profile_bots import qa_log_dir as profile_qa_log_dir

    def profile_specialist(bot_router, model: str):
        return specialist_hook(
            bot_router,
            store=store,
            live_fetch=live_fetch,
            external_v3_factory=external_v3_factory,
            specialist_model=model,
            internal_document_answers=True,
        )

    for result in build_profile_bots(
        taken=taken,
        tybot_configs={cfg.key: cfg for cfg in configs},
        labels=managed_labels,
        store=store,
        router=router,
        make_bot=WorkspaceBot,
        make_engine=AnswerEngine,
        make_qa_log=lambda key: QALog(
            profile_qa_log_dir(qa_log.root, key),
            write_md=_truthy(os.getenv("QA_LOG_MD", "1")),
        ),
        specialist_factory=profile_specialist,
        distinct=_require_distinct_runtime_tokens,
        archive_dir=archive_dir,
        answer_quota=answer_quota,
        live_reader=live_reader,
        path_problems=problems,
    ):
        bots.extend(result.bots)
    return bots


def _record_bot_runtime_result(bot: WorkspaceBot, error: str | None) -> None:
    """Publish status only for the bot that owns the workspace runtime row."""
    if not getattr(bot, "operational_owner", True) or not os.getenv("DATABASE_URL"):
        return
    with contextlib.suppress(Exception):
        from ..console.workspace_store import record_runtime_result

        record_runtime_result(bot.workspace, error)


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    # systemd EnvironmentFile 과 파싱 규칙이 어긋나는 문제를 피하려고 직접 읽는다.
    from ..envfile import load_env_file

    log.info("환경설정 출처: %s", load_env_file())
    # B-99 2단계: Master 의 DM 인계 거울은 은퇴했다. 값이 남아 있으면 아직 동작한다고
    # 믿게 되므로 한 줄 남긴다.
    if os.getenv("ARCHIVER_DM_MIRROR_ENABLED", "").strip():
        log.warning("retired setting ignored (B-99 stage 2): ARCHIVER_DM_MIRROR_ENABLED")

    # 봇이 두 곳에서 뜨면 같은 질문에 두 번 답하고 LLM 비용이 두 배가 된다.
    # Slack 에 연결하기 **전에** 막는다 — 연결한 뒤에 알면 이미 중복 응답이 나간다.
    lock = instance_lock("bot")
    try:
        lock.acquire()
    except AlreadyRunning as e:
        log.error(
            "봇이 이미 실행 중입니다. 이 프로세스는 종료합니다. %s "
            "이미 뜬 프로세스를 끄려면: systemctl stop tybot",
            e,
        )
        return 1
    except LockUnavailable as e:
        log.error("단일 실행 락을 만들 수 없어 기동을 멈춥니다 — %s", e)
        return 1

    bots: list[WorkspaceBot] = []
    stop = threading.Event()
    _install_stop_signal(stop)
    try:
        bots = build_bots()
        connected: list[WorkspaceBot] = []
        for bot in bots:
            try:
                bot.connect()
            except Exception as exc:
                log.exception(
                    "워크스페이스 연결 실패 — %s만 제외하고 나머지는 계속 기동합니다",
                    bot.workspace,
                )
                _record_bot_runtime_result(bot, str(exc))
                continue
            connected.append(bot)
            _record_bot_runtime_result(bot, None)
        if not connected:
            log.error("연결에 성공한 워크스페이스가 없어 기동을 중단합니다")
            return 1
        bots = connected
        log.info("기동 완료 — 워크스페이스 %d개: %s", len(bots), [b.workspace for b in bots])

        # 연결은 백그라운드 스레드가 유지한다. 메인 스레드는 종료 신호를 기다리면서
        # 주기적으로 상태 파일을 갱신한다. 갱신이 멈추면 콘솔이 '상태 모름'으로 표시하므로,
        # 봇이 죽었는데 화면만 멀쩡해 보이는 상황이 생기지 않는다.
        while not stop.wait(HEARTBEAT_SECONDS):
            restart = consume_restart_request()
            if restart is not None:
                log.warning(
                    "환경변수 설정 변경으로 봇을 재시작합니다 — actor=%s changed=%s",
                    restart.get("actor", "-"),
                    restart.get("changed", []),
                )
                break
            for bot in bots:
                bot.publish_status(connected=True)
        if stop.is_set():
            log.warning("종료 신호를 받았습니다 — 진행 중인 요청의 안내를 정리하고 멈춥니다")
    finally:
        _interrupt_in_flight()
        for bot in bots:
            bot.close()
        lock.release()
    return 0


def _install_stop_signal(stop: threading.Event) -> None:
    """systemd 의 SIGTERM 을 정상 종료로 바꾼다(2026-12-01).

    기본 동작은 즉시 죽는 것이라 ``finally`` 도 돌지 않았다 — 배포 재시작마다 처리 중이던
    요청의 「시간이 더 걸릴 수 있습니다」 안내가 영원히 남았다. 신호는 메인 스레드에서만
    걸 수 있으므로 거기서 실패하면(시험 등) 조용히 넘어간다.
    """
    import signal

    with contextlib.suppress(ValueError):
        signal.signal(signal.SIGTERM, lambda *_: stop.set())


def _interrupt_in_flight() -> None:
    """처리 중이던 요청의 진행 안내를 「중단되었습니다. 다시 질문해 주세요」 로 바꾼다."""
    from .progress import interrupt_all

    try:
        count = interrupt_all()
    except Exception:
        log.warning("진행 중 요청 정리 실패", exc_info=True)
        return
    if count:
        log.warning("재시작으로 중단된 요청 %d건에 안내를 남겼습니다", count)


if __name__ == "__main__":
    _code = main()
    # 안내 정리·락 해제는 main 의 finally 가 끝냈다. 처리 중이던 작업 스레드(LLM 호출 등)를
    # 기다리면 systemd 가 강제 종료할 때까지(기본 90초) 재시작이 늦어진다 — 바로 나간다.
    logging.shutdown()
    os._exit(_code)
