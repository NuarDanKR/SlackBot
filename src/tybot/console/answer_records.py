"""콘솔 질문·답변 원본 조회.

QA 기록은 감사 자료이며 아카이브가 아니다. 이 모듈은 읽기만 하고, 여기서 읽은 봇 답변을
`ArchiveStore`나 다음 답변의 근거로 넘기는 API를 만들지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from ..answer_status import answer_failed, failure_code
from ..feedback import event_id
from . import health, reader
from .auth import ConsoleUser

logger = logging.getLogger("tybot.console.answer_records")


@dataclass(frozen=True)
class ReviewScope:
    own_users: frozenset[tuple[str, str]] = frozenset()
    review_channels: frozenset[tuple[str, str]] = frozenset()


def review_scope(email: str) -> ReviewScope:
    """콘솔 이메일을 Slack 본인 ID와 담당 검토 채널로 바꾼다.

    매핑을 확인할 수 없으면 빈 범위를 돌려준다. 이름이나 워크스페이스 담당 권한만 보고
    질문 본문을 열어 주지 않는다.
    """
    url = os.getenv("DATABASE_URL", "").strip()
    if not url or not email:
        return ReviewScope()
    try:
        import psycopg

        with psycopg.connect(url) as conn, conn.cursor() as cur:
            cur.execute(
                """
                select distinct i.workspace, i.slack_user
                  from user_identity i
                  join employee e on e.emp_no = i.emp_no and e.active
                 where lower(btrim(e.email)) = lower(btrim(%s))
                """,
                (email,),
            )
            own = frozenset((str(row[0]), str(row[1])) for row in cur.fetchall())
            if not own:
                return ReviewScope()
            cur.execute(
                """
                select distinct cr.workspace, cr.channel_id
                  from channel_reviewer cr
                  join user_identity i
                    on i.workspace = cr.workspace
                   and i.slack_user = cr.reviewer_user
                  join employee e on e.emp_no = i.emp_no and e.active
                 where cr.enabled
                   and lower(btrim(e.email)) = lower(btrim(%s))
                """,
                (email,),
            )
            channels = frozenset((str(row[0]), str(row[1])) for row in cur.fetchall())
            return ReviewScope(own_users=own, review_channels=channels)
    except Exception as exc:  # noqa: BLE001 - 조회 실패 시 권한을 넓히면 안 된다
        logger.warning("검토자 질문 범위를 확인하지 못했습니다: %s", exc)
        return ReviewScope()


def record_key(row: dict) -> str:
    existing = str(row.get("record_id") or "").strip().lower()
    if existing and all(char in "0123456789abcdef" for char in existing):
        return existing
    identity = "\0".join(
        str(row.get(key) or "")
        for key in ("ts", "workspace", "channel_id", "user", "request_ts")
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


#: 어느 봇의 감사기록에서 읽었는지 붙여 두는 키. 파일에는 없다 — 폴더가 곧 봇이다.
BOT_KEY = "_answer_bot"


def _record_dirs() -> list[tuple[str, Path]]:
    """(봇, 폴더). VIPBot 폴더가 TYBot 폴더와 같게 잘못 설정돼도 두 번 읽지 않는다."""
    ty = reader.qa_log_dir()
    vip = reader.vip_qa_log_dir()
    dirs = [("tybot", ty)]
    try:
        same = vip.resolve() == ty.resolve()
    except OSError:
        same = False
    if not same:
        dirs.append(("vipbot", vip))
    return dirs


def _all_records() -> list[dict]:
    """TYBot·VIPBot 감사기록 전부. 각 줄에 답변한 봇(`BOT_KEY`)을 붙인다."""
    rows: list[dict] = []
    for bot, directory in _record_dirs():
        for path in sorted(directory.glob("qa-*.jsonl")):
            try:
                with path.open(encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            item = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(item, dict):
                            item[BOT_KEY] = bot
                            rows.append(item)
            except OSError as exc:
                logger.warning("질문·답변 기록을 읽지 못했습니다 (%s): %s", path, exc)
    rows.sort(key=lambda row: str(row.get("ts") or ""))
    return rows


def answer_bot(row: dict) -> str:
    return str(row.get(BOT_KEY) or "tybot")


def search_path(row: dict) -> list[str]:
    """이 질문이 근거를 찾은 경로(B-93). 검색 순서대로의 코드 목록이다.

    값은 `exhaustive|index|scan_no_index|scan_index_empty` 같은 코드뿐이라 본문이 가려진
    VIP 기록에서도 그대로 보여 준다. 이 칸이 생기기 전의 옛 기록과 손으로 고친 줄은
    빈 목록이다 — 화면은 그것을 「기록 없음」 으로 말한다.
    """
    value = row.get("search_path")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item][:16]


def search_stats(row: dict) -> list[dict[str, int]]:
    """검색마다의 `{"visibleLines": 볼 수 있던 줄 수, "ms": 검색 시간}`(B-93).

    `search_path` 와 **같은 순서**라 화면이 인덱스로 짝짓는다. 그래서 항목을 하나라도
    못 믿으면 일부만 남기지 않고 통째로 빈 목록으로 돌려준다(짝이 어긋난 숫자는 거짓이다).
    칸이 생기기 전의 옛 기록도 빈 목록이다. 숫자뿐이라 본문이 가려진 기록에도 보인다.
    """
    value = row.get("search_stats")
    if not isinstance(value, list):
        return []
    out: list[dict[str, int]] = []
    for item in value[:16]:
        if not isinstance(item, dict):
            return []
        lines, ms = item.get("visible_lines"), item.get("ms")
        # bool 은 int 의 하위형이라 따로 막는다(True 가 1줄로 읽히는 것을 방지).
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in (lines, ms)):
            return []
        out.append({"visibleLines": lines, "ms": ms})
    return out


#: 요약 기간 스캔 한 번의 숫자 키(`archive.store.SUMMARY_STAT_KEYS` 와 같다).
_SUMMARY_KEYS = (
    "visible_lines", "window_lines", "used_lines", "channels", "capped_channels", "ms",
)
_SUMMARY_CAMEL = {
    "visible_lines": "visibleLines", "window_lines": "windowLines", "used_lines": "usedLines",
    "channels": "channels", "capped_channels": "cappedChannels", "ms": "ms",
}


def summary_stats(row: dict) -> list[dict[str, int]]:
    """요약 질문의 기간 스캔 숫자(B-93) — 읽은 줄 → 기간 안 줄 → 쓴 줄, 잘린 채널 수, 시간.

    키가 하나라도 없거나 음수·정수가 아니면 **통째로 빈 목록**이다(일부만 남기면 줄이 어디서
    잘렸는지 읽는 사람이 틀리게 읽는다). 칸이 생기기 전의 옛 기록·요약이 아닌 질문도 빈 목록이다.
    숫자뿐이라 본문이 가려진 기록에도 보인다.
    """
    value = row.get("summary_stats")
    if not isinstance(value, list):
        return []
    out: list[dict[str, int]] = []
    for item in value[:16]:
        if not isinstance(item, dict):
            return []
        numbers = [item.get(key) for key in _SUMMARY_KEYS]
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in numbers):
            return []
        out.append({_SUMMARY_CAMEL[key]: n for key, n in zip(_SUMMARY_KEYS, numbers, strict=True)})
    return out


#: 근거 lane 숫자(B-111)에서 보여 주는 낱말 값. 그 밖의 문자열은 버린다.
_LANE_WORDS = frozenset(
    {
        "attachment",
        "chat",
        "balanced",
        # 어느 답변 경로가 lane 을 거쳤나(`evidence_lanes.PATHS`).
        "answer",
        "advise",
        "summarize",
        "followup",
        "scoped",
        # B-112 production semantic retrieval (metadata only).
        "ok", "disabled", "limited", "unavailable", "empty",
    }
)


#: 분해기 문맥 종류(운영 사례 A). 이 밖의 값은 버린다.
_CONTEXT_SCOPES = frozenset({"thread", "dm", "channel"})
_PRIOR_OUTCOMES = frozenset({"answered", "answered_partial", "clarify", "no_hits", "error"})


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def context_fields(row: dict) -> dict:
    """분해기에 준 문맥의 종류·크기(운영 사례 A). 고정 낱말과 정수뿐 — 질문 본문은 없다."""
    scope = str(row.get("context_scope") or "")
    raw = row.get("prior_outcome_counts")
    counts = (
        {
            key: _count(value)
            for key, value in raw.items()
            if key in _PRIOR_OUTCOMES and _count(value)
        }
        if isinstance(raw, dict)
        else {}
    )
    return {
        "contextScope": scope if scope in _CONTEXT_SCOPES else "",
        "channelContextTurns": _count(row.get("channel_context_turns")),
        "retriedPriorQuestions": _count(row.get("retried_prior_questions")),
        "priorOutcomeCounts": counts,
    }


def lane_stats(row: dict) -> list[dict]:
    """근거 lane 숫자(B-111) — 후보·선택·색인 누락 보완·구조 구간·거른 이유·ms.

    정수(0 이상)와 고정 낱말(`priority`)과 이유별 정수 사전만 남긴다. 그 밖의 값은 버린다 —
    숫자뿐이라 본문이 가려진 VIP 기록에서도 보여 준다. 칸이 없는 옛 기록은 빈 목록이다.
    """
    value = row.get("lane_stats")
    if not isinstance(value, list):
        return []
    out: list[dict] = []
    for item in value[:8]:
        if not isinstance(item, dict):
            continue
        clean: dict = {}
        for key, raw in item.items():
            if not isinstance(key, str):
                continue
            if isinstance(raw, bool):
                continue
            number = isinstance(raw, int) and raw >= 0
            if number or (isinstance(raw, str) and raw in _LANE_WORDS):
                clean[key] = raw
            elif key == "fileTrace" and isinstance(raw, dict):
                clean[key] = _file_trace(raw)
            elif isinstance(raw, dict):
                reasons = {
                    str(code): count
                    for code, count in raw.items()
                    if isinstance(code, str)
                    and code.replace("_", "").isalnum()
                    and isinstance(count, int)
                    and not isinstance(count, bool)
                    and count >= 0
                }
                clean[key] = reasons
        out.append(clean)
    return out


_FILE_ID = re.compile(r"F[A-Z0-9]{2,}")
_TRACE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _file_trace(raw: dict) -> dict:
    """`fileTrace`(B-113 3-3) — 파일 ID 와 고정 코드만 남긴다. 이름·본문 모양의 값은 버린다."""
    out: dict = {}
    for name in ("candidates", "input", "sources", "unverified"):
        values = raw.get(name)
        out[name] = [
            v for v in (values if isinstance(values, list) else [])[:50]
            if isinstance(v, str) and _FILE_ID.fullmatch(v)
        ]
    rows = raw.get("excluded")
    out["excluded"] = [
        {"fileId": r["fileId"], "code": r["code"]}
        for r in (rows if isinstance(rows, list) else [])[:50]
        if isinstance(r, dict)
        and isinstance(r.get("fileId"), str) and _FILE_ID.fullmatch(r["fileId"])
        and isinstance(r.get("code"), str) and _TRACE_CODE.fullmatch(r["code"])
    ]
    return out


#: 본문을 가린 VIP 기록에서도 보여 주는 작업 기록 키 — 처리 경로만, 내용은 없다.
_TRACE_KEYS = (
    "task_index", "task_kind", "required_capability", "routing_confidence",
    "final_responder", "attempted_specialists", "result", "error_code",
)


def body_visible(row: dict, user: ConsoleUser) -> bool:
    """질문·답변 본문을 보여 줘도 되는가.

    VIPBot(경영진) 질문 본문은 **콘솔 관리자와 질문한 본인**만 본다. 검토자 등 그 밖의
    계정은 시각·모델·결과·근거 건수 같은 처리 기록만 본다. 관리자도 담당 워크스페이스
    밖의 기록은 애초에 열 수 없다(`find_visible`). 열람은 감사기록에 남는다.
    (2026-11-18 「본인만」 → 2026-11-19 「관리자 + 본인」, 오너 결정)

    본인 확인은 회사 이메일 → 사번 → Slack ID 매핑으로만 한다 — 확인이 안 되면 가린다.
    """
    if answer_bot(row) != "vipbot" or user.is_admin:
        return True
    own = review_scope(user.email).own_users
    return (str(row.get("workspace") or ""), str(row.get("user") or "")) in own


def _visible(row: dict, user: ConsoleUser, scope: ReviewScope) -> bool:
    workspace = str(row.get("workspace") or "")
    if user.is_admin:
        return user.may_see(workspace)
    slack_user = str(row.get("user") or "")
    channel_id = str(row.get("channel_id") or "")
    return (workspace, slack_user) in scope.own_users or (
        bool(channel_id) and (workspace, channel_id) in scope.review_channels
    )


def visible_records(
    user: ConsoleUser,
    *,
    start: date,
    end: date,
    workspace: str = "",
    result: str = "",
    asker: str = "",
    bot: str = "",
) -> tuple[list[dict], ReviewScope]:
    scope = ReviewScope() if user.is_admin else review_scope(user.email)
    rows = [
        row
        for row in _all_records()
        if start.isoformat() <= str(row.get("ts") or "")[:10] <= end.isoformat()
        and _visible(row, user, scope)
    ]
    if workspace:
        rows = [row for row in rows if str(row.get("workspace") or "") == workspace]
    if bot:
        rows = [row for row in rows if answer_bot(row) == bot]
    if result == "slow":
        rows = [row for row in rows if int(row.get("elapsed_ms") or 0) > health.SLOW_MS]
    elif result == "error":
        rows = [row for row in rows if answer_result(row) == "failed"]
    elif result == "answered":
        rows = [row for row in rows if answer_result(row) == "answered"]
    elif result and result != "feedback":
        rows = [
            row
            for row in rows
            if str(row.get("reason") or "") == result
            or str(row.get("intent_kind") or "") == result
        ]
    if asker:
        needle = asker.casefold()
        rows = [
            row
            for row in rows
            if needle in str(row.get("user_name") or row.get("user") or "").casefold()
        ]
    rows.sort(key=lambda row: str(row.get("ts") or ""), reverse=True)
    return rows, scope


# 근거가 0건이지만 **자료 문제가 아닌** 사유. 운영자가 할 일이 전혀 다르다 —
# 자료를 찾으러 가는 것이 아니라 연결·권한을 본다. `no_hits` 로 접으면 그 구분이
# 화면에서 사라지고, 연결 장애가 「아카이브에 자료가 없다」 로 몇 주씩 남는다.
NOT_A_DATA_PROBLEM = {"permission_unverified"}


def answer_result(row: dict) -> str:
    """Separate successful Slack delivery from successful answer generation."""
    if answer_failed(row):
        return "failed"
    return "needs_review" if quality_reasons(row, include_failure=False) else "answered"


def quality_reasons(row: dict, *, include_failure: bool = True) -> list[str]:
    reasons: list[str] = []
    if include_failure and answer_result(row) == "failed":
        reasons.append("answer_failed")
    if str(row.get("error") or "").strip():
        reasons.append("error")
    reason = str(row.get("reason") or "")
    if reason in NOT_A_DATA_PROBLEM:
        reasons.append(reason)
    elif int(row.get("hits") or 0) == 0:
        reasons.append("no_hits")
    specialist_error = str(row.get("specialist_error_code") or "").strip()
    responder = str(row.get("final_responder") or "").strip()
    if specialist_error and responder not in {"", "none"}:
        reasons.append("specialist_fallback")
    if int(row.get("elapsed_ms") or 0) > health.SLOW_MS:
        reasons.append("slow")
    return reasons


def feedback_rows(days: int = 366) -> list[dict]:
    return health._read_feedback(days, None)


def summaries(rows: list[dict], feedback: list[dict]) -> list[dict]:
    feedback_ids = {
        str(item.get("qa_record_id") or "")
        for item in feedback
        if item.get("action") in {"added", "submitted"}
    }
    return [
        {
            "recordKey": record_key(row),
            "bot": answer_bot(row),
            "at": str(row.get("ts") or ""),
            "workspace": str(row.get("workspace") or ""),
            "channel": str(row.get("channel") or row.get("channel_id") or ""),
            "asker": str(row.get("user_name") or row.get("user") or "unknown"),
            "intent": str(row.get("intent_kind") or ""),
            "source": str(row.get("intent_source") or ""),
            "reason": str(row.get("reason") or ""),
            "coverage": str(row.get("coverage") or ""),
            "hits": int(row.get("hits") or 0),
            "model": str(row.get("model") or "-"),
            "costUsd": float(row.get("cost_usd") or 0),
            "ms": int(row.get("elapsed_ms") or 0),
            "qualityReasons": quality_reasons(row),
            "resultStatus": answer_result(row),
            "failureCode": failure_code(row),
            "hasFeedback": str(row.get("record_id") or "") in feedback_ids,
        }
        for row in rows
    ]


def summary(rows: list[dict]) -> dict:
    count = len(rows)
    grounded = sum(
        1
        for row in rows
        if int(row.get("hits") or 0) > 0 and not answer_failed(row)
    )
    return {
        "questions": count,
        "grounded": grounded,
        "noHits": sum(1 for row in rows if int(row.get("hits") or 0) == 0),
        # 확인한 부분만 답하고 나머지는 「원문에서 확인되지 않음」 으로 밝힌 답(B-108).
        # 기록이 이 칸을 남기기 전의 행은 세지 않는다(빈 값).
        "partial": sum(1 for row in rows if row.get("coverage") == "partial"),
        "groundedRate": grounded / count if count else None,
        "errors": sum(1 for row in rows if answer_failed(row)),
        "slowAnswers": sum(
            1 for row in rows if int(row.get("elapsed_ms") or 0) > health.SLOW_MS
        ),
        "spentUsd": round(sum(float(row.get("cost_usd") or 0) for row in rows), 6),
    }


def find_visible(user: ConsoleUser, key: str) -> tuple[dict | None, ReviewScope]:
    scope = ReviewScope() if user.is_admin else review_scope(user.email)
    for row in _all_records():
        if record_key(row) == key and _visible(row, user, scope):
            return row, scope
    return None, scope


def detail(row: dict, feedback: list[dict], *, show_body: bool = True) -> dict:
    raw_id = str(row.get("record_id") or "")
    events = [item for item in feedback if str(item.get("qa_record_id") or "") == raw_id]
    resolved = {
        str(item.get("target") or ""): item
        for item in feedback
        if item.get("action") == "resolved" and item.get("target")
    }
    visible_feedback = []
    for item in events:
        if item.get("action") not in {"added", "submitted"}:
            continue
        eid = event_id(item)
        done = resolved.get(eid)
        visible_feedback.append(
            {
                "id": eid,
                "at": str(item.get("at") or ""),
                "actor": str(item.get("actor") or ""),
                "kind": str(item.get("kind") or ""),
                "text": str(item.get("text") or ""),
                "handled": done is not None,
                "handledBy": str((done or {}).get("actor") or ""),
                "handledNote": str((done or {}).get("text") or ""),
            }
        )
    out = {
        "recordKey": record_key(row),
        "bot": answer_bot(row),
        "at": str(row.get("ts") or ""),
        "workspace": str(row.get("workspace") or ""),
        "channel": str(row.get("channel") or ""),
        "channelId": str(row.get("channel_id") or ""),
        "userId": str(row.get("user") or ""),
        "asker": str(row.get("user_name") or row.get("user") or "unknown"),
        "question": str(row.get("question") or ""),
        "answer": str(row.get("answer") or ""),
        "intent": str(row.get("intent_kind") or ""),
        "source": str(row.get("intent_source") or ""),
        "reason": str(row.get("reason") or ""),
        "coverage": str(row.get("coverage") or ""),
        "scope": str(row.get("scope") or ""),
        "hits": int(row.get("hits") or 0),
        "searchPath": search_path(row),
        "searchStats": search_stats(row),
        "summaryStats": summary_stats(row),
        "laneStats": lane_stats(row),
        **context_fields(row),
        "citations": list(row.get("citations") or []),
        "model": str(row.get("model") or "-"),
        "costUsd": float(row.get("cost_usd") or 0),
        "ms": int(row.get("elapsed_ms") or 0),
        "error": str(row.get("error") or ""),
        "requestTs": str(row.get("request_ts") or ""),
        "responseTs": str(row.get("response_ts") or ""),
        "decisionId": str(row.get("decision_id") or ""),
        "plannerModel": str(row.get("planner_model") or ""),
        "taskTraces": list(row.get("task_traces") or []),
        "qualityReasons": quality_reasons(row),
        "resultStatus": answer_result(row),
        "failureCode": failure_code(row),
        "finalResponder": str(row.get("final_responder") or ""),
        "specialistErrorCode": str(row.get("specialist_error_code") or ""),
        "feedback": visible_feedback,
    }
    out["bodyHidden"] = not show_body
    if not show_body:
        out.update(
            question="", answer="", citations=[],
            taskTraces=[{key: trace.get(key) for key in _TRACE_KEYS if key in trace}
                        for trace in out["taskTraces"] if isinstance(trace, dict)],
            feedback=[{**item, "text": "", "handledNote": ""} for item in out["feedback"]],
        )
    return out


#: 봇 분류 상태에서 전문 봇 없이 답한 질문의 결과 값.
DIRECT_RESULT = "direct"


def _parse_at(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def direct_answer_rows(
    *,
    exclude_keys: set[str],
    allowed: frozenset[str] | set[str] | None,
    bot: str = "",
    limit: int = 200,
) -> list[dict]:
    """전문 봇(Hermes)을 부르지 않고 봇이 **직접** 답한 질문 — 봇 분류 상태용.

    봇 분류 상태는 원래 전문 봇 호출(`specialist_call`)만 보였다. 그러면 VIPBot·TYBot 이
    스스로 답한 질문(짧은 질문, 이어 묻기 재검색, 조언 답변, 자료 없음 등)은 어느 봇이
    받았는지 그 화면에 남지 않는다. 감사기록(TYBot·VIPBot 폴더)에서 읽어, 이미 호출로
    잡힌 질문(`exclude_keys`)을 빼고 같은 모양으로 돌려준다. 본문은 담지 않는다.
    """
    out: list[dict] = []
    for row in reversed(_all_records()):
        key = record_key(row)
        if key in exclude_keys:
            continue
        workspace = str(row.get("workspace") or "")
        if allowed is not None and workspace not in allowed:
            continue
        answered_by = answer_bot(row)
        if bot and answered_by != bot:
            continue
        at = _parse_at(row.get("ts"))
        if at is None:
            continue
        intent = str(row.get("intent_kind") or "")
        source = str(row.get("intent_source") or "")
        model = str(row.get("model") or "-")
        reason = str(row.get("reason") or "")
        out.append({
            "id": f"qa:{key}",
            "at": at,
            "workspace": workspace,
            "specialist": "",
            "routingReason": " ".join(
                part for part in (
                    "direct",
                    f"intent={intent}" if intent else "",
                    f"source={source}" if source else "",
                    f"model={model}",
                    f"reason={reason}" if reason else "",
                ) if part
            ),
            "confidence": None,
            "result": DIRECT_RESULT,
            "answerResult": answer_result(row),
            "elapsedMs": int(row.get("elapsed_ms") or 0),
            "costUsd": float(row.get("cost_usd") or 0),
            "errorCode": failure_code(row),
            "qaRecordKey": key,
            "decisionId": "",
            "taskIndex": 0,
            "taskKind": intent,
            "requiredCapability": "",
            "bot": answered_by,
        })
        if len(out) >= limit:
            break
    return out
