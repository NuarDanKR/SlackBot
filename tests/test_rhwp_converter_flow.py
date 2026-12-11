"""rhwp 실제 경로 — 사람이 올린 HWP 를 승인된 rhwp 앱의 PDF 로 답한다(B-111 2단계).

운영 계약을 그대로 재현한다. **HWP 원본에서 본문을 직접 뽑은 시험 데이터는 만들지 않는다**
(그 모양은 `named-hwp-vs-filename-chat` 같은 일반 확장자 시험이고, rhwp 계약 시험이 아니다).

1. 사람이 가상협약서.hwp 를 올린다 → TYBot 은 변환하지 않고 `[첨부:변환앱위임]` 으로 원본만 보관
2. 승인된 rhwp 앱(DB 변환 정책의 App ID)이 같은 채널에 가상협약서.pdf 를 올린다
3. Archiver 는 rhwp 메시지 글은 버리고 PDF 파일만 받는다 → PDF 변환본이 근거
4. 「가상협약서.hwp / .pdf / (확장자 없이) 의 사업비 분담 비율」 이 모두 같은 PDF 정본을 찾는다
5. 출처·원본 링크는 rhwp 가 올린 PDF 다. HWP 원본은 근거로 나오지 않는다

실시간(`ingest_event`)·소급(`backfill` → `ingest_message`)·정기(`collect_workspace`) 세 경로가
같은 provenance 를 남기는지도 건다. 합성 데이터만 쓴다.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tybot import archiving_bot, attachment_review, conversion_policy, evidence_lanes
from tybot import attachment_lane_eval as lane_eval
from tybot.access import RequestContext
from tybot.archive import backfill, backfill_adapter, converter_bots, files, rhwp_link
from tybot.archive.store import ArchiveStore

APP = "A0RHWPAPP01"
OTHER_APP = "A0NOTAPPRV9"
CHANNEL_ID = "C12345678"
CHANNEL = "#팀-전산_abb155-공지"
HWP_ID = "F0HWPORIG01"
PDF_ID = "F0RHWPPDF01"
HWP_TS = "1790070000.000100"
PDF_TS = "1790070060.000100"
#: rhwp 메시지 글. 봇 출력이라 어디에도 남으면 안 된다.
BOT_TEXT = "변환완료안내문구 가상협약서 사업비 분담 비율은 원본을 보세요"
PDF_BODY = [
    "# 가상 공동사업 협약서",
    "제4조(목적) 갑과 을은 가상 공동사업을 수행한다.",
    "제5조(사업비 분담)",
    "① 사업비 분담 비율은 갑 6 을 4 로 한다.",
    "② 추가 사업비는 별도 합의로 정한다.",
]
GOLD = "① 사업비 분담 비율은 갑 6 을 4 로 한다."
QUESTIONS = (
    "가상협약서.hwp의 사업비 분담 비율 알려줘",
    "가상협약서.pdf의 사업비 분담 비율 알려줘",
    "가상협약서의 사업비 분담 비율 알려줘",
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("ENV_SETTINGS_PATH", str(tmp_path / "managed.env"))
    monkeypatch.setattr(converter_bots, "PRODUCTION_MANAGED_ENV", tmp_path / "absent.env")
    monkeypatch.delenv(converter_bots.CONVERTER_APPS_ENV, raising=False)
    converter_bots.clear_cache()
    conversion_policy.set_override(conversion_policy.from_db([APP], revision=7))
    monkeypatch.setattr(archiving_bot.ingest_ack, "advance", lambda **_kw: None)
    converted: list[str] = []

    def fake_download(f, *_a, **_k):
        return f"원본바이트:{f.name}".encode()

    def fake_convert(filetype, raw):
        # HWP 는 위임이라 여기에 오면 안 된다 — 오면 계약이 깨진 것이다.
        assert filetype == "pdf", filetype
        converted.append(filetype)
        return list(PDF_BODY)

    monkeypatch.setattr(files, "download_bytes", fake_download)
    monkeypatch.setattr(files, "convert", fake_convert)
    yield converted
    converter_bots.clear_cache()


def _slack_file(file_id: str, name: str, filetype: str) -> dict:
    return {
        "id": file_id,
        "name": name,
        "filetype": filetype,
        "size": 2048,
        "url_private_download": f"https://files.slack.com/files-pri/T1-{file_id}/{filetype}",
        "permalink": f"https://tyit.slack.com/files/U1/{file_id}/{name}",
    }


def _human_hwp(**over) -> dict:
    return {
        "channel_type": "channel",
        "channel": CHANNEL_ID,
        "user": "U0PERSON01",
        "ts": HWP_TS,
        "text": "협약서 초안 올립니다",
        "subtype": "file_share",
        "files": [_slack_file(HWP_ID, "가상협약서.hwp", "hwp")],
    } | over


def _rhwp_pdf(**over) -> dict:
    return {
        "channel_type": "channel",
        "channel": CHANNEL_ID,
        "user": "U0RHWPBOT1",
        "bot_id": "B0RHWP",
        "app_id": APP,
        "subtype": "bot_message",
        "ts": PDF_TS,
        "text": BOT_TEXT,
        "files": [_slack_file(PDF_ID, "가상협약서.pdf", "pdf")],
    } | over


class Client:
    def conversations_info(self, *, channel):
        return {"channel": {"id": channel, "name": CHANNEL[1:], "is_member": True}}

    def users_info(self, *, user):
        return {"user": {"name": user}}


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "ARCHIVER_CONFIG_SOURCE": "env",
        "ARCHIVER_WORKSPACES": "tyit",
        "ARCHIVER_BOT_TOKEN_TYIT": "archiver-bot",
        "ARCHIVER_APP_TOKEN_TYIT": "archiver-app",
        "ARCHIVER_TEAM_ID_TYIT": "T12345678",
        "SLACK_BOT_TOKEN_TYIT": "master-bot",
        "SLACK_APP_TOKEN_TYIT": "master-app",
        "ARCHIVER_MASTER_BOT_USER_TYIT": "U_MASTER",
        "ARCHIVER_CHANNEL_IDS_TYIT": CHANNEL_ID,
        "ARCHIVE_DIR": str(tmp_path / "live"),
    }


def _collector(root: Path):
    cfg = archiving_bot.load_archiver_workspaces(_env(root))[0]
    return archiving_bot.ArchiveCollector(cfg, root / "archive")


# --- 세 수집 경로 ---------------------------------------------------------------


class PrivateClient(Client):
    def conversations_info(self, *, channel):
        info = super().conversations_info(channel=channel)
        info["channel"]["is_private"] = True
        return info


def _live(root: Path, events, client=None) -> Path:
    collector = _collector(root)
    for event in events:
        collector.ingest_event(client or Client(), event)
    return root / "archive"


def _backfill(root: Path, events) -> Path:
    """소급 engine 이 쓰는 그대로 — `_collectable` 로 고르고 `make_ingest` 로 쓴다."""
    collector = _collector(root)
    ingest = backfill_adapter.make_ingest(
        collector, Client(), resolver=lambda _client, _ch: (CHANNEL, False)
    )
    target = backfill.Target(workspace="tyit", channel_id=CHANNEL_ID, channel=CHANNEL)
    for event in events:
        message = {k: v for k, v in event.items() if k not in ("channel_type", "channel")}
        kept = backfill._collectable(message)
        if kept is None:
            continue
        ingest(target, backfill.Found(CHANNEL_ID, str(kept["ts"]), kept))
    return root / "archive"


class _HistoryClient:
    def __init__(self, messages):
        self._messages = messages

    def conversations_list(self, **_kw):
        return {
            "channels": [{"id": CHANNEL_ID, "name": CHANNEL[1:], "is_member": True}],
            "response_metadata": {},
        }

    def conversations_history(self, channel, limit=15):
        # Slack 은 최신 것부터 준다.
        return {"messages": list(reversed(self._messages))}

    def users_info(self, user):
        return {"user": {"profile": {"real_name": f"사용자{user}"}}}

    def conversations_info(self, channel):
        return {"channel": {"id": channel, "properties": {}}}

    def files_info(self, file):
        return {"file": {}}


def _periodic(root: Path, events, monkeypatch) -> Path:
    """Master 정기 백필(`collect_workspace`). 옛 배치(`workspaces/`)로 쓰는 오프라인 루트."""
    from tybot import collect
    from tybot.archive.archiving_state import ChannelMode, ChannelState, WriterOwner
    from tybot.archive.write_owner import decide
    from tybot.workspaces import WorkspaceConfig

    class _MasterOwns:
        def __init__(self, workspace):
            self.workspace = workspace

        def master_may_write(self, channel_id):
            state = ChannelState(self.workspace, channel_id, ChannelMode.OFF, WriterOwner.MASTER)
            return decide(state, WriterOwner.MASTER)

    monkeypatch.setattr(collect, "OwnerLookup", _MasterOwns)
    monkeypatch.setenv("ARCHIVE_DIR", str(root / "live-elsewhere"))
    messages = [
        {k: v for k, v in event.items() if k not in ("channel_type", "channel")} for event in events
    ]
    client = _HistoryClient(messages)
    cfg = WorkspaceConfig(key="tyit", label="가상", bot_token="xoxb-fake_1", app_token="xapp-1")
    archive = root / "archive"
    with patch("slack_sdk.WebClient", return_value=client, create=True):
        collect.collect_workspace(cfg, str(archive), pace=0.0)
    return archive


def _staged(archive: Path) -> dict[str, attachment_review.Attachment]:
    return {item.file_id: item for item in attachment_review.scan(archive)}


def _metadata(item) -> dict:
    return json.loads(Path(item.meta_path).read_text(encoding="utf-8"))


def _provenance(archive: Path) -> dict:
    """경로와 무관해야 하는 값만 — 시각·로컬 경로는 뺀다."""
    staged = _staged(archive)
    pdf, hwp = _metadata(staged[PDF_ID]), _metadata(staged[HWP_ID])
    origin = dict(pdf[rhwp_link.ORIGIN_KEY])
    origin.pop("verified_at")
    return {
        "hwp": (hwp["status"], hwp["error_code"], hwp.get("extracted")),
        "hwp_human": hwp.get("human_upload_confirmed"),
        "pdf_human": pdf.get("human_upload_confirmed"),
        "pdf_message": pdf.get("origin_message_ts"),
        "origin": origin,
        "link": pdf[rhwp_link.LINK_KEY],
    }


EXPECTED_PROVENANCE = {
    "hwp": ("unsupported", converter_bots.DELEGATED_CODE, False),
    "hwp_human": True,
    "pdf_human": None,
    "pdf_message": PDF_TS,
    "origin": {
        "schema": 1,
        "app_id": APP,
        "approved": True,
        "policy_state": "db",
        "policy_revision": 7,
        "workspace": "tyit",
        "channel_id": CHANNEL_ID,
        "slack_file_id": PDF_ID,
        "file_name": "가상협약서.pdf",
    },
    "link": {
        "method": rhwp_link.METHOD,
        "revision": rhwp_link.REVISION,
        "state": rhwp_link.LINKED,
        "candidates": 1,
        "source_file_id": HWP_ID,
        "source_name": "가상협약서.hwp",
    },
}


@pytest.mark.parametrize("path", ["live", "backfill", "periodic"])
def test_every_collection_path_records_the_same_rhwp_provenance(
    tmp_path, monkeypatch, _isolated, path
):
    events = [_human_hwp(), _rhwp_pdf()]
    if path == "live":
        archive = _live(tmp_path, events)
    elif path == "backfill":
        archive = _backfill(tmp_path, events)
    else:
        archive = _periodic(tmp_path, events, monkeypatch)

    assert _provenance(archive) == EXPECTED_PROVENANCE
    # HWP 원본은 변환기에 가지 않았다. 변환된 것은 PDF 하나다.
    assert _isolated == ["pdf"]
    # rhwp 메시지 글은 어디에도 없다(원칙 1). 원문·정본·staging 전부.
    for written in archive.rglob("*"):
        if written.is_file() and written.suffix in (".md", ".json"):
            assert BOT_TEXT not in written.read_text(encoding="utf-8"), written
    raw = "\n".join(p.read_text(encoding="utf-8") for p in archive.rglob("raw/*.md"))
    assert "[첨부:변환앱위임] 가상협약서.hwp" in raw


def _ctx() -> RequestContext:
    return RequestContext(workspace="tyit", channels=frozenset({CHANNEL}))


def _ask(archive: Path, question: str, *, config: str = "tybot"):
    store = ArchiveStore(archive)
    engine, capture = lane_eval._engine(store, config)
    evidence_lanes.begin_lane_trail()
    answer = engine.answer(question, _ctx())
    return answer, lane_eval._evidence_lines(capture)


@pytest.mark.parametrize("path", ["live", "backfill"])
@pytest.mark.parametrize("question", QUESTIONS)
def test_hwp_pdf_and_bare_names_all_reach_the_same_rhwp_pdf(tmp_path, path, question):
    events = [_human_hwp(), _rhwp_pdf()]
    archive = (_live if path == "live" else _backfill)(tmp_path, events)

    answer, lines = _ask(archive, question)

    body = [ln for ln in lines if GOLD in ln]
    assert body, (path, question)
    # 근거 줄의 파일 칸은 PDF 정본이다. HWP 원본 이름으로 나온 본문은 없다.
    assert all(lane_eval._speaker(ln) == "가상협약서.pdf" for ln in body)
    assert not any(lane_eval._speaker(ln) == "가상협약서.hwp" for ln in lines)
    assert not any(BOT_TEXT in ln for ln in lines)
    # 미확인 항목(「변환 실패」 등)이 붙지 않는다 — PDF 로 확인됐다.
    assert "미확인 항목" not in answer.text
    # 출처 좌표는 rhwp 가 올린 PDF 메시지다.
    refs = [ref for ref in answer.attachment_refs if getattr(ref, "file_id", "") == PDF_ID]
    attachment_paths = {ref.document_path for ref in answer.evidence_refs}
    assert refs or any(PDF_ID in p for p in attachment_paths), (path, question)
    assert not any(HWP_ID in p for p in attachment_paths)


def test_the_named_hwp_question_puts_the_pdf_body_in_the_named_lane(tmp_path):
    archive = _live(tmp_path, [_human_hwp(), _rhwp_pdf()])
    store = ArchiveStore(archive)

    named = store.named_attachment_hits(["가상협약서.hwp"], "사업비 분담 비율", _ctx())

    assert named.found == ["가상협약서.hwp"]
    assert named.unresolved == [] and named.unresolved_codes == []
    assert named.rhwp_alias_docs == 1
    assert {h.line.speaker for h in named.hits} == {"가상협약서.pdf"}
    assert any(GOLD in h.line.text for h in named.hits)
    # 정본 좌표 = rhwp PDF 메시지.
    assert {h.line.message_ts for h in named.hits} == {PDF_TS}
    assert all(PDF_ID in str(h.doc.path) for h in named.hits)

    _, lines = _ask(archive, QUESTIONS[0])
    trail = evidence_lanes.lane_trail()
    assert trail[-1]["namedAttachmentSelected"] >= 1
    assert lane_eval._speaker(lines[0]) == "가상협약서.pdf"


# --- provenance 경계 ---------------------------------------------------------------


def test_a_pdf_from_an_unapproved_app_is_never_an_hwp_conversion(tmp_path):
    """DB 정책은 APP 만 승인했다. 옛 설정(legacy)으로 OTHER_APP 을 받는 전환 기간을 흉내 낸다."""
    conversion_policy.set_override(
        conversion_policy.ConversionPolicy(
            state=conversion_policy.STATE_LEGACY, app_ids=frozenset({OTHER_APP})
        )
    )
    archive = _live(tmp_path, [_human_hwp(), _rhwp_pdf(app_id=OTHER_APP)])
    staged = _staged(archive)
    origin = _metadata(staged[PDF_ID])[rhwp_link.ORIGIN_KEY]
    assert origin["approved"] is False and origin["policy_state"] == "legacy"
    assert rhwp_link.LINK_KEY not in _metadata(staged[PDF_ID])
    assert staged[PDF_ID].converter_approved is False

    named = ArchiveStore(archive).named_attachment_hits(["가상협약서.hwp"], "사업비", _ctx())
    assert named.hits == [] and named.rhwp_alias_docs == 0
    assert named.unresolved_codes == ["rhwp_pending"]
    assert named.unresolved == [("가상협약서.hwp", "rhwp 변환 대기")]


def test_a_human_uploaded_pdf_with_the_same_name_is_not_an_alias(tmp_path):
    human_pdf = _human_hwp(ts=PDF_TS, text="", files=[_slack_file(PDF_ID, "가상협약서.pdf", "pdf")])
    archive = _live(tmp_path, [_human_hwp(), human_pdf])
    staged = _staged(archive)
    assert rhwp_link.ORIGIN_KEY not in _metadata(staged[PDF_ID])

    named = ArchiveStore(archive).named_attachment_hits(["가상협약서.hwp"], "사업비", _ctx())
    assert named.hits == []
    assert named.unresolved == [("가상협약서.hwp", "rhwp 변환 대기")]
    # 이름 그대로(.pdf) 물으면 그 PDF 는 당연히 찾는다 — 별칭이 아닐 뿐이다.
    direct = ArchiveStore(archive).named_attachment_hits(["가상협약서.pdf"], "사업비", _ctx())
    assert direct.found == ["가상협약서.pdf"] and direct.rhwp_alias_docs == 0


def test_an_hwp_waiting_for_rhwp_is_not_a_conversion_failure(tmp_path):
    archive = _live(tmp_path, [_human_hwp()])
    named = ArchiveStore(archive).named_attachment_hits(["가상협약서.hwp"], "사업비", _ctx())
    assert named.unresolved_codes == ["rhwp_pending"]
    assert named.unresolved == [("가상협약서.hwp", "rhwp 변환 대기")]


def test_two_same_stem_hwps_before_one_pdf_are_not_linked_by_guess(tmp_path):
    second = _human_hwp(
        ts="1790070030.000100",
        files=[_slack_file("F0HWPORIG02", "가상협약서.hwp", "hwp")],
    )
    archive = _live(tmp_path, [_human_hwp(), second, _rhwp_pdf()])
    link = _metadata(_staged(archive)[PDF_ID])[rhwp_link.LINK_KEY]
    assert link["state"] == rhwp_link.AMBIGUOUS and link["candidates"] == 2
    assert "source_file_id" not in link

    named = ArchiveStore(archive).named_attachment_hits(["가상협약서.hwp"], "사업비", _ctx())
    assert named.hits == []
    assert named.unresolved == [("가상협약서.hwp", "변환 PDF 연결 미확인")]
    # PDF 이름으로 물으면 PDF 는 그대로 찾는다.
    direct = ArchiveStore(archive).named_attachment_hits(["가상협약서.pdf"], "사업비", _ctx())
    assert direct.found == ["가상협약서.pdf"]


def test_the_relation_is_recomputed_when_the_hwp_message_is_deleted(tmp_path):
    """수집 때 기록한 관계를 믿지 않는다 — 원본 메시지가 지워지면 별칭도 닫힌다."""
    archive = _live(tmp_path, [_human_hwp(), _rhwp_pdf()])
    removed = {("tyit", CHANNEL_ID, HWP_TS)}
    items = attachment_review.scan(archive)
    relations = rhwp_link.resolve(items, removed=removed)
    pdf = next(i for i in items if i.file_id == PDF_ID)
    assert relations.of_pdf(pdf).state == rhwp_link.UNMATCHED
    assert relations.source_names() == {}


def test_a_reupload_with_the_same_name_does_not_answer_with_the_old_pdf(tmp_path):
    second_hwp = _human_hwp(
        ts="1790080000.000100", files=[_slack_file("F0HWPORIG02", "가상협약서.hwp", "hwp")]
    )
    archive = _live(tmp_path, [_human_hwp(), _rhwp_pdf(), second_hwp])
    named = ArchiveStore(archive).named_attachment_hits(["가상협약서.hwp"], "사업비", _ctx())
    # 최신 원본(F0HWPORIG02)의 PDF 가 아직 없다. 옛 PDF 를 그 이름의 본문으로 내지 않는다.
    assert named.hits == []
    assert named.unresolved == [("가상협약서.hwp", "rhwp 변환 대기")]


def test_out_of_acl_rhwp_pdf_with_the_same_name_is_invisible(tmp_path):
    archive = _live(tmp_path, [_human_hwp(), _rhwp_pdf()], client=PrivateClient())
    assert ArchiveStore(archive).named_attachment_hits(["가상협약서.hwp"], "사업비", _ctx()).hits
    outsider = RequestContext(workspace="tyit", channels=frozenset({"#팀-다른_zzz901-채널"}))
    named = ArchiveStore(archive).named_attachment_hits(["가상협약서.hwp"], "사업비", outsider)
    assert named.hits == [] and named.unresolved == [] and named.found == []
    assert named.rhwp_alias_docs == 0


# --- 별칭 규칙 ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("named", "file_name", "source", "expected"),
    [
        ("보고서.hwp", "보고서.pdf", "보고서.hwp", True),
        ("보고서.hwpx", "보고서.pdf", "보고서.hwpx", True),
        ("보고서.HWP", "보고서.PDF", "보고서.hwp", True),
        ("보고서.hwp", "보고서.pdf", "", False),  # 관계가 확정되지 않았다
        ("보고서.hwpx", "보고서.pdf", "보고서.hwp", False),  # 원본은 hwp 였다
        ("다른보고서.hwp", "보고서.pdf", "보고서.hwp", False),
        ("예산.xlsx", "예산.pdf", "예산.xlsx", False),  # 다른 형식은 별칭이 아니다
        ("협약서.docx", "협약서.pdf", "협약서.docx", False),
        ("보고서.hwp", "보고서.xlsx", "보고서.hwp", False),
    ],
)
def test_alias_is_only_hwp_or_hwpx_to_a_linked_pdf(named, file_name, source, expected):
    assert evidence_lanes.alias_matches(named, file_name, source) is expected


def test_plain_name_matching_still_refuses_cross_extension():
    assert not evidence_lanes.name_matches("가상협약서.hwp", "가상협약서.pdf")
    assert not evidence_lanes.name_matches("예산.xlsx", "예산.pdf")
    assert evidence_lanes.name_matches("가상협약서", "가상협약서.pdf")


def test_stem_normalization_is_the_same_as_the_nightly_recheck():
    from tybot import conversion_recheck

    assert rhwp_link.stem is conversion_recheck._stem


# --- 미확인 사유 -----------------------------------------------------------------


def _item(file_id, name, *, state="succeeded", code="", ts, approved=False, app=""):
    return SimpleNamespace(
        workspace="w",
        channel_id="C1",
        file_id=file_id,
        name=name,
        filetype=Path(name).suffix.lstrip("."),
        conversion_state=state,
        error_code=code,
        message_ts=ts,
        staged_at="",
        converter_app_id=app,
        converter_approved=approved,
    )


def _hwp(ts="1790000000.0", file_id="H1"):
    return _item(
        file_id, "가상.hwp", state="unsupported", code=converter_bots.DELEGATED_CODE, ts=ts
    )


def _pdf(state, ts="1790000060.0", file_id="P1"):
    return _item(file_id, "가상.pdf", state=state, ts=ts, approved=True, app=APP)


@pytest.mark.parametrize(
    ("staged", "code", "label"),
    [
        ([_hwp()], "rhwp_pending", "rhwp 변환 대기"),
        (
            [_hwp(), _hwp("1790000030.0", "H2"), _pdf("succeeded")],
            "rhwp_link_ambiguous",
            "변환 PDF 연결 미확인",
        ),
        ([_hwp(), _pdf("failed")], "conversion_failed", "변환 실패"),
        ([_hwp(), _pdf("pending")], "conversion_pending", "변환 대기"),
        ([_hwp(), _pdf("partial")], "partial", "일부만 변환"),
        ([_hwp(), _pdf("succeeded")], "empty_body", "본문 없음"),
    ],
)
def test_unresolved_reason_for_a_delegated_hwp(tmp_path, staged, code, label):
    codes = evidence_lanes.unresolved_named_codes(
        tmp_path, ["가상.hwp"], [], {("w", "C1")}, staged=staged
    )
    assert codes == [("가상.hwp", code)]
    assert evidence_lanes.unresolved_named(
        tmp_path, ["가상.hwp"], [], {("w", "C1")}, staged=staged
    ) == [("가상.hwp", label)]


def test_unresolved_skips_files_whose_message_was_deleted(tmp_path):
    got = evidence_lanes.unresolved_named_codes(
        tmp_path,
        ["가상.hwp"],
        [],
        {("w", "C1")},
        removed={("w", "C1", "1790000000.0")},
        staged=[_hwp()],
    )
    assert got == []


def test_unresolved_reasons_never_reach_the_qa_record_as_words(tmp_path):
    archive = _live(tmp_path, [_human_hwp()])
    _ask(archive, QUESTIONS[0])
    stats = evidence_lanes.lane_trail()[-1]
    assert stats["namedUnresolvedByCode"] == {"rhwp_pending": 1}
    flat = repr(stats)
    assert "가상협약서" not in flat and "rhwp 변환 대기" not in flat


# --- 과거 rhwp PDF — derived reconciliation ----------------------------------------


def _as_legacy(archive: Path) -> Path:
    """provenance 칸이 생기기 전 metadata 로 되돌린다(과거 수집분 흉내)."""
    meta_path = Path(_staged(archive)[PDF_ID].meta_path)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.pop(rhwp_link.ORIGIN_KEY)
    meta.pop(rhwp_link.LINK_KEY)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return meta_path


def test_legacy_rhwp_pdf_is_reconciled_only_into_a_derived_sidecar(tmp_path):
    archive = _live(tmp_path, [_human_hwp(), _rhwp_pdf()])
    meta_path = _as_legacy(archive)
    before_meta = meta_path.read_bytes()
    before_raw = {p: p.read_bytes() for p in archive.rglob("*.md")}
    store = ArchiveStore(archive)
    assert store.named_attachment_hits(["가상협약서.hwp"], "사업비", _ctx()).hits == []

    asked: list[tuple] = []

    def lookup(*coordinate):
        asked.append(coordinate)
        return APP.lower()

    dry = rhwp_link.reconcile_legacy(archive, lookup_app_id=lookup)
    assert (dry["candidates"], dry["approved"], dry["written"]) == (1, 1, 0)
    assert not (meta_path.parent / attachment_review.CONVERTER_ORIGIN_SIDECAR).exists()

    done = rhwp_link.reconcile_legacy(archive, lookup_app_id=lookup, apply=True)
    assert done["written"] == 1
    assert asked[-1] == ("tyit", CHANNEL_ID, PDF_TS)
    sidecar = json.loads(
        (meta_path.parent / attachment_review.CONVERTER_ORIGIN_SIDECAR).read_text(encoding="utf-8")
    )
    assert sidecar["approved"] is True and sidecar["method"] == rhwp_link.LEGACY_METHOD
    # 원문·정본·metadata 는 그대로다.
    assert meta_path.read_bytes() == before_meta
    assert {p: p.read_bytes() for p in archive.rglob("*.md")} == before_raw

    named = ArchiveStore(archive).named_attachment_hits(["가상협약서.hwp"], "사업비", _ctx())
    assert named.rhwp_alias_docs == 1 and any(GOLD in h.line.text for h in named.hits)
    # 다시 돌려도 이미 확인된 것은 후보가 아니다.
    assert rhwp_link.reconcile_legacy(archive, lookup_app_id=lookup, apply=True)["candidates"] == 0


@pytest.mark.parametrize(
    ("app", "extra_hwp", "policy", "skipped"),
    [
        (OTHER_APP, False, None, "skippedNotApproved"),
        ("", False, None, "skippedNotApproved"),
        (APP, True, None, "skippedAmbiguousHwp"),
        (APP, False, "legacy", None),
    ],
)
def test_legacy_reconciliation_refuses_anything_uncertain(
    tmp_path, app, extra_hwp, policy, skipped
):
    events = [_human_hwp(), _rhwp_pdf()]
    if extra_hwp:
        events.insert(
            1,
            _human_hwp(
                ts="1790070030.000100",
                files=[_slack_file("F0HWPORIG02", "가상협약서.hwp", "hwp")],
            ),
        )
    archive = _live(tmp_path, events)
    meta_path = _as_legacy(archive)
    chosen = (
        conversion_policy.ConversionPolicy(
            state=conversion_policy.STATE_LEGACY, app_ids=frozenset({APP})
        )
        if policy == "legacy"
        else None
    )
    got = rhwp_link.reconcile_legacy(
        archive, lookup_app_id=lambda *_c: app, policy=chosen, apply=True
    )
    assert got["written"] == 0
    if skipped:
        assert got[skipped] == 1
    else:
        assert got["candidates"] == 0 and got["policyState"] == "legacy"
    assert not (meta_path.parent / attachment_review.CONVERTER_ORIGIN_SIDECAR).exists()
