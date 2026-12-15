"""B-111 2단계 — 첨부 lane 이 **모든 답변 경로**에 걸리는가, 성능 방어가 근거를 놓치지 않는가.

1단계는 `AnswerEngine.answer()` 에만 lane 을 달았다. 조언(`advise`)·기간 요약(`summarize`)·
후속 재검색(`_widen_followup`)·다시 연 좌표(scoped)는 예전 한 순위표·꼬리 자르기로 남아,
같은 낱말의 채팅이 첨부 표를 모델 입력에서 밀어냈다. 여기 시험은 전부 「모델이 받은
`<원문>` 블록」 또는 lane 숫자를 본다.

합성 데이터만 쓴다(사람·현장·금액은 가상). 운영 패킷 문장은 옮기지 않는다.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from tybot import attachment_lane_eval as lane_eval
from tybot import attachment_lane_perf as perf
from tybot import evidence_lanes, search_index
from tybot.access import RequestContext
from tybot.archive import attachment_doc, attachment_inventory
from tybot.archive.store import ArchiveDoc, ArchiveStore, RawLine, SearchHit
from tybot.intent import Intent

SUITE = lane_eval.load_cases()
CASES = {case["id"]: case for case in SUITE["cases"]}


@pytest.fixture(autouse=True)
def _no_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)


def _case(case_id: str, **changes) -> dict:
    case = dict(CASES[case_id])
    case.update(changes)
    return case


def _names(case) -> set[str]:
    return {spec["name"] for spec in case["attachments"]}


def _kinds(lines, names) -> list[str]:
    return ["attachment" if lane_eval._speaker(ln) in names else "chat" for ln in lines]


def _engine(tmp_path, case, config="tybot"):
    store, ctx = lane_eval.build_archive(tmp_path, SUITE, case)
    engine, capture = lane_eval._engine(store, config)
    evidence_lanes.begin_lane_trail()
    return store, ctx, engine, capture


# --- P0-5. 경로마다 같은 lane ----------------------------------------------------


def test_advise_uses_the_attachment_lane_instead_of_one_mixed_rank(tmp_path):
    case = _case("advice-attachment-evidence")
    _store, ctx, engine, capture = _engine(tmp_path, case)
    engine.advise(case["question"], ctx, terms=case["terms"])

    lines = lane_eval._evidence_lines(capture)
    kinds = _kinds(lines, _names(case))
    assert kinds[0] == "attachment"
    assert any(case["gold"][0] in ln for ln in lines)
    trail = evidence_lanes.lane_trail()
    assert [t["path"] for t in trail] == ["advise"]
    assert trail[0]["priority"] == "attachment"


def test_summary_keeps_the_title_and_header_of_a_long_table_attachment(tmp_path):
    case = _case("summary-table-vs-chat")
    _store, ctx, engine, capture = _engine(tmp_path, case)
    engine.summarize(ctx, days=36500, question=case["question"])

    lines = lane_eval._evidence_lines(capture)
    names = _names(case)
    body = [ln for ln in lines if lane_eval._speaker(ln) in names]
    for gold in case["gold"]:
        assert any(gold in ln for ln in body), gold
    # 파일 질문이라 첨부 블록이 먼저다(블록 안 줄 순서는 그대로).
    assert _kinds(lines, names)[0] == "attachment"
    stats = evidence_lanes.lane_trail()[-1]
    assert stats["path"] == "summarize"
    assert stats["attachmentSelected"] == len(body)
    assert stats["attachmentWindowMatch"] + stats["attachmentWindowHead"] == 1


def test_summary_without_question_words_takes_the_head_not_the_tail_of_an_attachment(tmp_path):
    case = _case("summary-table-vs-chat")
    _store, ctx, engine, capture = _engine(tmp_path, case)
    engine.summarize(ctx, days=36500, question="요약해줘")

    body = [
        ln for ln in lane_eval._evidence_lines(capture) if lane_eval._speaker(ln) in _names(case)
    ]
    assert any("| 공종 | 계획원가 | 실행원가 | 차이 |" in ln for ln in body)
    assert any("| 합계 | 4095억 | 4185억 | 90억 |" in ln for ln in body)
    assert evidence_lanes.lane_trail()[-1]["attachmentWindowHead"] == 1


def test_summary_budget_reserves_a_share_for_attachment_blocks():
    chat = [(f"### 채널 c{i}\n" + "가" * 9_000, [], []) for i in range(5)]
    attachment = [("### 채널 c0\n" + "| 표 | 1 |\n" * 100, [], [])]
    parts = [*chat, *attachment]
    kinds = ["chat"] * 5 + ["attachment"]

    picked, omitted = evidence_lanes.budget_blocks(
        parts, kinds, budget=40_000, priority=evidence_lanes.PRIORITY_BALANCED
    )
    assert 5 in picked  # 첨부 블록이 몫을 받는다
    assert omitted and all(kinds[i] == "chat" for i in omitted)


def test_scoped_followup_reformat_keeps_the_prior_attachment_table(tmp_path):
    case = _case("followup-table-reformat")
    store, ctx, engine, capture = _engine(tmp_path, case)
    prior = engine.answer(case["prior_question"], ctx, terms=case["prior_terms"])
    reopened, dropped = store.resolve_refs(prior.evidence_refs, ctx)
    assert reopened and not dropped
    evidence_lanes.begin_lane_trail()
    engine.answer(case["question"], ctx, terms=None, evidence_hits=reopened)

    lines = lane_eval._evidence_lines(capture)
    body = [ln for ln in lines if lane_eval._speaker(ln) in _names(case)]
    assert _kinds(lines, _names(case))[0] == "attachment"
    for gold in case["gold"]:
        assert any(gold in ln for ln in body), gold
    trail = evidence_lanes.lane_trail()
    assert [t["path"] for t in trail] == ["scoped"] and trail[0]["reopen"] == 1
    # 다시 연 줄은 덜지도 더하지도 않는다 — 이전 답의 근거 줄 수 그대로다.
    assert len(lines) == len(reopened)


def test_widened_followup_keeps_prior_attachment_coordinates_and_uses_lanes(tmp_path):
    case = _case("followup-keeps-prior-attachment")
    store, ctx, engine, capture = _engine(tmp_path, case)
    prior = engine.answer(case["prior_question"], ctx, terms=case["prior_terms"])
    reopened, _ = store.resolve_refs(prior.evidence_refs, ctx)
    evidence_lanes.begin_lane_trail()
    intent = Intent("search", terms=list(case["terms"]), question=case["question"])
    hits = engine._widen_followup(case["question"], ctx, intent, reopened)
    engine.answer(case["question"], ctx, terms=case["terms"], evidence_hits=hits)

    lines = lane_eval._evidence_lines(capture)
    assert _kinds(lines, _names(case))[0] == "attachment"
    for gold in case["gold"]:
        assert any(gold in ln for ln in lines), gold
    assert [t["path"] for t in evidence_lanes.lane_trail()] == ["followup", "scoped"]


def test_respond_routes_advice_and_summary_through_lanes(tmp_path):
    """TYBot·VIPBot 공통 진입점(`respond`) — 복합 질문의 하위질문도 이 문을 지난다."""
    case = _case("advice-attachment-evidence")
    _store, ctx, engine, _capture = _engine(tmp_path, case)
    engine.respond(case["question"], ctx, Intent("advice", terms=list(case["terms"]), question="x"))
    engine.respond("가상현장K 원가분석 보고서 요약", ctx, Intent("summary", days=36500))
    paths = [t["path"] for t in evidence_lanes.lane_trail()]
    assert paths[0] == "advise"
    assert paths[1:] == ["summarize", "summarize"]  # reopened source, then summary input


def test_out_of_scope_probe_is_not_promoted_to_a_question_attachment(tmp_path):
    case = _case("numeric-chat-flood")
    _store, ctx, engine, capture = _engine(tmp_path, case)
    engine.respond(
        "공정률 수치 알려줘",  # 아카이브 범위 낱말이 없어 탐침 경로로 간다
        ctx,
        Intent("out_of_scope", terms=["가상현장A", "공정률"], question="x"),
    )
    stats = evidence_lanes.lane_trail()[-1]
    assert stats["currentQuestionAttachmentSelected"] == 0
    assert _kinds(lane_eval._evidence_lines(capture), _names(case))[0] == "attachment"


@pytest.mark.parametrize("case_id", ["advice-attachment-evidence", "summary-table-vs-chat"])
def test_tybot_and_vipbot_get_the_same_attachment_lines_on_other_paths(tmp_path, case_id):
    case = _case(case_id)
    got = {}
    for config in lane_eval.CONFIGS:
        result = lane_eval.run_case(SUITE, case, config=config, root=tmp_path / config)
        got[config] = (result.gold_found, result.attachment_lines, result.first_kind)
    assert got["tybot"] == got["vipbot"]


def test_reopened_vision_transcript_replaces_local_ocr_of_the_same_image(tmp_path):
    from tybot import image_guide

    doc = ArchiveDoc(
        Path("w/channels/C1/attachments/F1/r1.md"),
        "w",
        "#c",
        "private",
        frozenset(),
        frozenset(),
        None,
        channel_id="C1",
    )
    ocr = SearchHit(doc, RawLine("2026-11-01 00:10", "현황판.png", "공정률 4S%", 1, doc.path), 1)
    vision = SearchHit(
        doc,
        RawLine(
            "2026-11-01 00:10",
            "현황판.png",
            f"{image_guide.VISION_TRANSCRIPT_LABEL} 공정률 45%",
            9000,
            doc.path,
        ),
        1,
    )
    out = evidence_lanes.arrange("방금 그 사진 다시", [ocr, vision], limit=10, reopen=True)
    assert [h.line.text for h in out.hits] == [vision.line.text]
    assert out.stats["attachmentRejectedByReason"]["ocr_superseded_by_vision"] == 1


# --- P0-7. 성능 방어가 권한·최신 판·색인 누락을 놓치지 않는다 ---------------------------


def _write(
    root: Path,
    *,
    channel,
    channel_id,
    file_id,
    text,
    revision="r01",
    state=None,
    converted_at="2026-11-01T00:10:00+00:00",
    workspace=perf.WORKSPACE,
):
    doc = attachment_doc.AttachmentDoc(
        workspace=workspace,
        channel_id=channel_id,
        channel=channel,
        file_id=file_id,
        name=f"{file_id}.xlsx",
        revision=revision,
        visibility="private",
        acl=frozenset({channel}),
        text=text,
        conversion_state=state or attachment_doc.CONVERTED,
        message_ts="1792000000.000001",
        filetype="xlsx",
        sha256="e" * 64,
        staged_at="2026-11-01T00:00:00+00:00",
        converted_at=converted_at,
    )
    path = root / doc.relative_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(attachment_doc.render(doc), encoding="utf-8")
    return path


def _age(root: Path) -> None:
    """디렉터리 시각을 과거로 — racy 판정을 지나 목록 캐시가 실제로 쓰이게 한다."""
    old = time.time() - 3600
    for dirpath, _dirs, _files in os.walk(root):
        os.utime(dirpath, (old, old))


@pytest.fixture
def big_scope(tmp_path):
    """채널 12개 × 첨부 40장(480장) — 첨부 많은 범위의 축소판."""
    perf.build(tmp_path, channels=12, attachments_per_channel=40, chat_per_channel=5, rows=4)
    _age(tmp_path)
    return tmp_path


def test_inventory_lists_only_visible_channel_directories_and_reuses_them(big_scope):
    store = ArchiveStore(big_scope)
    ctx = perf.context(3)
    with perf.simulated_index(store) as calls:
        first = store.search_lanes("가상현장001 원가율", ctx, limit=20)
        listed = store._inventory.listed
        second = store.search_lanes("가상현장001 원가율", ctx, limit=20)

    assert first.stats["attachmentInventoryFiles"] == 3 * 40
    # 두 번째 질문은 디렉터리를 다시 나열하지 않는다(시각 확인만).
    assert store._inventory.listed == listed
    assert [h.line.text for h in second.attachments] == [h.line.text for h in first.attachments]
    # 「색인에 있다」 는 짧게 기억한다 — 두 번째 질문은 첨부 경로를 DB 에 다시 묻지 않는다.
    assert calls["paths_asked"] < 2 * (3 * 40)


def test_cache_never_hides_a_new_unindexed_attachment_or_revision(big_scope):
    store = ArchiveStore(big_scope)
    ctx = perf.context(3)
    channel, channel_id = perf._channel(1)
    with perf.simulated_index(store):
        before = store.search_lanes("가상신규표 원가율", ctx, limit=20)
        assert not any("가상신규표" in h.line.text for h in before.attachments)
        _write(
            big_scope,
            channel=channel,
            channel_id=channel_id,
            file_id="F9NEW00001",
            text="## 가상신규표\n| 가상신규표 원가율 | 97.7% |",
        )
        after = store.search_lanes("가상신규표 원가율", ctx, limit=20)
        assert any("97.7%" in h.line.text for h in after.attachments)
        assert after.stats["attachmentFallbackScanned"] >= 1

        # 같은 가족에 새 판(변환 실패)이 생기면 옛 성공판이 되살아나지 않는다.
        _write(
            big_scope,
            channel=channel,
            channel_id=channel_id,
            file_id="F9NEW00001",
            text="",
            revision="r02",
            state="failed",
            converted_at="2026-11-05T00:10:00+00:00",
        )
        latest = store.search_lanes("가상신규표 원가율", ctx, limit=20)
    assert not any("97.7%" in h.line.text for h in latest.attachments)
    assert latest.stats["attachmentRejectedByReason"].get("not_converted", 0) >= 1


def test_racy_directories_are_listed_again_instead_of_trusted(tmp_path, monkeypatch):
    inventory = attachment_inventory.AttachmentInventory(tmp_path)
    family = tmp_path / "workspaces" / "w" / "channels" / "C1" / "attachments" / "F1"
    family.mkdir(parents=True)
    (family / "r01.md").write_text("x", encoding="utf-8")
    first = inventory.families({("w", "C1")})
    # 같은 시각 눈금 안의 두 번째 변경을 흉내 낸다 — 시각을 되돌려도 다시 나열해야 한다.
    stamp = os.stat(family).st_mtime_ns
    (family / "r02.md").write_text("y", encoding="utf-8")
    os.utime(family, ns=(stamp, stamp))
    second = inventory.families({("w", "C1")})
    assert len(first[("w", "C1", "F1")]) == 1
    assert len(second[("w", "C1", "F1")]) == 2


def test_cached_inventory_never_widens_a_narrower_requester(big_scope):
    store = ArchiveStore(big_scope)
    wide = RequestContext(workspace=perf.WORKSPACE, is_root=True)
    narrow = perf.context(2)
    secret_channel, secret_id = perf._channel(7)
    _write(
        big_scope,
        channel=secret_channel,
        channel_id=secret_id,
        file_id="F9SECRET01",
        text="| 가상비밀 원가율 | 11.1% |",
    )
    asked: list[list[str]] = []
    with perf.simulated_index(store):
        real = search_index.indexed_counts
        # simulated_index 가 나갈 때 원래 함수로 되돌린다 — 여기서 바꾼 것도 함께 사라진다.
        search_index.indexed_counts = lambda paths: asked.append(list(paths)) or real(paths)
        wide_hits = store.search_lanes("가상비밀 원가율", wide, limit=20)
        asked.clear()
        narrow_hits = store.search_lanes("가상비밀 원가율", narrow, limit=20)

    assert any("11.1%" in h.line.text for h in wide_hits.attachments)
    assert not any("11.1%" in h.line.text for h in narrow_hits.attachments)
    assert all(secret_id not in p for paths in asked for p in paths)
    assert narrow_hits.stats["attachmentInventoryFiles"] == 2 * 40


def test_perf_measure_reports_numbers_only(big_scope):
    got = perf.measure(big_scope, channels=12, repeat=2)
    assert got["files"] == 12 * 40
    assert got["warm"]["attachmentIndexMissing"] == 1
    assert all(isinstance(v, int | float) for v in got["warm"].values())


def test_lane_stats_on_every_path_are_numbers_and_fixed_words(tmp_path):
    case = _case("followup-keeps-prior-attachment")
    lane_eval.run_case(SUITE, case, root=tmp_path / "f")
    trail = evidence_lanes.lane_trail()
    allowed = evidence_lanes.PATHS | {"attachment", "chat", "balanced"}
    for stats in trail:
        for key, value in stats.items():
            if key == evidence_lanes.FILE_TRACE:
                # 파일 추적(B-113 3-3) — 파일 ID 문자열과 {fileId, code} 뿐이다.
                assert all(
                    isinstance(v, str) and v.startswith("F")
                    for name in ("candidates", "input", "sources", "unverified") for v in value[name]
                )
                assert all(set(row) == {"fileId", "code"} for row in value["excluded"])
                continue
            if isinstance(value, str):
                assert value in allowed
            elif isinstance(value, dict):
                assert all(isinstance(k, str) and isinstance(n, int) for k, n in value.items())
            else:
                assert isinstance(value, int)


def test_reopened_refs_never_revive_an_old_revision(tmp_path):
    """후속 질문은 이전 답의 첨부 좌표를 다시 연다 — 그 사이 새 판이 변환 실패했으면 옛 본문이
    되살아나지 않는다(재개방 경로). 메시지 삭제는 같은 함수(`iter_evidence`)가 거른다 —
    `test_attachment_lanes.test_deleted_message_blocks_its_attachment_body`."""
    case = _case("followup-table-reformat")
    store, ctx, engine, _capture = _engine(tmp_path, case)
    prior = engine.answer(case["prior_question"], ctx, terms=case["prior_terms"])
    refs = [r for r in prior.evidence_refs if "/attachments/" in r.document_path]
    assert refs and store.resolve_refs(refs, ctx)[0]
    spec = case["attachments"][0]
    doc = attachment_doc.AttachmentDoc(
        workspace=SUITE["workspace"],
        channel_id=SUITE["channel_id"],
        channel=SUITE["channel"],
        file_id=spec["file_id"],
        name=spec["name"],
        revision="r09",
        visibility="private",
        acl=frozenset({SUITE["channel"]}),
        text="",
        conversion_state="failed",
        message_ts="1792000000.000000",
        filetype="pdf",
        sha256="f" * 64,
        staged_at="2026-11-04T00:00:00+00:00",
        converted_at="2026-11-04T00:10:00+00:00",
    )
    (tmp_path / doc.relative_path()).write_text(attachment_doc.render(doc), encoding="utf-8")

    reopened, dropped = store.resolve_refs(refs, ctx)
    assert reopened == []
    assert "source_missing" in dropped
