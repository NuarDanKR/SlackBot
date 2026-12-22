"""B-105 P0-2 — 새 봇도 공유 `WorkspaceBot` 런타임에서 profile 로만 만든다.

시험용 generic profile 봇 `testbot` 을 등록해 지킨다:

- 같은 프로세스(`build_bots`)에서 TYBot 과 **같은** 저장소 객체·gateway 비용 장부를 쓴다
- 권한은 기존 두 판정기 중 profile 이 고른 것 — 새 정책 없음
- Slack 연결은 `bot_connection` 정본에서만, TYBot·VIPBot 과 같은 토큰이면 거절
- profile 오류·연결 없음·카탈로그 불일치·구성 예외는 **그 봇만** 빠지고 사유가 남는다
- 판을 되돌리면(판 0) 다음 기동에 만들지 않는다
- TYBot·VIPBot 구성은 그대로다
"""

from __future__ import annotations

import datetime as dt
import inspect
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from tybot import bot_profile, profile_bots
from tybot import bot_profile_store as store
from tybot.bot_profile import BotProfileError
from tybot.gateway.cost import CostGuard
from tybot.gateway.router import DEFAULT_REGISTRY, Router
from tybot.slack import pilot
from tybot.workspaces import WorkspaceConfig

NOW = dt.datetime(2026, 12, 10, 9, 0, tzinfo=dt.UTC)


def _testbot(**over) -> dict:
    """시험용 generic profile. 근거 정책은 TYBot 과 같은 `requester_acl`."""
    raw = {
        "schema": bot_profile.SCHEMA,
        "key": "testbot",
        "display_name": "시험봇",
        "slack_connection": "bot_connection",
        "models": {
            "judge": "claude-haiku-4-5-20251001",
            "answer": "claude-opus-5-5",
            "summary": "claude-sonnet-5-5",
        },
        "evidence_policy": "requester_acl",
        "prompts": {"set": "tybot"},
        "delivery": {"private_answers": True, "prefer_canvas": False},
        "capabilities": ["answer", "summarize", "realtime"],
        "cost": {"pool": "interactive"},
        "report_perspective": "none",
        "hooks": ["strip_model_override"],
        "summary_engine": "internal",
    }
    for path, value in over.items():
        node = raw
        parts = path.split("__")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    return raw


# --- 적용 가능 판정 -------------------------------------------------------------


def test_a_generic_profile_fits_the_shared_runtime():
    got = store.check_runtime_fit(_testbot())
    assert got.key == "testbot"
    assert store.runtime_supported("testbot") is True


@pytest.mark.parametrize(
    ("path", "value", "field"),
    [
        ("slack_connection", "workspace", "slack_connection"),
        ("summary_engine", "specialist", "summary_engine"),
        ("report_perspective", "ceo", "report_perspective"),
        ("cost__daily_limit_usd", 5, "cost.daily_limit_usd"),
        ("capabilities", ["answer", "operational"], "capabilities.operational"),
    ],
)
def test_unwired_generic_fields_are_refused(path, value, field):
    with pytest.raises(BotProfileError) as caught:
        store.check_runtime_fit(_testbot(**{path: value}))
    assert caught.value.code == "runtime-field-fixed"
    assert field in caught.value.detail


@pytest.mark.parametrize("field", ["entrypoint", "service", "socket", "port", "bot_token", "env"])
def test_a_generic_profile_still_cannot_declare_its_own_runtime(field):
    raw = _testbot()
    raw[field] = "x"
    with pytest.raises(BotProfileError) as caught:
        store.check_runtime_fit(raw)
    assert caught.value.code == "independent-runtime-denied"


@pytest.mark.parametrize("key", ["Test", "t", "1bot", "test_bot"])
def test_a_generic_key_follows_the_profile_key_rule(key):
    with pytest.raises(BotProfileError) as caught:
        store.check_runtime_fit(_testbot(key=key))
    assert caught.value.code == "invalid-value"
    assert store.runtime_supported(key) is False


def test_the_catalog_lists_the_generic_rules():
    cat = store.catalog(frozenset(DEFAULT_REGISTRY))
    assert cat["generic_runtime"]["fixed"]["slack_connection"] == "bot_connection"
    assert "operational" in cat["generic_runtime"]["deniedCapabilities"]
    assert {"tybot", "vipbot", "archiver"} <= set(cat["generic_runtime"]["reservedKeys"])
    assert set(cat["runtime_failure_codes"]) <= set(cat["error_codes"])


# --- 로드 ---------------------------------------------------------------------


def test_no_active_revision_means_not_created():
    loaded = store.resolve_generic("testbot", read=lambda key: (0, None))
    assert (loaded.profile, loaded.ok, loaded.error) == (None, True, "")


def test_an_applied_revision_is_the_profile():
    loaded = store.resolve_generic("testbot", read=lambda key: (4, _testbot()))
    assert loaded.ok and loaded.revision == 4
    assert loaded.profile.answer_model == "claude-opus-5-5"


def test_an_unfit_applied_revision_keeps_its_number_and_code():
    loaded = store.resolve_generic(
        "testbot", read=lambda key: (2, _testbot(slack_connection="workspace"))
    )
    assert (loaded.profile, loaded.ok, loaded.revision, loaded.error) == (
        None,
        False,
        2,
        "runtime-field-fixed",
    )


def test_an_unregistered_hook_in_a_hand_edited_row_is_refused():
    loaded = store.resolve_generic("testbot", read=lambda key: (2, _testbot(hooks=["lambda q: q"])))
    assert loaded.profile is None and loaded.error == "hook-not-registered"


def test_a_database_failure_is_recorded_not_raised():
    def read(_key):
        raise store.StoreUnavailable(store.DB_UNAVAILABLE)

    loaded = store.resolve_generic("testbot", read=read)
    assert (loaded.profile, loaded.ok, loaded.error) == (None, False, "db_unavailable")


# --- 공유 런타임에서 만들기 -------------------------------------------------------

CATALOG_ROW = {
    "key": "testbot",
    "category": "orchestrator",
    "slack_connectable": True,
    "internally_invokable": False,
    "state": "active",
}


class _Runtime:
    """`build_bots` 를 가짜 Slack·DB 로 돌린다. 만든 봇·엔진·기록을 모은다."""

    def __init__(self, monkeypatch, *, applied=None, tokens=None, catalog=None):
        self.made: list[tuple[WorkspaceConfig, dict]] = []
        self.engines: list[tuple[tuple, dict]] = []
        self.specialists: list[tuple[object, str]] = []
        self.recorded: list[tuple[str, store.Loaded]] = []
        self.qa_roots: list[object] = []
        self.applied = {"testbot": (3, _testbot())} if applied is None else applied
        self.tokens = tokens or {
            ("tyit", "vipbot"): ("vip-bot-tyit", "vip-app-tyit"),
            ("tyit", "testbot"): ("test-bot-tyit", "test-app-tyit"),
            ("mgmt", "testbot"): ("test-bot-mgmt", "test-app-mgmt"),
        }
        self.catalog = [CATALOG_ROW] if catalog is None else catalog
        made, engines, specialists = self.made, self.engines, self.specialists

        class FakeBot:
            def __init__(self, cfg, **kwargs):
                self.cfg = cfg
                self.workspace = cfg.key
                self.kwargs = kwargs
                made.append((cfg, kwargs))

        def fake_engine(*args, **kwargs):
            engines.append((args, kwargs))
            return SimpleNamespace(kind="engine", args=args, kwargs=kwargs)

        def fake_specialist(router, **kwargs):
            specialists.append((router, kwargs.get("specialist_model")))
            return ("specialist", kwargs.get("specialist_model"))

        tybot = WorkspaceConfig(
            "tyit",
            "TY IT",
            "master-bot",
            "master-app",
            readable=frozenset({"mgmt"}),
            is_root=False,
        )
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("QA_LOG_DIR", "/qa")
        monkeypatch.setattr(pilot, "load_workspaces", lambda: [tybot])
        monkeypatch.setattr(pilot, "_start_external_v3", lambda _configs: None)

        def fake_qa_log(root, **_kwargs):
            result = SimpleNamespace(root=root)
            self.qa_roots.append(root)
            return result

        monkeypatch.setattr(pilot, "QALog", fake_qa_log)
        monkeypatch.setattr(pilot, "check_paths", lambda *_args: {})
        monkeypatch.setattr(pilot, "enforce_archive_writable", lambda _problems: None)
        self.store = object()
        monkeypatch.setattr(pilot, "ArchiveStore", lambda _root: self.store)
        self.router = Router(
            providers={"anthropic": object(), "openai": object(), "google": object()},
            registry=dict(DEFAULT_REGISTRY),
            cost_guard=CostGuard(10.0),
            default_model="claude-sonnet-5",
        )
        from tybot.gateway import router as gateway_router

        monkeypatch.setattr(
            gateway_router.Router, "from_default_registry", lambda **_kw: self.router
        )
        monkeypatch.setattr(pilot, "AnswerEngine", fake_engine)
        monkeypatch.setattr(pilot, "specialist_hook", fake_specialist)
        monkeypatch.setattr(pilot, "WorkspaceBot", FakeBot)

        from tybot import vip_profile, vip_workspace
        from tybot.console import bot_identity, bot_repo, workspace_store

        monkeypatch.setattr(
            bot_identity,
            "runtime_workspaces",
            lambda key: sorted({ws for ws, k in self.tokens if k == key}),
        )

        def runtime_tokens(workspace, key):
            value = self.tokens[(workspace, key)]
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(bot_identity, "runtime_tokens", runtime_tokens)
        monkeypatch.setattr(
            workspace_store,
            "list_workspaces",
            lambda: [
                {"key": "tyit", "label": "TY IT", "state": "enabled"},
                {"key": "mgmt", "label": "경영본부", "state": "enabled"},
            ],
        )
        monkeypatch.setattr(vip_profile, "load_profile", lambda: object())
        monkeypatch.setattr(vip_workspace, "build_engine", lambda **_kw: "vip-engine")
        self.resolvers: list[tuple[str, str]] = []

        def context_resolver(workspace, *, bot="vipbot", **_kw):
            self.resolvers.append((workspace, bot))
            return ("resolver", workspace, bot)

        monkeypatch.setattr(vip_workspace, "context_resolver", context_resolver)
        monkeypatch.setattr(
            bot_repo,
            "default_repo",
            lambda: SimpleNamespace(catalog=lambda: list(self.catalog)),
        )

        def read_active(key, conn=None):
            if key not in self.applied:
                return 0, None
            value = self.applied[key]
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(store, "_read_active", read_active)
        monkeypatch.setattr(store, "profile_bot_keys", lambda conn=None: sorted(self.applied))
        monkeypatch.setattr(
            store,
            "record_runtime",
            lambda key, loaded, conn=None: self.recorded.append((key, loaded)),
        )

    def build(self):
        return pilot.build_bots()

    def by_bot(self, name: str):
        return [(cfg, kw) for cfg, kw in self.made if kw.get("bot_name") == name]

    def record(self, key: str) -> store.Loaded:
        hits = [loaded for k, loaded in self.recorded if k == key]
        assert len(hits) == 1, self.recorded
        return hits[0]


def test_main_tybot_engine_gets_the_business_code_dispatcher(monkeypatch):
    """B-114: 콘솔에서 TYBot 에 연결한 업무 코드는 본 TYBot 의 평소 답변 입구가 부른다."""
    from tybot.business_code import BusinessDispatcher

    rt = _Runtime(monkeypatch)
    rt.build()
    tybot = [kw for _, kw in rt.made if kw.get("bot_name") is None]
    assert tybot and isinstance(tybot[0]["engine"].kwargs["business_code"], BusinessDispatcher)


def test_the_generic_bot_is_built_in_the_same_process_on_shared_objects(monkeypatch):
    rt = _Runtime(monkeypatch)

    bots = rt.build()

    test = rt.by_bot("testbot")
    assert sorted(cfg.key for cfg, _ in test) == ["mgmt", "tyit"]
    # 같은 build_bots 호출(같은 프로세스)이 TYBot·VIPBot 과 함께 돌려준다.
    assert [kw.get("bot_name") for _, kw in rt.made] == [None, "vipbot", "testbot", "testbot"]
    assert len(bots) == len(rt.made) == 1 + 1 + 2
    # 같은 저장소 객체.
    assert all(kw["store"] is rt.store for _, kw in rt.made)
    # 엔진 하나를 두 워크스페이스가 나눠 쓴다 — TYBot 과는 다른 엔진, 같은 저장소.
    engine = test[0][1]["engine"]
    assert all(kw["engine"] is engine for _, kw in test)
    assert engine.args[0] is rt.store
    # 같은 gateway 비용 장부(일 상한·워크스페이스 상한·on_spend 원장이 이 객체에 있다).
    bot_router = engine.args[1]
    assert bot_router is not rt.router
    assert bot_router._cost is rt.router._cost
    assert bot_router._providers is rt.router._providers
    assert bot_router.default_model == "claude-opus-5-5"
    # 공통 전문가 hook(같은 함수)을 이 봇의 라우터·요약 모델로.
    assert (bot_router, "claude-sonnet-5-5") in rt.specialists
    assert engine.kwargs["specialist"] == ("specialist", "claude-sonnet-5-5")
    # profile 값이 엔진으로.
    assert engine.kwargs["planner_model"] == "claude-haiku-4-5-20251001"
    assert engine.kwargs["summary_engine"] == "internal"
    assert engine.kwargs["summary_model"] == "claude-sonnet-5-5"
    assert engine.kwargs["response_cache_namespace"] == "testbot"
    assert engine.kwargs["prompts"] is None  # tybot 묶음 = 엔진 기본
    assert engine.kwargs["live_reader"] is not None  # realtime capability
    # 전달·capability·hook.
    options = test[0][1]
    assert options["private_answers"] is True and options["prefer_canvas"] is False
    assert options["operational_owner"] is False and options["autojoin"] is False
    assert options["realtime"] is True
    from tybot.vip_profile import question_for_engine

    assert options["question_transform"] is question_for_engine
    # requester_acl: TYBot 과 같은 판정 — 판정기 교체 없음, 그 워크스페이스 TYBot 설정 복사.
    assert options["request_context_resolver"] is None
    tyit = next(cfg for cfg, _ in test if cfg.key == "tyit")
    assert tyit.readable == frozenset({"mgmt"}) and tyit.is_root is False
    assert (tyit.bot_token, tyit.app_token) == ("test-bot-tyit", "test-app-tyit")
    assert tyit.label == "TY IT 시험봇"
    # QA 기록 경로 규칙.
    assert profile_bots.qa_log_dir("/qa", "testbot") in rt.qa_roots
    assert options["qa_log"].root == profile_bots.qa_log_dir("/qa", "testbot")
    # 같은 답변 횟수 원장.
    assert options["answer_quota"] is rt.made[0][1]["answer_quota"]
    loaded = rt.record("testbot")
    assert (loaded.ok, loaded.revision, loaded.error) == (True, 3, "")


def test_tybot_and_vipbot_are_unchanged_by_a_generic_bot(monkeypatch):
    rt = _Runtime(monkeypatch)
    rt.build()

    tybot_cfg, tybot = rt.made[0]
    assert tybot_cfg.bot_token == "master-bot"
    assert "bot_name" not in tybot and "request_context_resolver" not in tybot
    vip = rt.by_bot("vipbot")
    assert [cfg.key for cfg, _ in vip] == ["tyit"]
    assert vip[0][1]["engine"] == "vip-engine"
    assert vip[0][1]["request_context_resolver"] == ("resolver", "tyit", "vipbot")
    # TYBot 엔진은 TYBot 라우터 그대로, testbot 이 없을 때와 같은 인자.
    args, kwargs = rt.engines[0]
    assert args[1] is rt.router
    assert kwargs["summary_model"] == bot_profile.builtin("tybot").summary_model
    assert "response_cache_namespace" not in kwargs


def test_a_vip_access_generic_bot_uses_the_vip_judge_with_its_own_key(monkeypatch):
    from tybot import bot_access

    monkeypatch.setitem(bot_access.BOTS, "testbot", "시험봇")
    rt = _Runtime(
        monkeypatch,
        applied={
            "testbot": (
                5,
                _testbot(
                    evidence_policy="vip_access",
                    prompts__set="vip_executive",
                    capabilities=["answer"],
                ),
            )
        },
    )
    rt.build()

    test = rt.by_bot("testbot")
    assert {kw["request_context_resolver"] for _, kw in test} == {
        ("resolver", "mgmt", "testbot"),
        ("resolver", "tyit", "testbot"),
    }
    engine = test[0][1]["engine"]
    assert engine.kwargs["exhaustive_search"] is True
    assert engine.kwargs["live_reader"] is None
    assert engine.kwargs["max_output_tokens"] == 16000
    assert "VIPBot 경영진 답변 규칙" in engine.kwargs["prompts"].answer
    tyit = next(cfg for cfg, _ in test if cfg.key == "tyit")
    assert tyit.readable == frozenset()  # vip_access 는 근거 채널이 범위다


def test_vip_access_without_a_bot_access_entry_is_not_built(monkeypatch):
    rt = _Runtime(
        monkeypatch,
        applied={"testbot": (5, _testbot(evidence_policy="vip_access"))},
    )
    bots = rt.build()

    assert rt.by_bot("testbot") == []
    assert len(bots) == 2  # TYBot·VIPBot 은 뜬다
    loaded = rt.record("testbot")
    assert (loaded.ok, loaded.revision, loaded.error) == (
        False,
        5,
        store.EVIDENCE_POLICY_UNREGISTERED,
    )


def test_the_vip_judge_refuses_an_unregistered_key_without_touching_the_database():
    from tybot import vip_access

    class NoConn:
        def cursor(self):
            raise AssertionError("must not query")

    got = vip_access.authorize(NoConn(), workspace="tyit", slack_user="U1", bot="testbot")
    assert (got.allowed, got.code) == (False, "unknown_bot")


@pytest.mark.parametrize(
    ("tokens", "code"),
    [
        # TYBot 과 같은 앱 토큰.
        ({("tyit", "testbot"): ("test-bot", "master-app")}, store.CONNECTION_DUPLICATE),
        # VIPBot 과 같은 봇 토큰.
        (
            {
                ("tyit", "vipbot"): ("vip-bot-tyit", "vip-app-tyit"),
                ("tyit", "testbot"): ("vip-bot-tyit", "test-app"),
            },
            store.CONNECTION_DUPLICATE,
        ),
        # 검증된 연결이 없다.
        ({("tyit", "vipbot"): ("vip-bot-tyit", "vip-app-tyit")}, store.CONNECTION_MISSING),
        # 토큰을 읽지 못했다.
        ({("tyit", "testbot"): RuntimeError("decrypt")}, store.CONNECTION_UNAVAILABLE),
        # 관리 워크스페이스 밖에만 있다.
        ({("old", "testbot"): ("b", "a")}, store.CONNECTION_MISSING),
    ],
)
def test_a_connection_problem_skips_only_that_bot(monkeypatch, tokens, code):
    rt = _Runtime(monkeypatch, tokens=tokens)
    bots = rt.build()

    assert rt.by_bot("testbot") == []
    assert bots and rt.made[0][0].bot_token == "master-bot"
    loaded = rt.record("testbot")
    assert (loaded.ok, loaded.error) == (False, code)


def test_one_duplicate_workspace_does_not_drop_the_other(monkeypatch):
    rt = _Runtime(
        monkeypatch,
        tokens={
            ("tyit", "testbot"): ("master-bot", "x"),
            ("mgmt", "testbot"): ("test-bot-mgmt", "test-app-mgmt"),
        },
    )
    rt.build()
    assert [cfg.key for cfg, _ in rt.by_bot("testbot")] == ["mgmt"]
    assert rt.record("testbot").ok is True


def test_two_generic_bots_cannot_share_a_slack_app(monkeypatch):
    other = _testbot(key="otherbot", display_name="다른봇")
    rt = _Runtime(
        monkeypatch,
        applied={"otherbot": (1, other), "testbot": (3, _testbot())},
        tokens={
            ("tyit", "otherbot"): ("same-bot", "same-app"),
            ("tyit", "testbot"): ("same-bot", "same-app"),
        },
        catalog=[CATALOG_ROW, {**CATALOG_ROW, "key": "otherbot"}],
    )
    rt.build()
    assert [cfg.key for cfg, _ in rt.by_bot("otherbot")] == ["tyit"]
    assert rt.by_bot("testbot") == []
    assert rt.record("testbot").error == store.CONNECTION_DUPLICATE


@pytest.mark.parametrize(
    "catalog",
    [
        [],
        [{**CATALOG_ROW, "category": "specialist"}],
        [{**CATALOG_ROW, "slack_connectable": False}],
        [{**CATALOG_ROW, "state": "retired"}],
    ],
)
def test_a_bot_outside_the_shared_runtime_catalog_is_not_built(monkeypatch, catalog):
    rt = _Runtime(monkeypatch, catalog=catalog)
    rt.build()
    assert rt.by_bot("testbot") == []
    assert rt.record("testbot").error == store.CATALOG_NOT_SHARED_RUNTIME


def test_a_broken_profile_skips_only_that_bot(monkeypatch):
    rt = _Runtime(
        monkeypatch,
        applied={
            "brokenbot": (7, _testbot(key="brokenbot", summary_engine="specialist")),
            "testbot": (3, _testbot()),
        },
        catalog=[CATALOG_ROW, {**CATALOG_ROW, "key": "brokenbot"}],
        tokens={
            ("tyit", "brokenbot"): ("b-bot", "b-app"),
            ("tyit", "testbot"): ("t-bot", "t-app"),
        },
    )
    rt.build()
    assert rt.by_bot("brokenbot") == []
    assert [cfg.key for cfg, _ in rt.by_bot("testbot")] == ["tyit"]
    broken = rt.record("brokenbot")
    assert (broken.ok, broken.revision, broken.error) == (False, 7, "runtime-field-fixed")


def test_a_build_exception_skips_only_that_bot(monkeypatch):
    rt = _Runtime(monkeypatch)

    def boom(*_a, **_k):
        raise RuntimeError("engine")

    monkeypatch.setattr(profile_bots, "engine_options", boom)
    bots = rt.build()
    assert rt.by_bot("testbot") == []
    assert len(bots) == 2
    assert rt.record("testbot").error == store.RUNTIME_BUILD_FAILED


def test_rolling_back_to_zero_means_the_next_start_builds_nothing(monkeypatch):
    rt = _Runtime(monkeypatch, applied={"testbot": (0, None)})
    bots = rt.build()
    assert rt.by_bot("testbot") == []
    assert len(bots) == 2
    loaded = rt.record("testbot")
    # 옛 「생성됨」 기록을 판 0 으로 고친다.
    assert (loaded.profile, loaded.ok, loaded.revision, loaded.error) == (None, True, 0, "")


def test_no_profile_store_means_no_generic_bots_and_no_noise(monkeypatch):
    rt = _Runtime(monkeypatch)

    def missing(conn=None):
        raise store.StoreUnavailable(store.DB_UNCONFIGURED)

    monkeypatch.setattr(store, "profile_bot_keys", missing)
    bots = rt.build()
    assert len(bots) == 2
    assert [key for key, _ in rt.recorded if key not in store.RUNTIME_BOTS] == []


# --- 계약: 새 봇은 자기 것을 갖지 않는다 ------------------------------------------


def test_the_profile_bot_builder_owns_no_runtime_of_its_own():
    """별도 프로세스·Socket Mode·env 토큰·프로바이더 SDK·아카이브 writer 를 쓰지 않는다."""
    source = inspect.getsource(profile_bots)
    for forbidden in (
        "SocketModeHandler",
        "os.getenv",
        "os.environ",
        "subprocess",
        "socket.",
        "import anthropic",
        "import openai",
        "archive.writer",
        "attachment_writer",
        "CostGuard(",
        "from_default_registry",
        "systemctl",
    ):
        assert forbidden not in source, forbidden
    # Slack 토큰은 bot_connection 정본에서만 온다.
    assert "runtime_workspaces" in source and "runtime_tokens" in source


def test_build_bots_hands_the_shared_objects_to_the_builder():
    source = inspect.getsource(pilot.build_bots)
    branch = source[source.index("build_profile_bots(") :]
    for wiring in (
        "taken=taken",
        "store=store",
        "router=router",
        "make_bot=WorkspaceBot",
        "make_engine=AnswerEngine",
        "distinct=_require_distinct_runtime_tokens",
        "answer_quota=answer_quota",
    ):
        assert wiring in branch, wiring


# --- 콘솔 -----------------------------------------------------------------------


def _routes(**deps):
    from tybot.console import app as console_app
    from tybot.console import bot_profile_routes as routes

    audited: list[dict] = []
    router = routes.build_router(
        current_user=console_app.current_user,
        require_admin=console_app._require_admin,
        check_write_request=console_app._check_write_request,
        audit_event=lambda **kw: audited.append(kw),
        state=deps.pop("state", lambda: {}),
        revisions=deps.pop("revisions", lambda key, limit=50: []),
        rollout_history=deps.pop("rollout_history", lambda key, limit=50: []),
        models=frozenset(DEFAULT_REGISTRY),
        **deps,
    )
    endpoints = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}
    return endpoints, audited


def _user():
    from tybot.console.auth import ConsoleUser

    return ConsoleUser(
        email="owner@taeyoung.com",
        name="운영자",
        role="admin",
        workspaces=frozenset({"tyit"}),
        all_workspaces=True,
    )


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/",
            "headers": [
                (b"host", b"console.example"),
                (b"origin", b"https://console.example"),
                (b"x-tybot-csrf", b"1"),
            ],
            "server": ("console.example", 443),
            "client": ("127.0.0.1", 1),
        }
    )


def _row(*, active=0, loaded=None, ok=True, error=""):
    row: dict = {"latest": {"revision": max(active, 1), "body": _testbot()}}
    if active:
        row["rollout"] = {"active_revision": active, "version": 1, "updated_by": "a"}
    if loaded is not None:
        row["runtime"] = {
            "loaded_revision": loaded,
            "load_ok": ok,
            "load_error": error,
            "loaded_at": NOW,
        }
    return row


@pytest.mark.parametrize(
    ("row", "rollout", "runtime"),
    [
        (_row(active=3, loaded=3), "active", "created"),
        (_row(active=3, loaded=0), "pending_restart", "pending_restart"),
        (_row(active=3), "pending_restart", "pending_restart"),
        (
            _row(active=3, loaded=3, ok=False, error=store.CONNECTION_MISSING),
            "active",
            "no_connection",
        ),
        (
            _row(active=3, loaded=3, ok=False, error=store.CATALOG_NOT_SHARED_RUNTIME),
            "active",
            "failed",
        ),
        (_row(), "draft", "not_created"),
        (_row(active=0, loaded=0), "draft", "not_created"),
        # 판 0 으로 되돌렸는데 아직 재시작 전 — 런타임은 옛 판으로 돈다.
        (_row(active=0, loaded=3), "pending_restart", "pending_restart"),
    ],
)
def test_the_console_shows_whether_the_runtime_built_it(row, rollout, runtime):
    from tybot.console import bot_profile_routes as routes

    rec = routes.record("testbot", row, bodies={("testbot", 3): _testbot()})
    assert rec["runtimeSupported"] is True
    assert rec["rollout"]["state"] == rollout
    assert rec["runtime"]["kind"] == "profile"
    assert rec["runtime"]["state"] == runtime


def test_the_console_runtime_block_for_builtins_and_reserved_keys():
    from tybot.console import bot_profile_routes as routes

    tybot = routes.record("tybot", {}, bodies={})
    assert tybot["runtime"] == {"kind": "builtin", "state": "unknown", "code": ""}
    hermes = routes.record("hermes", {"latest": {"revision": 1, "body": {}}}, bodies={})
    assert hermes["runtimeSupported"] is False
    assert hermes["runtime"]["state"] == "unsupported"
    assert hermes["rollout"]["state"] == "draft"


def test_the_list_carries_generic_bots_next_to_the_builtins():
    endpoints, _ = _routes(
        state=lambda: {"testbot": _row(active=3, loaded=3)},
        revisions=lambda key, limit=50: [
            {"revision": 3, "body": _testbot(), "created_by": "a", "reason": "r", "created_at": NOW}
        ],
    )
    got = {r["key"]: r for r in endpoints[("GET", "/api/bot-profiles")](user=_user())["profiles"]}
    assert set(got) == {"tybot", "vipbot", "testbot"}
    assert got["testbot"]["profile"]["key"] == "testbot"
    assert got["testbot"]["runtime"]["state"] == "created"
    assert got["testbot"]["builtin"] is False


def test_validate_reports_the_generic_runtime_fit():
    endpoints, _ = _routes()
    from tybot.console.bot_profile_routes import ValidateBody

    validate = endpoints[("POST", "/api/bot-profiles/validate")]
    ok = validate(body=ValidateBody(profile=_testbot()), user=_user())
    assert ok == {"ok": True, "runtime": {"ok": True, "code": "", "detail": ""}}
    bad = validate(body=ValidateBody(profile=_testbot(slack_connection="workspace")), user=_user())
    assert bad["ok"] is True and bad["runtime"]["code"] == "runtime-field-fixed"
    independent = _testbot()
    independent["service"] = "testbot.service"
    refused = validate(body=ValidateBody(profile=independent), user=_user())
    assert (refused["ok"], refused["code"]) == (False, "independent-runtime-denied")


def test_the_catalog_endpoint_registers_a_shared_runtime_identity():
    calls = []

    def register(key, **kwargs):
        calls.append((key, kwargs))
        return {"key": key, "category": "orchestrator"}

    endpoints, audited = _routes(register_catalog=register)
    from tybot.console.bot_profile_routes import CatalogBody

    got = endpoints[("POST", "/api/bot-profiles/{key}/catalog")](
        key="testbot",
        body=CatalogBody(displayName="시험봇", reason="P0-2 시험"),
        request=_request(),
        user=_user(),
    )
    assert got["bot"]["category"] == "orchestrator"
    assert calls[0][0] == "testbot"
    assert calls[0][1]["actor"].name == "owner@taeyoung.com"
    assert audited[0]["action"] == "profile_catalog"


class _FakeRepo:
    def __init__(self, rows):
        self.rows = rows
        self.audits = []

    def catalog(self):
        return list(self.rows)

    def registrations(self):
        return []

    def connections(self, workspace=""):
        return []

    def routes(self, workspace=""):
        return []

    def specialists(self):
        return []

    def legacy_services(self, workspace=""):
        return []

    def add_catalog(self, row):
        self.rows.append({**row, "state": "active"})

    def add_audit(self, row):
        self.audits.append(row)

    def transaction(self):
        import contextlib

        @contextlib.contextmanager
        def tx():
            yield self

        return tx()


def test_register_profile_bot_writes_an_orchestrator_row_once(monkeypatch):
    from tybot.console import bot_admin

    monkeypatch.setattr(bot_admin, "bot_detail", lambda key, repo=None: {"key": key})
    repo = _FakeRepo([])
    actor = bot_admin.Actor("a@x", "P0-2")
    bot_admin.register_profile_bot("testbot", display_name="시험봇", actor=actor, repo=repo)
    bot_admin.register_profile_bot("testbot", display_name="시험봇", actor=actor, repo=repo)
    assert len(repo.rows) == 1 and len(repo.audits) == 1
    row = repo.rows[0]
    assert (row["category"], row["slack_connectable"], row["internally_invokable"]) == (
        "orchestrator",
        True,
        False,
    )


@pytest.mark.parametrize("key", ["tybot", "vipbot", "archiver", "hermes", "Bad_Key"])
def test_register_profile_bot_refuses_reserved_or_bad_keys(key):
    from tybot.console import bot_admin

    with pytest.raises(bot_admin.BotAdminRefused):
        bot_admin.register_profile_bot(
            key, display_name="x", actor=bot_admin.Actor("a@x", "r"), repo=_FakeRepo([])
        )


def test_register_profile_bot_refuses_a_key_used_by_another_kind():
    from tybot.console import bot_admin

    repo = _FakeRepo([{**CATALOG_ROW, "category": "specialist", "internally_invokable": True}])
    with pytest.raises(bot_admin.BotAdminRefused):
        bot_admin.register_profile_bot(
            "testbot", display_name="x", actor=bot_admin.Actor("a@x", "r"), repo=repo
        )
