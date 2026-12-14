"""운영 사례 A — 일반 채널 root 질문이 같은 채널의 직전 문답을 잇는다.

사용자: 「방금 전 대답 못했던 건들을 다시 찾아 대답해줘」 → 예전 답: 「이전 대답 내용을 확인할 수
없어요」. 원인 둘(코드로 확인):

1. `WorkspaceBot._thread_turns` 는 같은 스레드·DM 만 문답 문맥을 읽고, 채널 root 는 무조건 빈 문맥
2. 실시간 후보(`answer._live_candidates`)는 질문 낱말이 겹치는 문장만 고른다 — 이 요청에는 주제어가 없다

고친 뒤의 계약(설계 `thread-follow-up-evidence.md` 「채널 root 문맥」):

- 두 층 — 같은 workspace·channel 의 최근 QA(질문·결말·좌표) + 최근 사람 메시지(실시간 조회기 재사용)
- 다시 찾을 질문은 분해기가 번호(`retry_turn`)로 제안하고, 코드가 **원래 사용자 질문**으로 되돌려
  새로 검색한다. 대답 못한 것이 먼저다
- 봇 답변 문장은 분해기 입력에도 근거에도 들어가지 않는다
- 대상이 여럿인데 지목이 없으면 고르지 않고 되묻는다
- 한 요청 안에서 Slack 조회는 한 번
"""

from __future__ import annotations

import inspect
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tybot import answer as answer_module
from tybot import audit as audit_module
from tybot import channel_context, intent
from tybot.access import RequestContext
from tybot.answer import Answer, AnswerEngine, _live_candidates, begin_live_trail, end_live_memo
from tybot.archive import writer
from tybot.archive.store import ArchiveStore
from tybot.audit import KST, QALog, QARecord
from tybot.evidence_refs import ref_from_hit, refs_to_json
from tybot.intent import Intent
from tybot.slack.pilot import WorkspaceBot
from tybot.thread_followup import ThreadFollowupResolver

WS, CH, CH_NAME = "tyit", "C0ROOT0001", "#팀-전산_abc-공지"
RETRY = "방금 전 대답 못했던 건들을 다시 찾아 대답해줘"
BOT_SENTENCE = "봇답변문장XYZ 15억으로 확정되었습니다"


@pytest.fixture(autouse=True)
def _default_master_path(monkeypatch):
    monkeypatch.delenv("TYBOT_MASTER_V2_WORKSPACES", raising=False)


def _write(log: QALog, **kw) -> None:
    base = dict(
        workspace=WS,
        channel=CH_NAME,
        channel_id=CH,
        user="U1",
        user_name="u",
        intent_kind="search",
        intent_source="llm",
        hits=0,
        scope="채널 1개",
        citations=[],
        model=None,
        cost_usd=0.0,
        elapsed_ms=1,
        reason="no_hits",
        outcome="no_hits",
        answer=BOT_SENTENCE,
        channel_type="channel",
    )
    base.update(kw)
    log.write(QARecord.build(**base))


def _rows(root: Path) -> list[dict]:
    return [
        json.loads(line)
        for path in sorted(root.glob("qa-*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


# --- 하네스: 공통 WorkspaceBot 경로를 끝까지 흘린다 -------------------------------


class FakeEngine:
    def __init__(self, tasks, answers, *, live=None):
        self._tasks = tasks
        self._answers = list(answers)
        self.asked: list[str] = []
        self.followups: list = []
        self.plan_contexts: list[str] = []
        self.router = None
        self.live_calls = 0
        self._live = live

    def plan(self, text, *, conversation_context="", thread_has_refs=False, specialists=None):
        self.plan_contexts.append(conversation_context)
        return list(self._tasks)

    def respond(self, question, ctx, intent, *, followup=None, task=None, seed_hits=()):
        self.asked.append(question)
        self.followups.append(followup)
        return self._answers.pop(0)

    def read_live(self, ctx):
        self.live_calls += 1
        return self._live

    def model_info(self):
        return "m"

    def spent_today(self):
        return 0.0


def _bot(engine, qa_log, *, vip: bool = False) -> WorkspaceBot:
    bot = WorkspaceBot.__new__(WorkspaceBot)
    bot.workspace = WS
    bot.bot_name = "vipbot" if vip else "tybot"
    bot.engine = engine
    bot.qa_log = qa_log
    bot.reply_in_thread = False
    bot._chan_cache = {CH: CH_NAME}
    bot.path_problems = {}
    bot._user_name = lambda client, uid: "사용자"
    bot._bot_users = {"U1": False}
    bot.store = Mock(docs=lambda: [], broken=lambda: [], root=Path("/tmp/archive"))
    bot._started = datetime.now(UTC)
    bot._last_ingest_at = None
    bot._ingested = 0
    bot.archive_dir = "/tmp/archive"
    bot.exec_users = set()
    bot.cfg = SimpleNamespace(label="TY IT", is_root=False, readable=frozenset(), bot_token="x")
    bot.realtime = not vip
    bot.autojoin = not vip
    bot.operational_owner = not vip
    bot.private_answers = vip
    bot._question_transform = lambda question: question
    if vip:
        bot._request_context_resolver = lambda _client, user: RequestContext(
            workspace=WS, user_id=user, evidence_sources=frozenset({(WS, "C-EXEC")})
        )
    else:
        bot._request_context_resolver = None
        bot._context = lambda client, uid: RequestContext(
            workspace=WS, user_id=uid, channels=frozenset({CH_NAME})
        )
    return bot


def _client() -> Mock:
    client = Mock()
    client.conversations_open.return_value = {"channel": {"id": "D-U1"}}
    client.chat_postMessage.return_value = {"ts": "9.0"}
    return client


def _handle(bot, text, *, user="U1", ts="5.0"):
    sent: list[dict] = []
    payload = {"text": text, "user": user, "channel": CH, "ts": ts, "channel_type": "channel"}
    bot._handle(payload, _client(), lambda **kw: sent.append(kw) or {"ts": "9.0"}, in_channel=True)
    return sent


def _answered(text="새로 찾은 답") -> Answer:
    return Answer(text, ["[전산팀]공지"], "m", 0.0, 1, "answered")


# --- 재현 ----------------------------------------------------------------------


def test_repro_channel_root_now_gets_prior_turns(tmp_path):
    """원인 1 — 예전에는 여기서 [] 였다(`_thread_turns` 의 `if not channel_id.startswith("D")`)."""
    log = QALog(tmp_path, write_md=False)
    _write(log, question="그룹웨어 비밀번호 초기화 절차")
    _write(log, question="노트북 반납 일정")
    bot = _bot(FakeEngine([], []), log)
    turns, scope = bot._context_turns({"channel": CH, "ts": "9.9", "user": "U1", "text": RETRY})
    assert scope == channel_context.SCOPE_CHANNEL
    assert [t["question"] for t in turns] == ["그룹웨어 비밀번호 초기화 절차", "노트북 반납 일정"]
    assert bot._thread_turns({"channel": CH, "user": "U1"}) == turns


def test_repro_live_candidates_need_topic_words_and_the_restored_question_has_them():
    """원인 2 — 재요청 문장에는 주제어가 없다. 원래 질문으로 되돌린 하위질문에는 있다."""
    doc = SimpleNamespace(raw_lines=[], channel=CH_NAME, workspace=WS)
    messages = [
        {
            "message_ts": "1.1",
            "ts": "2026-12-14 09:00",
            "speaker": "김",
            "text": "그룹웨어 비밀번호 초기화는 전산팀 포털에서 신청",
        },
    ]
    assert _live_candidates(doc, messages, RETRY) == []
    assert _live_candidates(doc, messages, "그룹웨어 비밀번호 초기화 절차")


# --- 필수 1: 직전 no_hits 질문 2개 복원 -------------------------------------------


def test_channel_root_restores_two_no_hits_questions(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(log, question="그룹웨어 비밀번호 초기화 절차", subject_terms=["그룹웨어", "비밀번호"])
    _write(log, question="노트북 반납 일정", subject_terms=["노트북"])
    tasks = [
        Intent("search", question="그룹웨어 비번", terms=["그룹웨어"], retry_turn=1),
        Intent("search", question="노트북", terms=[], retry_turn=2),
    ]
    engine = FakeEngine(tasks, [_answered("A"), _answered("B")])
    _handle(_bot(engine, log), RETRY)

    # 질문 문장은 모델이 옮겨 적은 것이 아니라 QA 기록의 원래 사용자 질문이다.
    assert engine.asked == ["그룹웨어 비밀번호 초기화 절차", "노트북 반납 일정"]
    assert engine.followups == [None, None]  # 새로 검색 — 이전 범위로 좁히지 않는다
    context = engine.plan_contexts[0]
    assert context.startswith("채널 문맥:")
    assert "그룹웨어 비밀번호 초기화 절차" in context and "노트북 반납 일정" in context
    record = _rows(tmp_path)[-1]
    assert record["context_scope"] == "channel"
    assert record["channel_context_turns"] == 2
    assert record["retried_prior_questions"] == 2
    assert record["prior_outcome_counts"] == {"no_hits": 2}


def test_the_planner_parses_retry_turns_and_does_not_merge_them():
    """`_dedupe` 가 같은 kind 를 합치면 두 질문이 한 검색으로 섞인다."""
    payload = {
        "tasks": [
            {"kind": "search", "question": "a", "terms": ["a"], "retry_turn": 1},
            {"kind": "search", "question": "b", "terms": ["b"], "retry_turn": 2},
        ]
    }
    router = Mock()
    router.complete.return_value = SimpleNamespace(
        text=json.dumps(payload, ensure_ascii=False),
        model="m",
        stop_reason="end_turn",
        input_tokens=1,
        output_tokens=1,
    )
    got = intent.plan(RETRY, router, conversation_context="채널 문맥: …")
    assert [(t.question, t.retry_turn) for t in got] == [("a", 1), ("b", 2)]
    # 문맥이 없으면 번호는 뜻이 없다.
    assert {t.retry_turn for t in intent.plan(RETRY, router)} == {0}
    assert "retry_turn" in intent.PLANNER_PROMPT


# --- 필수 2: 실패·부분 답변 우선 --------------------------------------------------


def test_failed_and_partial_questions_come_before_successful_ones(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(log, question="성공한 질문", reason="answered", outcome="answered")
    _write(log, question="부분 답변 질문", reason="answered", outcome="answered_partial")
    _write(log, question="근거 없는 질문")
    turns = log.context_for_channel(WS, CH, user="U1")
    assert [t["outcome"] for t in turns] == ["answered", "answered_partial", "no_hits"]

    plan = channel_context.resolve_tasks([Intent("search", retry_turn=n) for n in (1, 2, 3)], turns)
    assert [t.question for t in plan.tasks] == ["부분 답변 질문", "근거 없는 질문", "성공한 질문"]
    block = channel_context.planner_block(turns, [])
    assert "다시 찾을 후보(근거 못 찾음·부분 답변·되물음·오류): [문답 2], [문답 3]" in block


def test_the_qa_cap_keeps_unresolved_questions_first(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(log, question="오래된 실패")
    for i in range(30):
        _write(log, question=f"성공 {i}", reason="answered", outcome="answered")
    turns = log.context_for_channel(WS, CH)
    assert len(turns) == channel_context.CHANNEL_QA_TURNS == 20
    assert turns[0]["question"] == "오래된 실패"
    assert turns[-1]["question"] == "성공 29"


def test_only_the_last_24_hours_are_read(tmp_path):
    old = {
        "ts": (datetime.now(KST) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%S+09:00"),
        "workspace": WS,
        "channel_id": CH,
        "question": "어제 이전 질문",
        "intent_kind": "search",
        "reason": "no_hits",
    }
    (tmp_path / f"qa-{datetime.now(KST):%Y-%m}.jsonl").write_text(
        json.dumps(old, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    log = QALog(tmp_path, write_md=False)
    _write(log, question="오늘 질문")
    assert [t["question"] for t in log.context_for_channel(WS, CH)] == ["오늘 질문"]


def test_channel_context_reads_only_a_bounded_jsonl_tail(tmp_path, monkeypatch):
    """채널 질문마다 커지는 월간 QA 파일 전체를 메모리에 올리지 않는다."""

    now = datetime.now(KST)
    old = {
        "ts": (now - timedelta(hours=25)).isoformat(),
        "workspace": WS,
        "channel_id": CH,
        "question": "오래된 질문",
        "intent_kind": "search",
        "reason": "no_hits",
    }
    recent = {
        **old,
        "ts": now.isoformat(),
        "question": "최근 질문",
    }
    path = tmp_path / f"qa-{now:%Y-%m}.jsonl"
    old_line = json.dumps(old, ensure_ascii=False) + "\n"
    path.write_text(old_line * 30_000 + json.dumps(recent, ensure_ascii=False) + "\n", encoding="utf-8")
    total_size = path.stat().st_size

    real_open = Path.open
    bytes_read = 0

    class _CountingReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size=-1):
            nonlocal bytes_read
            data = self.handle.read(size)
            bytes_read += len(data)
            return data

    def _open(candidate, *args, **kwargs):
        handle = real_open(candidate, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if candidate == path and mode == "rb":
            return _CountingReader(handle)
        return handle

    monkeypatch.setattr(Path, "open", _open)
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda *_args, **_kwargs: pytest.fail("channel context loaded the whole QA file"),
    )

    turns = QALog(tmp_path, write_md=False).context_for_channel(WS, CH)

    assert [turn["question"] for turn in turns] == ["최근 질문"]
    assert bytes_read <= audit_module._REVERSE_JSONL_BLOCK_BYTES
    assert bytes_read < total_size // 10


def test_channel_context_tolerates_a_torn_tail_and_crosses_a_month_file(tmp_path):
    """마지막 쓰기가 잘렸어도 앞의 정상 줄과 직전 월 파일을 계속 읽는다."""

    now = datetime.now(KST)
    row = {
        "ts": now.isoformat(),
        "workspace": WS,
        "channel_id": CH,
        "question": "월 경계 질문",
        "intent_kind": "search",
        "reason": "no_hits",
    }
    (tmp_path / "qa-9999-12.jsonl").write_bytes(b'{"torn":')
    (tmp_path / "qa-9999-11.jsonl").write_text(
        json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    turns = QALog(tmp_path, write_md=False).context_for_channel(WS, CH)

    assert [turn["question"] for turn in turns] == ["월 경계 질문"]


def test_reverse_jsonl_reader_keeps_utf8_split_across_tiny_blocks(tmp_path):
    path = tmp_path / "qa-lines.jsonl"
    path.write_text("첫째 줄\n둘째 한글 줄\n", encoding="utf-8")

    assert list(audit_module._reverse_jsonl_lines(path, block_bytes=2)) == [
        "둘째 한글 줄",
        "첫째 줄",
    ]


# --- 필수 3: 다른 채널·workspace·DM 은 섞이지 않는다 -------------------------------


def test_other_channels_workspaces_and_dms_do_not_mix(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(log, question="이 채널 질문")
    _write(log, question="다른 채널 질문", channel_id="C0OTHER")
    _write(log, question="다른 워크스페이스 질문", workspace="mgmt")
    _write(log, question="DM 질문", channel_id="D0DM", channel_type="im")
    _write(log, question="im 표시 질문", channel_type="im")
    _write(log, question="잡담", intent_kind="smalltalk")
    assert [t["question"] for t in log.context_for_channel(WS, CH)] == ["이 채널 질문"]
    assert log.context_for_channel(WS, "D0DM") == []
    # DM 문맥에는 채널 기록이 섞이지 않는다(기존 규칙 그대로).
    assert [t["question"] for t in log.context_for_dm(WS, "D0DM", "U1")] == ["DM 질문"]


def test_a_retry_request_is_not_itself_a_question_to_retry(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(log, question="원래 질문")
    _write(log, question=RETRY, retried_prior_questions=1)
    _write(
        log,
        question="그거",
        reason="clarify",
        outcome="clarify",
        context_resolution=channel_context.AMBIGUOUS_RESOLUTION,
    )
    assert [t["question"] for t in log.context_for_channel(WS, CH)] == ["원래 질문"]


# --- 필수 4: 이전 봇 답변 본문은 planner 입력·근거에 없다 ---------------------------


def test_bot_answer_text_never_reaches_the_planner_or_the_evidence(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(
        log,
        question="기성금 확정 금액",
        reason="answered",
        outcome="answered_partial",
        answer=f"{BOT_SENTENCE}\n\n확인 질문: 어느 현장인가요?",
        awaiting_clarification=True,
    )
    _write(log, question="자금 계획", reason="clarify", outcome="clarify", answer=BOT_SENTENCE)
    turns = log.context_for_channel(WS, CH, user="U1")
    for turn in turns:
        assert not {"editing_text", "legacy_answer", "clarification_question"} & set(turn)
    live = (
        SimpleNamespace(channel=CH_NAME),
        [
            {
                "message_ts": f"{time.time() - 60:.6f}",
                "ts": "t",
                "speaker": "봇",
                "text": BOT_SENTENCE,
                "is_bot": True,
            },
            {
                "message_ts": f"{time.time() - 30:.6f}",
                "ts": "t",
                "speaker": "김",
                "text": "기성금 자료 올렸습니다",
            },
        ],
    )
    engine = FakeEngine(
        [Intent("search", retry_turn=1), Intent("search", retry_turn=2)],
        [_answered(), _answered()],
        live=live,
    )
    _handle(_bot(engine, log), RETRY)
    context = engine.plan_contexts[0]
    assert BOT_SENTENCE not in context
    assert "15억" not in context
    assert "어느 현장인가요" not in context  # 되물음 문장도 봇 출력이다
    assert "봇이 범위를 되물음" in context  # 표지만 싣는다(B-108 재개)
    assert "기성금 자료 올렸습니다" in context  # 사람 메시지 층은 실린다
    assert all(BOT_SENTENCE not in q for q in engine.asked)


def test_a_channel_follow_up_never_carries_the_prior_answer_as_editing_text(tmp_path, world):
    """2026-11-20 지칭 해석용 직전 답변 예외는 채널 문맥에 적용되지 않는다."""
    store, archive, ctx = world
    hit = store.search("미수금액", ctx)[0]
    log = QALog(tmp_path / "qa", write_md=False)
    _write(
        log,
        question="광주 미수금",
        reason="answered",
        outcome="answered",
        evidence_refs=refs_to_json([ref_from_hit(hit, archive)]),
    )
    turns = log.context_for_channel(WS, CH, user="U1")
    task = Intent("search", reference_mode="prior_turn", reference_turn=1)
    got = ThreadFollowupResolver(store, archive_dir=archive).resolve(
        task, ctx, turns=turns, channel_id=CH
    )
    assert got.evidence_hits and got.editing_text == ""


# --- 필수 5: 좌표는 현재 ACL·최신 판으로 다시 연다 ---------------------------------


@pytest.fixture
def world(tmp_path):
    archive = tmp_path / "archive"
    writer.ingest(
        archive,
        workspace=WS,
        channel=CH_NAME,
        channel_id=CH,
        acl=[CH_NAME],
        messages=[
            writer.IncomingMessage(
                datetime(2026, 12, 13, 1, tzinfo=UTC), "담당", "광주 미수금 현황"
            ),
            writer.IncomingMessage(
                datetime(2026, 12, 13, 2, tzinfo=UTC), "담당", "미수금액 3억 2천만원"
            ),
        ],
    )
    ctx = RequestContext(
        workspace=WS, channels=frozenset({CH_NAME}), channel_id=CH, channel=CH_NAME
    )
    return ArchiveStore(archive), archive, ctx


def _channel_turns_with_refs(tmp_path, world):
    store, archive, ctx = world
    hit = store.search("미수금액", ctx)[0]
    ref = ref_from_hit(hit, archive)
    log = QALog(tmp_path / "qa", write_md=False)
    _write(
        log,
        question="광주 미수금",
        reason="answered",
        outcome="answered",
        evidence_refs=refs_to_json([ref]),
    )
    _write(log, question="노트북 반납")
    return log.context_for_channel(WS, CH, user="U1"), ref


def test_prior_coordinates_are_reopened_under_the_current_acl(tmp_path, world):
    store, archive, ctx = world
    turns, _ref = _channel_turns_with_refs(tmp_path, world)
    plan = channel_context.resolve_tasks(
        [
            Intent(
                "search", question="그 미수금 다시", reference_mode="prior_turn", reference_turn=1
            )
        ],
        turns,
    )
    (task,) = plan.tasks
    resolver = ThreadFollowupResolver(store, archive_dir=archive)
    ok = resolver.resolve(task, ctx, turns=turns, channel_id=CH)
    assert [h.line.text for h in ok.evidence_hits] == ["미수금액 3억 2천만원"]

    gone = RequestContext(workspace=WS, channels=frozenset(), channel_id=CH, channel=CH_NAME)
    denied = resolver.resolve(task, gone, turns=turns, channel_id=CH)
    assert denied.evidence_hits == []


def test_a_revised_or_deleted_line_is_not_reused(tmp_path, world):
    _store, archive, ctx = world
    turns, ref = _channel_turns_with_refs(tmp_path, world)
    task = Intent("search", reference_mode="prior_turn", reference_turn=1)
    path = archive / ref.document_path
    path.write_text(
        path.read_text(encoding="utf-8").replace("3억 2천만원", "99억원"), encoding="utf-8"
    )
    revised = ThreadFollowupResolver(ArchiveStore(archive), archive_dir=archive)
    got = revised.resolve(task, ctx, turns=turns, channel_id=CH)
    assert got.evidence_hits == [] and "hash_mismatch" in got.dropped_codes
    path.unlink()
    deleted = ThreadFollowupResolver(ArchiveStore(archive), archive_dir=archive)
    assert deleted.resolve(task, ctx, turns=turns, channel_id=CH).evidence_hits == []


def test_a_pointed_turn_without_coordinates_is_searched_afresh(tmp_path, world):
    turns, _ref = _channel_turns_with_refs(tmp_path, world)
    plan = channel_context.resolve_tasks(
        [Intent("search", question="그거", reference_mode="prior_turn", reference_turn=2)], turns
    )
    (task,) = plan.tasks
    assert (task.question, task.reference_mode, task.retry_turn) == ("노트북 반납", "none", 2)
    assert plan.retried == 1


# --- 필수 6: 모호한 「그거」 는 되묻는다 -------------------------------------------


def test_an_ambiguous_reference_asks_instead_of_choosing(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(log, question="그룹웨어 비밀번호 초기화 절차", subject_terms=["그룹웨어", "비밀번호"])
    _write(log, question="노트북 반납 일정", reason="answered", outcome="answered")
    engine = FakeEngine([Intent("search", question="그거 다시", reference_mode="prior_turn")], [])
    sent = _handle(_bot(engine, log), "그거 다시 찾아줘")

    assert engine.asked == []  # 검색도 답도 만들지 않았다
    text = sent[-1]["text"]
    assert "그룹웨어, 비밀번호" in text and "노트북 반납 일정" in text
    assert text.index("그룹웨어") < text.index("노트북")  # 대답 못한 것 먼저
    assert "확인 질문:" in text
    record = _rows(tmp_path)[-1]
    assert record["outcome"] == "clarify" and record["awaiting_clarification"] is True
    assert record["context_resolution"] == channel_context.AMBIGUOUS_RESOLUTION
    # 되물은 「그거」 는 다음 채널 문맥에서 다시 찾을 질문이 아니다.
    assert "그거 다시 찾아줘" not in [t["question"] for t in log.context_for_channel(WS, CH)]


def test_a_single_prior_question_needs_no_pointer():
    turns = [{"question": "노트북 반납 일정", "outcome": "no_hits"}]
    plan = channel_context.resolve_tasks([Intent("search", reference_mode="prior_turn")], turns)
    assert not plan.needs_clarification
    assert [t.question for t in plan.tasks] == ["노트북 반납 일정"]


# --- 필수 7: TYBot·VIPBot 같은 WorkspaceBot 경로 ------------------------------------


def test_tybot_and_vipbot_share_the_channel_context_path(tmp_path):
    for vip in (False, True):
        root = tmp_path / ("vip" if vip else "ty")
        log = QALog(root, write_md=False)
        _write(log, question="내 질문", user="U1")
        _write(log, question="남의 질문", user="U2")
        engine = FakeEngine([Intent("search", retry_turn=1)], [_answered()])
        _handle(_bot(engine, log, vip=vip), RETRY)
        context = engine.plan_contexts[0]
        assert "내 질문" in context
        # 상세 답변을 DM 으로만 보내는 봇은 남의 결말도 싣지 않는다(구성값, 이름 분기 아님).
        assert ("남의 질문" in context) is (not vip)
    for method in (
        "_context_turns",
        "_channel_turns",
        "_channel_planner_context",
        "_channel_live_lines",
    ):
        body = inspect.getsource(getattr(WorkspaceBot, method))
        assert "vipbot" not in body


# --- 필수 8 은 기존 thread·DM 시험이 그대로 지킨다. 여기서는 갈래만 본다 ----------------


def test_thread_and_dm_keep_their_own_context(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(log, question="채널 질문")
    bot = _bot(FakeEngine([], []), log)
    _turns, scope = bot._context_turns({"channel": CH, "thread_ts": "1.0", "user": "U1"})
    assert scope == channel_context.SCOPE_THREAD
    turns, scope = bot._context_turns({"channel": "D0DM", "user": "U1"})
    assert scope == channel_context.SCOPE_DM and turns == []


# --- Slack API 는 한 요청에서 한 번 ---------------------------------------------


def test_one_slack_read_per_request_is_shared(tmp_path):
    calls: list[int] = []
    now = time.time()
    messages = [
        {
            "message_ts": f"{now - 60:.6f}",
            "ts": "2026-12-14 09:00",
            "speaker": "김",
            "text": "그룹웨어 비밀번호 초기화 문의",
        },
    ]
    doc = SimpleNamespace(raw_lines=[], channel=CH_NAME, workspace=WS, channel_id=CH)

    def reader(ctx, limit):
        calls.append(limit)
        return doc, messages

    engine = AnswerEngine(ArchiveStore(tmp_path), Mock(), live_reader=reader)
    ctx = RequestContext(
        workspace=WS, channels=frozenset({CH_NAME}), channel_id=CH, channel=CH_NAME, user_id="U1"
    )
    bot = _bot(engine, QALog(tmp_path / "qa", write_md=False))

    begin_live_trail()
    try:
        assert bot._channel_live_lines(ctx, {"ts": "5.0"}, [])  # 분해기 문맥
        engine._with_live("그룹웨어 비밀번호", [], ctx)  # 하위질문 1
        engine._with_live("그룹웨어 초기화", [], ctx)  # 하위질문 2
        engine._summary_live(ctx, cutoff="", terms=[], workspace_filter=None)
    finally:
        end_live_memo()
    assert calls == [answer_module.LIVE_FETCH_LIMIT]

    # 다음 요청은 새로 읽는다 — 옛 결과를 돌려쓰지 않는다.
    begin_live_trail()
    try:
        engine._with_live("그룹웨어", [], ctx)
    finally:
        end_live_memo()
    assert len(calls) == 2


def test_live_lines_are_bounded_masked_and_skip_bots_canvas_and_the_request():
    now = time.time()
    messages = [
        {"message_ts": f"{now - 30 * 3600:.6f}", "ts": "old", "speaker": "김", "text": "어제 이전"},
        {"message_ts": "5.0", "ts": "t", "speaker": "김", "text": "현재 요청"},
        {"ts": "t", "speaker": "채널 Canvas", "text": "[캔버스:수집] 본문"},
        {"message_ts": f"{now - 10:.6f}", "ts": "t", "speaker": "봇", "text": "봇", "is_bot": True},
    ] + [
        {
            "message_ts": f"{now - 100 + i:.6f}",
            "ts": "t",
            "speaker": "김",
            "text": f"메시지 {i} 연락처 010-1234-5678 " + "가" * 300,
        }
        for i in range(60)
    ]
    lines = channel_context.live_lines(messages, exclude_ts={"5.0"}, now=now)
    joined = "\n".join(lines)
    assert "어제 이전" not in joined and "현재 요청" not in joined
    assert "캔버스" not in joined and "봇" not in joined
    assert "010-1234-5678" not in joined
    assert len(lines) <= channel_context.CHANNEL_LIVE_MESSAGES
    assert len(joined) <= channel_context.CHANNEL_LIVE_CONTEXT_CHARS + len(lines)
    assert lines[-1].endswith("…")  # 줄마다 잘라 싣는다


def test_the_live_limit_is_one_shared_constant():
    assert answer_module.LIVE_FETCH_LIMIT == channel_context.CHANNEL_LIVE_MESSAGES == 50


# --- 관측 -----------------------------------------------------------------------


def test_observation_fields_hold_only_fixed_values(tmp_path):
    from tybot import answer_quality
    from tybot.console.answer_records import context_fields

    log = QALog(tmp_path, write_md=False)
    _write(
        log,
        question="질문 원문",
        context_scope="channel",
        channel_context_turns=3,
        retried_prior_questions=2,
        prior_outcome_counts={"no_hits": 2, "answered": 1},
    )
    row = _rows(tmp_path)[-1]
    detail = context_fields(row)
    assert detail == {
        "contextScope": "channel",
        "channelContextTurns": 3,
        "retriedPriorQuestions": 2,
        "priorOutcomeCounts": {"no_hits": 2, "answered": 1},
    }
    assert "질문 원문" not in json.dumps(detail, ensure_ascii=False)
    assert context_fields({"context_scope": "<script>", "prior_outcome_counts": {"x": "y"}}) == {
        "contextScope": "",
        "channelContextTurns": 0,
        "retriedPriorQuestions": 0,
        "priorOutcomeCounts": {},
    }
    week = answer_quality.WeekRow(week=datetime.now(KST).date())
    week.add(row)
    assert week.to_json()["channelContext"] == {"questions": 1, "turns": 3, "retried": 2}


def test_the_qa_layer_is_bounded_and_keeps_its_numbers():
    turns = [
        {"question": f"질문 {n} " + "가" * 400, "outcome": "no_hits", "ts": ""}
        for n in range(1, 21)
    ]
    block = channel_context.planner_block(turns, [])
    assert len(block) <= channel_context.CHANNEL_QA_CONTEXT_CHARS + 400
    # 상한 20건의 질문을 잘라 실으면 6,000자 안에 전부 들어간다 — 번호도 그대로다.
    assert all(f"[문답 {n}]" in block for n in range(1, 21))
    assert "가" * 201 not in block  # 질문 한 줄도 잘라 싣는다
    # 상한을 넘기면 오래된 것부터 빠지고 남은 번호는 밀리지 않는다.
    many = turns * 3
    block = channel_context.planner_block(many, [])
    assert "[문답 60]" in block and "[문답 1] " not in block


def test_a_topic_that_matches_exactly_one_prior_question_needs_no_pointer():
    turns = [
        {"question": "그룹웨어 비밀번호 초기화", "outcome": "no_hits"},
        {"question": "노트북 반납 일정", "outcome": "no_hits"},
    ]
    task = Intent("search", reference_mode="prior_topic", topic_terms=["노트북"])
    plan = channel_context.resolve_tasks([task], turns)
    assert [t.question for t in plan.tasks] == ["노트북 반납 일정"]
    both = Intent("search", reference_mode="prior_topic", topic_terms=["일정", "초기화"])
    assert channel_context.resolve_tasks([both], turns).needs_clarification
