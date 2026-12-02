"""고친 메시지가 **파일 줄 모양 때문에** 근거에서 빠지지 않는다 (2026-12-01).

수집기는 수정 본문의 해시를 Slack 원문 그대로 남겼다. 파일에는 줄바꿈이 접히고
민감정보가 가려진 줄이 들어간다. 여러 줄이거나 가린 값이 있으면 reader 가 둘을
맞춰 보다 항상 실패했고, 고친 문장이 문서를 읽을 때마다 조용히 빠졌다.

이제 파일 줄 모양(`writer.stored_text`)의 해시를 옆 표에 함께 남기고, reader 는
둘 중 하나가 맞으면 남긴다. 예전 행은 파일에서 계산해 채운다(백필).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tybot.archive import revision_line_backfill as backfill
from tybot.archive import revision_reader as reader
from tybot.archive import revision_store, writer
from tybot.archive.store import RawLine

WS, CH = "tec", "C0SITE"
TS = "1795501430.361119"
DOC = "tec/C0SITE__site/archive/raw/2026-11-25.md"

MULTILINE = "11시로\n변경합니다"
MASKED = "담당 010-1234-5678 로 연락 주세요"


# --- 1. 파일 줄 모양은 ingest 가 쓴 그대로다 -------------------------------------


@pytest.mark.parametrize("body", [MULTILINE, MASKED, "그대로인 한 줄"])
def test_stored_text_is_exactly_what_ingest_writes(tmp_path, body):
    """두 곳이 갈리면 고친 문장이 다시 빠진다 — 실제 파일과 견준다."""
    when = datetime(2026, 11, 25, 1, 0, tzinfo=UTC)
    result = writer.ingest(
        tmp_path,
        workspace=WS,
        channel="site",
        channel_id=CH,
        messages=[
            writer.IncomingMessage(
                when,
                "사람",
                f"{reader.CURRENT_MARKER} {body}",
                source_ts=TS,
            )
        ],
        acl=["site"],
    )
    written = next(
        line for line in result.path.read_text(encoding="utf-8").splitlines() if TS in line
    )
    file_body = reader.strip_marker(written.split("사람: ", 1)[1])[1]

    expected = reader.strip_marker(writer.stored_text(f"{reader.CURRENT_MARKER} {body}"))[1]
    assert file_body == expected


def test_multiline_and_masked_bodies_differ_from_the_slack_hash():
    """고치기 전 버그의 모양. 원문 해시로는 파일 줄을 영원히 못 찾는다."""
    for body in (MULTILINE, MASKED):
        assert reader.body_digest(writer.stored_text(body)) != reader.body_digest(body)
    assert "010-1234-5678" not in writer.stored_text(MASKED)


# --- 2. reader 는 파일 줄 해시로도 맞춘다 -----------------------------------------


def _line(text: str, lineno: int, *, path: str = DOC) -> RawLine:
    return RawLine(
        ts="2026-11-25 10:00",
        speaker="사람",
        text=text,
        lineno=lineno,
        source_path=Path(path),
        message_ts=TS,
    )


def _edited(body: str) -> list[RawLine]:
    stored = writer.stored_text(body)
    return [
        _line("10시로 변경합니다", 1),
        _line("[수정 전] 10시로 변경합니다", 2),
        _line(f"[수정 후] {stored}", 3),
    ]


@pytest.mark.parametrize("body", [MULTILINE, MASKED])
def test_an_edited_multiline_or_masked_message_is_visible_with_its_line_hash(body):
    lines = _edited(body)
    latest = reader.LatestRevision(
        "change",
        reader.body_digest(body),
        reader.body_digest(writer.stored_text(body)),
    )
    got = reader.visible_lines(lines, workspace=WS, channel_id=CH, lookup=lambda *_: latest)

    assert [line.lineno for line in got] == [3]


@pytest.mark.parametrize("body", [MULTILINE, MASKED])
def test_without_the_line_hash_it_stays_hidden_as_before(body):
    """줄 해시가 없는 예전 행은 여전히 감춘다(fail-closed). 그래서 백필이 필요하다."""
    latest = reader.LatestRevision("change", reader.body_digest(body))
    got = reader.visible_lines(_edited(body), workspace=WS, channel_id=CH, lookup=lambda *_: latest)

    assert got == []


def test_a_wrong_line_hash_still_hides_the_coordinate():
    latest = reader.LatestRevision(
        "change", reader.body_digest("다른 본문"), reader.body_digest("또 다른 본문")
    )
    got = reader.visible_lines(
        _edited(MULTILINE), workspace=WS, channel_id=CH, lookup=lambda *_: latest
    )

    assert got == []


def test_the_batch_query_survives_a_server_without_the_line_table():
    """스키마 적용 전 서버에서 조회가 실패하면 표시줄 있는 메시지가 전부 감춰진다."""
    assert "LEFT JOIN archive_message_revision_line" in reader._latest_sql(True)
    without = reader._latest_sql(False)
    assert "archive_message_revision_line" not in without
    assert "'' AS line_sha256" in without
    for sql in (reader._latest_sql(True), without):
        assert "WHERE r.workspace = %s" in sql


# --- 3. 수집기가 줄 해시를 같이 남긴다 --------------------------------------------


class _Cursor:
    def __init__(self, latest=None, *, fail_line=False):
        self.latest = latest
        self.fail_line = fail_line
        self.executed: list[tuple[str, tuple]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query, params=()):
        if self.fail_line and "INSERT INTO archive_message_revision_line" in query:
            raise RuntimeError("relation does not exist")
        self.executed.append((query, params))

    def fetchone(self):
        return self.latest


class _Conn:
    def __init__(self, cur):
        self.cur = cur

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def cursor(self):
        return self.cur


def _change(monkeypatch, cur):
    monkeypatch.setattr(revision_store, "_connect", lambda: _Conn(cur))
    return revision_store.record_revision(
        workspace=WS,
        channel_id=CH,
        message_ts=TS,
        kind="change",
        body=MULTILINE,
        edited_ts="1795501500.000001",
        previous_body="10시로 변경합니다",
        line_body=writer.stored_text(MULTILINE),
        doc_path=DOC,
    )


def test_a_change_records_the_file_line_hash_next_to_the_revision(monkeypatch):
    cur = _Cursor(
        {
            "revision_no": 1,
            "kind": "create",
            "edited_ts": "",
            "body_sha256": reader.body_digest("10시로 변경합니다"),
        }
    )
    assert _change(monkeypatch, cur) == 2

    insert = next(p for q, p in cur.executed if "archive_message_revision_line" in q)
    assert insert[:4] == (WS, CH, TS, 2)
    assert insert[4] == reader.body_digest(writer.stored_text(MULTILINE))
    assert insert[5] == "ingest"
    # 본문 자체는 DB 로 가지 않는다.
    assert all(MULTILINE not in str(p) for _, p in cur.executed)


def test_a_missing_line_table_does_not_lose_the_revision(monkeypatch):
    """표가 없는 서버에서 수집이 멈추면 원문을 잃는다. revision 은 그대로 남긴다."""
    cur = _Cursor(
        {
            "revision_no": 1,
            "kind": "create",
            "edited_ts": "",
            "body_sha256": reader.body_digest("10시로 변경합니다"),
        },
        fail_line=True,
    )
    assert _change(monkeypatch, cur) == 2

    queries = [q for q, _ in cur.executed]
    assert "ROLLBACK TO SAVEPOINT revision_line" in queries
    assert any(
        "INSERT INTO archive_message_revision\n" in q
        or "INSERT INTO archive_message_revision " in q
        for q in queries
    )


def test_no_line_body_writes_no_line_row(monkeypatch):
    cur = _Cursor(None)
    monkeypatch.setattr(revision_store, "_connect", lambda: _Conn(cur))
    revision_store.record_revision(
        workspace=WS, channel_id=CH, message_ts=TS, kind="delete", body="", previous_body="x"
    )

    assert not any("archive_message_revision_line" in q for q, _ in cur.executed)


# --- 4. 예전 행 백필 --------------------------------------------------------------


class _Store:
    def __init__(self, root: Path, docs):
        self.root = root
        self._docs = docs
        self.scopes: list[str] = []

    def audit_docs(self, *, dm_scope=""):
        # 실제 저장소처럼 dm_scope 가 비면 DM 을 주지 않는다.
        self.scopes.append(dm_scope)
        return [d for d in self._docs if dm_scope or not d.dm_user]


def _doc(lines, *, workspace=WS, channel_id=CH, dm_user=None):
    return SimpleNamespace(workspace=workspace, channel_id=channel_id, raw_lines=lines,
                           dm_user=dm_user)


def _store(tmp_path, lines, **kw):
    for line in lines:
        object.__setattr__(line, "source_path", tmp_path / str(line.source_path))
    return _Store(tmp_path, [_doc(lines, **kw)])


def _latest(kind="change", *, body=MULTILINE, line_sha="", doc_path=DOC, revision_no=4):
    return backfill._Latest(revision_no, kind, reader.body_digest(body), line_sha, doc_path)


def test_backfill_takes_the_last_current_line_of_the_recorded_file(tmp_path):
    lines = [*_edited("옛 수정"), _line(f"[수정 후] {writer.stored_text(MULTILINE)}", 9)]
    lines[2] = _line("[수정 후] 옛 수정", 3)
    store = _store(tmp_path, lines)

    plan = backfill.scan(store, workspace=WS, fetch=lambda *_: {(CH, TS): _latest()})

    assert plan.mismatched == 1
    assert plan.fixes == [
        backfill.Fix(CH, TS, 4, reader.body_digest(writer.stored_text(MULTILINE)))
    ]
    assert plan.summary()["samples"] == [{"channelId": CH, "messageTs": TS}]
    # 결과에는 본문이 없다.
    assert MULTILINE not in str(plan.summary())


def test_backfill_ignores_current_lines_from_another_day(tmp_path):
    """최신 revision 이 기록한 파일의 줄만 믿는다. 다른 날 줄은 옛 수정이다."""
    store = _store(tmp_path, _edited(MULTILINE))
    other = "tec/C0SITE__site/archive/raw/2026-11-26.md"

    plan = backfill.scan(store, workspace=WS, fetch=lambda *_: {(CH, TS): _latest(doc_path=other)})

    assert plan.fixes == []
    assert plan.unresolved == [(CH, TS, backfill.REASON_LINE_MISSING)]


def test_backfill_leaves_matching_deleted_and_other_scopes_alone(tmp_path):
    store = _store(tmp_path, _edited(MULTILINE))
    ok = _latest(line_sha=reader.body_digest(writer.stored_text(MULTILINE)))

    assert backfill.scan(store, workspace=WS, fetch=lambda *_: {(CH, TS): ok}).mismatched == 0
    assert (
        backfill.scan(
            store, workspace=WS, fetch=lambda *_: {(CH, TS): _latest("delete")}
        ).mismatched
        == 0
    )
    assert backfill.scan(store, workspace="other", fetch=lambda *_: {}).mismatched == 0
    assert (
        backfill.scan(store, workspace=WS, channel_id="C0ELSE", fetch=lambda *_: {}).mismatched == 0
    )


def test_backfill_reports_what_it_cannot_fix(tmp_path):
    store = _store(tmp_path, _edited(MULTILINE))

    missing = backfill.scan(store, workspace=WS, fetch=lambda *_: {})
    created = backfill.scan(store, workspace=WS, fetch=lambda *_: {(CH, TS): _latest("create")})

    assert missing.unresolved == [(CH, TS, backfill.REASON_NO_RECORD)]
    assert created.unresolved == [(CH, TS, backfill.REASON_NOT_CHANGE)]
    assert created.summary()["unresolvedReasons"] == {backfill.REASON_NOT_CHANGE: 1}


def test_backfill_apply_inserts_only_into_the_line_table(tmp_path):
    """append-only 표는 고치지 않는다. 옆 표에 INSERT 만 한다."""
    store = _store(tmp_path, _edited(MULTILINE))
    plan = backfill.scan(store, workspace=WS, fetch=lambda *_: {(CH, TS): _latest()})
    cur = _Cursor({"present": True})

    assert backfill.apply(plan, actor="admin@example.com", connect=lambda: _Conn(cur)) == 1

    queries = [q for q, _ in cur.executed]
    assert not any("UPDATE" in q or "DELETE" in q for q in queries)
    insert = next(p for q, p in cur.executed if "INSERT INTO archive_message_revision_line" in q)
    assert insert[5:] == ("backfill", "admin@example.com")


def test_backfill_refuses_without_the_line_table(tmp_path):
    store = _store(tmp_path, _edited(MULTILINE))
    plan = backfill.scan(store, workspace=WS, fetch=lambda *_: {(CH, TS): _latest()})

    with pytest.raises(backfill.LineTableMissing):
        backfill.apply(plan, actor="a", connect=lambda: _Conn(_Cursor({"present": False})))


# --- 5. DM 은 본인만의 기록이다 ----------------------------------------------------

def test_the_console_scan_never_opens_dm_records(tmp_path):
    """DM 은 exec·root 도 예외가 아니다. 콘솔 경로(기본값)는 DM 을 읽지도 세지도 않는다."""
    store = _store(tmp_path, _edited(MULTILINE), channel_id="D0SELF", dm_user="U0SELF")

    plan = backfill.scan(store, workspace=WS, fetch=lambda *_: {("D0SELF", TS): _latest()})

    assert store.scopes == [""]
    assert plan.mismatched == 0 and plan.fixes == []


def test_even_a_leaky_store_does_not_put_dm_into_the_console_scan(tmp_path):
    """저장소가 DM 을 섞어 줘도 여기서 한 번 더 막는다."""
    store = _store(tmp_path, _edited(MULTILINE), channel_id="D0SELF", dm_user="U0SELF")
    store.audit_docs = lambda **_: store._docs

    plan = backfill.scan(store, workspace=WS, fetch=lambda *_: {("D0SELF", TS): _latest()})

    assert plan.fixes == []


def test_the_cli_can_fill_dm_but_never_lists_dm_coordinates(tmp_path):
    store = _store(tmp_path, _edited(MULTILINE), channel_id="D0SELF", dm_user="U0SELF")

    plan = backfill.scan(store, workspace=WS, include_dm=True,
                         fetch=lambda *_: {("D0SELF", TS): _latest()})

    assert store.scopes == ["*"]
    assert len(plan.fixes) == 1 and plan.fixes[0].dm is True
    summary = plan.summary()
    assert summary["dmFixable"] == 1 and summary["samples"] == []
    assert "D0SELF" not in str(summary)
