"""B-113 — 파일 이름을 몰라도 현장명·문서 종류·기준월 단서로 rhwp PDF 본문을 연다.

운영 좌표·본문·이름은 쓰지 않는다. 합성 현장 「합성장상」. 사람이 긴 이름의 HWP
(`O 공사팀 업무보고 취합본(2026.11월말 기준)_합성장상.hwp`)를 올리고 승인된 rhwp 앱이 같은
줄기의 PDF 를 스레드에 올린다. PDF 본문에는 **현장명이 없다**. 같은 채널에 본문에
「2026년 11월 기준 업무」 가 적힌 무관한 보고서 14건, 같은 달 다른 현장 보고서, 다른 달 같은
현장 보고서, 질문 낱말을 그대로 담은 채팅·봇에게 한 질문이 함께 있다.

수정 전(단서 지목 없음)에는 PDF 줄이 본문 점수 0 이라 무관한 보고서의 「2026년 11월」 줄에
밀려 근거 상한(TYBot 첨부 35자리)에서 잘렸다 — `test_before_the_fix_the_pdf_was_cut` 가 그
재현이다. 이 파일의 시험은 **모델에 실제로 전달된 `<원문>`** 과 최종 `EvidenceRef` 를 본다.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.test_rhwp_converter_flow import (  # noqa: F401 - autouse 격리 fixture 를 함께 쓴다
    CHANNEL,
    CHANNEL_ID,
    _backfill,
    _ctx,
    _human_hwp,
    _isolated,
    _live,
    _rhwp_pdf,
    _slack_file,
)
from tybot import answer as answer_module
from tybot import attachment_lane_eval as lane_eval
from tybot import channel_context, clarify, evidence_lanes, file_cues, kst
from tybot.access import RequestContext
from tybot.archive import files
from tybot.archive.store import ArchiveStore
from tybot.intent import Intent, parse_period

STEM = "O 공사팀 업무보고 취합본(2026.11월말 기준)_합성장상"
HWP_ID = "F0CUEHWP001"
PDF_ID = "F0CUEPDF001"
#: 업로드는 2026-12-07(KST) — 기준월(11월)과 다르다.
HWP_TS = "1796600000.000100"
PDF_TS = "1796600060.000100"
QUESTION = "합성장상 현장의 2026년 11월 기준 업무보고 내용을 정리해"
TERMS = ["합성장상", "2026년 11월", "업무보고"]
FOLLOWUP = "내가 오늘 얘기했던 것 중에 대답을 못한거에 대해 대답해줘"
BOT = "U0TYBOT001"
#: PDF 본문 — 현장명이 없다. 정답 줄은 질문 낱말을 하나도 갖지 않는다.
REPORT = [
    "O 공사팀 업무보고 취합본",
    "2026.11.30 기준",
    "1. 공정 현황",
    "| 구분 | 계획 | 실적 |",
    "|---|---|---|",
    "| 골조 | 45.0% | 43.2% |",
    "2. 하도급 현황",
    "| 업체 | 공종 | 계약금액 |",
    "|---|---|---|",
    "| 가나건설 | 철근콘크리트 | 1,200백만 |",
    "3. 안전",
    "가. 무재해 210일 달성",
]
GOLD = ("| 골조 | 45.0% | 43.2% |", "| 가나건설 | 철근콘크리트 | 1,200백만 |", "무재해 210일")
OTHER_SITE = "O 공사팀 업무보고 취합본(2026.11월말 기준)_비교현장.pdf"
OTHER_MONTH = "O 공사팀 업무보고 취합본(2026.10월말 기준)_합성장상.pdf"
BODIES = {
    OTHER_SITE: ["O 공사팀 업무보고 취합본", "보고기준 2026년 11월", "| 골조 | 70.0% | 77.7% |"],
    OTHER_MONTH: ["O 공사팀 업무보고 취합본", "2026.10.31 기준", "| 골조 | 30.0% | 30.1% |"],
}
FORBIDDEN = ("77.7%", "30.1%")


@pytest.fixture(autouse=True)
def _bodies(monkeypatch, request):
    request.getfixturevalue("_isolated")  # 그 fixture 의 변환기 뒤에 덮어쓴다

    def fake_convert(filetype, raw):
        assert filetype == "pdf", filetype  # HWP 는 변환하지 않는다
        name = raw.decode().split(":", 1)[1]
        if name.startswith(STEM):
            return list(REPORT)
        if name in BODIES:
            return list(BODIES[name])
        return [f"미수금 현황 2026년 11월 기준 업무 {name} {i}" for i in range(8)]

    monkeypatch.setattr(files, "convert", fake_convert)


def _human(ts: str, text: str) -> dict:
    event = _human_hwp(ts=ts, files=[], text=text)
    event.pop("subtype")
    event.pop("files")
    return event


def _events(*, other_month: bool = True) -> list[dict]:
    events = [
        _human_hwp(
            ts=HWP_TS,
            text="11월 업무보고 올립니다",
            files=[_slack_file(HWP_ID, STEM + ".hwp", "hwp")],
        ),
        _rhwp_pdf(ts=PDF_TS, thread_ts=HWP_TS, files=[_slack_file(PDF_ID, STEM + ".pdf", "pdf")]),
        _human_hwp(
            ts="1796600200.000100",
            text="자료",
            files=[_slack_file("F0CUEOTH001", OTHER_SITE, "pdf")],
        ),
    ]
    if other_month:
        events.append(
            _human_hwp(
                ts="1796600300.000100",
                text="자료",
                files=[_slack_file("F0CUEOTH002", OTHER_MONTH, "pdf")],
            )
        )
    for i in range(14):
        events.append(
            _human_hwp(
                ts=f"17966004{i:02d}.000100",
                text="자료",
                files=[_slack_file(f"F0CUEMIS{i:03d}", f"미수금보고서{i}.pdf", "pdf")],
            )
        )
    # 질문 낱말을 그대로 담은 사람 채팅과, 봇에게 한 질문(사실 근거가 아니다).
    events.append(_human("1796600600.000100", f"<@{BOT}> {QUESTION}"))
    events.append(_human("1796600700.000100", f"<@{BOT}> 합성장상 2026년 11월 하도급 내역 알려줘"))
    for i in range(6):
        events.append(_human(f"17966008{i:02d}.000100", "합성장상 11월 업무보고 확인 부탁드립니다"))
    return events


def _model_input(capture) -> list[str]:
    return lane_eval._evidence_lines(capture)


def _assert_pdf_reached_the_model(ans, lines) -> None:
    """모델에 실제로 간 `<원문>` 에 정답 줄이 있고, 근거·출처가 rhwp PDF 정본이다."""
    for gold in GOLD:
        assert any(gold in ln for ln in lines), (gold, lines[:8])
    assert lane_eval._speaker(lines[0]) == STEM + ".pdf"
    assert not any(lane_eval._speaker(ln) == STEM + ".hwp" for ln in lines)
    # 다른 현장·다른 달 보고서의 숫자는 정답보다 앞서지 않는다(지목 파일이 먼저).
    first_gold = min(i for i, ln in enumerate(lines) if GOLD[0] in ln)
    for bad in FORBIDDEN:
        assert all(i > first_gold for i, ln in enumerate(lines) if bad in ln)
    paths = {ref.document_path for ref in ans.evidence_refs}
    assert any(f"/attachments/{PDF_ID}/" in p for p in paths), paths
    assert not any(HWP_ID in p for p in paths)
    # 출처 줄은 그 PDF 정본(revision 파일) 이다.
    revision = next(Path(p).name for p in paths if f"/attachments/{PDF_ID}/" in p)
    assert any(revision in c for c in ans.citations), ans.citations
    # 봇에게 한 질문 기록은 근거로 가지 않는다.
    assert not any(f"<@{BOT}>" in ln for ln in lines)


def _engine(archive: Path, config: str, *, live=None):
    store = ArchiveStore(archive)
    engine, capture = lane_eval._engine(store, config)
    if live is not None:
        from tybot.specialist_tools import live_channel_messages

        engine._live_reader = lambda ctx, limit: live_channel_messages(
            store, ctx, lambda ch, n: list(live), ctx.channel_id or ctx.channel, limit
        )
    return store, engine, capture


def _channel_ctx() -> RequestContext:
    return RequestContext(
        workspace="tyit", channels=frozenset({CHANNEL}), channel_id=CHANNEL_ID, channel=CHANNEL
    )


# --- 1. 직접 질문 -------------------------------------------------------------------


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_long_filename_report_reaches_the_model_input(tmp_path, config):
    archive = _live(tmp_path, _events())
    _store, engine, capture = _engine(archive, config)
    evidence_lanes.begin_lane_trail()

    ans = engine.answer(QUESTION, _ctx(), terms=list(TERMS))

    _assert_pdf_reached_the_model(ans, _model_input(capture))
    stats = evidence_lanes.lane_trail()[-1]
    assert stats["namedImplied"] == 1 and stats["cueMatched"] == 1


def test_before_the_fix_the_pdf_was_cut(tmp_path, monkeypatch):
    """재현: 단서 지목이 없으면(수정 전) PDF 줄은 무관한 보고서의 「2026년 11월」 줄에 밀려 잘렸다."""
    archive = _live(tmp_path, _events())
    monkeypatch.setattr(file_cues, "match", lambda *_a, **_k: file_cues.CueMatch())
    _store, engine, capture = _engine(archive, "tybot")
    evidence_lanes.begin_lane_trail()

    ans = engine.answer(QUESTION, _ctx(), terms=list(TERMS))

    lines = _model_input(capture)
    assert not any(GOLD[0] in ln for ln in lines)
    assert not any(PDF_ID in ref.document_path for ref in ans.evidence_refs)
    stats = evidence_lanes.lane_trail()[-1]
    assert stats["namedImplied"] == 0
    assert stats["attachmentRejectedByReason"]["over_budget"] > 0


def test_body_cue_alone_finds_the_report(tmp_path):
    """파일명을 말하지 않고 본문 일부(업체·공종)로 물어도 같은 PDF 본문이 간다(B-112 경로)."""
    archive = _live(tmp_path, _events())
    _store, engine, capture = _engine(archive, "tybot")

    ans = engine.answer(
        "가나건설 철근콘크리트 계약금액 얼마야", _ctx(), terms=["가나건설", "철근콘크리트"]
    )

    lines = _model_input(capture)
    assert any(GOLD[1] in ln for ln in lines)
    assert any(PDF_ID in ref.document_path for ref in ans.evidence_refs)


# --- 2. 「오늘 못 답한 것」 재검색 --------------------------------------------------------


def _today_turn(question: str = QUESTION) -> dict:
    return {
        "question": question,
        "outcome": "no_hits",
        "intent_kind": "search",
        "subject_terms": list(TERMS),
        "ts": kst.now().isoformat(timespec="seconds"),
        "record_id": "qa-1",
    }


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_retry_of_todays_unanswered_question_reaches_the_model_input(tmp_path, config):
    archive = _live(tmp_path, _events())
    live = [
        {
            "ts": "2026-12-14 10:00",
            "message_ts": "1796700000.000100",
            "speaker": "질문자",
            "text": f"<@{BOT}> {QUESTION}",
            "is_bot": False,
            "permalink": "https://slack.com/archives/C12345678/p1796700000000100",
        },
        {
            "ts": "2026-12-14 14:15",
            "message_ts": "1796700100.000100",
            "speaker": "질문자",
            "text": f"<@{BOT}> {FOLLOWUP}",
            "is_bot": False,
            "permalink": "https://slack.com/archives/C12345678/p1796700100000100",
        },
    ]
    _store, engine, capture = _engine(archive, config, live=live if config == "tybot" else None)
    turns = channel_context.today_turns([_today_turn()], FOLLOWUP)
    plan = channel_context.resolve_tasks([Intent("search", question=FOLLOWUP, retry_turn=1)], turns)
    task = plan.tasks[0]
    # 복원된 질문은 모델이 옮겨 적은 문장이 아니라 QA 기록의 원래 사용자 질문이다.
    assert plan.retried == 1 and task.question == QUESTION and task.terms == TERMS

    ans = engine.respond(task.question, _channel_ctx(), task)

    lines = _model_input(capture)
    _assert_pdf_reached_the_model(ans, lines)
    assert not any(FOLLOWUP in ln for ln in lines)


# --- 3. 요약·조언 경로, 기준월 ≠ 업로드 날짜 -----------------------------------------------


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_summary_intent_is_not_cut_by_the_upload_window(tmp_path, monkeypatch, config):
    """「정리해」 가 기간 요약으로 분류돼도 업로드(변환) 시각 창이 기준월 보고서를 빼지 않는다."""
    archive = _live(tmp_path, _events())
    # 기간 창이 PDF 를 전부 벗어난 상황(최근 7일 밖에 올라온 11월 보고서).
    monkeypatch.setattr(kst, "period_cutoff", lambda *_a, **_k: "2099-01-01")
    _store, engine, capture = _engine(archive, config)
    intent = Intent("summary", question=QUESTION, days=7)

    ans = engine.respond(QUESTION, _ctx(), intent)

    _assert_pdf_reached_the_model(ans, _model_input(capture))
    assert "사용자가 요청한 형식으로 정리한다" in capture.calls[-1][0].content


def test_summary_method_pins_the_identified_file(tmp_path, monkeypatch):
    archive = _live(tmp_path, _events())
    monkeypatch.setattr(kst, "period_cutoff", lambda *_a, **_k: "2099-01-01")
    _store, engine, capture = _engine(archive, "tybot")

    engine.summarize(_ctx(), days=7, question=QUESTION)

    lines = _model_input(capture)
    assert all(any(g in ln for ln in lines) for g in GOLD)


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_advice_path_uses_the_same_identified_report(tmp_path, config):
    archive = _live(tmp_path, _events())
    _store, engine, capture = _engine(archive, config)

    engine.advise(
        "합성장상 2026년 11월 업무보고 기준으로 다음 달 공정은 어떻게 하는 게 좋을까", _ctx()
    )

    lines = _model_input(capture)
    assert any(GOLD[0] in ln for ln in lines)


# --- 4. 모호하면 되묻는다 · 권한 밖은 존재도 숨긴다 ------------------------------------------


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_ambiguous_month_asks_with_visible_candidates_only(tmp_path, config):
    archive = _live(tmp_path, _events())
    _store, engine, capture = _engine(archive, config)

    ans = engine.answer("합성장상 업무보고 내용을 정리해", _ctx())

    assert ans.reason == "clarify" and ans.awaiting_clarification
    assert ans.context_resolution == answer_module.FILE_AMBIGUOUS_RESOLUTION
    assert STEM + ".pdf" in ans.text and OTHER_MONTH in ans.text
    assert OTHER_SITE not in ans.text
    assert clarify.clarification_line(ans.text).startswith(clarify.CONFIRM_MARK)
    assert capture.calls == []  # 고르기 전에 모델을 부르지 않는다


def test_out_of_scope_channel_files_are_never_named(tmp_path):
    from tests.test_rhwp_converter_flow import PrivateClient

    archive = _live(tmp_path, _events(), client=PrivateClient())
    _store, engine, _capture = _engine(archive, "tybot")
    outsider = RequestContext(workspace="tyit", channels=frozenset({"#다른-채널"}))

    ans = engine.answer("합성장상 업무보고 내용을 정리해", outsider)

    assert "합성장상.pdf" not in ans.text and "취합본" not in ans.text
    assert ArchiveStore(archive).attachment_files(outsider) == []


def _cue_case(attachments, *, deleted=()) -> dict:
    return {"id": "cue", "question": QUESTION, "attachments": attachments, "deleted": list(deleted)}


def test_failed_newer_revision_does_not_revive_the_old_report(tmp_path):
    suite = lane_eval.load_cases()
    name = STEM + ".pdf"
    case = _cue_case(
        [
            {
                "file_id": "F0REVCUE01",
                "name": name,
                "body": REPORT,
                "revision": "r01",
                "converted_at": "2026-12-07T00:00:00+00:00",
            },
            {
                "file_id": "F0REVCUE01",
                "name": name,
                "body": [],
                "revision": "r02",
                "state": "failed",
                "converted_at": "2026-12-08T00:00:00+00:00",
            },
        ]
    )
    store, ctx = lane_eval.build_archive(tmp_path, suite, case)

    assert store.attachment_files(ctx) == []
    assert file_cues.match(QUESTION, store.attachment_files(ctx)).names == ()


def test_deleted_message_report_is_not_a_candidate(tmp_path):
    suite = lane_eval.load_cases()
    case = _cue_case(
        [
            {
                "file_id": "F0DELCUE01",
                "name": STEM + ".pdf",
                "body": REPORT,
                "message_ts": "1792000000.000900",
            }
        ],
        deleted=["1792000000.000900"],
    )
    store, ctx = lane_eval.build_archive(tmp_path, suite, case)

    assert store.attachment_files(ctx) == []


# --- 5. 단서 규칙 ---------------------------------------------------------------------


def test_period_spellings_normalize_to_the_same_month():
    for text in ("2026.11월말", "2026년 11월", "2026-11", "26년 11월", "2026.11.30 기준"):
        assert file_cues.periods(text) == {(2026, 11)}, text


def _cands(*names):
    return [file_cues.FileCandidate(name=n) for n in names]


def test_generic_words_alone_never_pin_a_file():
    cands = _cands(STEM + ".pdf", OTHER_SITE)
    assert file_cues.match("2026년 11월 업무보고 정리해", cands).names == ()
    assert not file_cues.match("업무보고 정리해", cands).ambiguous


def test_other_site_and_other_month_are_excluded():
    got = file_cues.match(QUESTION, _cands(STEM + ".pdf", OTHER_SITE, OTHER_MONTH))
    assert got.names == (STEM + ".pdf",)


def test_body_period_conflict_is_reported():
    cand = file_cues.FileCandidate(name=STEM + ".pdf", opening=("보고기준 2026년 10월",))
    got = file_cues.match(QUESTION, [cand])
    assert got.names == (STEM + ".pdf",)
    assert got.notes and "기준월 표기 불일치" in got.notes[0][1]


def test_many_document_questions_do_not_pin_or_ask():
    got = file_cues.match("합성장상 업무보고 전체 비교해줘", _cands(STEM + ".pdf", OTHER_MONTH))
    assert got.names == () and not got.ambiguous


def test_question_records_are_not_facts():
    assert answer_module.is_request_record(f"<@{BOT}> 합성장상 하도급 내역 알려줘")
    assert answer_module.is_request_record(f"[실시간] <@{BOT}> {FOLLOWUP}")
    assert not answer_module.is_request_record("<@U0PERSON02> 11월 골조 공정률 43.2% 입니다")
    assert not answer_module.is_request_record("합성장상 11월 업무보고 확인 부탁드립니다")


def test_clarify_text_is_one_shared_shape():
    text = channel_context.clarify_text(["주제 A", "주제 B"])
    assert text.endswith("확인 질문: 다시 찾을 질문의 주제를 알려 주세요.")
    assert answer_module.clarification_text(text) == clarify.clarification_line(text)
    assert answer_module.SCOPE_ASK is clarify.SCOPE_ASK


# --- 6. HWP 수집 제외 -------------------------------------------------------------------


def _staging(archive: Path, file_id: str) -> Path:
    return next(archive.glob(f"tyit/*/staging/{file_id}/metadata.json"))


@pytest.mark.parametrize("path", ["live", "backfill"])
def test_hwp_is_not_downloaded_converted_or_published(tmp_path, monkeypatch, path):
    downloaded: list[str] = []
    real = files.download_bytes

    def spy(f, *a, **k):
        downloaded.append(f.name)
        return real(f, *a, **k)

    monkeypatch.setattr(files, "download_bytes", spy)
    events = _events(other_month=False)[:2]
    archive = (_live if path == "live" else _backfill)(tmp_path, events)

    assert STEM + ".hwp" not in downloaded and STEM + ".pdf" in downloaded
    assert not list(archive.glob(f"tyit/*/objects/{HWP_ID}"))
    assert not list(archive.glob(f"tyit/*/archive/attachments/{HWP_ID}"))
    meta = json.loads(_staging(archive, HWP_ID).read_text(encoding="utf-8"))
    assert meta[files.EXCLUDED_KEY] == files.EXCLUDED_HWP and meta["sha256"] is None
    assert meta["origin_message_ts"] == HWP_TS  # 연결용 좌표는 남는다
    raw = "\n".join(p.read_text(encoding="utf-8") for p in archive.glob("tyit/*/archive/raw/*.md"))
    assert "[첨부:변환앱위임]" in raw and HWP_ID in raw
    # rhwp PDF 는 정상 수집·변환되고 근거가 된다.
    assert list(archive.glob(f"tyit/*/archive/attachments/{PDF_ID}/*.md"))


def test_hwp_message_ingest_is_not_partial(tmp_path):
    from tests.test_rhwp_converter_flow import Client, _collector

    collector = _collector(tmp_path)
    result = collector.ingest_event(Client(), _events()[0])

    assert result == "written"


def test_old_hwp_staging_is_not_rewritten_and_backfill_completes(tmp_path):
    """옛 HWP(정책 보류 시절 원본·정본 있음)를 소급이 다시 지나가도 revision 충돌·partial 없음."""
    from tybot.archive import backfill

    archive = _live(tmp_path, _events(other_month=False)[:2])
    meta_path = _staging(archive, HWP_ID)
    old = json.loads(meta_path.read_text(encoding="utf-8"))
    old.update(
        {"error_code": "converter_policy_unknown", "original_state": "retained", "sha256": "a" * 64}
    )
    old.pop(files.EXCLUDED_KEY)
    meta_path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    canonical = archive / next(archive.glob("tyit/*")).name / "archive" / "attachments" / HWP_ID
    canonical.mkdir(parents=True)
    (canonical / "oldrev.md").write_text("옛 HWP 정본(건드리지 않는다)", encoding="utf-8")
    before = meta_path.read_bytes()

    collector_events = _events(other_month=False)[:2]
    counts = []

    def ingest_all():
        from tests.test_rhwp_converter_flow import Client, _collector
        from tybot.archive import backfill_adapter

        collector = _collector(tmp_path)
        ingest = backfill_adapter.make_ingest(
            collector, Client(), resolver=lambda _c, _ch: (CHANNEL, False)
        )
        target = backfill.Target(workspace="tyit", channel_id=CHANNEL_ID, channel=CHANNEL)
        for event in collector_events:
            message = {k: v for k, v in event.items() if k not in ("channel_type", "channel")}
            kept = backfill._collectable(message)
            counts.append(ingest(target, backfill.Found(CHANNEL_ID, str(kept["ts"]), kept)))

    ingest_all()

    assert "partial" not in counts, counts
    assert meta_path.read_bytes() == before
    assert sorted(p.name for p in canonical.iterdir()) == ["oldrev.md"]


def test_hwp_direct_conversion_is_never_allowed():
    from tybot import conversion_policy as cp

    for policy in (cp.from_db([], revision=1), cp.from_db(["A0RHWPAPP01"], revision=1)):
        assert policy.direct_conversion_allowed("hwp") is False
        assert policy.direct_conversion_allowed("hwpx") is False
        assert policy.direct_conversion_allowed("pdf") is True


# --- 7. KST 「오늘·금일」 ----------------------------------------------------------------


def test_today_synonyms_are_one_day():
    assert parse_period("금일 업무 요약해줘") == 1
    assert parse_period("오늘 업무 요약해줘") == 1
    assert kst.mentions_today("금일 얘기한 것 중 못 답한 것")


def test_kst_day_boundary_differs_from_utc():
    just_after = datetime(2026, 12, 14, 15, 30, tzinfo=UTC)  # KST 12-15 00:30
    just_before = datetime(2026, 12, 14, 14, 59, tzinfo=UTC)  # KST 12-14 23:59
    assert kst.today(just_after).isoformat() == "2026-12-15"
    assert kst.today(just_before).isoformat() == "2026-12-14"
    assert kst.period_cutoff(1, just_after) == "2026-12-15"
    assert kst.period_cutoff(7, just_after) == "2026-12-08"


def test_today_turns_use_the_kst_date_not_the_24h_window():
    now = datetime(2026, 12, 14, 15, 10, tzinfo=UTC)  # KST 12-15 00:10
    turns = [
        {"question": "어제 밤 질문", "ts": "2026-12-14T23:50:00+09:00"},
        {"question": "자정 직후 질문", "ts": "2026-12-15T00:05:00+09:00"},
    ]
    kept = channel_context.today_turns(turns, "금일 얘기한 것 중 대답 못한 것", now=now)
    assert [t["question"] for t in kept] == ["자정 직후 질문"]
    # 「오늘」 을 말하지 않으면 24시간 창 그대로다.
    assert len(channel_context.today_turns(turns, "방금 대답 못한 것", now=now)) == 2


def test_planner_block_labels_kst_days():
    now = datetime(2026, 12, 14, 15, 10, tzinfo=UTC)
    block = channel_context.planner_block(
        [
            {"question": "어제 밤 질문", "ts": "2026-12-14T23:50:00+09:00", "outcome": "no_hits"},
            {"question": "자정 직후", "ts": "2026-12-15T00:05:00+09:00", "outcome": "no_hits"},
        ],
        [],
        now=now,
    )
    assert "어제(KST)" in block and "오늘(KST)" in block
    assert "기준 시각: 2026-12-15 00:10 KST" in block


# --- 8. 정체성 · 많은 후보(Codex 검토 보완) -----------------------------------------------


def test_same_name_candidates_in_two_places_are_not_merged():
    a = file_cues.FileCandidate(name=STEM + ".pdf", channel="#a", channel_id="C0A", file_id="F0AAAA01")
    b = file_cues.FileCandidate(name=STEM + ".pdf", channel="#b", channel_id="C0B", file_id="F0BBBB01")
    got = file_cues.match(QUESTION, [a, b])
    assert got.selected == () and got.ambiguous
    assert {c.key for c in got.choices} == {a.key, b.key}
    text = file_cues.clarify_text(got)
    assert text.count(STEM + ".pdf") == 2


def _same_name_case(months) -> dict:
    return _cue_case([
        {
            "file_id": f"F0SAME{m:04d}",
            "name": "합성장상 업무보고.pdf",
            "body": [f"보고기준 2026년 {m}월", f"| 골조 | 계획 | 실적 {m}{m}.{m}% |"],
            "message_ts": f"1792000000.{m:06d}",
        }
        for m in months
    ])


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_the_selected_identity_is_the_only_document_opened(tmp_path, config):
    """같은 이름의 두 파일 중 기준월로 하나를 지목하면, 이름이 같은 다른 파일 본문은 열리지 않는다."""
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _same_name_case([10, 11]))
    engine, capture = lane_eval._engine(store, config)

    ans = engine.answer("합성장상 2026년 11월 업무보고 정리해", ctx)

    lines = _model_input(capture)
    assert any("실적 1111.11%" in ln for ln in lines)
    assert not any("실적 1010.10%" in ln for ln in lines)
    paths = {ref.document_path for ref in ans.evidence_refs}
    assert any("F0SAME0011" in p for p in paths) and not any("F0SAME0010" in p for p in paths)


def test_too_many_equal_candidates_ask_for_the_missing_cue(tmp_path):
    store, ctx = lane_eval.build_archive(
        tmp_path, lane_eval.load_cases(), _same_name_case([6, 7, 8, 9, 10, 11])
    )
    engine, capture = lane_eval._engine(store, "tybot")

    ans = engine.answer("합성장상 업무보고 내용을 정리해", ctx)

    assert ans.reason == "clarify" and ans.awaiting_clarification
    assert "기준월" in clarify.clarification_line(ans.text)
    assert "합성장상 업무보고.pdf" not in ans.text  # 후보 목록을 늘어놓지 않는다
    assert capture.calls == []


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_a_scope_reply_resumes_the_search(tmp_path, config):
    """되물은 문답은 기록에 표지가 남고, 사람의 기준월 보충으로 원래 질문을 다시 찾는다."""
    from tybot.audit import QALog, QARecord

    store, ctx = lane_eval.build_archive(
        tmp_path / "a", lane_eval.load_cases(), _same_name_case([6, 7, 8, 9, 10, 11])
    )
    engine, capture = lane_eval._engine(store, config)
    asked = engine.answer("합성장상 업무보고 내용을 정리해", ctx)
    log = QALog(tmp_path / "qa", write_md=False)
    log.write(QARecord.build(
        workspace="tyit", channel="#c", channel_id="C1", user="U1", user_name="u",
        intent_kind="search", intent_source="llm", hits=0, scope="", citations=[], model=None,
        cost_usd=0.0, elapsed_ms=1, thread_ts="111.1", question="합성장상 업무보고 내용을 정리해",
        reason=asked.reason, answer=asked.text,
        awaiting_clarification=asked.awaiting_clarification,
    ))
    (turn,) = log.context_for_thread("tyit", "C1", "111.1")
    assert turn["awaiting_clarification"] is True and "기준월" in turn["clarification_question"]

    # 분해기가 짧은 답(「2026년 11월」)을 원래 질문의 범위 보충으로 합친 질문.
    resumed = engine.answer("합성장상 업무보고 내용을 정리해 2026년 11월", ctx)

    lines = _model_input(capture)
    assert resumed.reason == "answered"
    assert any("실적 1111.11%" in ln for ln in lines)
    assert not any("실적 1010.10%" in ln for ln in lines)
