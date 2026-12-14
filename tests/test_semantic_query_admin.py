from dataclasses import replace

import pytest
from fastapi import HTTPException

from tests.test_embedding_admin import DB, Conn, Cur, _request, _router, _user
from tybot.console import embedding_admin as admin
from tybot.console import embedding_routes as routes


class QueryDB(DB):
    def __init__(self):
        super().__init__()
        self.query_policies = {}

    def connect(self):
        return QueryConn(self)


class QueryConn(Conn):
    def cursor(self):
        return QueryCur(self)


class QueryCur(Cur):
    def execute(self, sql, params=()):
        statement = " ".join(sql.split())
        if "search_embedding_query_policy" not in statement:
            return super().execute(sql, params)
        self.rows = []
        if statement.startswith("SELECT"):
            row = self.db.query_policies.get(params[0])
            self.rows = [row] if row else []
            return
        keys = (
            "allow_query", "answer_enabled", "model_revision", "transport",
            "query_external_transfer_approved", "candidate_limit", "max_query_chars",
            "max_query_usd", "reason", "updated_by",
        )
        if statement.startswith("INSERT"):
            workspace, *values = params
            if workspace in self.db.query_policies:
                return
            revision = 1
        else:
            *values, workspace, expected = params
            current = self.db.query_policies.get(workspace)
            if not current or current["revision"] != expected:
                return
            revision = expected + 1
        self.db.query_policies[workspace] = {
            **dict(zip(keys, values, strict=True)), "workspace": workspace, "revision": revision,
        }
        self.rows = [{"revision": revision}]


def change(**over):
    req = admin.QueryPolicyChange(
        workspace="tyit", expected_revision=None, enabled=True, model_revision="m1",
        transport="external", external_approved=True, candidate_limit=40,
        max_query_chars=2000, max_query_usd=0.001, reason="내용 기반 검색", actor="owner@example.org",
    )
    return replace(req, **over)


def test_policy_activation_sets_both_switches_and_records_actor():
    db = QueryDB()
    db.add_model()
    saved = admin.save_query_policy(change(), connect=db.connect)
    row = db.query_policies["tyit"]
    assert row["allow_query"] and row["answer_enabled"]
    assert saved.view["revision"] == 1
    assert saved.audit["action"] == "embedding_query_policy_save"
    assert saved.audit["actor"] == "owner@example.org"


def test_policy_compare_and_swap_never_overwrites_a_newer_revision():
    db = QueryDB()
    db.add_model()
    admin.save_query_policy(change(), connect=db.connect)
    with pytest.raises(admin.EmbeddingAdminError, match="policy_conflict"):
        admin.save_query_policy(change(expected_revision=2, enabled=False), connect=db.connect)
    assert db.query_policies["tyit"]["answer_enabled"]
    admin.save_query_policy(change(expected_revision=1, enabled=False), connect=db.connect)
    assert not db.query_policies["tyit"]["answer_enabled"]


@pytest.mark.parametrize("model", [
    {"state": "draft"}, {"external_approved": False}, {"price": None},
])
def test_inactive_unapproved_or_unpriced_models_cannot_be_enabled(model):
    db = QueryDB()
    db.add_model(**model)
    with pytest.raises(admin.EmbeddingAdminError, match="activation_blocked"):
        admin.save_query_policy(change(), connect=db.connect)
    assert not db.query_policies


@pytest.mark.parametrize("over", [
    {"max_query_chars": 0}, {"candidate_limit": 101}, {"max_query_usd": float("nan")},
    {"max_query_usd": 1}, {"external_approved": False}, {"transport": "local"},
])
def test_invalid_limits_and_transfer_mismatch_are_refused(over):
    db = QueryDB()
    db.add_model()
    with pytest.raises(admin.EmbeddingAdminError):
        admin.save_query_policy(change(**over), connect=db.connect)
    assert not db.query_policies


def test_disabled_policy_can_be_saved_without_a_model():
    db = QueryDB()
    admin.save_query_policy(change(enabled=False, model_revision=None), connect=db.connect)
    assert not admin.query_policy("tyit", connect=db.connect)["enabled"]


def test_console_endpoint_checks_permissions_csrf_and_audits():
    db, audits = QueryDB(), []
    db.add_model()
    endpoints = _router(db, audits)
    put = endpoints[("PUT", "/api/embedding/query-policy/{workspace}")]
    body = routes.QueryPolicyBody(
        enabled=True, modelRevision="m1", transport="external",
        externalApproved=True, reason="내용 검색",
    )
    with pytest.raises(HTTPException):
        put("tyit", body, _request(csrf=""), _user())
    with pytest.raises(HTTPException):
        put("tyit", body, _request(), _user(role="developer", all_workspaces=False))
    with pytest.raises(HTTPException):
        put("mgmt", body, _request(), _user(workspaces=("tyit",), all_workspaces=False))
    result = put("tyit", body, _request(), _user())
    assert result["audited"] and audits[0]["action"] == "embedding_query_policy_save"
