"""옛 이미지 전사 표 위험 미리보기·재처리 요청 (2026-12-15). 합성 자료·가짜 DB 손잡이."""

from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from tybot.archive import image_table_reprocess as rp

WS, CH = "tyit", "C0SITE0001"
CROSSED = "\n".join(
    [
        "주간업무 보고",
        "전산 유지보수비 예산 | 팀별 최근 1주일 사용량",
        "항목 | 예산 | 집행 | 비고",
        "서버 유지보수 | 120 | 80 | 경영: 4개 채널, 17건 보고",
    ]
)
PLAIN_OLD = "항목 | 예산\n서버 | 120\n네트워크 | 60"
NEW = "[표 1] 예산\n| 항목 | 예산 |\n| --- | --- |\n| 서버 | 120 |"
TEXT = "안전제일 출입금지"


class Conn:
    """SQL 앞부분으로 답을 고르는 가짜 손잡이. 실행한 SQL·값을 남긴다."""

    def __init__(self, transcripts, *, notices=None, retries=None, calls=0, daily=50):
        self.transcripts = transcripts
        self.notices = (
            notices if notices is not None else {fid: "1794000000.000100" for fid, _ in transcripts}
        )
        self.retries = retries or {}
        self.calls = calls
        self.daily = daily
        self.executed: list = []
        self._rows: list = []

    @contextmanager
    def cursor(self):
        yield self

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=()):
        self.executed.append((" ".join(sql.split()), params))
        if "FROM archiver_image_transcript_revision" in sql:
            self._rows = [
                {"channel_id": CH, "file_id": fid, "prompt_revision": "2026-11-26.1", "body": body}
                for fid, body in self.transcripts
            ]
        elif "FROM image_status_notice" in sql:
            ts = self.notices.get(params[2])
            self._rows = [{"message_ts": ts}] if ts else []
        elif "FROM image_description_retry" in sql:
            self._rows = list(self.retries.get(params[2], []))
        elif "FROM archiver_image_description_job" in sql:
            self._rows = [{"calls": self.calls}]
        else:
            self._rows = []

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def inserts(self):
        return [
            p for sql, p in self.executed if sql.startswith("INSERT INTO image_description_retry")
        ]


@pytest.fixture(autouse=True)
def _policy(monkeypatch):
    monkeypatch.setattr(rp, "_calls_today", lambda conn, ws: (conn.daily, conn.calls), raising=True)


def _conn(**kw):
    rows = [
        ("F0IMG00001", CROSSED),
        ("F0IMG00002", PLAIN_OLD),
        ("F0IMG00003", NEW),
        ("F0IMG00004", TEXT),
    ]
    return Conn(rows, **kw)


def test_preview_lists_codes_only_never_the_body():
    items = rp.preview(_conn(), WS)
    got = {item.file_id: item for item in items}
    assert set(got) == {"F0IMG00001", "F0IMG00002"}  # 새 판·글자만 있는 전사는 빠진다
    assert got["F0IMG00001"].eligible and not got["F0IMG00002"].eligible
    dumped = json.dumps([i.to_json() for i in items], ensure_ascii=False)
    assert "경영" not in dumped and "120" not in dumped
    assert rp.summary(items)["eligible"] == 1


def test_request_is_a_dry_run_by_default_and_needs_a_channel():
    conn = _conn()
    plan = rp.request(conn, WS, CH)
    assert plan.selected == ("F0IMG00001",) and not plan.applied
    assert conn.inserts() == []
    with pytest.raises(rp.ReprocessError, match="channel_required"):
        rp.request(conn, WS, "")


def test_apply_queues_only_the_selected_file_on_the_b102_retry_table():
    conn = _conn()
    plan = rp.request(conn, WS, CH, actor="admin@example.com", apply=True)
    assert plan.applied
    assert conn.inserts() == [(WS, CH, "F0IMG00001", 1, "1794000000.000100", "admin@example.com")]


def test_a_named_old_table_file_can_be_sent_but_not_a_plain_text_one():
    plan = rp.request(_conn(), WS, CH, file_ids=["F0IMG00002", "F0IMG00004"])
    assert plan.selected == ("F0IMG00002",)
    assert plan.skipped == {"F0IMG00004": "no_table_risk"}


def test_pending_used_up_and_unnotified_images_are_skipped_with_codes():
    conn = _conn(
        retries={
            "F0IMG00001": [
                {"generation": 1, "job_id": "a" * 32},
                {"generation": 2, "job_id": "b" * 32},
            ]
        },
    )
    assert rp.request(conn, WS, CH).skipped == {"F0IMG00001": "limit_reached"}
    conn = _conn(retries={"F0IMG00001": [{"generation": 1, "job_id": ""}]})
    assert rp.request(conn, WS, CH).skipped == {"F0IMG00001": "already_pending"}
    conn = _conn(notices={})
    assert rp.request(conn, WS, CH).skipped == {"F0IMG00001": "no_status_notice"}


def test_apply_respects_the_daily_call_cap_and_the_file_cap():
    with pytest.raises(rp.ReprocessError, match="daily_calls_insufficient"):
        rp.request(_conn(calls=50), WS, CH, actor="admin@example.com", apply=True)
    with pytest.raises(rp.ReprocessError, match="daily_calls_unconfigured"):
        rp.request(_conn(daily=None), WS, CH, actor="admin@example.com", apply=True)
    many = Conn([(f"F0IMG{i:05d}", CROSSED) for i in range(rp.MAX_FILES + 1)])
    with pytest.raises(rp.ReprocessError, match="too_many_files"):
        rp.request(many, WS, CH)


def test_apply_needs_a_valid_actor():
    with pytest.raises(rp.ReprocessError, match="actor_invalid"):
        rp.request(_conn(), WS, CH, apply=True)
