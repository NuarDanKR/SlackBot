"""B-108 3b — 채널 질문은 아직 아카이브에 없는 그 채널 대화도 근거 후보로 쓴다.

전에는 실시간 대화를 전문 봇 도구(`fetch_recent_slack`)만 읽었다. 요약이 내부 경로로
바뀌면(B-106) 그 도구가 불리지 않아 「방금 오간 이야기」 가 근거에서 사라진다.

- 후보는 질문 낱말이 걸린 사람 발언만. 프롬프트에 대화를 통째로 넣지 않는다
- 출처는 Slack 메시지 링크(`🔴실시간`), 좌표는 메시지 좌표 — 아카이브 문서 좌표가 아니다
- 권한·봇 발언 제외는 `live_channel_messages` 한 곳에서 한다
- 실시간 조회가 실패해도 아카이브로 답한다
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path
from types import SimpleNamespace

from tybot.access import RequestContext
from tybot.answer import LIVE_MARK, LiveHit, _live_candidates
from tybot.archive.store import ArchiveDoc, ArchiveStore, RawLine, SearchHit
from tybot.evidence_refs import LIVE_MESSAGE, ref_from_hit, refs_from_hits
from tybot.specialist_tools import pick_visible_channel

ROOT = Path(__file__).resolve().parents[1]
CHANNEL_ID = "C0BQYAC28F3"


def _doc(archived_ts: tuple[str, ...] = ()) -> ArchiveDoc:
    lines = [
        RawLine(
            ts="2026-12-10 09:00", speaker="홍길동", text="옛 이야기", lineno=i + 1, message_ts=ts
        )
        for i, ts in enumerate(archived_ts)
    ]
    return ArchiveDoc(
        path=Path("channels/tyit/C0BQYAC28F3.md"),
        workspace="tyit",
        channel="#전산_업무",
        visibility="private",
        acl=frozenset({"#전산_업무"}),
        share_with=frozenset(),
        last_ingested="",
        channel_id=CHANNEL_ID,
        raw_lines=lines,
    )


def _msg(ts: str, text: str, **kw) -> dict:
    base = {
        "ts": "2026-12-10 10:00",
        "message_ts": ts,
        "speaker": "김철수",
        "text": text,
        "is_bot": False,
        "permalink": f"https://slack.com/archives/{CHANNEL_ID}/p{ts.replace('.', '')}",
    }
    base.update(kw)
    return base


# --- 후보 고르기 -------------------------------------------------------------------


def test_only_messages_that_match_the_question_become_candidates():
    got = _live_candidates(
        _doc(),
        [_msg("1.1", "점심 뭐 먹지"), _msg("1.2", "기성금 12억 확정됐습니다")],
        "기성금 얼마야",
    )
    assert [h.line.message_ts for h in got] == ["1.2"]
    assert got[0].line.text.startswith(LIVE_MARK)


def test_already_archived_bot_and_uncoordinated_messages_are_dropped():
    got = _live_candidates(
        _doc(archived_ts=("1.1",)),
        [
            _msg("1.1", "기성금 12억"),  # 이미 아카이브에 있다
            _msg("1.2", "기성금 15억", is_bot=True),  # 봇 발언
            _msg("", "기성금 Canvas 표"),  # 다시 열 좌표가 없다
            _msg("1.4", "기성금 집행 72%"),
        ],
        "기성금",
    )
    assert [h.line.message_ts for h in got] == ["1.4"]


def test_newest_first_up_to_the_cap_then_read_in_time_order():
    messages = [_msg(f"1.{i}", f"기성금 보고 {i}") for i in range(1, 13)]
    got = _live_candidates(_doc(), messages, "기성금", limit=3)
    assert [h.line.message_ts for h in got] == ["1.10", "1.11", "1.12"]


def test_live_text_goes_through_the_same_masker():
    got = _live_candidates(_doc(), [_msg("1.1", "기성금 담당 010-1234-5678 로 연락")], "기성금")
    assert "010-1234-5678" not in got[0].line.text


def test_no_document_or_no_query_words_means_no_candidates():
    assert _live_candidates(None, [_msg("1.1", "기성금")], "기성금") == []
    assert _live_candidates(_doc(), [_msg("1.1", "기성금")], "") == []


# --- 출처와 좌표 -------------------------------------------------------------------


def test_a_live_hit_cites_the_slack_message_and_keeps_a_message_coordinate():
    (hit,) = _live_candidates(_doc(), [_msg("1700000000.000100", "기성금 12억")], "기성금")
    assert hit.citation().startswith("🔴실시간 <https://slack.com/archives/")
    ref = ref_from_hit(hit, ROOT)
    assert ref.kind == LIVE_MESSAGE and ref.message_ts == "1700000000.000100"
    assert ref.channel_id == CHANNEL_ID and not ref.document_path


def test_two_live_messages_are_two_refs():
    hits = _live_candidates(_doc(), [_msg("1.1", "기성금 a"), _msg("1.2", "기성금 b")], "기성금")
    assert len(refs_from_hits(hits, ROOT)) == 2


def test_an_archive_hit_is_still_an_archive_line():
    hit = SearchHit(doc=_doc(), line=RawLine("2026-12-10 09:00", "홍", "기성금", 3), score=1)
    assert not isinstance(hit, LiveHit) and not getattr(hit, "is_live", False)


def test_the_requesting_channel_is_picked_by_id():
    store = SimpleNamespace(
        visible_docs=lambda ctx: [
            SimpleNamespace(channel="#전산_공지", channel_id="C1"),
            SimpleNamespace(channel="#전산_업무", channel_id=CHANNEL_ID),
        ]
    )
    assert pick_visible_channel(store, None, CHANNEL_ID).channel == "#전산_업무"


def test_recent_messages_carries_the_message_coordinate():
    src = (ROOT / "src/tybot/slack/pilot.py").read_text(encoding="utf-8")
    assert '"message_ts": ts,' in src
    assert "live_reader=live_reader," in src


# --- 답변 경로 ---------------------------------------------------------------------


def _write(tmp_path, line: str) -> None:
    today = _dt.date.today()
    path = tmp_path / "channels" / "tyit" / f"{CHANNEL_ID}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '---\nworkspace: tyit\nchannel: "#전산_업무"\n'
        f"channel_id: {CHANNEL_ID}\nsource_date: {today}\nvisibility: private\n"
        "acl: [#전산_업무]\ndoc_count: 1\n"
        f"last_ingested: {today}T17:00+09:00\n"
        "---\n\n## 요약\n-\n\n## 원문 (자동 취합, 편집 금지)\n"
        f"> [{today} 09:00] 홍길동: {line}\n",
        encoding="utf-8",
    )


class _Fake:
    name = "anthropic"

    def __init__(self):
        self.calls = []

    def complete(self, spec, messages, *, max_tokens=1024, temperature=0.0):
        from tybot.gateway.base import LLMResponse

        self.calls.append(list(messages))
        text = "기성금은 12억입니다."
        if "SOURCE_번호" in messages[-1].content:
            text += " [[SOURCE_1]]"
        return LLMResponse(text, spec.model, self.name, 200, 40, 0.001)


def _engine(tmp_path, live_reader):
    from tybot.answer import AnswerEngine
    from tybot.gateway.base import ModelSpec, Sensitivity
    from tybot.gateway.cost import CostGuard
    from tybot.gateway.router import Router

    fake = _Fake()
    router = Router(
        providers={"anthropic": fake},
        registry={
            "claude-sonnet-5": ModelSpec(
                "claude-sonnet-5", "anthropic", 3.0, 15.0, Sensitivity.CONFIDENTIAL
            )
        },
        cost_guard=CostGuard(10.0),
    )
    store = ArchiveStore(tmp_path)
    eng = AnswerEngine(
        store,
        router,
        allow_master_business_answers=True,
        live_reader=(lambda ctx, limit: live_reader(store, ctx, limit)) if live_reader else None,
    )
    return eng, fake


def _ctx(**kw) -> RequestContext:
    base = {
        "workspace": "tyit",
        "channels": frozenset({"#전산_업무"}),
        "channel_id": CHANNEL_ID,
        "channel": "#전산_업무",
        "user_id": "U1",
    }
    base.update(kw)
    return RequestContext(**base)


def _reader(messages):
    def read(store, ctx, limit):
        from tybot.specialist_tools import live_channel_messages

        return live_channel_messages(
            store, ctx, lambda ch, n: list(messages), ctx.channel_id or ctx.channel, limit
        )

    return read


def test_a_channel_question_answers_from_a_live_message_with_a_slack_source(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    eng, fake = _engine(tmp_path, _reader([_msg("1700000000.000100", "기성금 12억 확정")]))

    ans = eng.answer("기성금 확정 금액", _ctx(), terms=["기성금"])

    assert ans.reason == "answered"
    prompt = str(fake.calls[-1][-1].content)
    assert f"{LIVE_MARK} 기성금 12억 확정" in prompt
    assert any(c.startswith("🔴실시간 <https://slack.com/archives/") for c in ans.citations)
    assert any(r.kind == LIVE_MESSAGE for r in ans.evidence_refs)


def test_a_live_failure_falls_back_to_the_archive(tmp_path):
    _write(tmp_path, "기성금 집행률 72% 보고")

    def broken(store, ctx, limit):
        raise RuntimeError("slack down")

    eng, _fake = _engine(tmp_path, broken)
    ans = eng.answer("기성금 집행률", _ctx(), terms=["기성금"])
    assert ans.reason == "answered"
    assert not any("실시간" in c for c in ans.citations)


def test_a_dm_question_does_not_read_live_channels(tmp_path):
    _write(tmp_path, "기성금 집행률 72% 보고")
    called = []

    def spy(store, ctx, limit):
        called.append(ctx)
        return None, []

    eng, _fake = _engine(tmp_path, spy)
    eng.answer("기성금 집행률", _ctx(channel_id="", channel=""), terms=["기성금"])
    assert called == []


def test_live_evidence_is_never_answered_from_the_response_cache(tmp_path):
    """실시간 대화는 매번 다시 읽어야 한다. 캐시가 붙으면 바뀐 대화에 옛 답이 나간다."""
    from tybot.answer import _response_cache_scope

    (hit,) = _live_candidates(_doc(), [_msg("1.1", "기성금 12억")], "기성금")
    assert _response_cache_scope(_ctx(), [hit], tmp_path, namespace="tybot") is None


# --- 「요약해줘」 -------------------------------------------------------------------


def _today_msg(ts: str, text: str, days_ago: int = 0, **kw) -> dict:
    day = _dt.date.today() - _dt.timedelta(days=days_ago)
    return _msg(ts, text, **kw) | {"ts": f"{day} 10:00"}


def test_period_live_hits_use_the_period_not_question_words():
    from tybot.answer import _live_period_hits

    cutoff = (_dt.date.today() - _dt.timedelta(days=7)).isoformat()
    got = _live_period_hits(
        _doc(archived_ts=("1.0",)),
        [
            _today_msg("0.9", "지난달 이야기", days_ago=30),
            _today_msg("1.0", "이미 아카이브"),
            _today_msg("1.1", "봇 말", is_bot=True),
            _today_msg("1.2", "오늘 현장 점검 완료"),
        ],
        cutoff=cutoff,
        terms=None,
    )
    assert [h.line.message_ts for h in got] == ["1.2"]
    narrowed = _live_period_hits(
        _doc(), [_today_msg("1.2", "오늘 현장 점검 완료")], cutoff=cutoff, terms=["기성금"]
    )
    assert narrowed == []  # 주제어가 있으면 걸린 것만


def test_a_channel_summary_includes_unarchived_talk_with_a_slack_source(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    eng, fake = _engine(tmp_path, _reader([_today_msg("1700000000.000100", "기성금 12억 확정")]))

    ans = eng.summarize(_ctx(), days=7)

    assert ans.reason == "answered"
    prompt = str(fake.calls[-1][-1].content)
    assert f"{LIVE_MARK} 기성금 12억 확정" in prompt and "주간 회의 일정 공유" in prompt
    assert any(c.startswith("🔴실시간 <https://slack.com/archives/") for c in ans.citations)


def test_a_new_channel_with_no_archive_yet_can_still_be_summarized(tmp_path):
    _write(tmp_path, "옛 이야기")  # 기간 밖으로 밀어낸다
    path = tmp_path / "channels" / "tyit" / f"{CHANNEL_ID}.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace(str(_dt.date.today()) + " 09:00", "2020-01-01 09:00"),
        encoding="utf-8",
    )
    eng, _fake = _engine(tmp_path, _reader([_today_msg("1.5", "오늘 타설 완료")]))
    ans = eng.summarize(_ctx(), days=7)
    assert ans.reason == "answered"
    assert all("실시간" in c for c in ans.citations if "📄" not in c)


def test_summary_live_respects_dm_workspace_filter_and_failures(tmp_path):
    _write(tmp_path, "주간 회의 일정 공유")
    called = []

    def spy(store, ctx, limit):
        called.append(ctx)
        raise RuntimeError("slack down")

    eng, _fake = _engine(tmp_path, spy)
    eng.summarize(_ctx(channel_id="", channel=""), days=7)
    assert called == []  # DM 에서는 채널 대화를 읽지 않는다
    eng.summarize(_ctx(), days=7, workspace_filter=frozenset({"mgmt"}))
    assert called == []  # 필터가 이 채널을 뺐다
    ans = eng.summarize(_ctx(), days=7)
    assert len(called) == 1 and ans.reason == "answered"  # 실패해도 아카이브로 요약
