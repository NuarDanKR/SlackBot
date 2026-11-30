"""B-101 Vision 카탈로그 재검증 — **서버가 막는가**를 건다. 화면을 믿지 않는다."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tybot.archive.image_description_store import ImageDescriptionStore
from tybot.archive.image_model_catalog import FreeQuotaState
from tybot.console import app as console_app
from tybot.console import image_catalog_reverify as rv
from tybot.console.auth import ConsoleUser

NOW = datetime(2026, 11, 27, 2, 30, tzinfo=UTC)
OLD = datetime(2026, 11, 23, 23, 31, tzinfo=UTC)
REV = "google-vision-unlimited-owner-approved-2026-11-24"


def _row(**over) -> dict:
    base = {
        "provider": "google",
        "model": "gemini-3.1-flash-lite",
        "supports_vision": True,
        "zero_cost_verified": False,
        "verified_at": OLD,
        "verification_revision": REV,
        "max_sensitivity": "internal",
        "allowed_regions": ["global"],
        "credential_ready": True,
        "quota_state": "unknown",
        "quota_remaining": None,
        "quota_resets_at": None,
        "updated_by": "runtime-cost-guard",
        "updated_at": OLD,
    }
    return base | over


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._one = None
        self._all: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.sql.append(sql)
        if "FROM archiver_image_model_catalog" in sql:
            self._one = self.conn.catalog
        elif "FROM archiver_image_description_job" in sql:
            self._all = self.conn.jobs
        elif "FROM archiver_image_description_policy" in sql:
            self._all = self.conn.policies

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._all)


class _Conn:
    def __init__(self, catalog=None, jobs=(), policies=()):
        self.catalog = catalog
        self.jobs = list(jobs)
        self.policies = list(policies)
        self.sql: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cursor(self)


@pytest.fixture
def saved(monkeypatch):
    calls: list[dict] = []

    def save_catalog(self, entry, *, expected_revision, actor):
        calls.append({"entry": entry, "expected": expected_revision, "actor": actor})

    monkeypatch.setattr(ImageDescriptionStore, "save_catalog", save_catalog)
    return calls


def _req(**over) -> rv.ReverifyRequest:
    base = {
        "provider": "google",
        "model": "gemini-3.1-flash-lite",
        "expected_revision": REV,
        "quota_state": "unlimited",
        "quota_remaining": None,
        "confirm_no_charge": True,
        "reason": "11-24 타임아웃 오판 — Google 콘솔 과금 0 확인",
        "actor": "owner@taeyoung.com",
    }
    return rv.ReverifyRequest(**(base | over))


# --- 재검증 경계 -----------------------------------------------------------------


def test_reverify_turns_the_free_claim_back_on_with_a_fresh_verification(saved):
    conn = _Conn(_row())
    said = rv.reverify(_req(), now=NOW, connect=lambda: conn)

    (call,) = saved
    entry = call["entry"]
    assert call["expected"] == REV and call["actor"] == "owner@taeyoung.com"
    assert entry.zero_cost_verified is True
    assert entry.verified_at == NOW  # 옛 검증 시각을 두면 TTL 로 다시 막힌다
    assert entry.verification_revision == "console-reverified-20261127T023000Z"
    assert entry.quota_state is FreeQuotaState.UNLIMITED and entry.quota_remaining is None
    # 다른 칸은 그대로다.
    assert entry.supports_vision and entry.credential_ready
    assert entry.allowed_regions == frozenset({"global"})
    meta = said.audit["metadata"]
    assert said.audit["action"] == "image_model_catalog_reverify"
    assert said.audit["target_id"] == "google/gemini-3.1-flash-lite"
    assert meta["previous_updated_by"] == "runtime-cost-guard"
    assert meta["previous_revision"] == REV and meta["reason"].startswith("11-24")


def test_available_quota_needs_a_positive_remaining(saved):
    conn = _Conn(_row())
    with pytest.raises(rv.CatalogReverifyError) as exc:
        rv.reverify(_req(quota_state="available"), now=NOW, connect=lambda: conn)
    assert exc.value.code == "quota_remaining_invalid"
    rv.reverify(_req(quota_state="available", quota_remaining=1000), now=NOW, connect=lambda: conn)
    assert saved[-1]["entry"].quota_remaining == 1000


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"confirm_no_charge": False}, "confirmation_required"),
        ({"reason": "   "}, "reason_required"),
        ({"quota_state": "unknown"}, "quota_state_invalid"),
        ({"quota_state": "exhausted"}, "quota_state_invalid"),
        ({"quota_remaining": 5}, "quota_remaining_invalid"),
        ({"model": "bad model; drop"}, "invalid_request"),
    ],
)
def test_bad_requests_are_refused_before_touching_the_database(saved, over, code):
    conn = _Conn(_row())
    with pytest.raises(rv.CatalogReverifyError) as exc:
        rv.reverify(_req(**over), now=NOW, connect=lambda: conn)
    assert exc.value.code == code
    assert saved == [] and conn.sql == []


def test_a_stale_revision_is_a_conflict(saved):
    conn = _Conn(_row(verification_revision="someone-else"))
    with pytest.raises(rv.CatalogReverifyError) as exc:
        rv.reverify(_req(), now=NOW, connect=lambda: conn)
    assert exc.value.code == "catalog_conflict"
    assert saved == []


def test_a_model_that_still_cannot_run_is_not_turned_on(saved):
    """다시 켜도 안 도는 모델을 켜면 운영자는 켰다고 믿는다."""
    conn = _Conn(_row(credential_ready=False, supports_vision=False))
    with pytest.raises(rv.CatalogReverifyError) as exc:
        rv.reverify(_req(), now=NOW, connect=lambda: conn)
    assert exc.value.code == "reverify_blocked"
    assert set(exc.value.blockers) == {"credential_not_ready", "vision_not_verified"}
    assert saved == []


def test_missing_model_and_database_errors_become_fixed_codes(saved):
    with pytest.raises(rv.CatalogReverifyError) as exc:
        rv.reverify(_req(), now=NOW, connect=lambda: _Conn(None))
    assert exc.value.code == "catalog_not_found"

    def broken():
        raise RuntimeError("password=secret host=db")

    with pytest.raises(rv.CatalogReverifyError) as exc:
        rv.reverify(_req(), now=NOW, connect=broken)
    assert exc.value.code == "catalog_unavailable"
    assert "secret" not in str(exc.value)


# --- 조회 ------------------------------------------------------------------------


def test_inspect_shows_who_turned_it_off_and_which_workspaces_will_resume():
    conn = _Conn(
        _row(),
        jobs=[
            {
                "created_at": OLD,
                "workspace": "tyit",
                "error_code": "model_timeout,cost_unverified",
                "actual_usd": None,
            },
        ],
        policies=[
            {
                "workspace": "",
                "enabled": True,
                "config": {"provider": "google", "model": "gemini-3.1-flash-lite"},
            },
            {"workspace": "tyit", "enabled": True, "config": {}},
            {"workspace": "tec", "enabled": False, "config": {}},
            {"workspace": "invest", "enabled": True, "config": {"model": "other"}},
        ],
    )
    got = rv.inspect("google", "gemini-3.1-flash-lite", connect=lambda: conn)
    assert got["disabledByGuard"] is True and got["zeroCostVerified"] is False
    assert got["costJobs"][0]["errorCode"] == "model_timeout,cost_unverified"
    assert got["chargeSeen"] is False
    assert got["affectedWorkspaces"] == [
        {"workspace": "tec", "enabled": False},
        {"workspace": "tyit", "enabled": True},
    ]
    assert not any("INSERT" in sql or "UPDATE" in sql for sql in conn.sql)


def test_inspect_flags_a_real_charge():
    conn = _Conn(
        _row(),
        jobs=[
            {
                "created_at": OLD,
                "workspace": "tyit",
                "error_code": "unexpected_charge",
                "actual_usd": "0.0012",
            }
        ],
    )
    assert rv.inspect("google", "gemini-3.1-flash-lite", connect=lambda: conn)["chargeSeen"]


# --- 라우트 ----------------------------------------------------------------------


def _user(*, role="admin", all_workspaces=True) -> ConsoleUser:
    return ConsoleUser(
        email="owner@taeyoung.com",
        name="운영자",
        role=role,
        workspaces=frozenset({"tyit"}),
        all_workspaces=all_workspaces,
    )


def _request(*, csrf="1") -> Request:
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


def _routes(conn, audits):
    router = rv.build_router(
        current_user=console_app.current_user,
        require_admin=console_app._require_admin,
        check_write_request=console_app._check_write_request,
        audit_event=lambda **kw: audits.append(kw),
        now=lambda: NOW,
        connect=lambda: conn,
    )
    return {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}


def _body(**over) -> rv.ReverifyBody:
    base = {
        "provider": "google",
        "model": "gemini-3.1-flash-lite",
        "expectedRevision": REV,
        "quotaState": "unlimited",
        "confirmNoCharge": True,
        "reason": "과금 0 확인",
    }
    return rv.ReverifyBody(**(base | over))


def test_the_route_is_registered_on_the_console_app():
    pairs = set()
    for route in console_app.app.routes:
        # 최신 FastAPI 는 include_router 를 `_IncludedRouter` 로 감싼다.
        inner = getattr(route, "original_router", None)
        for r in inner.routes if inner is not None else (route,):
            pairs |= {(m, getattr(r, "path", "")) for m in getattr(r, "methods", ()) or ()}
    assert ("GET", rv.PATH) in pairs and ("POST", rv.PATH) in pairs


def test_route_saves_and_audits_with_the_logged_in_actor(saved):
    audits: list[dict] = []
    post = _routes(_Conn(_row()), audits)[("POST", rv.PATH)]
    got = post(body=_body(), request=_request(), user=_user())
    assert got["revision"] == "console-reverified-20261127T023000Z"
    assert got["previousUpdatedBy"] == "runtime-cost-guard" and got["audited"] is True
    assert audits[0]["actor"] == "owner@taeyoung.com"
    assert saved[0]["actor"] == "owner@taeyoung.com"


@pytest.mark.parametrize(
    ("user", "csrf", "status"),
    [
        (_user(all_workspaces=False), "1", 403),  # 전역 카탈로그 — 일부만 보는 관리자 거절
        (_user(role="viewer"), "1", 403),
        (_user(), "", 403),  # CSRF
    ],
)
def test_route_refuses_without_global_admin_or_csrf(saved, user, csrf, status):
    post = _routes(_Conn(_row()), [])[("POST", rv.PATH)]
    with pytest.raises(HTTPException) as exc:
        post(body=_body(), request=_request(csrf=csrf), user=user)
    assert exc.value.status_code == status
    assert saved == []


def test_route_maps_conflict_and_missing_confirmation(saved):
    post = _routes(_Conn(_row(verification_revision="x")), [])[("POST", rv.PATH)]
    with pytest.raises(HTTPException) as exc:
        post(body=_body(), request=_request(), user=_user())
    assert exc.value.status_code == 409
    post = _routes(_Conn(_row()), [])[("POST", rv.PATH)]
    with pytest.raises(HTTPException) as exc:
        post(body=_body(confirmNoCharge=False), request=_request(), user=_user())
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "confirmation_required"


def test_body_refuses_an_actor_field():
    with pytest.raises(ValueError):
        _body(actor="someone@else")


def test_get_route_is_admin_and_global_only():
    get = _routes(_Conn(_row()), [])[("GET", rv.PATH)]
    with pytest.raises(HTTPException) as exc:
        get(provider="google", model="gemini-3.1-flash-lite", user=_user(all_workspaces=False))
    assert exc.value.status_code == 403
    got = get(provider="google", model="gemini-3.1-flash-lite", user=_user())
    assert got["disabledByGuard"] is True


# --- 검증 유효기간 (B-101 후속, 2026-11-30) -----------------------------------------

GLOBAL_REV = "3885664cfeecce8fcf243d299f658b84"
GLOBAL_CONFIG = {
    "provider": "google",
    "model": "gemini-3.1-flash-lite",
    "region": "global",
    "sensitivity": "internal",
    "catalog_verification_ttl_seconds": 86400,
    "daily_calls": 500,
}


def _policies(*, tyit_config=None):
    return [
        {"workspace": "", "revision": GLOBAL_REV, "enabled": True, "config": dict(GLOBAL_CONFIG)},
        {"workspace": "tyit", "revision": "ws-rev", "enabled": True, "config": tyit_config or {}},
    ]


@pytest.fixture
def policy_saved(monkeypatch):
    calls: list[dict] = []

    def save_policy(self, workspace, *, expected_revision, enabled, config, actor):
        calls.append(
            {
                "workspace": workspace,
                "expected": expected_revision,
                "enabled": enabled,
                "config": config,
                "actor": actor,
            }
        )
        return "new-rev"

    monkeypatch.setattr(ImageDescriptionStore, "save_policy", save_policy)
    return calls


def _ttl(**over) -> rv.TtlRequest:
    base = {
        "expected_revision": f"{GLOBAL_REV}:ws-rev",  # 현황 API 의 합성 revision
        "ttl_days": 30,
        "reason": "1일이라 매일 멈춤 — 오너 승인 30일",
        "actor": "owner@taeyoung.com",
    }
    return rv.TtlRequest(**(base | over))


def test_ttl_changes_only_that_key_on_the_global_row(policy_saved):
    conn = _Conn(policies=_policies())
    said = rv.set_verification_ttl(_ttl(), connect=lambda: conn)

    (call,) = policy_saved
    assert call["workspace"] == "" and call["expected"] == GLOBAL_REV
    assert call["enabled"] is True  # 기간을 바꾼다고 켜고 끄지 않는다
    # 나머지 칸은 서버가 읽은 그대로 — 화면이 들고 온 낡은 값으로 덮지 않는다.
    assert call["config"] == GLOBAL_CONFIG | {"catalog_verification_ttl_seconds": 2_592_000}
    assert said.seconds == 2_592_000 and said.previous_seconds == 86400
    assert said.overridden_by == ()
    assert said.audit["action"] == "image_description_verification_ttl_save"
    assert said.audit["metadata"]["previous_ttl_seconds"] == 86400


def test_ttl_reports_workspaces_that_override_the_global_value(policy_saved):
    conn = _Conn(policies=_policies(tyit_config={"catalog_verification_ttl_seconds": 3600}))
    said = rv.set_verification_ttl(_ttl(), connect=lambda: conn)
    assert said.overridden_by == ("tyit",)


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"ttl_days": 0}, "ttl_days_invalid"),
        ({"ttl_days": 91}, "ttl_days_invalid"),
        ({"ttl_days": True}, "ttl_days_invalid"),
        ({"reason": "  "}, "reason_required"),
        ({"actor": ""}, "actor_required"),
    ],
)
def test_ttl_bad_requests_never_touch_the_database(policy_saved, over, code):
    conn = _Conn(policies=_policies())
    with pytest.raises(rv.CatalogReverifyError) as exc:
        rv.set_verification_ttl(_ttl(**over), connect=lambda: conn)
    assert exc.value.code == code
    assert policy_saved == [] and conn.sql == []


def test_ttl_stale_revision_is_a_conflict(policy_saved):
    conn = _Conn(policies=_policies())
    with pytest.raises(rv.CatalogReverifyError) as exc:
        rv.set_verification_ttl(_ttl(expected_revision="old:ws-rev"), connect=lambda: conn)
    assert exc.value.code == "policy_conflict"
    assert policy_saved == []


def test_ttl_route_is_global_admin_only_and_audited(policy_saved):
    audits: list[dict] = []
    routes = _routes(_Conn(policies=_policies()), audits)
    put = routes[("PUT", rv.TTL_PATH)]
    body = rv.TtlBody(expectedRevision=f"{GLOBAL_REV}:ws-rev", ttlDays=30, reason="30일")
    with pytest.raises(HTTPException) as exc:
        put(body=body, request=_request(), user=_user(all_workspaces=False))
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        put(body=body, request=_request(csrf=""), user=_user())
    assert exc.value.status_code == 403
    assert policy_saved == []

    got = put(body=body, request=_request(), user=_user())
    assert got["ttlSeconds"] == 2_592_000 and got["audited"] is True
    assert audits[0]["actor"] == "owner@taeyoung.com"

    stale = rv.TtlBody(expectedRevision="old", ttlDays=30, reason="30일")
    with pytest.raises(HTTPException) as exc:
        put(body=stale, request=_request(), user=_user())
    assert exc.value.status_code == 409


def test_ttl_body_refuses_an_actor_field():
    with pytest.raises(ValueError):
        rv.TtlBody(expectedRevision="r", ttlDays=30, reason="x", actor="someone@else")


def test_ttl_route_is_registered_on_the_console_app():
    pairs = set()
    for route in console_app.app.routes:
        inner = getattr(route, "original_router", None)
        for r in inner.routes if inner is not None else (route,):
            pairs |= {(m, getattr(r, "path", "")) for m in getattr(r, "methods", ()) or ()}
    assert ("PUT", rv.TTL_PATH) in pairs


# --- 만료 경고 -------------------------------------------------------------------


def _expiry(verified_at, *, ttl=86400, zero_cost=True, now=NOW, source="global"):
    from tybot.console.image_description_admin import catalog_expiry

    policy = {
        "provider": "google",
        "model": "gemini-3.1-flash-lite",
        "catalogVerificationTtlSeconds": ttl,
    }
    catalog = [
        {
            "provider": "google",
            "model": "gemini-3.1-flash-lite",
            "zeroCostVerified": zero_cost,
            "verifiedAt": verified_at,
        }
    ]
    return catalog_expiry(policy, catalog, {"catalog_verification_ttl_seconds": source}, now)


def test_expiry_states_follow_the_catalog_evaluation():
    from datetime import timedelta

    day = timedelta(days=1)
    # 11-30 사고: 11-27 검증 + 1일 → 만료(verification_stale)
    assert _expiry(NOW - 3 * day)["state"] == "expired"
    got = _expiry(NOW - day / 2)
    assert got["state"] == "soon" and got["secondsLeft"] == 43200
    assert got["expiresAt"] == NOW + day / 2
    assert _expiry(NOW, ttl=30 * 86400)["state"] == "ok"
    assert _expiry(NOW - 27 * day - day / 2, ttl=30 * 86400)["state"] == "soon"
    assert _expiry(NOW, zero_cost=False)["state"] == "unverified"
    assert _expiry(None)["state"] == "unverified"
    assert _expiry(NOW + day)["state"] == "unverified"  # 미래 검증 시각은 막힌다
    assert _expiry(NOW, source="workspace")["ttlSource"] == "workspace"


def test_expiry_is_missing_when_the_policy_model_is_not_in_the_catalog():
    from tybot.console.image_description_admin import catalog_expiry

    got = catalog_expiry({"provider": "x", "model": "y"}, [], {}, NOW)
    assert got["state"] == "missing"
