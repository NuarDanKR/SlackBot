"""B-108 P1-4 — 채널 문맥 계약을 시험으로 고정한다(`answer.py` 모듈 docstring 이 정본).

- 검색 대상은 요청자가 볼 수 있는 아카이브 채널 이력 **전체**
- 아직 수집 안 된 대화는 그 채널 최근 50건만 읽는다
- 모델에는 관련도로 거른 제한 후보만(질문 8건 · 요약 30건)
- 봇 발언 제외 · 출처는 Slack 링크 · 아카이브에 다시 쓰지 않는다
- 애매한 지칭은 추측하지 않고 되묻는다
- 실시간 조회마다 숫자만 QA 기록에 남긴다
"""

from __future__ import annotations

import datetime as _dt
from types import SimpleNamespace

from test_live_answer_candidates import _ctx, _engine, _msg, _reader, _today_msg, _write

from tybot import answer as answer_module
from tybot.answer import (
    CONFIRM_MARK,
    LIVE_CANDIDATES_MAX,
    LIVE_FETCH_LIMIT,
    LIVE_MARK,
    LIVE_STAT_KEYS,
    LIVE_SUMMARY_MAX,
    NO_PRIOR_EVIDENCE_TEXT,
    Answer,
    begin_live_trail,
    live_stats,
    live_used,
)


def test_the_contract_numbers():
    assert LIVE_FETCH_LIMIT == 50
    assert LIVE_CANDIDATES_MAX == 8
    assert LIVE_SUMMARY_MAX == 30
    doc = answer_module.__doc__ or ""
    for needle in ("LIVE_FETCH_LIMIT` = 50", "LIVE_CANDIDATES_MAX` = 8", "LIVE_SUMMARY_MAX` = 30"):
        assert needle in doc


def _prompt(fake) -> str:
    return str(fake.calls[-1][-1].content)


def test_a_channel_question_reads_at_most_50_recent_messages(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    asked = []

    def spy(store, ctx, limit):
        asked.append(limit)
        return _reader([])(store, ctx, limit)

    eng, _fake = _engine(tmp_path, spy)
    eng.answer("기성금 확정 금액", _ctx(), terms=["기성금"])
    assert asked == [LIVE_FETCH_LIMIT]


def test_only_8_relevant_live_lines_reach_the_model(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    messages = [_msg(f"1700000000.{i:06d}", f"기성금 보고 {i}") for i in range(1, 21)]
    messages.append(_msg("1700000001.000001", "점심 뭐 먹지"))
    eng, fake = _engine(tmp_path, _reader(messages))
    eng.answer("기성금 보고", _ctx(), terms=["기성금"])
    prompt = _prompt(fake)
    assert prompt.count(f": {LIVE_MARK} ") == LIVE_CANDIDATES_MAX
    assert "점심" not in prompt


def test_a_summary_takes_at_most_30_live_lines(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    messages = [_today_msg(f"1700000000.{i:06d}", f"현장 점검 {i}") for i in range(1, 41)]
    eng, fake = _engine(tmp_path, _reader(messages))
    eng.summarize(_ctx(), days=7)
    assert _prompt(fake).count(f": {LIVE_MARK} ") == LIVE_SUMMARY_MAX


def test_bot_messages_never_become_evidence(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    eng, fake = _engine(
        tmp_path,
        _reader([_msg("1700000000.000100", "기성금 99억이라고 봇이 말함", is_bot=True)]),
    )
    ans = eng.answer("기성금 금액", _ctx(), terms=["기성금"])
    assert ans.reason != "answered"
    assert all("99억" not in str(m.content) for call in fake.calls for m in call)
    assert not any("실시간" in c for c in ans.citations)


def test_the_whole_archived_channel_history_is_searched(tmp_path):
    """기간 제한이 없다 — 오래된 원문도 검색 대상이다."""
    _write(tmp_path, "주간 회의 일정 공유")
    path = tmp_path / "channels" / "tyit" / "C0BQYAC28F3.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "> [2019-03-02 09:00] 홍길동: 하자보수 보증금 3억 예치\n",
        encoding="utf-8",
    )
    eng, fake = _engine(tmp_path, None)
    ans = eng.answer("하자보수 보증금", _ctx(), terms=["하자보수"])
    assert ans.reason == "answered"
    assert "하자보수 보증금 3억" in _prompt(fake)


def test_live_messages_are_never_written_to_the_archive(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    eng, _fake = _engine(tmp_path, _reader([_msg("1700000000.000100", "기성금 12억 확정")]))
    eng.answer("기성금 확정 금액", _ctx(), terms=["기성금"])
    eng.summarize(_ctx(), days=7)
    after = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after


def test_a_used_live_message_is_cited_even_behind_five_archive_lines(tmp_path):
    """전에는 출처가 `hits[:5]` 라, 아카이브 근거 5줄 뒤의 실시간 대화가 출처에서 빠졌다."""
    _write(tmp_path, "기성금 1차 보고")
    path = tmp_path / "channels" / "tyit" / "C0BQYAC28F3.md"
    today = _dt.date.today()
    extra = "".join(f"> [{today} 09:0{i}] 홍길동: 기성금 {i}차 보고\n" for i in range(2, 8))
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")
    eng, _fake = _engine(tmp_path, _reader([_msg("1700000000.000100", "기성금 12억 확정")]))
    ans = eng.answer("기성금 보고", _ctx(), terms=["기성금"])
    live = [c for c in ans.citations if c.startswith("🔴실시간")]
    assert len(live) == 1 and "slack.com/archives" in live[0]
    assert live_used(ans.citations) == 1


def test_an_unused_live_message_gets_no_citation():
    from test_live_answer_candidates import _doc

    from tybot.answer import _hit_citations, _live_candidates

    hits = _live_candidates(_doc(), [_msg("1.1", "기성금 결재 올림")], "기성금")
    assert _hit_citations(hits, _ctx(), "주간 회의는 화요일입니다.") == []
    assert _hit_citations(hits, _ctx(), "기성금 결재가 올라왔습니다.")


def test_each_live_lookup_leaves_numbers_only(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    messages = [
        _msg("1700000000.000100", "기성금 12억 확정"),
        _msg("1700000000.000200", "점심 뭐 먹지"),
    ]
    eng, _fake = _engine(tmp_path, _reader(messages))
    begin_live_trail()
    eng.answer("기성금 확정 금액", _ctx(), terms=["기성금"])
    (stat,) = live_stats()
    assert set(stat) == {"mode", *LIVE_STAT_KEYS}
    assert stat["mode"] == "question"
    assert stat["read"] == 2 and stat["eligible"] == 2 and stat["candidates"] == 1
    assert stat["chars"] > 0 and stat["est_tokens"] > 0
    assert all(isinstance(v, int) for k, v in stat.items() if k != "mode")


def test_no_trail_no_numbers_and_dm_reads_nothing(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    eng, _fake = _engine(tmp_path, _reader([_msg("1.1", "기성금 12억")]))
    begin_live_trail()
    eng.answer("기성금", _ctx(channel_id="", channel=""), terms=["기성금"])
    assert live_stats() == []


# --- 애매한 지칭 ---------------------------------------------------------------------


def test_an_unresolvable_reference_asks_instead_of_guessing():
    assert CONFIRM_MARK in NO_PRIOR_EVIDENCE_TEXT
    ans = Answer(NO_PRIOR_EVIDENCE_TEXT, [], None, 0.0, 0, "clarify")
    assert ans.awaiting_clarification and ans.outcome == "clarify"


def test_an_ambiguous_file_reference_lists_choices_and_asks(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    eng, _fake = _engine(tmp_path, None)
    followup = SimpleNamespace(
        needs_clarification=True,
        choices=["기성정산_11월.xlsx", "기성정산_12월.xlsx"],
        parent_record_ids=["p1"],
        resolution="prior_attachments",
    )
    ans = eng._respond_scoped(
        "아까 그 파일 다시", _ctx(), SimpleNamespace(format_only=False), followup
    )
    assert ans.reason == "clarify" and ans.awaiting_clarification
    assert "기성정산_11월.xlsx" in ans.text and ans.citations == []
