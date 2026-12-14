"""일반 채널 root 질문의 **최근 채널 문맥**(운영 사례 A · B-108 정정).

같은 Slack 스레드와 DM 은 전부터 이전 문답을 분해기(planner)에 넘겼다. 채널에 새로
올라온 root 질문은 아무것도 받지 못해서, 「방금 전 대답 못했던 건들을 다시 찾아
대답해줘」 는 무엇을 다시 찾으라는지 알 수 없었다. 이 모듈은 그 자리에 **두 층**의
문맥을 결정적으로 만든다.

1. **최근 QA 기록** — 같은 workspace · 같은 channel(DM 제외)의 사용자 질문, 결말
   (`answered` · `answered_partial` · `clarify` · `no_hits` · `error`), 원문·첨부
   좌표(`EvidenceRef` · `AttachmentRef`). **봇 답변 문장은 싣지 않는다** — 되물음
   문장도, 구형 레코드의 답변 조각도 싣지 않는다. 2026-11-20 「지칭 해석용 직전 답변」
   예외는 같은 스레드의 「좌표를 전부 다시 연 직전 답변」 에만 적용되고 여기에는 없다.
2. **최근 사람 Slack 메시지** — 실시간 조회기(`AnswerEngine.read_live` →
   `specialist_tools.live_channel_messages`)가 **이 요청에서 한 번** 읽은 결과를
   공유한다. 봇·앱 메시지는 그 함수가 이미 뺐고, 요청자가 볼 수 없는 채널은 읽지
   않는다. 지칭 해석용이지 근거가 아니다(근거는 검색과 `_with_live` 가 따로 고른다).

다시 찾아 달라는 요청은 분해기가 `retry_turn`(문답 번호)으로 **제안**만 하고, 실제
질문 문장은 코드가 QA 기록의 **원래 사용자 질문**으로 되돌려 새로 검색한다
(`resolve_tasks`). 모델이 옮겨 적은 문장도, 이전 봇 답변도 검색 입력이 되지 않는다.

상한은 모두 여기 한곳이다. 실시간 상한은 답변 엔진의 계약값(`answer.LIVE_FETCH_LIMIT`)이
이 값을 그대로 쓴다 — 같은 수로 한 번 읽어야 같은 요청 안에서 중복 조회가 없다.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

# --- 상한 (토큰·비용 방어, 결정적) ---------------------------------------------------
#: QA 기록과 사람 메시지를 볼 시간창. 그보다 오래된 주제는 새 질문으로 묻는 편이 맞다.
CHANNEL_CONTEXT_MINUTES = 24 * 60
#: 분해기에 싣는 QA 질문 수. 실패·부분 답변을 먼저 고르고 남은 자리를 최신 순으로 채운다.
CHANNEL_QA_TURNS = 20
#: 실시간으로 읽는 최근 메시지 수. **답변 엔진의 `LIVE_FETCH_LIMIT` 가 이 값이다**(한 번 읽기).
CHANNEL_LIVE_MESSAGES = 50
#: 사람 메시지 한 줄과 그 층 전체의 글자 상한. 전문을 싣는 자리가 아니다.
CHANNEL_LIVE_LINE_CHARS = 160
CHANNEL_LIVE_CONTEXT_CHARS = 4000
#: QA 질문 한 줄의 글자 상한과 QA 층 전체의 글자 상한(스레드 문맥 `MAX_THREAD_CONTEXT_CHARS` 와 같은 6,000).
CHANNEL_QUESTION_CHARS = 200
CHANNEL_QA_CONTEXT_CHARS = 6000
#: 되물을 때 보여 줄 후보 수.
CHANNEL_CLARIFY_CHOICES = 5

# --- 문맥 종류 (QA 기록 `context_scope`) ----------------------------------------------
SCOPE_THREAD = "thread"
SCOPE_DM = "dm"
SCOPE_CHANNEL = "channel"

# --- 결말 -------------------------------------------------------------------------
ANSWERED = "answered"
PARTIAL = "answered_partial"
CLARIFY = "clarify"
NO_HITS = "no_hits"
ERROR = "error"
OUTCOMES = (ANSWERED, PARTIAL, CLARIFY, NO_HITS, ERROR)
#: 「대답 못했던 것」 — 다시 찾을 때 먼저 고른다.
UNRESOLVED = frozenset({PARTIAL, CLARIFY, NO_HITS, ERROR})
_NO_EVIDENCE_REASONS = frozenset(
    {"no_hits", "no_access", "channel_no_archive", "evidence_insufficient", "permission_unverified"}
)
#: 업무 질문이 아닌 의도. 다시 찾을 대상이 아니므로 채널 문맥에 싣지 않는다.
NON_BUSINESS_KINDS = frozenset(
    {"smalltalk", "help", "status", "feedback", "ingest", "ingest_all", "memory", "out_of_scope"}
)
_LABELS = {
    ANSWERED: "답함",
    PARTIAL: "부분 답변",
    CLARIFY: "봇이 되물음",
    NO_HITS: "근거 못 찾음",
    ERROR: "오류",
}
_ARCHIVE_KINDS = ("summary", "search", "advice")
#: 대상을 확정하지 못해 되물은 기록의 `context_resolution`. 그 질문(「그거 다시」)은 다시 찾을
#: 질문이 아니므로 다음 채널 문맥에서 뺀다.
AMBIGUOUS_RESOLUTION = "channel_ambiguous"
_MENTION_RE = re.compile(r"<[@!#][^>]*>")


def outcome_of(row: dict) -> str:
    """QA 기록 한 건의 결말을 다섯 값으로 접는다. 옛 기록(`outcome` 없음)은 `reason` 으로."""
    outcome = str(row.get("outcome") or "")
    if outcome in (ANSWERED, PARTIAL, CLARIFY, NO_HITS):
        return outcome
    reason = str(row.get("reason") or "")
    if reason in ("answered", "advice"):
        return PARTIAL if row.get("coverage") == "partial" else ANSWERED
    if reason == "answered_partial":
        return PARTIAL
    if reason == "clarify":
        return CLARIFY
    if reason in _NO_EVIDENCE_REASONS:
        return NO_HITS
    return ERROR


def is_channel_row(row: dict) -> bool:
    """채널 문맥에 실을 수 있는 기록인가 — DM·비업무·재요청 기록은 뺀다."""
    channel_id = str(row.get("channel_id") or "")
    if not channel_id or channel_id.startswith("D"):
        return False
    if str(row.get("channel_type") or "") in ("im", "mpim"):
        return False
    if str(row.get("intent_kind") or "") in NON_BUSINESS_KINDS:
        return False
    if str(row.get("context_resolution") or "") == AMBIGUOUS_RESOLUTION:
        return False
    # 「다시 찾아줘」 요청 자체는 다시 찾을 질문이 아니다. 실으면 다음 재요청이 재요청을
    # 복원한다.
    try:
        if int(row.get("retried_prior_questions") or 0) > 0:
            return False
    except (TypeError, ValueError):
        return False
    return bool(str(row.get("question") or "").strip())


def pick_rows(rows: list[dict], *, limit: int = CHANNEL_QA_TURNS) -> list[dict]:
    """상한 안에서 고른다 — 대답 못한 것 먼저, 남은 자리는 최신. 돌려줄 때는 시간순."""
    if limit < 1:
        return []
    ordered = sorted(rows, key=lambda row: str(row.get("ts") or ""))
    unresolved = [row for row in ordered if outcome_of(row) in UNRESOLVED]
    kept = unresolved[-limit:]
    room = limit - len(kept)
    if room > 0:
        rest = [row for row in ordered if outcome_of(row) not in UNRESOLVED]
        kept.extend(rest[-room:])
    keep_ids = {id(row) for row in kept}
    return [row for row in ordered if id(row) in keep_ids]


def outcome_counts(turns: list[dict]) -> dict[str, int]:
    """결말별 수(감사 기록 `prior_outcome_counts`). 본문 없이 고정 키와 정수만."""
    counts = Counter(str(turn.get("outcome") or ERROR) for turn in turns)
    return {key: int(counts[key]) for key in OUTCOMES if counts[key]}


def _age(stamp: str, now: datetime) -> str:
    try:
        recorded = datetime.fromisoformat(str(stamp or ""))
    except ValueError:
        return "시점 미상"
    if recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=KST)
    minutes = max(0, int((now - recorded).total_seconds() // 60))
    if minutes < 5:
        age = "방금"
    elif minutes < 60:
        age = f"{minutes}분 전"
    else:
        age = f"{minutes // 60}시간 전"
    # 「오늘·금일」 은 KST 날짜다(B-113). 「3시간 전」 만으로는 자정을 넘었는지 모른다.
    return f"{age} · {_kst_day_label(recorded, now)}"


def _kst_day_label(recorded: datetime, now: datetime) -> str:
    from . import kst

    day, today = kst.day_of(recorded.isoformat()), kst.today(now)
    if day == today:
        return "오늘(KST)"
    if day == today - timedelta(days=1):
        return "어제(KST)"
    return f"{day.isoformat()}(KST)" if day else "날짜 미상"


def today_turns(turns: list[dict], text: str, *, now: datetime | None = None) -> list[dict]:
    """질문이 「오늘·금일·당일」 을 말하면 **KST 오늘 00:00 이후** 문답만 남긴다(B-113).

    채널 문맥 창은 24시간이라 자정 전 문답(어제)이 섞인다. 「오늘 얘기했던 것 중 대답 못한 것」
    에서 어제 문답을 다시 찾으면 사람이 말한 범위가 아니다. 서버 시계(UTC)가 아니라 사용자
    시간(KST) 날짜로 자른다 — UTC 15:00 이후는 KST 다음 날이다.
    """
    from . import kst

    if not kst.mentions_today(text):
        return list(turns)
    today = kst.today(now)
    return [turn for turn in turns if kst.day_of(turn.get("ts")) == today]


def live_lines(
    messages,
    *,
    exclude_ts=(),
    now: float | None = None,
    minutes: int = CHANNEL_CONTEXT_MINUTES,
    limit: int = CHANNEL_LIVE_MESSAGES,
    line_chars: int = CHANNEL_LIVE_LINE_CHARS,
    budget: int = CHANNEL_LIVE_CONTEXT_CHARS,
) -> list[str]:
    """실시간으로 읽은 사람 메시지를 분해기용 줄로. 최신부터 상한만큼, 돌려줄 때는 시간순.

    - 봇·앱 메시지는 다시 한 번 뺀다(`is_bot`). 읽는 쪽이 이미 뺐어도 두 번째 문이다
    - 메시지 좌표가 없는 것(채널 Canvas)은 뺀다 — 대화가 아니다
    - 현재 요청 메시지와 QA 기록에 이미 있는 질문(`exclude_ts`)은 뺀다(같은 말 두 번)
    - 시간창 밖은 뺀다. 본문은 같은 마스커를 거치고 잘라 싣는다
    """
    from .sensitive_mask import mask_sensitive

    skip = {str(ts) for ts in exclude_ts if ts}
    cutoff = (now if now is not None else time.time()) - max(1, minutes) * 60
    out: list[str] = []
    used = 0
    for message in reversed(list(messages or ())):
        if message.get("is_bot"):
            continue
        ts = str(message.get("message_ts") or "")
        if not ts or ts in skip:
            continue
        try:
            if float(ts) < cutoff:
                continue
        except ValueError:
            continue
        text = _MENTION_RE.sub("", str(message.get("text") or "")).strip()
        if not text:
            continue
        text = " ".join(mask_sensitive(text).text.split())
        if len(text) > line_chars:
            text = text[:line_chars] + "…"
        speaker = str(message.get("speaker") or "?")
        line = f"- ({message.get('ts') or '시점 미상'}) {speaker}: {text}"
        if used + len(line) > budget:
            break
        out.append(line)
        used += len(line)
        if len(out) >= limit:
            break
    out.reverse()
    return out


def planner_block(turns: list[dict], lines: list[str], *, now: datetime | None = None) -> str:
    """분해기에 줄 채널 문맥. **질문·결말·좌표 개수뿐** — 봇 답변 문장은 없다."""
    if not turns and not lines:
        return ""
    now = now or datetime.now(UTC)
    parts: list[str] = []
    if turns:
        parts.append(
            "채널 문맥: 같은 채널의 최근 문답(사용자 질문과 결말만, 봇 답변 문장 없음 · "
            "사실 근거 아님)"
        )
        rows: list[str] = []
        used = 0
        # 최신부터 글자 상한 안에서 싣는다. 번호는 `turns` 의 자리 그대로라(`retry_turn`·
        # `reference_turn` 이 그 번호를 가리킨다) 빠진 문답이 있어도 번호가 밀리지 않는다.
        for number, turn in reversed(list(enumerate(turns, start=1))):
            who = "본인" if turn.get("own") else "다른 구성원"
            outcome = str(turn.get("outcome") or ERROR)
            bits = [
                f"[문답 {number}] ({_age(str(turn.get('ts') or ''), now)}, {who}) "
                f"사용자 질문: {str(turn.get('question') or '')[:CHANNEL_QUESTION_CHARS]}",
                f"결말: {_LABELS.get(outcome, outcome)}",
            ]
            topics = [str(t) for t in (turn.get("subject_terms") or []) if str(t).strip()]
            if topics:
                bits.append(f"이전 주제: {', '.join(topics[:6])}")
            refs = turn.get("evidence_refs") or []
            files = turn.get("attachment_refs") or []
            if refs or files:
                bits.append(f"이전 근거 좌표: 원문 {len(refs)}줄, 파일 {len(files)}건")
            if turn.get("own") and turn.get("awaiting_clarification"):
                # 본인 문답에서 봇이 범위를 되물었다 — 짧은 다음 답은 이 질문의 범위 보충일 수
                # 있다(B-108 재개). 표지만 싣고 되물음 문장(봇 출력)은 싣지 않는다.
                bits.append("봇이 범위를 되물음 — 다음 답이 이 질문의 대상·기간 보충일 수 있음")
            row = " | ".join(bits)
            if used + len(row) > CHANNEL_QA_CONTEXT_CHARS:
                break
            rows.insert(0, row)
            used += len(row)
        parts.extend(rows)
        pending = [
            f"[문답 {n}]"
            for n, turn in enumerate(turns, start=1)
            if str(turn.get("outcome") or "") in UNRESOLVED
        ]
        if pending:
            parts.append(
                "다시 찾을 후보(근거 못 찾음·부분 답변·되물음·오류): " + ", ".join(pending)
            )
    if lines:
        parts.append("최근 사람 메시지(실시간, 지칭 해석용 · 사실 근거 아님):")
        parts.extend(lines)
    # 상대 날짜의 기준(B-113). 서버 시계(UTC)가 아니라 사용자 시간(KST)이다.
    parts.append(f"기준 시각: {now.astimezone(KST):%Y-%m-%d %H:%M} KST — 「오늘·금일」 은 이 날짜다")
    return "\n".join(parts)


def choice_label(turn: dict) -> str:
    """되물을 때 보여 줄 짧은 이름 — 주제어가 있으면 주제어, 없으면 질문 앞부분."""
    topics = [str(t) for t in (turn.get("subject_terms") or []) if str(t).strip()]
    if topics:
        return ", ".join(topics[:3])
    question = " ".join(str(turn.get("question") or "").split())
    return question[:40] + ("…" if len(question) > 40 else "")


def _priority(turns: list[dict], number: int) -> tuple[int, int]:
    outcome = str(turns[number - 1].get("outcome") or "")
    return (0 if outcome in UNRESOLVED else 1, number)


def _retry_intent(task, turn: dict, number: int):
    """분해기가 지목한 문답을 **원래 사용자 질문**으로 되돌린 독립 하위질문.

    새로 검색한다(`reference_mode=none`) — 이전 답변 문장도, 이전 좌표의 옛 판도
    근거로 끌고 오지 않는다. 검색은 현재 권한·최신 판으로 다시 한다.
    """
    question = str(turn.get("question") or "").strip()
    terms = [t for t in (task.terms or []) if str(t).strip()] or [
        str(t) for t in (turn.get("subject_terms") or []) if str(t).strip()
    ][:8]
    kind = (
        task.kind
        if task.kind in _ARCHIVE_KINDS
        else (
            str(turn.get("intent_kind") or "")
            if str(turn.get("intent_kind") or "") in _ARCHIVE_KINDS
            else "search"
        )
    )
    record_id = str(turn.get("record_id") or "")
    return replace(
        task,
        kind=kind,
        question=question,
        standalone_question=question,
        research_question="",
        terms=terms,
        reference_mode="none",
        reference_turn=0,
        topic_terms=[],
        format_only=False,
        retry_turn=number,
        referenced_record_ids=[record_id] if record_id else [],
    )


def clarify_text(choices: list[str]) -> str:
    """대상을 확정하지 못했을 때의 되물음. 후보 주제만 짧게 — 이전 답변 내용은 싣지 않는다.

    문구 뼈대·끝 줄 표시는 공통 함수(`clarify.ask`)다 — 파일 후보 되물음(B-113)과 같다.
    """
    from . import clarify

    return clarify.ask(
        "최근 이 채널의 질문 중 어느 것을 말씀하시는지 확정하지 못했습니다. "
        "임의로 고르지 않고 여쭙니다.",
        choices,
        "다시 찾을 질문의 주제를 알려 주세요.",
    )


def _topic_match(turns: list[dict], topics) -> int:
    """주제어(`prior_topic`)에 맞는 문답이 **정확히 하나**면 그 번호, 아니면 0(되묻는다)."""
    wanted = [str(t).casefold() for t in (topics or []) if str(t).strip()]
    if not wanted:
        return 0
    hits = [
        n
        for n, turn in enumerate(turns, start=1)
        if any(
            w in " ".join(
                [str(turn.get("question") or "")]
                + [str(t) for t in (turn.get("subject_terms") or [])]
            ).casefold()
            for w in wanted
        )
    ]
    return hits[0] if len(hits) == 1 else 0


#: 재탐색 문장에 흔한 낱말 — 주제가 아니다(「첨부파일 관련 내용 확인」).
_RECHECK_NOISE = frozenset({
    "첨부", "첨부파일", "파일", "문서", "자료", "내용", "관련", "해당", "표", "아래", "위",
    "보고서", "pdf", "확인", "다시", "첨부자료", "첨부문서",
})


def _own_subject(task) -> bool:
    """하위질문이 재탐색 낱말 말고 **자기 대상**(파일 이름·주제어)을 갖고 있나."""
    return any(
        str(t).strip() and str(t).strip().lower() not in _RECHECK_NOISE
        for t in (getattr(task, "terms", None) or ())
    )


def recheck_tasks(tasks: list, turns: list[dict], text: str) -> tuple[list, int]:
    """「첨부에 있을 텐데 확인해줘」 같은 **재탐색 요청**을 직전 업무 질문의 새 검색으로 바꾼다(B-113).

    스레드·DM·채널 문맥 어디서나 같다. 대상은 가장 최근의 업무 문답(대답 못한 것 우선은
    `resolve_tasks` 의 몫이고, 여기서는 사람이 방금 정정한 직전 문답)이고, 질문 문장은 그 문답의
    **원래 사용자 질문**이다 — 대상·기준월·요구를 그대로 이어받고, 봇 답변 문장은 쓰지 않는다.
    분해기가 이미 `retry_turn` 을 골랐으면 건드리지 않는다. 돌려주는 둘째 값은 바꾼 수.
    """
    from .intent import is_attachment_recheck

    if not turns or not is_attachment_recheck(text):
        return list(tasks), 0
    if any(int(getattr(t, "retry_turn", 0) or 0) for t in tasks):
        return list(tasks), 0
    number = next(
        (
            n
            for n in range(len(turns), 0, -1)
            if str(turns[n - 1].get("question") or "").strip()
            and str(turns[n - 1].get("intent_kind") or "search") in _ARCHIVE_KINDS
        ),
        0,
    )
    if not number:
        return list(tasks), 0
    out: list = []
    changed = 0
    for task in tasks:
        if changed or (task.kind not in _ARCHIVE_KINDS and not task.asks_about_our_sources):
            out.append(task)
            continue
        if not task.asks_about_our_sources and _own_subject(task):
            # 분해기가 이미 대상(「가정산서.pdf 다시 확인해줘」)을 풀었다 — 그 질문을 존중한다.
            out.append(task)
            continue
        # 재탐색 문장의 낱말(「첨부」「확인」)은 주제가 아니다 — 이전 문답의 주제어를 쓴다.
        restored = _retry_intent(replace(task, terms=[]), turns[number - 1], number)
        out.append(replace(restored, asks_about_our_sources=False))
        changed += 1
    return out, changed


class ChannelPlan:
    """`resolve_tasks` 의 결과. `choices` 가 있으면 대상을 확정하지 못해 되물어야 한다."""

    def __init__(self, tasks: list, retried: int = 0, choices: list[str] | None = None):
        self.tasks = tasks
        self.retried = retried
        self.choices = list(choices or [])

    @property
    def needs_clarification(self) -> bool:
        return bool(self.choices)


def resolve_tasks(tasks: list, turns: list[dict]) -> ChannelPlan:
    """채널 문맥을 가리키는 하위질문을 **코드가** 확정한다.

    - `retry_turn` — 그 문답의 원래 사용자 질문으로 바꾸어 새로 검색. 대답 못한 것이 먼저
      (상한 `MAX_TASKS` 로 잘릴 때 실패한 질문이 남는다). 같은 문답은 한 번만
    - 이어 묻기(`reference_mode != none`) — 문답 번호가 있거나 업무 문답이 하나뿐일 때만 대상이
      정해진다. 대상에 좌표가 있으면 그 좌표를 현재 권한으로 다시 연다(`ThreadFollowupResolver`),
      좌표가 없으면(근거 못 찾음) 그 원래 질문으로 새로 찾는다
    - 대상이 여럿인데 지목이 없으면 **임의로 고르지 않는다** — 후보 주제를 돌려주고 되묻는다
    """
    if not turns:
        return ChannelPlan(list(tasks))
    retries: list[tuple[tuple[int, int], object]] = []
    kept: list = []
    seen: set[int] = set()
    for task in tasks:
        number = int(getattr(task, "retry_turn", 0) or 0)
        if 1 <= number <= len(turns):
            if number not in seen:
                seen.add(number)
                retries.append(
                    (_priority(turns, number), _retry_intent(task, turns[number - 1], number))
                )
            continue
        if number:
            # 범위 밖 번호 — 모델이 지어낸 번호다. 복원하지 않고 이번 질문 그대로 둔다.
            task = replace(task, retry_turn=0)
        if not task.is_followup:
            kept.append(task)
            continue
        pointed = int(task.reference_turn or 0)
        if not 1 <= pointed <= len(turns):
            pointed = 1 if len(turns) == 1 else _topic_match(turns, task.topic_terms)
        if not pointed:
            ordered = sorted(
                range(1, len(turns) + 1),
                key=lambda n: (_priority(turns, n)[0], -n),  # 대답 못한 것 먼저, 그다음 최신
            )
            labels = [choice_label(turns[n - 1]) for n in ordered]
            return ChannelPlan(
                list(tasks),
                choices=[label for label in dict.fromkeys(labels) if label][
                    :CHANNEL_CLARIFY_CHOICES
                ],
            )
        target = turns[pointed - 1]
        if target.get("evidence_refs") or target.get("attachment_refs"):
            kept.append(replace(task, reference_turn=pointed))
        elif pointed not in seen:
            seen.add(pointed)
            retries.append((_priority(turns, pointed), _retry_intent(task, target, pointed)))
    retries.sort(key=lambda item: item[0])
    restored = [intent for _, intent in retries]
    return ChannelPlan(restored + kept, retried=len(restored))


__all__ = [
    "AMBIGUOUS_RESOLUTION",
    "CHANNEL_CONTEXT_MINUTES",
    "CHANNEL_LIVE_CONTEXT_CHARS",
    "CHANNEL_LIVE_LINE_CHARS",
    "CHANNEL_LIVE_MESSAGES",
    "CHANNEL_QA_CONTEXT_CHARS",
    "CHANNEL_QA_TURNS",
    "SCOPE_CHANNEL",
    "SCOPE_DM",
    "SCOPE_THREAD",
    "UNRESOLVED",
    "ChannelPlan",
    "clarify_text",
    "is_channel_row",
    "live_lines",
    "outcome_counts",
    "outcome_of",
    "pick_rows",
    "planner_block",
    "recheck_tasks",
    "resolve_tasks",
    "today_turns",
]
