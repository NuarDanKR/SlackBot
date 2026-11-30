"""B-102 Vision 재처리 — 사람이 요청한 이미지만, 회차 상한 안에서, 식별값을 바꿔 한 번 더."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from test_image_description_coordinator import NOW, ImageDescriptionRun, Store, _doc, _image

from tybot import archiving_bot
from tybot.archive import image_description_retry as retry
from tybot.archive import image_status_notice as notices
from tybot.archive.image_description_coordinator import run_approved_batch
from tybot.archive.image_description_store import (
    MAX_RETRY_GENERATION,
    ImageDescriptionStore,
    dispatch_identity,
)
from tybot.console import app as console_app
from tybot.console import image_description_admin as admin
from tybot.console.auth import ConsoleUser

CH = "C0BQ12345"
TS = "1764460000.123456"
FILE = "F0CM52KR00K"


# --- 요청 말 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "재처리",
        " 재처리 ",
        "재처리!",
        "재처리 해줘",
        "재처리해 주세요.",
        "다시 처리",
        "<@U0BOT1234> 재처리",
    ],
)
def test_retry_command_accepts_short_requests(text):
    assert retry.is_retry_command(text)


@pytest.mark.parametrize(
    "text",
    ["재처리 비용이 얼마죠?", "이거 재처리 됐나요", "처리", "", None, "재처리재처리"],
)
def test_retry_command_ignores_conversation(text):
    assert not retry.is_retry_command(text)


# --- DB 함수 호출 ------------------------------------------------------------------


class _Cursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.calls.append((sql, params))

    def fetchall(self):
        return list(self.conn.rows)


class _Conn:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cursor(self)


def _rows(*items):
    return [{"retry_file_id": f, "retry_code": c, "retry_generation": g} for f, c, g in items]


def test_request_retry_calls_the_single_function_with_exact_arguments():
    conn = _Conn(_rows((FILE, "requested", 1)))
    got = retry.request_retry(
        conn,
        workspace="tyit",
        channel_id=CH,
        message_ts=TS,
        source="slack",
        requested_by="U0BQQ54GFTM",
    )
    ((sql, params),) = conn.calls
    assert "image_description_request_retry(" in sql
    assert params == ("tyit", CH, TS, "", "slack", "U0BQQ54GFTM")
    assert got == [retry.RetryResult(FILE, "requested", 1)] and got[0].requested


@pytest.mark.parametrize(
    "over",
    [
        {"workspace": "TYIT"},
        {"channel_id": "D12345678"},
        {"message_ts": "abc"},
        {"file_id": "x"},
        {"source": "cron"},
        {"requested_by": "a b"},
    ],
)
def test_request_retry_refuses_bad_coordinates_before_the_database(over):
    conn = _Conn()
    args = {
        "workspace": "tyit",
        "channel_id": CH,
        "message_ts": TS,
        "source": "slack",
        "requested_by": "U0BQQ54GFTM",
    } | over
    with pytest.raises(retry.RetryRequestError):
        retry.request_retry(conn, **args)
    assert conn.calls == []


def test_unknown_codes_from_the_database_are_not_trusted():
    conn = _Conn(_rows((FILE, "something_else", 9)))
    (got,) = retry.request_retry(
        conn, workspace="tyit", channel_id=CH, message_ts=TS, source="slack", requested_by="U1"
    )
    assert got.code == "not_found" and not got.requested


def test_slack_reply_explains_each_outcome_without_file_names():
    asked = retry.slack_reply([retry.RetryResult(FILE, "requested", 2)])
    assert "2/2회" in asked and FILE not in asked
    assert "이미 재처리 대기" in retry.slack_reply([retry.RetryResult(FILE, "already_pending", 0)])
    assert "한도(2회)" in retry.slack_reply([retry.RetryResult(FILE, "limit_reached", 2)])
    assert "실패 이미지가 없습니다" in retry.slack_reply([retry.RetryResult(FILE, "not_failed", 0)])
    assert "상태 댓글이 달린 이미지가 없습니다" in retry.slack_reply(
        [retry.RetryResult("", "not_found", 0)]
    )


# --- 식별값 -------------------------------------------------------------------------


def test_identity_changes_only_with_a_retry_generation():
    scope = {"workspace": "tyit", "file_id": FILE, "original_sha256": "a" * 64}
    base = dispatch_identity(scope, max_output_tokens=100, catalog_verification_revision="v1")
    # 회차 0 은 기존 식별값 그대로 — 이미 끝난 이미지가 한꺼번에 다시 나가지 않는다.
    assert (
        dispatch_identity(
            scope, max_output_tokens=100, catalog_verification_revision="v1", retry_generation=0
        )
        == base
    )
    first = dispatch_identity(
        scope, max_output_tokens=100, catalog_verification_revision="v1", retry_generation=1
    )
    second = dispatch_identity(
        scope, max_output_tokens=100, catalog_verification_revision="v1", retry_generation=2
    )
    assert len({base, first, second}) == 3


@pytest.mark.parametrize("generation", [-1, MAX_RETRY_GENERATION + 1, True, "1"])
def test_reserve_refuses_an_invalid_generation_before_the_database(generation):
    store = ImageDescriptionStore(SimpleNamespace(autocommit=True))
    with pytest.raises(Exception) as exc:
        store.reserve(
            object(),
            prompt_revision="p",
            expires_at=NOW,
            checks={},
            retry_generation=generation,
        )
    assert exc.value.args[0] == "retry_generation_invalid"


# --- 배치 ---------------------------------------------------------------------------


def _batch(monkeypatch, docs, store, retries=None, limit=50):
    monkeypatch.setattr(
        "tybot.archive.image_description_coordinator.dispatch_reserved_image",
        lambda *_a, **_k: ImageDescriptionRun("job-1", "published", revision_id="r"),
    )
    return run_approved_batch(
        docs,
        workspace="tyit",
        store=store,
        router=object(),
        load_image=_image,
        checks_for=lambda *_a: {
            "source_verified": True,
            "access_verified": True,
            "pii_blocked": False,
            "bot_generated": False,
        },
        dispatch_expires_at=NOW + timedelta(minutes=5),
        limit=limit,
        retries=retries,
    )


def test_only_requested_images_carry_a_generation(monkeypatch):
    store = Store()
    docs = [_doc(), _doc(file_id="F87654321", sha256="b" * 64)]
    _batch(monkeypatch, docs, store, retries={("C12345678", "F87654321"): 1})
    kwargs = {image.file_id: kw for image, kw in store.reserved}
    assert kwargs["F87654321"]["retry_generation"] == 1
    assert "retry_generation" not in kwargs["F12345678"]


def test_requested_images_are_not_pushed_out_by_the_batch_limit(monkeypatch):
    store = Store()
    docs = [_doc(file_id=f"F1234567{i}", sha256=str(i) * 64) for i in range(3)]
    asked = docs[-1]
    _batch(monkeypatch, docs, store, retries={(asked.channel_id, asked.file_id): 1}, limit=1)
    ((image, kwargs),) = store.reserved
    assert image.file_id == asked.file_id and kwargs["retry_generation"] == 1


# --- 상태 댓글 ----------------------------------------------------------------------


def test_waiting_comment_says_a_retry_was_requested():
    text = notices.render(
        notices.DEFERRED, {"reason": "retry", "retry_generation": 1, "retry_max": 2}
    )
    assert "재처리 요청을 받아" in text and "1/2회" in text
    # 숫자가 아니면 회차를 싣지 않는다.
    assert "재처리)" in notices.render(
        notices.DEFERRED, {"reason": "retry", "retry_generation": "x"}
    )


def test_failed_comment_tells_people_how_to_retry():
    text = notices.render(notices.FAILED, {"reason": "unusable_output"})
    assert "`재처리`" in text


# --- Archiver ----------------------------------------------------------------------


class _Client:
    def __init__(self):
        self.ephemeral: list[dict] = []

    def chat_postEphemeral(self, **kwargs):
        self.ephemeral.append(kwargs)


def _cfg():
    return SimpleNamespace(key="tyit", allowed_channels=frozenset({CH}))


def _event(**over):
    return {
        "channel_type": "channel",
        "channel": CH,
        "user": "U0BQQ54GFTM",
        "ts": "1764460100.000100",
        "thread_ts": TS,
        "text": "재처리",
    } | over


def test_thread_reply_queues_a_retry_and_answers_only_the_requester():
    conn = _Conn(_rows((FILE, "requested", 1)))
    client = _Client()
    got = archiving_bot.handle_image_retry_command(client, _cfg(), _event(), connect=lambda: conn)
    assert got == "requested"
    ((_, params),) = conn.calls
    # 스레드의 **부모** 메시지 좌표로 묻는다 — 답글 ts 가 아니다.
    assert params == ("tyit", CH, TS, "", "slack", "U0BQQ54GFTM")
    (sent,) = client.ephemeral
    assert sent["user"] == "U0BQQ54GFTM" and sent["thread_ts"] == TS
    assert "재처리 요청을 받았습니다" in sent["text"]


@pytest.mark.parametrize(
    "over",
    [
        {"thread_ts": None},  # 스레드 답글이 아님
        {"thread_ts": "1764460100.000100"},  # 부모 메시지 자신
        {"bot_id": "B1"},
        {"subtype": "message_changed"},
        {"text": "재처리 언제 되나요?"},
        {"channel_type": "im"},
        {"channel": "C0OTHER123"},  # 수집 대상이 아닌 채널
    ],
)
def test_other_messages_never_touch_the_database(over):
    conn = _Conn()
    client = _Client()
    got = archiving_bot.handle_image_retry_command(
        client, _cfg(), _event(**over), connect=lambda: conn
    )
    assert got.startswith("skipped")
    assert conn.calls == [] and client.ephemeral == []


def test_database_failure_is_answered_without_its_text():
    class Broken:
        def __enter__(self):
            raise RuntimeError("password=secret host=db")

        def __exit__(self, *exc):
            return False

    client = _Client()
    got = archiving_bot.handle_image_retry_command(
        client, _cfg(), _event(), connect=lambda: Broken()
    )
    assert got == "failed"
    assert "secret" not in client.ephemeral[0]["text"]


# --- 콘솔 ---------------------------------------------------------------------------


def _user(**over) -> ConsoleUser:
    values = {
        "email": "owner@taeyoung.com",
        "name": "운영자",
        "role": "admin",
        "workspaces": frozenset({"tyit"}),
        "all_workspaces": False,
    } | over
    return ConsoleUser(**values)


def _request(csrf="1") -> Request:
    headers = [(b"host", b"console.example"), (b"origin", b"https://console.example")]
    if csrf:
        headers.append((b"x-tybot-csrf", csrf.encode()))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/",
            "headers": headers,
            "server": ("console.example", 443),
            "client": ("127.0.0.1", 1),
        }
    )


def _body(**over):
    values = {"workspace": "tyit", "channelId": CH, "messageTs": TS, "fileId": FILE} | over
    return console_app.ImageNoticeResendBody(**values)


@pytest.fixture
def console(monkeypatch):
    audits: list[dict] = []
    calls: list[dict] = []
    result = {"value": retry.RetryResult(FILE, "requested", 1)}

    def fake(workspace, channel_id, message_ts, file_id, *, requested_by, connect=None):
        calls.append({"workspace": workspace, "file": file_id, "by": requested_by})
        return result["value"]

    monkeypatch.setattr(admin, "request_retry", fake)
    monkeypatch.setattr(console_app, "_audit_event", lambda **kw: audits.append(kw))
    return SimpleNamespace(audits=audits, calls=calls, result=result)


def test_console_retry_queues_one_image_and_audits(console):
    got = console_app.post_image_notice_retry(_body(), _request(), _user())
    assert got == {"requested": True, "generation": 1}
    assert console.calls == [{"workspace": "tyit", "file": FILE, "by": "owner@taeyoung.com"}]
    assert console.audits[0]["action"] == "image_description_retry_request"


def test_console_retry_refusals(console):
    with pytest.raises(HTTPException) as exc:
        console_app.post_image_notice_retry(_body(workspace="other"), _request(), _user())
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        console_app.post_image_notice_retry(_body(), _request(csrf=""), _user())
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        console_app.post_image_notice_retry(_body(), _request(), _user(role="viewer"))
    assert exc.value.status_code == 403
    assert console.calls == []

    console.result["value"] = retry.RetryResult(FILE, "limit_reached", 2)
    with pytest.raises(HTTPException) as exc:
        console_app.post_image_notice_retry(_body(), _request(), _user())
    assert exc.value.status_code == 409 and "한도" in exc.value.detail
    assert console.audits == []


# --- 스키마 -------------------------------------------------------------------------


def test_schema_is_applied_after_the_notice_table_and_owned_by_vision():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    order = (root / "deploy" / "apply-schema.sh").read_text(encoding="utf-8")
    assert order.index("image_status_notice_schema.sql") < order.index(
        "image_description_retry_schema.sql"
    )
    sql = (root / "deploy" / "sql" / "image_description_retry_schema.sql").read_text(
        encoding="utf-8"
    )
    # Archiver 는 표 권한 없이 함수만 부른다.
    assert "TO tybot_archiver" in sql
    assert "ON TABLE image_description_retry TO tybot_archiver" not in sql
    assert "generation BETWEEN 1 AND 2" in sql and "v_max constant integer := 2" in sql
    from scripts import check_schema_drift

    assert (
        check_schema_drift.VISION_TABLES["image_description_retry"]
        == "image_description_retry_schema.sql"
    )
    assert retry.MAX_RETRY == MAX_RETRY_GENERATION == 2


# --- 실패 댓글의 남은 횟수 (2026-11-30) -------------------------------------


def test_a_failed_notice_without_retries_invites_the_first_retry():
    text = notices.render(notices.FAILED, {"name": "image.png", "reason": "unusable_output"})
    assert "`재처리` 라고 답해 주세요" in text
    assert "남은 횟수" not in text


def test_a_failed_notice_after_one_retry_shows_what_is_left():
    payload = {
        "name": "image.png",
        "reason": "provider_error",
        "retry_generation": 1,
        "retry_max": 2,
    }
    text = notices.render(notices.FAILED, payload)
    assert "`재처리` 라고 답해 주세요 (남은 횟수 1회)" in text


def test_a_failed_notice_at_the_limit_stops_inviting_retries():
    """한도를 다 쓴 뒤에도 「재처리」 를 권하면 사람은 답하고 거절만 받는다."""
    payload = {
        "name": "image.png",
        "reason": "unusable_output",
        "retry_generation": 2,
        "retry_max": 2,
    }
    text = notices.render(notices.FAILED, payload)
    assert "재처리 한도(2회)를 모두 썼습니다" in text
    assert "라고 답해 주세요" not in text
