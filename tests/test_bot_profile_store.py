"""B-105 2단계 — 봇 profile 판 원장·적용·런타임 로드·콘솔 API.

지키는 것:
- 런타임이 **실제로 배선된 칸**(요약 경로·요약 모델)만 DB 판에서 받는다. 나머지 칸이
  다른 판은 적용을 거절한다 — 화면은 「적용됨」 인데 봇은 그대로인 상태를 만들지 않는다
- DB 를 못 읽어도 봇은 기본 profile 로 뜨고, 그 사실을 고정 낱말로 남긴다
- 저장·적용·반영은 다른 상태로 보인다(재시작 전 = `pending_restart`)
- 쓰기는 전체 워크스페이스 관리자 + CSRF 만
"""

from __future__ import annotations

import copy
import datetime as dt
import os
import re
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tybot import bot_profile
from tybot import bot_profile_store as store
from tybot.bot_profile import BotProfileError

ROOT = Path(__file__).resolve().parents[1]


def _tybot(**over) -> dict:
    raw = copy.deepcopy(bot_profile.TYBOT)
    for path, value in over.items():
        node = raw
        parts = path.split("__")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    return raw


# --- 적용 가능 판정 -------------------------------------------------------------


def test_the_summary_path_and_model_can_change_at_runtime():
    got = store.check_runtime_fit(
        _tybot(summary_engine="internal", models__summary="claude-opus-5-5")
    )
    assert got.summary_engine == "internal"
    assert got.summary_model == "claude-opus-5-5"


@pytest.mark.parametrize(
    ("path", "value", "field"),
    [
        ("evidence_policy", "vip_access", "evidence_policy"),
        ("models__answer", "claude-opus-5-5", "models.answer"),
        ("prompts__set", "vip_executive", "prompts.set"),
        ("hooks", ["strip_model_override"], "hooks"),
        ("capabilities", ["answer"], "capabilities"),
    ],
)
def test_unwired_fields_cannot_be_rolled_out(path, value, field):
    """배선되지 않은 칸을 바꾼 판을 적용하면 화면만 바뀌고 봇은 그대로다."""
    with pytest.raises(BotProfileError) as caught:
        store.check_runtime_fit(_tybot(**{path: value}))
    assert caught.value.code == "runtime-field-fixed"
    assert field in caught.value.detail


def test_a_new_bot_key_cannot_roll_out_tybot_only_fields():
    """B-105 P0-2: 새 key 는 공유 런타임 profile 봇이 될 수 있지만, TYBot 몫의 칸
    (워크스페이스 연결·운영 소유자)을 그대로 베낀 판은 적용할 수 없다."""
    raw = _tybot(key="legal", display_name="법무")
    bot_profile.validate(raw)  # 저장은 된다
    with pytest.raises(BotProfileError) as caught:
        store.check_runtime_fit(raw)
    assert caught.value.code == "runtime-field-fixed"
    assert "slack_connection" in caught.value.detail
    assert "capabilities.operational" in caught.value.detail


@pytest.mark.parametrize("key", sorted(store.RESERVED_KEYS))
def test_another_runtimes_key_is_never_a_profile_bot(key):
    raw = _tybot(key=key, display_name="x", slack_connection="bot_connection")
    with pytest.raises(BotProfileError) as caught:
        store.check_runtime_fit(raw)
    assert caught.value.code == "runtime-unsupported"
    assert store.runtime_supported(key) is False


def test_the_runtime_overlay_ignores_hand_edited_unwired_fields():
    """표를 손으로 고쳐 적용 검사를 우회해도, 런타임은 배선된 칸만 받는다."""
    body = _tybot(summary_engine="internal", evidence_policy="vip_access")
    got = bot_profile.validate(store.effective_raw("tybot", body))
    assert got.summary_engine == "internal"
    assert got.evidence_policy == "requester_acl"


# --- 런타임 로드 ---------------------------------------------------------------


def _load(read, key="tybot"):
    recorded = []
    loaded = store.load(key, read=read, record=lambda k, v: recorded.append((k, v)))
    return loaded, recorded


def test_no_rollout_loads_the_builtin_profile():
    loaded, recorded = _load(lambda key: (0, None))
    assert loaded.revision == 0 and loaded.ok
    assert loaded.profile == bot_profile.builtin("tybot")
    assert recorded and recorded[0][0] == "tybot"


def test_an_applied_revision_reaches_the_runtime():
    loaded, _ = _load(lambda key: (3, _tybot(summary_engine="internal")))
    assert loaded.revision == 3 and loaded.ok
    assert loaded.profile.summary_engine == "internal"
    assert store.loaded("tybot").summary_engine == "internal"
    store.clear_loaded()
    assert store.loaded("tybot") == bot_profile.builtin("tybot")


@pytest.mark.parametrize(
    ("error", "ok", "code"),
    [
        (store.StoreUnavailable(store.DB_UNAVAILABLE), False, "db_unavailable"),
        (store.StoreUnavailable(store.TABLE_MISSING), True, ""),
        (store.StoreUnavailable(store.DB_UNCONFIGURED), True, ""),
        (BotProfileError("revision-missing", "4"), False, "revision-missing"),
    ],
)
def test_a_failed_load_falls_back_and_says_so(error, ok, code):
    def read(_key):
        raise error

    loaded, recorded = _load(read)
    assert loaded.profile == bot_profile.builtin("tybot")
    assert (loaded.ok, loaded.error) == (ok, code)
    assert recorded[0][1].error == code
    store.clear_loaded()


def test_an_unfit_stored_revision_falls_back_to_builtin():
    loaded, _ = _load(lambda key: (2, _tybot(evidence_policy="vip_access")))
    assert (loaded.ok, loaded.error, loaded.revision) == (False, "runtime-field-fixed", 0)
    assert loaded.profile.evidence_policy == "requester_acl"
    store.clear_loaded()


def test_a_failing_record_does_not_stop_the_bot():
    def boom(_k, _v):
        raise RuntimeError("db down")

    loaded = store.load("tybot", read=lambda key: (0, None), record=boom)
    assert loaded.ok
    store.clear_loaded()


def test_load_errors_fit_the_runtime_table_check():
    """`bot_profile_runtime.load_error` CHECK 를 넘는 값을 쓰면 기록이 통째로 실패한다."""
    pattern = re.compile(r"^[a-z0-9_-]{0,64}$")
    for code in (*store.ERROR_CODES, store.DB_UNAVAILABLE, store.TABLE_MISSING):
        assert pattern.fullmatch(code), code


# --- 카탈로그 ------------------------------------------------------------------


def test_the_catalog_lists_every_allowed_value():
    cat = store.catalog(frozenset({"m1", "m2"}))
    assert cat["models"] == ["m1", "m2"]
    assert set(cat["capabilities"]) == bot_profile.CAPABILITIES
    assert set(cat["prompt_sets"]) == bot_profile.PROMPT_SETS
    assert set(cat["hooks"]) == bot_profile.HOOKS
    assert cat["runtime_mutable"] == ["summary_engine", "models.summary"]
    assert {"runtime-field-fixed", "runtime-unsupported"} <= set(cat["error_codes"])


def test_the_catalog_error_codes_cover_every_validator_code():
    source = (ROOT / "src/tybot/bot_profile.py").read_text(encoding="utf-8")
    store_src = (ROOT / "src/tybot/bot_profile_store.py").read_text(encoding="utf-8")
    raised = set(re.findall(r'BotProfileError\(\s*"([a-z-]+)"', source + store_src))
    assert raised <= store.ERROR_CODES, raised - store.ERROR_CODES


# --- 스키마 ---------------------------------------------------------------------


def test_the_schema_is_applied_and_the_ledgers_are_insert_only():
    sql = (ROOT / "deploy/sql/bot_profile_schema.sql").read_text(encoding="utf-8")
    apply = (ROOT / "deploy/apply-schema.sh").read_text(encoding="utf-8")
    assert "bot_profile_schema.sql" in apply
    assert "GRANT SELECT, INSERT ON TABLE bot_profile_revision TO tyslackai" in sql
    assert "GRANT SELECT, INSERT ON TABLE bot_profile_rollout_audit TO tyslackai" in sql
    assert not re.search(r"INSERT INTO bot_profile", sql), "행을 미리 넣지 않는다"


# --- 콘솔 API ------------------------------------------------------------------

NOW = dt.datetime(2026, 12, 8, 9, 0, tzinfo=dt.UTC)


def _state(*, active=0, loaded=0, latest=0):
    row: dict = {}
    if latest:
        row["latest"] = {"revision": latest, "body": _tybot(), "created_by": "a", "created_at": NOW}
    if active:
        row["rollout"] = {
            "active_revision": active,
            "version": 2,
            "updated_by": "a",
            "updated_at": NOW,
        }
    row["runtime"] = {
        "loaded_revision": loaded,
        "load_ok": True,
        "load_error": "",
        "loaded_at": NOW,
    }
    return {"tybot": row}


def _revs(n):
    return [
        {
            "revision": i,
            "body": _tybot(summary_engine="internal"),
            "created_by": "a@x",
            "reason": "r",
            "created_at": NOW,
        }
        for i in range(n, 0, -1)
    ]


def _routes(**deps):
    from tybot.console import app as console_app
    from tybot.console import bot_profile_routes as routes

    audited: list[dict] = []
    router = routes.build_router(
        current_user=console_app.current_user,
        require_admin=console_app._require_admin,
        check_write_request=console_app._check_write_request,
        audit_event=lambda **kw: audited.append(kw),
        state=deps.pop("state", lambda: _state()),
        revisions=deps.pop("revisions", lambda key, limit=50: []),
        rollout_history=deps.pop("rollout_history", lambda key, limit=50: []),
        models=frozenset(_models()),
        **deps,
    )
    endpoints = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}
    return endpoints, audited


def _models():
    from tybot.gateway.router import DEFAULT_REGISTRY

    return set(DEFAULT_REGISTRY)


def _user(*, role="admin", all_workspaces=True):
    from tybot.console.auth import ConsoleUser

    return ConsoleUser(
        email="owner@taeyoung.com",
        name="운영자",
        role=role,
        workspaces=frozenset({"tyit"}),
        all_workspaces=all_workspaces,
    )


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


def test_the_list_shows_builtins_even_with_no_rows():
    endpoints, _ = _routes(state=lambda: {})
    got = endpoints[("GET", "/api/bot-profiles")](user=_user())["profiles"]
    keys = {r["key"]: r for r in got}
    assert set(keys) == {"tybot", "vipbot"}
    assert keys["tybot"]["builtin"] is True
    assert keys["tybot"]["profile"]["summary_engine"] == "internal"  # B-106 P0-1
    assert keys["tybot"]["warnings"] == []
    # 바꾼 적 없는 봇은 기다릴 재시작이 없다 — 기본 profile 로 돈다.
    # 런타임이 실제로 읽었는지는 `load.ok` 가 따로 말한다(기록 없음 = None).
    assert keys["tybot"]["rollout"]["state"] == "active"
    assert keys["tybot"]["load"]["ok"] is None


def test_a_new_bot_without_a_code_default_is_never_called_builtin():
    from tybot.console import bot_profile_routes as routes

    row = routes.record(
        "legal",
        {"latest": {"revision": 1, "body": {"key": "legal"}}},
        bodies={},
    )
    assert row["builtin"] is False and row["revision"] == 0
    assert row["profile"] == {"key": "legal"}
    assert row["rollout"]["state"] == "draft"


def test_a_rollout_without_a_runtime_record_waits_for_restart():
    from tybot.console import bot_profile_routes as routes

    row = routes.record("tybot", {"rollout": {"active_revision": 2}}, bodies={})
    assert row["rollout"]["state"] == "pending_restart"


def test_a_table_missing_store_still_renders_the_builtins():
    def missing():
        raise store.StoreUnavailable(store.TABLE_MISSING)

    endpoints, _ = _routes(state=missing)
    assert len(endpoints[("GET", "/api/bot-profiles")](user=_user())["profiles"]) == 2


def test_applied_but_not_restarted_is_pending_restart():
    endpoints, _ = _routes(
        state=lambda: _state(active=3, loaded=0, latest=3), revisions=lambda k, limit=50: _revs(3)
    )
    row = endpoints[("GET", "/api/bot-profiles/{key}")](key="tybot", user=_user())
    assert row["revision"] == 3 and row["builtin"] is False
    assert row["profile"]["summary_engine"] == "internal"
    assert row["rollout"]["state"] == "pending_restart"
    assert "draft" not in row


def test_loaded_revision_matching_the_rollout_is_active_and_newer_is_a_draft():
    endpoints, _ = _routes(
        state=lambda: _state(active=2, loaded=2, latest=3), revisions=lambda k, limit=50: _revs(3)
    )
    row = endpoints[("GET", "/api/bot-profiles/{key}")](key="tybot", user=_user())
    assert row["rollout"]["state"] == "active"
    assert row["draft"]["revision"] == 3


def test_validate_separates_saveable_from_rollable():
    endpoints, _ = _routes()
    from tybot.console.bot_profile_routes import ValidateBody

    validate = endpoints[("POST", "/api/bot-profiles/validate")]
    assert validate(body=ValidateBody(profile=_tybot(summary_engine="internal")), user=_user()) == {
        "ok": True,
        "runtime": {"ok": True, "code": "", "detail": ""},
    }
    got = validate(body=ValidateBody(profile=_tybot(evidence_policy="vip_access")), user=_user())
    assert got["ok"] and got["runtime"]["code"] == "runtime-field-fixed"
    got = validate(body=ValidateBody(profile=_tybot(token="xoxb-1")), user=_user())
    assert got == {"ok": False, "code": "independent-runtime-denied", "detail": "profile: token"}


def test_writes_need_an_all_workspace_admin_and_csrf():
    from tybot.console.bot_profile_routes import ActiveBody, DraftBody

    endpoints, _ = _routes(
        save_draft=lambda *a, **k: pytest.fail("must not save"),
        set_active=lambda *a, **k: pytest.fail("must not set"),
    )
    draft = DraftBody(profile=_tybot(), expectedRevision=0, reason="r")
    active = ActiveBody(revision=1, expectedActive=0, reason="r")
    put = endpoints[("PUT", "/api/bot-profiles/{key}/draft")]
    roll = endpoints[("POST", "/api/bot-profiles/{key}/rollout")]
    for user in (_user(role="developer"), _user(all_workspaces=False)):
        with pytest.raises(HTTPException) as caught:
            put(key="tybot", body=draft, request=_request(), user=user)
        assert caught.value.status_code == 403
        with pytest.raises(HTTPException) as caught:
            roll(key="tybot", body=active, request=_request(), user=user)
        assert caught.value.status_code == 403
    with pytest.raises(HTTPException) as caught:
        put(key="tybot", body=draft, request=_request(csrf=""), user=_user())
    assert caught.value.status_code == 403


def test_vip_budget_console_write_requires_admin_and_updates_revision(monkeypatch):
    from decimal import Decimal

    from tybot import vip_budget_policy
    from tybot.console.bot_profile_routes import VipBudgetBody

    saved = []
    monkeypatch.setattr(vip_budget_policy, "read", lambda: {
        "daily_limit_usd": Decimal("20.00"), "revision": 2, "updated_at": NOW,
    })
    monkeypatch.setattr(vip_budget_policy, "save", lambda **kw: (
        saved.append(kw) or {"daily_limit_usd": kw["limit"], "revision": 3}
    ))
    endpoints, _ = _routes()
    path = "/api/bot-profiles/vipbot/daily-budget"
    assert endpoints[("GET", path)](user=_user())["dailyLimitUsd"] == 20
    body = VipBudgetBody(dailyLimitUsd=Decimal("25.00"), expectedRevision=2, reason="승인")
    for user in (_user(role="developer"), _user(all_workspaces=False)):
        with pytest.raises(HTTPException) as caught:
            endpoints[("PUT", path)](body=body, request=_request(), user=user)
        assert caught.value.status_code == 403
    with pytest.raises(HTTPException) as caught:
        endpoints[("PUT", path)](body=body, request=_request(csrf=""), user=_user())
    assert caught.value.status_code == 403
    assert saved == []
    result = endpoints[("PUT", path)](body=body, request=_request(), user=_user())
    assert result["revision"] == 3
    assert saved[0]["expected_revision"] == 2


def test_refusals_are_code_and_blockers():
    from tybot.console.bot_profile_routes import ActiveBody

    def refuse(*_a, **_k):
        raise BotProfileError("runtime-field-fixed", "evidence_policy")

    def conflict(*_a, **_k):
        raise store.StoreConflict("먼저 저장됨")

    for fake, status, code in (
        (refuse, 422, "runtime-field-fixed"),
        (conflict, 409, "profile-conflict"),
    ):
        endpoints, audited = _routes(set_active=fake)
        with pytest.raises(HTTPException) as caught:
            endpoints[("POST", "/api/bot-profiles/{key}/rollout")](
                key="tybot",
                body=ActiveBody(revision=1, expectedActive=0, reason="r"),
                request=_request(),
                user=_user(),
            )
        assert caught.value.status_code == status
        assert caught.value.detail["code"] == code
        assert isinstance(caught.value.detail["blockers"], list)
        assert audited == []


def test_a_rollout_is_audited_and_says_a_restart_is_needed():
    from tybot.console.bot_profile_routes import ActiveBody

    calls = []

    def set_active(key, **kw):
        calls.append((key, kw))
        return {"active_revision": kw["revision"], "version": 3}

    endpoints, audited = _routes(set_active=set_active)
    got = endpoints[("POST", "/api/bot-profiles/{key}/rollback")](
        key="tybot",
        body=ActiveBody(revision=0, expectedActive=3, reason="되돌림"),
        request=_request(),
        user=_user(),
    )
    assert calls[0][1]["action"] == "rollback" and calls[0][1]["actor"] == "owner@taeyoung.com"
    assert got["revision"] == 0 and "재시작" in got["restartNote"]
    assert audited[0]["action"] == "profile_rollback"
    assert audited[0]["metadata"] == {"fromRevision": 3, "toRevision": 0}


def test_the_draft_body_refuses_an_actor_field():
    from pydantic import ValidationError

    from tybot.console.bot_profile_routes import DraftBody

    with pytest.raises(ValidationError):
        DraftBody(profile=_tybot(), expectedRevision=0, reason="r", actor="someone")


# --- 폐기 가능한 전용 DB --------------------------------------------------------

_DSN = os.getenv("TEST_DATABASE_URL") or os.getenv("TYBOT_SCHEMA_TEST_DSN")


@pytest.mark.skipif(not _DSN, reason="전용 시험 DB 가 없다")
def test_on_a_disposable_database_profiles_round_trip():
    """**폐기 가능한 전용 DB 에서만** 돈다. 운영 DB 는 쓰지 않는다."""
    import psycopg

    sql = (ROOT / "deploy/sql/bot_profile_schema.sql").read_text(encoding="utf-8")
    schema = "b105_bot_profile_test"
    actor = "owner@taeyoung.com"
    with psycopg.connect(_DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        conn.execute(f"CREATE SCHEMA {schema}")
        try:
            conn.execute(f"SET search_path TO {schema}")
            with pytest.raises(store.StoreUnavailable) as caught:
                store.state(conn=conn)
            assert caught.value.reason == store.TABLE_MISSING
            conn.execute(sql)
            assert store.state(conn=conn) == {}  # 행을 미리 넣지 않는다

            rev = store.save_draft(
                _tybot(summary_engine="internal"),
                key="tybot", actor=actor, reason="절체", expected_latest=0, conn=conn,
            )
            assert rev == 1
            with pytest.raises(store.StoreConflict):
                store.save_draft(
                    _tybot(), key="tybot", actor=actor, reason="r", expected_latest=0, conn=conn
                )
            bad = store.save_draft(
                _tybot(evidence_policy="vip_access"),
                key="tybot", actor=actor, reason="r", expected_latest=1, conn=conn,
            )
            with pytest.raises(BotProfileError) as caught:
                store.set_active(
                    "tybot", revision=bad, action="rollout", actor=actor, reason="r",
                    expected_active=0, conn=conn,
                )
            assert caught.value.code == "runtime-field-fixed"

            store.set_active(
                "tybot", revision=1, action="rollout", actor=actor, reason="절체",
                expected_active=0, conn=conn,
            )
            with pytest.raises(store.StoreConflict):
                store.set_active(
                    "tybot", revision=1, action="rollout", actor=actor, reason="r",
                    expected_active=0, conn=conn,
                )
            assert store._read_active("tybot", conn=conn)[0] == 1

            loaded = store.load(
                "tybot",
                read=lambda key: store._read_active(key, conn=conn),
                record=lambda key, value: store.record_runtime(key, value, conn=conn),
            )
            assert loaded.profile.summary_engine == "internal"
            st = store.state(conn=conn)["tybot"]
            assert st["runtime"]["loaded_revision"] == 1 and st["runtime"]["load_ok"]
            assert st["latest"]["revision"] == 2

            store.set_active(
                "tybot", revision=0, action="rollback", actor=actor, reason="되돌림",
                expected_active=1, conn=conn,
            )
            assert store._read_active("tybot", conn=conn) == (0, None)
            assert [r["action"] for r in store.rollout_history("tybot", conn=conn)] == [
                "rollback", "rollout",
            ]
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "INSERT INTO bot_profile_revision (bot_key, revision, body, created_by, reason)"
                    " VALUES ('tybot', 9, '{\"key\": \"vipbot\"}', 'a', 'r')"
                )
        finally:
            store.clear_loaded()
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
# --- B-106 P0-1: 옛 specialist 판은 조용히 덮지 않는다 · 멱등 이관 CLI ---------------


def test_an_explicit_specialist_rollout_is_honoured_but_flagged():
    """DB 에 사람이 적용한 `specialist` 판은 그대로 읽고 `legacy_specialist_rollout` 으로 남긴다."""
    loaded, recorded = _load(lambda key: (4, _tybot(summary_engine="specialist")))

    assert loaded.profile.summary_engine == "specialist"
    assert loaded.ok and loaded.error == ""
    assert loaded.warning == store.LEGACY_SPECIALIST_ROLLOUT
    assert recorded[0][1].status_code == store.LEGACY_SPECIALIST_ROLLOUT
    # 런타임 표 CHECK(고정 낱말)를 넘지 않는다.
    assert re.fullmatch(r"[a-z0-9_-]{0,64}", recorded[0][1].status_code)


def _without_engine() -> dict:
    return {k: v for k, v in _tybot().items() if k != "summary_engine"}


@pytest.mark.parametrize(
    "read",
    [
        lambda key: (0, None),
        lambda key: (2, _tybot(summary_engine="internal")),
        # 옛 판에 칸이 없으면 기본(internal)이다 — 옛 「기본 = specialist」 로 돌아가지 않는다.
        lambda key: (2, _without_engine()),
    ],
)
def test_no_warning_unless_a_specialist_revision_is_applied(read):
    loaded, _ = _load(read)
    assert loaded.profile.summary_engine == "internal"
    assert loaded.warning == "" and loaded.status_code == ""


def test_current_prefers_what_this_process_loaded():
    """콘솔·배치는 DB 를 보고, 봇 프로세스는 기동 때 읽은 것을 본다."""
    store.clear_loaded()
    try:
        seen = store.current("tybot", read=lambda key: (3, _tybot(summary_engine="specialist")))
        assert seen.warning == store.LEGACY_SPECIALIST_ROLLOUT
        _load(lambda key: (0, None))
        assert store.current("tybot", read=lambda key: 1 / 0).profile.summary_engine == "internal"
    finally:
        store.clear_loaded()


def test_the_console_shows_a_legacy_specialist_rollout():
    state = _state(active=2, loaded=2, latest=2)
    state["tybot"]["runtime"]["load_error"] = store.LEGACY_SPECIALIST_ROLLOUT
    revs = [
        {
            "revision": 2,
            "body": _tybot(summary_engine="specialist"),
            "created_by": "a@x",
            "reason": "r",
            "created_at": NOW,
        }
    ]
    endpoints, _ = _routes(state=lambda: state, revisions=lambda key, limit=50: revs)
    listed = endpoints[("GET", "/api/bot-profiles")](user=_user())["profiles"]
    got = {r["key"]: r for r in listed}

    assert got["tybot"]["warnings"] == [store.LEGACY_SPECIALIST_ROLLOUT]
    # 경고는 실패가 아니다 — error 가 아니라 warning 에 싣는다.
    assert got["tybot"]["load"]["error"] == ""
    assert got["tybot"]["load"]["warning"] == store.LEGACY_SPECIALIST_ROLLOUT
    assert got["vipbot"]["warnings"] == []
    assert store.LEGACY_SPECIALIST_ROLLOUT in store.catalog(frozenset(_models()))["warning_codes"]


class _Result:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class _FakeDB:
    """`migrate_internal` 이 쓰는 쿼리만 아는 가짜 DB. 표 셋을 dict·list 로 들고 있다."""

    def __init__(self, revisions: dict, rollouts: dict):
        self.revisions = {k: dict(v) for k, v in revisions.items()}  # (key, rev) -> body
        self.rollouts = dict(rollouts)  # key -> active
        self.audit: list[tuple] = []
        self.writes = 0

    def transaction(self):
        import contextlib

        return contextlib.nullcontext()

    def execute(self, sql: str, params=()):
        text = " ".join(sql.split())
        if "pg_advisory_xact_lock" in text:
            return _Result()
        if text.startswith("SELECT active_revision, version"):
            key = params[0]
            if key not in self.rollouts:
                return _Result()
            return _Result(
                {
                    "active_revision": self.rollouts[key],
                    "version": 1,
                    "updated_by": "a",
                    "updated_at": NOW,
                }
            )
        if text.startswith("SELECT body FROM bot_profile_revision"):
            body = self.revisions.get((params[0], int(params[1])))
            return _Result({"body": body} if body is not None else None)
        if text.startswith("SELECT coalesce(max(revision), 0)"):
            revs = [r for (k, r) in self.revisions if k == params[0]]
            return _Result({"n": max(revs, default=0)})
        if text.startswith("INSERT INTO bot_profile_revision"):
            key, rev, body = params[0], params[1], params[2]
            self.revisions[(key, rev)] = dict(getattr(body, "obj", body))
            self.writes += 1
            return _Result()
        if text.startswith("UPDATE bot_profile_rollout"):
            target, actor, key = params
            self.rollouts[key] = target
            self.writes += 1
            return _Result(
                {"active_revision": target, "version": 2, "updated_by": actor, "updated_at": NOW}
            )
        if text.startswith("INSERT INTO bot_profile_rollout_audit"):
            self.audit.append(params)
            self.writes += 1
            return _Result()
        raise AssertionError(f"모르는 쿼리: {text[:80]}")


def _legacy_db() -> _FakeDB:
    vip = copy.deepcopy(bot_profile.VIPBOT)
    vip["summary_engine"] = "specialist"
    return _FakeDB(
        {
            ("tybot", 1): _tybot(summary_engine="specialist", models__summary="claude-opus-5-5"),
            ("vipbot", 1): vip,
            ("vipbot", 2): {**vip, "display_name": "VIP 초안"},  # 적용 안 된 초안
        },
        {"tybot": 1, "vipbot": 1},
    )


def test_migrate_internal_is_a_dry_run_by_default():
    db = _legacy_db()

    steps = store.migrate_internal(conn=db)

    assert [(s.key, s.action, s.active_revision, s.new_revision) for s in steps] == [
        ("tybot", "migrate", 1, 2),
        ("vipbot", "migrate", 1, 3),
    ]
    assert db.writes == 0


def test_migrate_internal_appends_a_new_internal_revision_and_is_idempotent():
    db = _legacy_db()

    steps = store.migrate_internal(apply=True, conn=db)

    assert [(s.key, s.action, s.new_revision) for s in steps] == [
        ("tybot", "migrated", 2),
        ("vipbot", "migrated", 3),
    ]
    # 옛 판은 그대로 남는다(append-only) — 되돌리기는 콘솔에서 옛 판으로 rollback.
    assert db.revisions[("tybot", 1)]["summary_engine"] == "specialist"
    new = db.revisions[("tybot", 2)]
    assert new["summary_engine"] == "internal"
    assert new["models"]["summary"] == "claude-opus-5-5", "summary_engine 말고는 바꾸지 않는다"
    assert db.rollouts == {"tybot": 2, "vipbot": 3}
    # 감사: (bot_key, action, from, to, actor, reason)
    assert [a[:5] for a in db.audit] == [
        ("tybot", "rollout", 1, 2, store.MIGRATE_ACTOR),
        ("vipbot", "rollout", 1, 3, store.MIGRATE_ACTOR),
    ]
    assert all("B-106" in a[5] for a in db.audit)
    loaded, _ = _load(lambda key: (2, db.revisions[("tybot", 2)]))
    assert loaded.warning == ""

    writes = db.writes
    again = store.migrate_internal(apply=True, conn=db)
    assert [s.action for s in again] == ["internal", "internal"]
    assert db.writes == writes, "두 번째 실행은 아무것도 쓰지 않는다"


def test_migrate_internal_does_nothing_on_a_default_server():
    db = _FakeDB({}, {})

    steps = store.migrate_internal(apply=True, conn=db)

    assert [s.action for s in steps] == ["none", "none"]
    assert db.writes == 0


def test_the_migrate_cli_is_a_dry_run_without_apply(monkeypatch, capsys):
    import json

    seen = {}

    def fake(**kw):
        seen.update(kw)
        return [store.MigrationStep("tybot", "migrate", 1, 2)]

    monkeypatch.setattr(store, "migrate_internal", fake)
    monkeypatch.setattr("tybot.envfile.load_env_file", lambda: "")

    assert store._main(["--migrate-internal"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[0])
    assert seen["apply"] is False and out["apply"] is False
    assert out["steps"][0]["action"] == "migrate"
    assert store._main([]) == 2, "옵션 없이 부르면 아무것도 하지 않는다"


@pytest.mark.skipif(not _DSN, reason="전용 시험 DB 가 없다")
def test_on_a_disposable_database_migrate_internal_round_trips():
    """**폐기 가능한 전용 DB 에서만** 돈다. 운영 DB 는 쓰지 않는다."""
    import psycopg

    sql = (ROOT / "deploy/sql/bot_profile_schema.sql").read_text(encoding="utf-8")
    schema = "b106_migrate_internal_test"
    with psycopg.connect(_DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        conn.execute(f"CREATE SCHEMA {schema}")
        try:
            conn.execute(f"SET search_path TO {schema}")
            conn.execute(sql)
            rev = store.save_draft(
                _tybot(summary_engine="specialist"),
                key="tybot",
                actor="a",
                reason="옛 판",
                expected_latest=0,
                conn=conn,
            )
            store.set_active(
                "tybot",
                revision=rev,
                action="rollout",
                actor="a",
                reason="옛 판",
                expected_active=0,
                conn=conn,
            )
            assert [s.action for s in store.migrate_internal(conn=conn)] == ["migrate", "none"]
            steps = store.migrate_internal(apply=True, conn=conn)
            assert [(s.action, s.new_revision) for s in steps] == [("migrated", 2), ("none", 0)]
            assert store._read_active("tybot", conn=conn)[1]["summary_engine"] == "internal"
            assert [s.action for s in store.migrate_internal(apply=True, conn=conn)] == [
                "internal",
                "none",
            ]
        finally:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
