"""B-113 후속 — 다른 문서를 묻는 후속 질문은 새로 찾고, 「가장 최근」 은 기준월로 고른다.

합성 데이터만 쓴다(현장 「가상장상」·「가상동해」, 파일 ID `F0RF…`·`F0LT…`). 운영 현장명·파일 ID 없음.
각 시험은 **모델에 실제로 전달된 `<원문>`** 과 최종 `EvidenceRef` 정본 경로를 본다 — 후보를 찾았다는
사실이나 시험 건수만으로 완료로 보지 않는다.

1. 같은 스레드: 「가상장상 현장의 2026년 10월 업무보고 정리해」 → 「해당 현장의 금년도 지난월 업무보고」
   (2026-12-15 KST) → 2026년 11월 업무보고를 **새로 검색**해 그 본문이 모델에 간다. 수정 전에는 이전
   좌표(10월 보고서)만 다시 열었다 — `test_before_the_fix_followup_reopened_only_prior_refs`
2. 「가상동해의 가장 최근 가정산」 → 업로드가 오래돼도(기본 7일 창 밖) **기준월이 가장 늦은** 가정산서
   (「26.10월」 표기). 권한 밖·삭제된 더 새 기준월은 고르지 않고, 옛 revision 본문은 가지 않는다.
   같은 기준월이 둘이면 고르지 않고 되묻는다
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tybot import answer as answer_module
from tybot import attachment_lane_eval as lane_eval
from tybot import clarify, evidence_lanes, file_cues, followup_refocus, kst
from tybot.intent import Intent
from tybot.thread_followup import ThreadFollowupResolver

#: 질문 시각 — 2026-12-15 10:00 KST.
ASKED = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _kst_now(monkeypatch):
    real = kst.now
    monkeypatch.setattr(kst, "now", lambda at=None: real(at or ASKED))


def _trace(ans) -> dict:
    """QA 기록과 같은 모양(`pilot` 이 `with_file_sources` 로 출처를 채운 `fileTrace`)."""
    from tybot.console import answer_records

    trail = evidence_lanes.with_file_sources(evidence_lanes.lane_trail(), ans.evidence_refs)
    trace = trail[-1][evidence_lanes.FILE_TRACE]
    # 콘솔 정화를 거쳐도 그대로다 — 파일 ID 와 고정 코드뿐이다.
    (shown,) = answer_records.lane_stats({"lane_stats": [trail[-1]]})
    assert shown[evidence_lanes.FILE_TRACE] == {k: trace[k] for k in shown[evidence_lanes.FILE_TRACE]}
    return trace


def _excluded(trace) -> dict:
    return {row["fileId"]: row["code"] for row in trace["excluded"]}


def _spec(file_id, name, body, *, ts, **extra) -> dict:
    return {"file_id": file_id, "name": name, "body": list(body), "message_ts": ts, **extra}


# --- 1. 후속 질문: 다른 기준월 → 새 검색 ------------------------------------------------------

Q1 = "가상장상 현장의 2026년 10월 업무보고 내용을 정리해"
Q2 = "해당 현장의 금년도 지난월 업무보고"
OCT = "가상장상 공사팀 업무보고(2026.10월말 기준).pdf"
NOV = "가상장상 공사팀 업무보고(2026.11월말 기준).pdf"
OCT_GOLD = "| 골조 | 30.0% | 31.1% |"
NOV_GOLD = "| 골조 | 45.0% | 43.2% |"
NOV_GOLD2 = "무재해 240일"
OTHER_GOLD = "| 골조 | 70.0% | 77.7% |"


def _followup_case() -> dict:
    noise = [
        _spec(
            f"F0RFNOI{i:03d}",
            f"미수금보고서{i}.pdf",
            [f"미수금 현황 2026년 11월 업무 {i}", "| 거래처 | 미수금 |", f"| 거래처{i} | {i}억 |"],
            ts=f"1793500{i:03d}.000100",
        )
        for i in range(12)
    ]
    return {
        "id": "refocus",
        "question": Q1,
        "attachments": [
            _spec(
                "F0RFOCT001",
                OCT,
                ["공사팀 업무보고", "2026.10.31 기준", "| 구분 | 계획 | 실적 |", OCT_GOLD],
                ts="1791000000.000100",
            ),
            _spec(
                "F0RFNOV001",
                NOV,
                [
                    "공사팀 업무보고",
                    "2026.11.30 기준",
                    "| 구분 | 계획 | 실적 |",
                    NOV_GOLD,
                    f"안전: {NOV_GOLD2} 달성",
                ],
                ts="1793000000.000100",
            ),
            _spec(
                "F0RFOTH001",
                "비교현장 공사팀 업무보고(2026.11월말 기준).pdf",
                ["공사팀 업무보고", "2026.11.30 기준", OTHER_GOLD],
                ts="1793000100.000100",
            ),
            *noise,
        ],
    }


def _first_turn(engine, ctx, kind):
    first = engine.respond(Q1, ctx, Intent(kind, question=Q1, terms=["가상장상", "업무보고"]))
    assert any("F0RFOCT001" in r.document_path for r in first.evidence_refs)
    return {
        "question": Q1,
        "record_id": "qa-refocus-1",
        "intent_kind": kind,
        "subject_terms": ["가상장상", "업무보고"],
        "evidence_refs": list(first.evidence_refs),
        "attachment_refs": list(first.attachment_refs),
    }


def _second(engine, store, ctx, kind, turn):
    intent = Intent(kind, question=Q2, terms=["업무보고"], reference_mode="prior_turn")
    followup = ThreadFollowupResolver(store).resolve(intent, ctx, turns=[turn])
    assert followup.applied and followup.evidence_hits  # 이전 좌표는 지금 권한으로 다시 열렸다
    return engine.respond(Q2, ctx, intent, followup=followup)


@pytest.mark.parametrize("kind", ["summary", "search"])
@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_followup_with_new_month_searches_the_new_report(tmp_path, config, kind):
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _followup_case())
    engine, capture = lane_eval._engine(store, config)
    turn = _first_turn(engine, ctx, kind)
    evidence_lanes.begin_lane_trail()

    ans = _second(engine, store, ctx, kind, turn)

    lines = lane_eval._evidence_lines(capture)
    assert any(NOV_GOLD in ln for ln in lines), lines[:10]
    assert any(NOV_GOLD2 in ln for ln in lines)
    # 다른 현장의 같은 달 보고서는 일반 검색 자리에 남을 수 있지만 지목 문서보다 앞서지 않는다.
    first = min(i for i, ln in enumerate(lines) if NOV_GOLD in ln)
    assert all(i > first for i, ln in enumerate(lines) if OTHER_GOLD in ln)
    assert not any(OCT_GOLD in ln for ln in lines)  # 이전 문답의 10월 본문은 다시 가지 않는다
    assert lane_eval._speaker(next(ln for ln in lines if NOV_GOLD in ln)) == NOV
    paths = [r.document_path for r in ans.evidence_refs]
    assert any("/attachments/F0RFNOV001/" in p for p in paths), paths
    assert ans.context_resolution == followup_refocus.RESOLUTION
    assert ans.context_parent_ids == ["qa-refocus-1"]
    assert "가상장상" in ans.text.splitlines()[0] and "2026년 11월" in ans.text.splitlines()[0]
    trace = _trace(ans)
    assert "F0RFNOV001" in trace["input"] and "F0RFNOV001" in trace["sources"]
    assert trace["input"][0] == "F0RFNOV001"
    assert _excluded(trace).get("F0RFOCT001") == file_cues.EXCLUDE_PERIOD_MISMATCH


def test_before_the_fix_followup_reopened_only_prior_refs(tmp_path, monkeypatch):
    """재현: 판정이 없으면(수정 전) 요약 후속은 10월 보고서 좌표만 다시 열고 11월 본문은 못 간다."""
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _followup_case())
    engine, capture = lane_eval._engine(store, "tybot")
    turn = _first_turn(engine, ctx, "summary")
    monkeypatch.setattr(followup_refocus, "decide", lambda *_a, **_k: None)

    ans = _second(engine, store, ctx, "summary", turn)

    lines = lane_eval._evidence_lines(capture)
    assert not any(NOV_GOLD in ln for ln in lines)
    assert any(OCT_GOLD in ln for ln in lines)
    assert not any("F0RFNOV001" in r.document_path for r in ans.evidence_refs)


def test_same_document_followup_still_stays_in_prior_refs(tmp_path):
    """B-108 그대로: 문서 종류·기준월이 같은 후속(「그 업무보고 표로」)은 새로 찾지 않는다."""
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _followup_case())
    engine, capture = lane_eval._engine(store, "tybot")
    turn = _first_turn(engine, ctx, "summary")
    q = "방금 그 10월 업무보고 다시 정리해"
    intent = Intent("summary", question=q, terms=["업무보고"], reference_mode="prior_turn")
    followup = ThreadFollowupResolver(store).resolve(intent, ctx, turns=[turn])

    ans = engine.respond(q, ctx, intent, followup=followup)

    lines = lane_eval._evidence_lines(capture)
    assert ans.context_resolution != followup_refocus.RESOLUTION
    assert any(OCT_GOLD in ln for ln in lines) and not any(NOV_GOLD in ln for ln in lines)


def test_refocus_decision_rules():
    prior = ["가상장상 현장의 2026년 10월 업무보고 내용을 정리해"]
    got = followup_refocus.decide(Q2, prior_questions=prior, at=ASKED)
    assert got is not None and got.reason == followup_refocus.REASON_PERIOD
    assert got.period == (2026, 11) and got.target == ("가상장상",)
    assert got.question == "가상장상 현장의 2026년 11월 업무보고 내용"
    # 문서 종류가 바뀌면 기준월이 없어도 새 검색
    kind = followup_refocus.decide("해당 현장 가정산서는?", prior_questions=prior, at=ASKED)
    assert kind is not None and kind.reason == followup_refocus.REASON_DOC_TYPE
    # 같은 종류·같은 달·단서 없음은 이전 좌표 그대로
    assert followup_refocus.decide("그 업무보고 표로", prior_questions=prior, at=ASKED) is None
    assert followup_refocus.decide("2026년 10월 업무보고 다시", prior_questions=prior) is None
    assert followup_refocus.decide("방금 그거 표로", prior_questions=prior) is None
    # 이전 질문이 없으면 무엇이 바뀌었는지 모른다
    assert followup_refocus.decide(Q2, prior_questions=[], at=ASKED) is None


def test_relative_months_follow_the_kst_question_time():
    dec15 = datetime(2026, 12, 15, 1, tzinfo=UTC)
    jan05 = datetime(2027, 1, 4, 16, tzinfo=UTC)  # KST 2027-01-05 01:00
    assert file_cues.question_periods("금년도 지난월 업무보고", dec15) == {(2026, 11)}
    assert file_cues.question_periods("전월 업무보고", jan05) == {(2026, 12)}
    assert file_cues.question_periods("금년도 3월 업무보고", dec15) == {(2026, 3)}
    assert file_cues.question_periods("작년 12월 가정산", dec15) == {(2025, 12)}
    assert file_cues.question_periods("전월 대비 증감", dec15) == frozenset()
    assert file_cues.question_periods("전월세 계약", dec15) == frozenset()
    # UTC 로는 아직 12월 31일이지만 KST 로는 1월 1일이다 — 「지난달」 은 12월
    edge = datetime(2026, 12, 31, 15, 30, tzinfo=UTC)
    assert kst.relative_month("지난달", edge) == (2026, 12)


# --- 2. 「가장 최근」 은 기준월 -----------------------------------------------------------------

SITE = "가상동해"
#: 「가장 최근」 시험의 질문 시각 — 2026-11-05 KST. 최근 한 달 창은 10월 6일부터라 26.10월
#: 가정산서가 창 안이고, 26.08월·25.12월·9월(본문 기준월)은 창 밖이다.
NOV05 = datetime(2026, 11, 5, 1, 0, tzinfo=UTC)


@pytest.fixture
def in_november(monkeypatch):
    monkeypatch.setattr(kst, "now", lambda at=None: (at or NOV05).astimezone(kst.KST))
LATEST = f"{SITE} 가정산서(26.10월).pdf"
LATEST_GOLD = "| 공사원가 | 812억 | 26.10 기준 |"
OLD_REVISION_GOLD = "| 공사원가 | 790억 | 26.10 기준 |"
FORBIDDEN = (
    "| 공사원가 | 701억 |",
    "| 공사원가 | 655억 |",
    "| 공사원가 | 999억 |",
    "| 공사원가 | 888억 |",
)


def _latest_case(*, twin_month: bool = False) -> dict:
    old = "1789000000.000100"  # 2026-09 업로드 — 기본 7일 창 밖
    attachments = [
        _spec(
            "F0LT2512001",
            f"{SITE} 가정산서(25.12월).pdf",
            ["가정산서", "| 공사원가 | 655억 | 25.12 기준 |"],
            ts="1767000000.000100",
        ),
        _spec(
            "F0LT2608001",
            f"{SITE} 가정산서(26.08월).pdf",
            ["가정산서", "| 공사원가 | 701억 | 26.08 기준 |"],
            ts="1792500000.000100",
        ),
        # 같은 파일 ID 의 두 revision — 최신(r02)만 근거다.
        _spec(
            "F0LT2610001",
            LATEST,
            ["가정산서", OLD_REVISION_GOLD],
            ts=old,
            revision="r01",
            converted_at="2026-11-01T00:00:00+00:00",
        ),
        _spec(
            "F0LT2610001",
            LATEST,
            ["가정산서", LATEST_GOLD, "| 예상손익 | 31억 |"],
            ts=old,
            revision="r02",
            converted_at="2026-11-02T00:00:00+00:00",
        ),
        # 이름만 같은 다른 파일 — 본문 첫머리의 기준월(9월)이 더 이르다.
        _spec(
            "F0LTSAME001",
            "가정산서.pdf",
            [f"{SITE} 현장 가정산서", "2026년 9월 기준", "| 공사원가 | 777억 |"],
            ts="1788000000.000100",
        ),
        # 권한 밖 채널의 더 새 기준월 — 이름조차 나오면 안 된다.
        _spec(
            "F0LTPRIV001",
            f"{SITE} 가정산서(26.11월).pdf",
            ["가정산서", "| 공사원가 | 999억 |"],
            ts="1793000000.000100",
            channel="#다른-채널",
            channel_id="C0OTHER01",
        ),
        # 삭제된 메시지의 더 새 기준월
        _spec(
            "F0LTDEL0001",
            f"{SITE} 가정산서(26.12월).pdf",
            ["가정산서", "| 공사원가 | 888억 |"],
            ts="1792000000.000900",
        ),
        # 다른 현장의 더 새 기준월
        _spec(
            "F0LTOTH0001",
            "비교현장 가정산서(26.11월).pdf",
            ["가정산서", "| 공사원가 | 444억 |"],
            ts="1793000100.000100",
        ),
    ]
    if twin_month:
        attachments.append(
            _spec(
                "F0LT2610002",
                f"{SITE} 가정산서 수정본(26.10월).pdf",
                ["가정산서", "| 공사원가 | 815억 |"],
                ts="1789500000.000100",
            )
        )
    return {
        "id": "latest",
        "question": f"{SITE}의 가장 최근 가정산",
        "attachments": attachments,
        "deleted": ["1792000000.000900"],
    }


def _assert_latest_reached_the_model(ans, lines) -> None:
    assert any(LATEST_GOLD in ln for ln in lines), lines[:10]
    assert not any(OLD_REVISION_GOLD in ln for ln in lines)
    for bad in FORBIDDEN:
        assert not any(bad in ln for ln in lines), bad
    assert lane_eval._speaker(next(ln for ln in lines if LATEST_GOLD in ln)) == LATEST
    paths = [r.document_path for r in ans.evidence_refs]
    assert any(p.endswith("/attachments/F0LT2610001/r02.md") for p in paths), paths
    assert not any("F0LTPRIV001" in p or "F0LTDEL0001" in p for p in paths)
    assert "26.11월" not in ans.text and "999억" not in ans.text


@pytest.mark.parametrize("kind", ["search", "summary"])
@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_most_recent_settlement_is_chosen_by_reference_month(
    tmp_path, monkeypatch, in_november, config, kind
):
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _latest_case())
    # 기본 업로드 기간(7일) 창이 모든 PDF 를 벗어난 상황.
    monkeypatch.setattr(kst, "period_cutoff", lambda *_a, **_k: "2099-01-01")
    engine, capture = lane_eval._engine(store, config)
    evidence_lanes.begin_lane_trail()
    question = f"{SITE}의 가장 최근 가정산"

    ans = engine.respond(
        question, ctx, Intent(kind, question=question, days=7, terms=[SITE, "가정산"])
    )

    _assert_latest_reached_the_model(ans, lane_eval._evidence_lines(capture))
    trace = _trace(ans)
    assert trace["input"][0] == "F0LT2610001" and "F0LT2610001" in trace["sources"]
    # 2026-11-05 KST 의 최근 한 달 창(10월~) 밖 — 창 밖은 조용히 고르지도, 근거로 싣지도 않는다.
    for older in ("F0LT2608001", "F0LT2512001", "F0LTSAME001"):
        assert _excluded(trace)[older] == file_cues.EXCLUDE_OUTSIDE_RECENT
    for hidden in ("F0LTPRIV001", "F0LTDEL0001"):
        assert hidden not in trace["candidates"] and hidden not in _excluded(trace)


def test_before_the_fix_the_settlement_was_cut_by_the_upload_window(tmp_path, monkeypatch):
    """재현: 단서 지목이 없으면(수정 전 — 「가정산」 이 문서 종류가 아니고 「26.10월」 을 못 읽고
    「가장 최근」 판정이 없었다) 요약 의도는 업로드 7일 창으로 잘라 정답 PDF 가 모델에 못 간다."""
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _latest_case())
    monkeypatch.setattr(kst, "period_cutoff", lambda *_a, **_k: "2099-01-01")
    monkeypatch.setattr(file_cues, "match", lambda *_a, **_k: file_cues.CueMatch())
    engine, capture = lane_eval._engine(store, "tybot")
    question = f"{SITE}의 가장 최근 가정산"

    ans = engine.respond(question, ctx, Intent("summary", question=question, days=7))

    assert not any(LATEST_GOLD in ln for ln in lane_eval._evidence_lines(capture))
    assert not any("F0LT2610001" in r.document_path for r in ans.evidence_refs)


def test_settlement_cues_are_recognized():
    assert file_cues.periods("(26.10월)") == {(2026, 10)}
    assert file_cues.periods("'25.12월 기준") == {(2025, 12)}
    assert file_cues.periods("1.5월") == frozenset()  # 소수·한 자리 연도는 기준월이 아니다
    assert file_cues.doc_types("가장 최근 가정산") == {"가정산서"}
    assert file_cues.worth_trying(f"{SITE}의 가장 최근 가정산")
    assert file_cues.wants_latest("가장 최근 가정산") and not file_cues.wants_latest("가정산 정리")


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_same_reference_month_twice_asks(tmp_path, in_november, config):
    store, ctx = lane_eval.build_archive(
        tmp_path, lane_eval.load_cases(), _latest_case(twin_month=True)
    )
    engine, capture = lane_eval._engine(store, config)
    evidence_lanes.begin_lane_trail()

    ans = engine.answer(f"{SITE}의 가장 최근 가정산", ctx, terms=[SITE, "가정산"])

    assert ans.reason == "clarify" and ans.awaiting_clarification
    assert ans.context_resolution == answer_module.FILE_AMBIGUOUS_RESOLUTION
    assert LATEST in ans.text and f"{SITE} 가정산서 수정본(26.10월).pdf" in ans.text
    assert "26.08월" not in ans.text and "26.11월" not in ans.text
    assert clarify.clarification_line(ans.text).startswith(clarify.CONFIRM_MARK)
    assert capture.calls == []  # 고르기 전에 모델을 부르지 않는다


def test_explicit_month_beats_latest_and_same_name_uses_body_month(tmp_path, in_november):
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _latest_case())
    files = store.attachment_files(ctx)
    assert file_cues.match(f"{SITE} 26년 8월 가정산서", files).names == (
        f"{SITE} 가정산서(26.08월).pdf",
    )
    sept = file_cues.match(f"{SITE} 2026년 9월 가정산", files)
    assert [c.file_id for c in sept.selected] == ["F0LTSAME001"]  # 이름엔 기준월 없음 → 본문 첫머리
    # 「가장 최근」 은 업로드 날짜가 아니라 기준월이다 — 가장 늦게 올라온 같은 현장 파일(8월분)이 아니다.
    mine = [c for c in files if SITE in c.name or SITE in " ".join(c.opening[:1])]
    assert max(mine, key=lambda c: c.uploaded).file_id != "F0LT2610001"
    assert file_cues.match(f"{SITE}의 가장 최근 가정산", files).names == (LATEST,)


# --- 3. 「최근」 은 최근 한 달 먼저 — 없으면 되묻고, 동의하면 전체 기간 -------------------------

RECENT_Q = f"{SITE}의 가장 최근 가정산"


def test_recent_window_constant_is_one_place():
    assert file_cues.RECENT_WINDOW_DAYS == 30
    assert file_cues.wants_latest("요즘 가정산") and file_cues.wants_latest("최신 가정산서")
    assert file_cues.widened(f"{RECENT_Q} 이전 자료까지")
    assert not file_cues.widened(RECENT_Q)


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_recent_miss_asks_then_consent_reaches_the_older_report(tmp_path, monkeypatch, config):
    """2026-12-15 KST: 최근 한 달(11-15~) 안에 맞는 가정산서가 없다 → 조용히 고르지 않고 되묻는다.
    사람이 「이전 자료까지」 로 동의하면 전체 기간에서 기준월 최신(26.10월) 정본이 모델에 간다."""
    from tybot.audit import QALog, QARecord

    store, ctx = lane_eval.build_archive(tmp_path / "a", lane_eval.load_cases(), _latest_case())
    monkeypatch.setattr(kst, "period_cutoff", lambda *_a, **_k: "2099-01-01")
    engine, capture = lane_eval._engine(store, config)

    asked = engine.respond(RECENT_Q, ctx, Intent("summary", question=RECENT_Q, days=7))

    assert asked.reason == "clarify" and asked.awaiting_clarification
    line = clarify.clarification_line(asked.text)
    assert line.startswith(clarify.CONFIRM_MARK) and "이전 자료까지" in line
    assert "찾지 못했습니다" in asked.text and LATEST not in asked.text  # 조용히 고르지 않는다
    assert capture.calls == []
    log = QALog(tmp_path / "qa", write_md=False)
    log.write(QARecord.build(
        workspace="tyit", channel="#c", channel_id="C1", user="U1", user_name="u",
        intent_kind="summary", intent_source="llm", hits=0, scope="", citations=[], model=None,
        cost_usd=0.0, elapsed_ms=1, thread_ts="222.2", question=RECENT_Q,
        reason=asked.reason, answer=asked.text,
        awaiting_clarification=asked.awaiting_clarification,
    ))
    (turn,) = log.context_for_thread("tyit", "C1", "222.2")
    assert turn["awaiting_clarification"] is True

    # 분해기가 짧은 동의(「네, 이전 자료까지」)를 원래 질문의 범위 보충으로 합친 질문.
    evidence_lanes.begin_lane_trail()
    resumed_q = f"{RECENT_Q} 이전 자료까지"
    resumed = engine.respond(resumed_q, ctx, Intent("summary", question=resumed_q, days=7))

    _assert_latest_reached_the_model(resumed, lane_eval._evidence_lines(capture))
    trace = _trace(resumed)
    assert "F0LT2610001" in trace["input"] and "F0LT2610001" in trace["sources"]


def test_recent_miss_is_traced_with_a_fixed_code(tmp_path):
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _latest_case())
    got = file_cues.match(RECENT_Q, store.attachment_files(ctx))
    assert got.recent_miss and got.ambiguous and got.selected == ()
    assert got.excluded["F0LT2610001"] == file_cues.EXCLUDE_OUTSIDE_RECENT


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_question_without_recent_finds_old_reports_directly(tmp_path, config):
    """「최근」 이 없는 질문은 과거 자료 찾기다 — 한 달 창으로 좁히지 않는다(2026-12-15 KST)."""
    store, ctx = lane_eval.build_archive(tmp_path, lane_eval.load_cases(), _latest_case())
    engine, capture = lane_eval._engine(store, config)

    ans = engine.answer(f"{SITE} 25년 12월 가정산서 정리해", ctx)

    lines = lane_eval._evidence_lines(capture)
    assert ans.reason == "answered"
    assert any("| 공사원가 | 655억 | 25.12 기준 |" in ln for ln in lines)
    assert any("/attachments/F0LT2512001/" in r.document_path for r in ans.evidence_refs)
