"""B-111 첨부 우선 검색 lane — 「채팅이 첨부를 밀어내지 않는다」 를 고정한다.

예전 시험은 「첨부를 찾을 수 있다」 만 봤다. 운영에서 실제로 난 실패는 그게 아니었다 —
첨부는 찾았지만 같은 낱말의 채팅 수십 줄이 근거 자리를 먼저 채워 **모델에 가지 못했다**.
그래서 여기 시험은 모두 「모델이 받은 `<원문>` 블록」 을 본다.

합성 데이터만 쓴다. 운영 문제 패킷의 문장은 저장소에 옮기지 않는다(qa-issue-fix §0).
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from tybot import attachment_lane_eval as lane_eval
from tybot import evidence_lanes, search_index
from tybot.access import RequestContext
from tybot.archive import attachment_doc, attachment_reader
from tybot.archive.store import ArchiveDoc, RawLine, SearchHit

SUITE = lane_eval.load_cases()
CASES = {case["id"]: case for case in SUITE["cases"]}
CHANNEL = SUITE["channel"]


@pytest.fixture(autouse=True)
def _no_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)


def _case(case_id: str, **changes) -> dict:
    case = dict(CASES[case_id])
    case.update(changes)
    return case


def _run(tmp_path, case, *, config="tybot", question=None, terms=None, extra_hits=()):
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    engine, capture = lane_eval._engine(store, config)
    evidence_lanes.begin_lane_trail()
    answer = engine.answer(
        question or case["question"],
        ctx,
        terms=terms if terms is not None else list(case.get("terms") or ()) or None,
        extra_hits=extra_hits,
    )
    lines = lane_eval._evidence_lines(capture)
    trail = evidence_lanes.lane_trail()
    return SimpleNamespace(
        store=store,
        ctx=ctx,
        engine=engine,
        answer=answer,
        lines=lines,
        stats=trail[-1] if trail else {},
    )


def _attachment_names(case) -> set[str]:
    return {spec["name"] for spec in case["attachments"]}


def _kinds(lines, names) -> list[str]:
    return ["attachment" if lane_eval._speaker(ln) in names else "chat" for ln in lines]


def _write_attachment(
    root: Path,
    *,
    file_id,
    name,
    text,
    state="succeeded",
    revision="r01",
    converted_at="2026-11-01T00:10:00+00:00",
    channel=None,
    channel_id=None,
):
    doc = attachment_doc.AttachmentDoc(
        workspace=SUITE["workspace"],
        channel_id=channel_id or SUITE["channel_id"],
        channel=channel or CHANNEL,
        file_id=file_id,
        name=name,
        revision=revision,
        visibility="private",
        acl=frozenset({channel or CHANNEL}),
        text=text,
        conversion_state=state,
        message_ts="1792000000.000900",
        filetype=Path(name).suffix.lstrip("."),
        sha256="e" * 64,
        staged_at="2026-11-01T00:00:00+00:00",
        converted_at=converted_at,
    )
    path = root / doc.relative_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(attachment_doc.render(doc), encoding="utf-8")
    return path


# --- 1. 채팅 100줄이 첨부 본문을 밀어내지 않는다 ------------------------------------


def test_attachment_body_reaches_the_model_before_100_same_word_chat_lines(tmp_path):
    case = _case("numeric-chat-flood")
    got = _run(tmp_path, case)
    kinds = _kinds(got.lines, _attachment_names(case))

    assert kinds[0] == "attachment"
    first_chat = kinds.index("chat")
    attachment_block = got.lines[:first_chat]
    assert any("| 공정률 | 45.0% | 43.2% |" in ln for ln in attachment_block)
    assert got.stats["priority"] == "attachment"
    assert got.stats["chatCandidates"] >= 40


# --- 2. 색인에 채팅 후보만 있어도 첨부 fallback 이 돈다 ------------------------------


def test_attachment_fallback_scan_runs_when_index_has_only_chat_candidates(tmp_path):
    case = _case("index-chat-only")
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    with lane_eval._simulated_index(store, ctx, "chat_only"):
        assert search_index.candidates("가상현장B 원가율", [CHANNEL])  # 채팅 후보는 있다
        lanes = store.search_lanes("가상현장B 원가율", ctx, limit=20)

    assert lanes.chat
    assert any("| 가상현장B | 91.2% | 93.4% |" in h.line.text for h in lanes.attachments)
    assert lanes.stats["attachmentFallbackScanned"] == 1
    assert lanes.stats["attachmentIndexMissing"] == 1


def test_attachment_fallback_scan_reaches_the_model_through_the_index_path(tmp_path):
    case = _case("index-chat-only")
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    engine, capture = lane_eval._engine(store, "tybot")
    engine._exhaustive_max_lines = 0  # 색인 경로(대규모 범위와 같은 길)
    with lane_eval._simulated_index(store, ctx, "chat_only"):
        engine.answer(case["question"], ctx, terms=case["terms"])
    lines = lane_eval._evidence_lines(capture)
    assert "| 가상현장B | 91.2% | 93.4% |" in lines[0] or any(
        "| 가상현장B | 91.2% | 93.4% |" in ln for ln in lines[:6]
    )


# --- 3. 지목한 파일의 본문이 파일명 채팅보다 먼저 -----------------------------------


@pytest.mark.parametrize("ext", ["pdf", "hwp", "xlsx"])
def test_named_pdf_hwp_xlsx_body_outranks_filename_only_chat(tmp_path, ext):
    base = _case("named-hwp-vs-filename-chat")
    name = f"가상협약서.{ext}"
    case = dict(base)
    case["chat"] = {
        "count": 40,
        "template": base["chat"]["template"]
        .replace("가상협약서.hwp", name)
        .replace("(hwp,", f"({ext},"),
    }
    case["attachments"] = [dict(base["attachments"][0], name=name)]
    question = base["question"].replace("가상협약서.hwp", name)
    got = _run(tmp_path, case, question=question, terms=[name, "사업비", "분담", "비율"])

    names = _attachment_names(case)
    kinds = _kinds(got.lines, names)
    assert kinds[0] == "attachment"
    assert got.stats["namedAttachmentSelected"] >= 1
    body = [ln for ln, kind in zip(got.lines, kinds, strict=True) if kind == "attachment"]
    assert any("제5조(사업비 분담)" in ln for ln in body)
    assert any("① 갑과 을은 총사업비를 6:4 의 비율로 나눈다." in ln for ln in body)
    # 업로드 안내 줄은 본문으로 세지 않는다.
    assert all("[첨부:" not in ln for ln in body)


def test_upload_notice_lines_are_never_counted_as_attachment_bodies():
    doc = ArchiveDoc(
        Path("raw/2026-11-02.md"), "w", CHANNEL, "private", frozenset(), frozenset(), None
    )
    notice = SearchHit(
        doc, RawLine("2026-11-02 09:00", "담당자", "[첨부:converted] 가상.pdf (pdf, 1KB)", 1), 3
    )
    bare = SearchHit(doc, RawLine("2026-11-02 09:01", "담당자", "가상.hwp", 2), 3)
    assert evidence_lanes.hit_kind(notice) == "chat" and evidence_lanes.is_file_notice(notice)
    assert evidence_lanes.hit_kind(bare) == "chat" and evidence_lanes.is_file_notice(bare)


# --- 4. 긴 표의 헤더·일치 행·합계가 함께 ------------------------------------------


def test_long_table_sends_header_matching_row_and_total_together(tmp_path):
    case = _case("long-table-row-total")
    got = _run(tmp_path, case)
    names = _attachment_names(case)
    body = [ln for ln in got.lines if lane_eval._speaker(ln) in names]

    header = next(
        i for i, ln in enumerate(body) if "| 현장 | 계획원가율 | 실행원가율 | 차이 |" in ln
    )
    row = next(i for i, ln in enumerate(body) if "| 가상현장C | 92.1% | 95.3% | 3.2% |" in ln)
    total = next(i for i, ln in enumerate(body) if "| 합계 | 93.0% | 94.1% | 1.1% |" in ln)
    # 원래 줄 순서다 — 헤더 → 행 → 합계. 행이 헤더 앞에 오면 열을 알 수 없다.
    assert header < row < total
    assert got.stats["tableExpandedLines"] > 0
    # 60행 전체를 보내지 않는다(전체 요청이 아니다).
    assert len(body) < 40


# --- 5. 「전체·표·비교·순위」 는 관련 표의 여러 행 ---------------------------------


@pytest.mark.parametrize("wording", ["전체", "표로", "비교", "순위"])
def test_whole_table_request_sends_many_related_rows(tmp_path, wording):
    case = _case("whole-table-ranking")
    question = f"가상수주 현황 {wording} 알려줘"
    got = _run(tmp_path, case, question=question, terms=["가상수주", "현황"])
    names = _attachment_names(case)
    body = [ln for ln in got.lines if lane_eval._speaker(ln) in names]

    rows = [ln for ln in body if "| 가상사업" in ln]
    assert len(rows) == 12
    assert any("| 합계 | - | 780억 |" in ln for ln in body)
    assert got.stats["whole"] == 1


def test_a_table_too_big_for_the_budget_is_split_but_keeps_its_header(tmp_path):
    rows = "\n".join(f"| 가상행{i:03d} | {i} |" for i in range(1, 301))
    text = f"## 가상 큰표\n| 이름 | 값 |\n|---|---|\n{rows}\n| 합계 | 45150 |"
    path = _write_attachment(tmp_path, file_id="F0BIG00001", name="가상큰표.xlsx", text=text)
    loaded = attachment_reader.load_checked(path, tmp_path)
    doc = attachment_reader.as_archive_doc(loaded, tmp_path)
    hit = next(SearchHit(doc, ln, 2) for ln in doc.raw_lines if "가상행150" in ln.text)

    out, added = evidence_lanes.expand_structure([hit], whole=True)
    texts = [h.line.text for h in out]
    assert texts[0] == "## 가상 큰표" or "| 이름 | 값 |" in texts[:3]
    assert "| 이름 | 값 |" in texts and "|---|---|" in texts
    assert any("가상행150" in t for t in texts)
    assert "| 합계 | 45150 |" in texts
    assert added <= evidence_lanes.DOC_EXPAND_MAX_WHOLE
    assert [h.line.lineno for h in out] == sorted(h.line.lineno for h in out)


def test_agreement_clause_opens_its_heading_and_neighbouring_paragraphs(tmp_path):
    text = "\n".join(
        [
            "# 가상 협약서",
            "제1조(목적) 가상사업을 함께 한다.",
            "제7조(지체상금)",
            "① 지체 하루마다 계약금의 천분의 일을 낸다.",
            "② 상한은 계약금의 십분의 일이다.",
            "제8조(해지) 중대한 위반이면 해지한다.",
        ]
    )
    path = _write_attachment(tmp_path, file_id="F0AGR00001", name="가상협약.hwp", text=text)
    doc = attachment_reader.as_archive_doc(attachment_reader.load_checked(path, tmp_path), tmp_path)
    hit = next(SearchHit(doc, ln, 2) for ln in doc.raw_lines if "상한은" in ln.text)

    out, _ = evidence_lanes.expand_structure([hit], whole=False)
    texts = [h.line.text for h in out]
    assert "제7조(지체상금)" in texts
    assert "① 지체 하루마다 계약금의 천분의 일을 낸다." in texts


# --- 6. Vision 전사가 로컬 OCR 보다 먼저 ------------------------------------------


def test_vision_transcript_precedes_local_ocr_of_the_same_image(tmp_path, monkeypatch):
    from tybot import image_guide

    case = _case("numeric-chat-flood", attachments=[])
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    path = _write_attachment(
        tmp_path,
        file_id="F0IMG00001",
        name="가상현장A_현황판.png",
        text="가상현장A 공정률 4S.2% (OCR 깨짐)\n가상현장A 공정률 표 흐림",
    )
    image_doc = attachment_reader.as_archive_doc(
        attachment_reader.load_checked(path, tmp_path), tmp_path
    )
    transcript = SearchHit(
        image_doc,
        RawLine(
            "2026-11-01 00:10",
            image_doc.raw_lines[0].speaker,
            f"{image_guide.VISION_TRANSCRIPT_LABEL} 가상현장A 공정률 45.2%",
            9001,
            path,
        ),
        3,
    )
    monkeypatch.setattr(image_guide, "expand", lambda *_a, **_k: [transcript])
    engine, capture = lane_eval._engine(store, "tybot")
    evidence_lanes.begin_lane_trail()
    engine.answer(case["question"], ctx, terms=case["terms"])
    lines = lane_eval._evidence_lines(capture)

    image_lines = [ln for ln in lines if "가상현장A_현황판.png" in ln]
    assert image_lines and image_guide.VISION_TRANSCRIPT_LABEL in image_lines[0]
    assert not any("OCR 깨짐" in ln for ln in lines)
    stats = evidence_lanes.lane_trail()[-1]
    assert stats["attachmentRejectedByReason"].get("ocr_superseded_by_vision", 0) >= 1


def test_pdf_page_transcript_comes_before_local_lines_of_the_same_pdf():
    doc = ArchiveDoc(
        Path("w/channels/C1/attachments/F1/r1.md"),
        "w",
        CHANNEL,
        "private",
        frozenset(),
        frozenset(),
        None,
        channel_id="C1",
    )
    local = SearchHit(
        doc, RawLine("2026-11-01 00:10", "가상.pdf", "가상 2쪽 로컬 줄", 4, doc.path), 5
    )
    vision = SimpleNamespace(
        doc=doc,
        line=RawLine(
            "2026-11-01 00:10", "가상.pdf", "[AI 문서 전사·파생 · PDF 3쪽] 가상", 1, doc.path
        ),
        score=1,
        revision_id="rev-1",
    )
    out, _ = evidence_lanes.expand_structure([local, vision], whole=False)
    assert out[0] is vision


# --- 7. 질문 첨부가 최우선이고 영구 좌표로 남지 않는다 ------------------------------


def test_current_question_attachment_is_first_and_never_a_durable_coordinate(tmp_path):
    case = _case("numeric-chat-flood")
    source = tmp_path / "__question_attachment__.txt"
    doc = ArchiveDoc(
        source,
        SUITE["workspace"],
        "질문 첨부",
        "private",
        frozenset(),
        frozenset(),
        None,
        channel_id=None,
    )
    line = RawLine("2026-11-03 10:00", "질문 첨부", "가상 질문 첨부 본문 공정률 47%", 1, source)
    doc.raw_lines = [line]
    seed = [SearchHit(doc, line, 1)]

    got = _run(tmp_path, case, extra_hits=seed)
    assert "가상 질문 첨부 본문 공정률 47%" in got.lines[0]
    assert got.stats["currentQuestionAttachmentSelected"] == 1
    assert all(
        "__question_attachment__" not in ref.document_path for ref in got.answer.evidence_refs
    )


# --- 8. 후속 질문은 이전 첨부 좌표를 현재 권한으로 다시 연다 --------------------------


def test_followup_reopens_prior_attachment_evidence_ref_with_current_acl(tmp_path):
    case = _case("numeric-chat-flood")
    got = _run(tmp_path, case)
    refs = [r for r in got.answer.evidence_refs if "/attachments/" in r.document_path]
    assert refs

    reopened, dropped = got.store.resolve_refs(refs, got.ctx)
    assert reopened and not dropped
    outsider = RequestContext(workspace=SUITE["workspace"], channels=frozenset({"#다른-채널"}))
    blocked, codes = got.store.resolve_refs(refs, outsider)
    assert blocked == [] and "permission_changed" in codes


# --- 9. 최신 판·삭제·실패/보류 판이 옛 본문을 막는다 --------------------------------


@pytest.mark.parametrize("newer_state", ["failed", "blocked", "partial", "succeeded"])
def test_latest_revision_failed_withheld_or_replaced_blocks_the_old_body(tmp_path, newer_state):
    case = _case("index-chat-only", attachments=[])
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    _write_attachment(
        tmp_path,
        file_id="F0REV00001",
        name="가상개정.pdf",
        text="가상현장B 원가율 옛값 88.8%",
        revision="r01",
    )
    _write_attachment(
        tmp_path,
        file_id="F0REV00001",
        name="가상개정.pdf",
        text="가상현장B 원가율 새값 90.1%" if newer_state == "succeeded" else "",
        revision="r02",
        state=newer_state,
        converted_at="2026-11-05T00:10:00+00:00",
    )
    lanes = store.search_lanes("가상현장B 원가율", ctx, limit=20)
    texts = [h.line.text for h in lanes.attachments]

    assert not any("옛값" in t for t in texts)
    if newer_state == "succeeded":
        assert any("새값" in t for t in texts)
    else:
        assert lanes.stats["attachmentRejectedByReason"].get("not_converted", 0) >= 1


def test_deleted_message_blocks_its_attachment_body(tmp_path):
    _write_attachment(tmp_path, file_id="F0DEL00001", name="가상삭제.pdf", text="가상 삭제된 본문")
    channel = SimpleNamespace(
        workspace=SUITE["workspace"],
        channel_id=SUITE["channel_id"],
        removed_message_ts=frozenset({"1792000000.000900"}),
        raw_lines=[],
        channel=CHANNEL,
    )
    rejected: Counter = Counter()
    docs = list(attachment_reader.iter_evidence(tmp_path, [channel], rejected=rejected))
    assert docs == []
    assert rejected["message_deleted"] == 1


# --- 10. 대화 질문은 채팅 우선, 첨부 몫은 0 이 아니다 --------------------------------


def test_conversation_question_keeps_chat_first_with_nonzero_attachment_share(tmp_path):
    case = _case("conversation-chat-first")
    got = _run(tmp_path, case)
    kinds = _kinds(got.lines, _attachment_names(case))

    assert got.stats["priority"] == "chat"
    assert kinds[0] == "chat"
    assert "attachment" in kinds
    assert got.stats["attachmentSelected"] >= 1


@pytest.mark.parametrize(
    ("question", "priority"),
    [
        ("가상현장A 공정률?", "attachment"),
        ("가상보고서 내용 알려줘", "attachment"),
        ("회의에서 말한 계약서 금액", "attachment"),
        ("가상현장D 논의에서 누가 뭐라고 했어", "chat"),
        ("최근 메시지 정리해줘", "chat"),
        ("가상팀 소식", "balanced"),
    ],
)
def test_lane_priority_is_decided_by_code_from_the_question(question, priority):
    assert evidence_lanes.plan_for(question).priority == priority


def test_named_file_detection_and_matching():
    plan = evidence_lanes.plan_for("「가상 사업계획」 과 가상예산.xlsx 비교")
    assert "가상예산.xlsx" in plan.named and "가상 사업계획" in plan.named
    assert plan.whole
    assert evidence_lanes.name_matches("가상예산.xlsx", "가상예산.XLSX")
    assert not evidence_lanes.name_matches("가상예산.xlsx", "가상예산.pdf")
    assert evidence_lanes.name_matches("가상 사업계획", "가상사업계획_최종.hwp")


# --- 11. TYBot/VIPBot 공통 경로 ---------------------------------------------------


@pytest.mark.parametrize("case_id", ["numeric-chat-flood", "long-table-row-total"])
def test_tybot_and_vipbot_share_the_same_lane_order(tmp_path, monkeypatch, case_id):
    case = _case(case_id)
    calls: list[str] = []
    real = evidence_lanes.arrange

    def spy(*args, **kwargs):
        calls.append("arrange")
        return real(*args, **kwargs)

    monkeypatch.setattr(evidence_lanes, "arrange", spy)
    ty = _run(tmp_path / "ty", case, config="tybot")
    vip = _run(tmp_path / "vip", case, config="vipbot")
    names = _attachment_names(case)

    assert calls == ["arrange", "arrange"]
    ty_body = [ln for ln in ty.lines if lane_eval._speaker(ln) in names]
    vip_body = [ln for ln in vip.lines if lane_eval._speaker(ln) in names]
    assert ty_body == vip_body
    assert _kinds(ty.lines, names)[: len(ty_body)] == _kinds(vip.lines, names)[: len(vip_body)]


# --- 12. 권한 밖 첨부는 후보 수집에서 빠진다 -----------------------------------------


def test_out_of_acl_attachment_never_reaches_lane_candidates(tmp_path):
    case = _case("named-hwp-vs-filename-chat")
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    _write_attachment(
        tmp_path,
        file_id="F0SECRET01",
        name="가상비밀협약.hwp",
        text="제5조(사업비 분담) 비밀 채널 본문 사업비 분담 비율 9:1",
        channel="#팀-비밀_zzz901-금지",
        channel_id="C0SECRET01",
    )
    engine, capture = lane_eval._engine(store, "tybot")
    evidence_lanes.begin_lane_trail()
    engine.answer(
        "가상비밀협약.hwp 사업비 분담 비율",
        ctx,
        terms=["가상비밀협약.hwp", "사업비", "분담", "비율"],
    )
    lines = lane_eval._evidence_lines(capture)
    assert not any("비밀 채널 본문" in ln for ln in lines)

    lanes = store.search_lanes("사업비 분담 비율", ctx, limit=40, exhaustive=True)
    assert not any("비밀 채널 본문" in h.line.text for h in lanes.attachments)
    named = store.named_attachment_hits(["가상비밀협약.hwp"], "사업비", ctx)
    assert named.hits == [] and named.unresolved == []


def test_index_missing_scan_never_asks_the_database_about_invisible_channels(tmp_path, monkeypatch):
    case = _case("index-chat-only")
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    _write_attachment(
        tmp_path,
        file_id="F0SECRET02",
        name="가상비밀.pdf",
        text="가상현장B 원가율 비밀",
        channel="#팀-비밀_zzz901-금지",
        channel_id="C0SECRET01",
    )
    asked: list[list[str]] = []
    monkeypatch.setattr(search_index, "candidates", lambda *_a, **_k: [])
    monkeypatch.setattr(search_index, "attachment_candidates", lambda *_a, **_k: [])
    monkeypatch.setattr(
        search_index, "indexed_counts", lambda paths: asked.append(list(paths)) or {}
    )
    store.search_lanes("가상현장B 원가율", ctx, limit=20)

    assert asked and all("C0SECRET01" not in p for paths in asked for p in paths)


# --- E. 실패 표시 -----------------------------------------------------------------


def test_named_file_that_failed_conversion_is_listed_as_an_unconfirmed_item(tmp_path, monkeypatch):
    from tybot import attachment_review

    case = _case("named-hwp-vs-filename-chat", attachments=[])
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    staged = SimpleNamespace(
        workspace=SUITE["workspace"],
        channel_id=SUITE["channel_id"],
        name="가상협약서.hwp",
        conversion_state="failed",
        staged_at="2026-11-01T00:00:00+00:00",
    )
    hidden = SimpleNamespace(
        workspace=SUITE["workspace"],
        channel_id="C0SECRET01",
        name="가상협약서.hwp",
        conversion_state="failed",
        staged_at="2026-11-02T00:00:00+00:00",
    )
    monkeypatch.setattr(attachment_review, "scan", lambda *_a, **_k: [staged, hidden])
    engine, _ = lane_eval._engine(store, "tybot")
    answer = engine.answer(case["question"], ctx, terms=case["terms"])

    # 확인된 부분(채팅 근거)으로 답하고, 맨 끝 한 줄에 미확인 파일과 이유만.
    assert answer.reason == "answered"
    last = answer.text.strip().splitlines()[-1]
    assert last == "미확인 항목: 가상협약서.hwp(변환 실패)"
    assert answer.coverage == "partial"


@pytest.mark.parametrize(
    ("state", "label"),
    [
        ("failed", "변환 실패"),
        ("pending_review", "변환 대기"),
        ("partial", "일부만 변환"),
        ("converted", "본문 없음"),
    ],
)
def test_unresolved_named_file_reason_is_distinguished(tmp_path, monkeypatch, state, label):
    from tybot import attachment_review

    item = SimpleNamespace(
        workspace="w", channel_id="C1", name="가상.pdf", conversion_state=state, staged_at=""
    )
    monkeypatch.setattr(attachment_review, "scan", lambda *_a, **_k: [item])
    got = evidence_lanes.unresolved_named(tmp_path, ["가상.pdf"], [], {("w", "C1")})
    assert got == [("가상.pdf", label)]


# --- F. 관측 ----------------------------------------------------------------------


def test_lane_stats_are_numbers_and_fixed_codes_only(tmp_path):
    case = _case("numeric-chat-flood")
    got = _run(tmp_path, case)
    stats = got.stats
    for key in (
        "attachmentCandidates",
        "chatCandidates",
        "attachmentSelected",
        "chatSelected",
        "currentQuestionAttachmentSelected",
        "namedAttachmentSelected",
        "attachmentFallbackScanned",
        "tableExpandedLines",
        "inputAttachmentLines",
        "inputChatLines",
        "laneMs",
    ):
        assert isinstance(stats[key], int), key
    assert isinstance(stats["attachmentRejectedByReason"], dict)
    words = {v for v in stats.values() if isinstance(v, str)}
    # 우선 lane 낱말과 답변 경로 이름(`evidence_lanes.PATHS`)뿐이다.
    assert words <= {"attachment", "chat", "balanced"} | evidence_lanes.PATHS
    # 질문·본문·파일명이 들어가지 않는다.
    flat = repr(stats)
    assert "가상현장A" not in flat and ".pdf" not in flat
