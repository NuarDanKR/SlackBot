"""B-113 단계 B-3 — 채널 파일 탭에만 있는 파일을 Archiver 소급 작업이 발견·수집한다.

메시지 기록 소급(`backfill.run`)은 메시지에 붙은 파일만 본다. 봇 초대 전·캔버스·목록에서 올린
파일은 채널 파일 탭에만 있다. 소급 작업이 끝나면 같은 작업 안에서 파일 목록
(`channel_files.scan` → `file_inventory.preview`)을 끝까지 읽고, 빠진 파일을 기존 복구 도구
(`file_recovery.recover`)로 받는다. 합성 데이터만 쓴다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tests.test_backfill_runner import Jobs, Membership
from tybot import attachment_lane_eval as lane_eval
from tybot.access import RequestContext
from tybot.archive import channel_files, files
from tybot.archive.backfill_runner import BackfillRunner
from tybot.archive.store import ArchiveStore

CHANNEL = "C0FILES0001"
NAME = "board"
PDF = {
    "id": "F0TABPDF01",
    "name": "합성현장 2026년 11월 공정보고.pdf",
    "filetype": "pdf",
    "size": 2048,
    "user": "UHUMAN0001",
    "groups": [CHANNEL],
    "permalink": "https://example.slack.com/files/UHUMAN0001/F0TABPDF01/report.pdf",
    "url_private_download": "https://files.slack.com/fixture/pdf",
}
def _file(file_id: str, **over) -> dict:
    return dict(
        PDF,
        id=file_id,
        permalink=f"https://example.slack.com/files/UHUMAN0001/{file_id}/report",
        **over,
    )


BODY = ["합성현장 공정보고", "보고기준 2026년 11월", "| 골조 | 45.0% | 43.2% |"]


class Slack:
    """메시지 기록은 비어 있고(메시지 수집에서 빠짐) 파일 탭에만 파일이 있다."""

    def __init__(self, files_=(PDF,), *, fail_page=0, bots=(), pages=1):
        self.files = list(files_)
        self.fail_page = fail_page
        self.bots = set(bots)
        self.pages = pages

    def conversations_history(self, **kwargs):
        return {"messages": [], "response_metadata": {"next_cursor": ""}}

    def conversations_info(self, **kwargs):
        return {"channel": {"id": CHANNEL, "name": NAME, "is_private": True, "is_member": True}}

    def files_list(self, **kwargs):
        assert kwargs["channel"] == CHANNEL  # 워크스페이스 전체 목록은 부르지 않는다
        page = int(kwargs.get("page") or 1)
        if page == self.fail_page:
            raise RuntimeError("ratelimited")
        per = max(1, len(self.files) // self.pages or 1)
        chunk = (
            self.files[(page - 1) * per : page * per]
            if page < self.pages
            else self.files[(page - 1) * per :]
        )
        return {"files": chunk, "paging": {"pages": self.pages}}

    def files_info(self, *, file):
        return {"file": next(f for f in self.files if f["id"] == file)}

    def users_info(self, *, user):
        return {"user": {"id": user, "is_bot": user in self.bots}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    root = tmp_path / "live"
    root.mkdir()
    downloads: list[str] = []

    def download(f, *_a, **_k):
        downloads.append(f.id)
        return f"원본:{f.name}".encode()

    monkeypatch.setattr(files, "download_bytes", download)
    monkeypatch.setattr(files, "convert", lambda filetype, raw: list(BODY))
    monkeypatch.setattr(channel_files, "_page_pause", lambda: 0)
    monkeypatch.setattr(channel_files, "_max_pages", lambda: 0)
    collector = SimpleNamespace(
        root=root,
        cfg=SimpleNamespace(
            key="mgmt",
            bot_token="test-credential",
            bot_user_id="UARCHIVER",
            master_bot_user_id="UMASTER",
        ),
        _owner_lookup=SimpleNamespace(
            archiver_live_flag=lambda: True,
            archiver_may_write_live=lambda channel, archiver_flag: archiver_flag,
        ),
        received=[],
        _collection_channel=lambda client, channel_id: (f"#{NAME}", True),
        ingest_message=lambda *a, **k: "written",
    )
    return SimpleNamespace(root=root, collector=collector, downloads=downloads)


def _run(env, slack):
    job = {
        "id": 9,
        "workspace": "mgmt",
        "channel_id": CHANNEL,
        "dry_run": False,
        "from_ts": "",
        "to_ts": "",
    }
    jobs = Jobs(job)
    row = {
        "channel_id": CHANNEL,
        "channel_name": NAME,
        "membership": "joined",
        "operator_hold": False,
        "mode": "active",
    }
    runner = BackfillRunner("mgmt", slack, env.collector, jobs, Membership([row]))
    assert runner.run_once()
    return jobs.finished[2]


def _canonical(env, file_id):
    return list(env.root.glob(f"mgmt/*/archive/attachments/{file_id}/*.md"))


def test_a_pdf_only_in_the_file_tab_is_found_collected_and_answerable(env):
    result = _run(env, Slack())

    assert result["state"] == "succeeded" and result["written"] == 1 and result["found"] == 1
    assert env.downloads == ["F0TABPDF01"]
    assert _canonical(env, "F0TABPDF01")
    # 같은 작업을 다시 돌려도 받지 않는다(이미 staging 된 파일은 목록에서 빠진다).
    again = _run(env, Slack())
    assert again["found"] == 0 and env.downloads == ["F0TABPDF01"]


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_the_recovered_pdf_reaches_the_model_for_both_bots(env, config):
    _run(env, Slack())
    store = ArchiveStore(env.root)
    engine, capture = lane_eval._engine(store, config)
    ctx = RequestContext(workspace="mgmt", channels=frozenset({f"#{NAME}"}))

    ans = engine.answer("합성현장 2026년 11월 공정보고 내용을 정리해", ctx)

    lines = lane_eval._evidence_lines(capture)
    assert any("| 골조 | 45.0% | 43.2% |" in ln for ln in lines)
    assert any("F0TABPDF01" in ref.document_path for ref in ans.evidence_refs)
    # 그 채널을 볼 수 없는 사람에게는 Slack 봇이 봤다는 이유로 나가지 않는다.
    outsider = RequestContext(workspace="mgmt", channels=frozenset({"#other"}))
    assert store.attachment_files(outsider) == []


def test_a_failed_middle_page_is_incomplete_not_no_files(env):
    slack = Slack(files_=(PDF, _file("F0TABPDF02")), fail_page=2, pages=2)

    result = _run(env, slack)

    assert result["state"] == "partial"
    assert result["error_code"] == "files_list_incomplete"
    assert env.downloads == []  # 목록을 끝까지 못 읽으면 받지도 않는다


def test_bot_outputs_and_hwp_are_not_collected(env):
    bot_file = _file("F0TABBOT01", user="UBOT000001")
    hwp = _file("F0TABHWP01", name="합성현장 업무보고.hwp", filetype="hwp")
    slack = Slack(files_=(bot_file, hwp), bots={"UBOT000001"})

    result = _run(env, slack)

    assert env.downloads == []
    assert not _canonical(env, "F0TABBOT01") and not _canonical(env, "F0TABHWP01")
    assert result["written"] == 0
    # 봇 출력·HWP 는 일부러 받지 않은 것이라 실패가 아니라 거절(refused)로 센다.
    assert result["state"] == "succeeded" and result["refused"] == 2 and result["failed"] == 0
    meta = json.loads(
        next(env.root.glob("mgmt/*/staging/F0TABHWP01/metadata.json")).read_text(encoding="utf-8")
    )
    assert meta["collection_excluded"] == "hwp_not_collected"
