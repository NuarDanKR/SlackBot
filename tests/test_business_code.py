"""B-114 승인된 업무 코드가 TYBot 평소 답변 입구(`AnswerEngine.respond`)로 실제로 불리는가.

격리 컨테이너는 Windows 에서 띄울 수 없으므로 전송만 바꾼다 — `SubprocessTransport` 가
템플릿의 실제 `handle` 을 **별도 프로세스**(`python -I business_runner --once`)로 돌린다.
엔진·호출기·계약 검사·마스킹·기록은 운영과 같은 코드다.
"""
import json
import re
import shutil
import time
from types import SimpleNamespace

import pytest

from tybot import bot_profile, bot_repository, business_code
from tybot.access import RequestContext
from tybot.answer import AnswerEngine
from tybot.business_store import Deployment
from tybot.intent import Intent

QUESTION = "수량 3 단가 1200 합계 알려줘"


class FakeRouter:
    """공통 gateway 대역. 받은 메시지를 남기고, 업무 코드 결과의 합계를 그대로 답한다."""

    def __init__(self):
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        found = re.search(r"합계 ([0-9,]+)", messages[-1].content)
        text = f"계산 결과 합계는 {found[1]}입니다." if found else "결과 없음"
        return SimpleNamespace(text=text, model="fake-model", cost_usd=0.002, raw=None)


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(bot_repository.TEMPLATE, root)
    return root


def inspected(root):
    raw = bot_repository.inspect(root, key="example-bot", repo="https://github.com/example/test-bot",
                                 tag="v0.1.0", commit="a" * 40)
    return raw, bot_profile.validate(raw)


def deployment(spec, **changes):
    values = dict(enabled=True, state="running", health="ok", revision=1,
                  image_digest="sha256:" + "b" * 64, business_sha256=spec.sha256,
                  hmac_ciphertext=b"unused")
    values.update(changes)
    return Deployment(**values)


def make_client(root, profile, *, records=None, employee="E1234", transport=None, **changes):
    spec = profile.business
    found = deployment(spec, **changes)
    sent = []
    real = transport or business_code.SubprocessTransport(root, source_sha256=spec.sha256)

    def recording(key, body, headers, timeout):
        sent.append(json.loads(body))
        return real(key, body, headers, timeout)

    client = business_code.BusinessCodeClient(
        key=profile.key, revision=1, spec=spec,
        deployment=lambda key: found,
        transport=recording,
        secret=lambda dep: b"fake-secret",
        employee=lambda ws, user: employee,
        record=(records.append if records is not None else lambda audit: None),
    )
    return client, sent


def engine(router, client):
    return AnswerEngine(object(), router, business_code=client, summary_engine="internal")


CTX = RequestContext(workspace="ws", channel_id="C1", user_id="U1")


def test_approved_handler_runs_through_the_normal_answer_entry_and_shapes_the_answer(source):
    _raw, profile = inspected(source)
    records = []
    client, sent = make_client(source, profile, records=records)
    router = FakeRouter()

    ans = engine(router, client).respond(QUESTION, CTX)

    assert ans.reason == "answered"
    assert "3,600" in ans.text  # 격리 프로세스가 계산한 값이 답에 들어갔다
    assert ans.cost_usd == pytest.approx(0.002)  # 공통 gateway 비용이 답에 실린다
    assert ans.citations == ["승인된 업무 코드 example-bot v0.1.0 (판 1)"]
    assert ans.evidence_refs == []  # 후속 질문이 이 답을 원문처럼 다시 열지 않는다
    messages, kwargs = router.calls[0]
    assert "<업무코드결과" in messages[-1].content and "3,600" in messages[-1].content
    assert "업무 코드 결과 규칙" in messages[0].content
    assert kwargs.get("cache_scope") is None
    # 사번은 업무 코드에는 가고, 모델 입력에는 없다.
    assert sent[0]["context"]["requester"] == {"slack_user": "U1", "employee_id": "E1234"}
    assert sent[0]["version"] == "0.1.0"
    assert all("E1234" not in str(m.content) for m in messages)
    # 기록은 메타데이터만.
    assert ans.business_call["status"] == "ok"
    assert set(records[0]) == {"request_id", "bot", "revision", "version", "status",
                               "error_code", "elapsed_ms", "result_bytes", "masked"}
    assert "3,600" not in json.dumps(records, ensure_ascii=False)


def test_not_applicable_falls_back_to_the_normal_path(source):
    _raw, profile = inspected(source)
    client, _sent = make_client(source, profile)
    ans = engine(FakeRouter(), client).respond("안녕", CTX, Intent("smalltalk"))
    assert ans.reason == "smalltalk"
    assert ans.business_call["status"] == "not_applicable"
    assert business_code.FAILED_NOTICE not in ans.text


@pytest.mark.parametrize(("changes", "code"), [
    ({"business_sha256": "c" * 64}, "version-mismatch"),  # 다른 업무 코드가 떠 있다
    ({"revision": 2}, "version-mismatch"),  # 되돌리기 뒤 재시작 전
    ({"health": "error"}, "unhealthy"),
    ({"state": "deploying"}, "unhealthy"),
])
def test_unapproved_or_unhealthy_deployment_is_never_called(source, changes, code):
    _raw, profile = inspected(source)
    client, sent = make_client(source, profile, **changes)
    ans = engine(FakeRouter(), client).respond(QUESTION, CTX, Intent("smalltalk"))
    assert sent == []
    assert ans.business_call["error_code"] == code
    assert business_code.FAILED_NOTICE in ans.text


def test_disabled_code_is_skipped_quietly(source):
    _raw, profile = inspected(source)
    records = []
    client, sent = make_client(source, profile, records=records, enabled=False)
    ans = engine(FakeRouter(), client).respond(QUESTION, CTX, Intent("smalltalk"))
    assert sent == [] and records == []
    assert ans.business_call["status"] == "skipped"
    assert business_code.FAILED_NOTICE not in ans.text


def test_tampered_response_from_another_build_is_refused(source):
    _raw, profile = inspected(source)
    real = business_code.SubprocessTransport(source, source_sha256="d" * 64)
    client, _sent = make_client(source, profile, transport=real)
    call = client(QUESTION, CTX)
    assert (call.status, call.error_code) == ("failed", "version-mismatch")


def test_permission_unverified_context_is_not_forwarded(source):
    _raw, profile = inspected(source)
    client, sent = make_client(source, profile)
    call = client(QUESTION, RequestContext(workspace="ws", user_id="U1",
                                           permission_unverified=True))
    assert call.status == "skipped" and sent == []


def write_handler(root, body):
    (root / "business" / "handler.py").write_text(body, encoding="utf-8")


def test_timeout_is_bounded_and_falls_back(source):
    write_handler(source, "import time\n\ndef handle(request):\n    time.sleep(30)\n")
    _raw, profile = inspected(source)
    raw_spec = profile.business
    fast = bot_profile.BusinessSpec(**{**raw_spec.__dict__, "timeout_seconds": 1})
    profile = bot_profile.BotProfile(**{**profile.__dict__, "business": fast})
    client, _sent = make_client(source, profile)
    started = time.monotonic()
    ans = engine(FakeRouter(), client).respond(QUESTION, CTX, Intent("smalltalk"))
    assert time.monotonic() - started < 10
    assert ans.business_call["error_code"] == "timeout"
    assert business_code.FAILED_NOTICE in ans.text


def test_oversized_result_is_refused(source):
    write_handler(source, "def handle(request):\n"
                  "    return {\"status\": \"ok\", \"summary\": \"x\", \"data\": {\"b\": \"y\" * 20000}}\n")
    _raw, profile = inspected(source)
    call = make_client(source, profile)[0](QUESTION, CTX)
    assert (call.status, call.error_code) == ("failed", "result-too-large")
    assert call.summary == "" and call.data_text == ""


def test_handler_exception_does_not_leak_its_message(source):
    write_handler(source, "def handle(request):\n"
                  "    raise RuntimeError(request[\"question\"])\n")
    _raw, profile = inspected(source)
    router = FakeRouter()
    ans = engine(router, make_client(source, profile)[0]).respond(QUESTION, CTX, Intent("smalltalk"))
    assert ans.business_call["error_code"] == "handler-exception"
    assert "단가 1200" not in json.dumps(ans.business_call, ensure_ascii=False)
    assert router.calls == []


def test_pii_and_employee_id_are_masked_before_the_model(source):
    write_handler(source, "def handle(request):\n"
                  "    who = request[\"context\"][\"requester\"][\"employee_id\"]\n"
                  "    return {\"status\": \"ok\", \"summary\": \"담당 \" + who + \" 연락 010-1234-5678\","
                  " \"data\": {\"rrn\": \"900101-1234567\"}}\n")
    _raw, profile = inspected(source)
    router = FakeRouter()
    ans = engine(router, make_client(source, profile)[0]).respond(QUESTION, CTX)
    prompt = router.calls[0][0][-1].content
    assert "E1234" not in prompt and "010-1234-5678" not in prompt and "900101-1234567" not in prompt
    assert ans.business_call["masked"] is True


def test_required_employee_id_refuses_unverified_requester(source):
    path = source / "bot.toml"
    path.write_text(path.read_text(encoding="utf-8").replace(
        "capabilities = [\"question\"]", "capabilities = [\"question\", \"requires_employee_id\"]"),
        encoding="utf-8")
    _raw, profile = inspected(source)
    client, sent = make_client(source, profile, employee=None)
    call = client(QUESTION, CTX)
    assert (call.status, call.error_code) == ("failed", "employee-id-unverified") and sent == []


def test_question_is_not_forwarded_without_the_capability(source):
    path = source / "bot.toml"
    path.write_text(path.read_text(encoding="utf-8").replace(
        "capabilities = [\"question\"]", "capabilities = []"), encoding="utf-8")
    _raw, profile = inspected(source)
    client, sent = make_client(source, profile)
    assert client(QUESTION, CTX).status == "not_applicable"
    assert sent[0]["question"] == ""


def test_busy_slots_refuse_without_waiting(source):
    _raw, profile = inspected(source)
    client, sent = make_client(source, profile)
    for _ in range(business_code.CONCURRENCY):
        client._slots.acquire()
    assert client(QUESTION, CTX).error_code == "busy" and sent == []


def test_production_client_uses_the_isolation_socket_not_a_subprocess(source):
    _raw, profile = inspected(source)
    client = business_code.client_for(profile, 3)
    assert isinstance(client._transport, business_code.UnixSocketTransport)
    assert client.revision == 3 and client.version == "0.1.0"
    assert business_code.client_for(bot_profile.builtin("tybot"), 0) is None


def test_shared_runtime_binds_the_client_to_the_loaded_revision(source):
    _shared_runtime_binding(source)


def test_main_tybot_calls_bound_code_only_in_bound_workspaces(source):
    _raw, profile = inspected(source)
    records = []
    client, sent = make_client(source, profile, records=records)
    binding = business_code.Binding("example-bot", 1, profile.business, frozenset({"ws"}))
    dispatcher = business_code.BusinessDispatcher(
        bindings=lambda: [binding], make_client=lambda b: client)
    router = FakeRouter()
    tybot = engine(router, dispatcher)

    ans = tybot.respond(QUESTION, CTX)
    assert ans.reason == "answered" and "3,600" in ans.text
    assert ans.citations == ["승인된 업무 코드 example-bot v0.1.0 (판 1)"]

    other = tybot.respond("안녕", RequestContext(workspace="other", user_id="U1"), Intent("smalltalk"))
    assert other.business_call == {} and len(sent) == 1  # 연결하지 않은 워크스페이스는 부르지 않는다


def test_main_tybot_without_bindings_behaves_as_before(source):
    dispatcher = business_code.BusinessDispatcher(bindings=lambda: [])
    ans = engine(FakeRouter(), dispatcher).respond("안녕", CTX, Intent("smalltalk"))
    assert ans.reason == "smalltalk" and ans.business_call == {}


def test_several_bindings_each_decide_applicability(source):
    _raw, profile = inspected(source)
    first, _ = make_client(source, profile)
    not_mine = business_code.BusinessCall("not_applicable", "other-bot", 2, "0.2.0", "r")
    bindings = [business_code.Binding("example-bot", 1, profile.business, frozenset({"ws"})),
                business_code.Binding("other-bot", 2, profile.business, frozenset({"ws"}))]
    clients = {"example-bot": first, "other-bot": lambda q, ctx: not_mine}
    dispatcher = business_code.BusinessDispatcher(
        bindings=lambda: bindings, make_client=lambda b: clients[b.key])
    call = dispatcher(QUESTION, CTX)
    assert call.status == "ok" and call.citations() == [
        "승인된 업무 코드 example-bot v0.1.0 (판 1)"]
    assert [c["status"] for c in call.audit()["calls"]] == ["ok", "not_applicable"]


def test_binding_store_failure_never_calls_code():
    def broken():
        raise RuntimeError("db down")

    dispatcher = business_code.BusinessDispatcher(bindings=broken)
    assert dispatcher(QUESTION, CTX) is None


class _Rows:
    def __init__(self, rows):
        self.rows = rows
        self.sql = []

    def transaction(self):
        from contextlib import nullcontext

        return nullcontext()

    def execute(self, sql, params=()):
        self.sql.append(sql)
        return self

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


def test_active_bindings_use_the_approved_revision_and_skip_tampered_bodies(source):
    from tybot import business_store

    raw, profile = inspected(source)
    tampered = json.loads(json.dumps(raw))
    tampered["business"]["sha256"] = "f" * 64
    rows = [
        {"bot_key": "example-bot", "workspaces": ["ws"], "active_revision": 4, "body": raw},
        {"bot_key": "example-bot", "workspaces": ["ws"], "active_revision": 5, "body": tampered},
    ]
    found = business_store.active_bindings(conn=_Rows(rows))
    assert [(b.key, b.revision, b.spec.sha256, b.workspaces) for b in found] == [
        ("example-bot", 4, profile.business.sha256, frozenset({"ws"}))]


def test_binding_requires_an_approved_revision_with_business_code(source):
    from tybot import business_store
    from tybot.bot_profile import BotProfileError

    with pytest.raises(BotProfileError, match="business-approval-required"):
        business_store.bind_tybot("example-bot", workspaces=["ws"], actor="a",
                                  conn=_Rows([]))
    with pytest.raises(BotProfileError, match="invalid-value"):
        business_store.bind_tybot("example-bot", workspaces=["../x"], actor="a",
                                  conn=_Rows([]))


def test_repeated_timeouts_do_not_accumulate_work(source):
    """마감을 넘긴 전송이 슬롯을 쥐고 있는 동안 새 호출은 기다리지 않고 busy 다."""
    import threading

    _raw, profile = inspected(source)
    fast = bot_profile.BusinessSpec(**{**profile.business.__dict__, "timeout_seconds": 1})
    release = threading.Event()
    started = []

    def hung(key, body, headers, timeout):
        started.append(1)
        release.wait(30)
        raise TimeoutError

    client, _sent = make_client(source, bot_profile.BotProfile(
        **{**profile.__dict__, "business": fast}), transport=hung)
    codes = [client(QUESTION, CTX).error_code for _ in range(business_code.CONCURRENCY + 3)]
    assert codes[: business_code.CONCURRENCY] == ["timeout"] * business_code.CONCURRENCY
    assert codes[business_code.CONCURRENCY:] == ["busy"] * 3
    assert len(started) == business_code.CONCURRENCY  # 밀린 전송이 쌓이지 않았다
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and client._slots._value < business_code.CONCURRENCY:
        time.sleep(0.05)
    assert client._slots._value == business_code.CONCURRENCY  # 끝나면 슬롯이 돌아온다


def test_transport_threads_never_block_shutdown(source):
    import threading

    _raw, profile = inspected(source)
    fast = bot_profile.BusinessSpec(**{**profile.business.__dict__, "timeout_seconds": 1})
    gate = threading.Event()
    client, _ = make_client(source, bot_profile.BotProfile(
        **{**profile.__dict__, "business": fast}),
        transport=lambda *args: gate.wait(30))
    client(QUESTION, CTX)
    assert all(t.daemon for t in threading.enumerate() if t.name.startswith("biz-"))
    gate.set()


def _shared_runtime_binding(source):
    from tybot import bot_profile_store, profile_bots

    _raw, profile = inspected(source)
    engines, bound = [], []

    class Router:
        def with_default_model(self, model):
            return self

    def make_engine(*args, **kwargs):
        engines.append(kwargs)
        return SimpleNamespace(**kwargs)

    results = profile_bots.build_profile_bots(
        taken=[], tybot_configs={}, labels={"ws": "가짜"}, store=object(), router=Router(),
        make_bot=lambda cfg, **kwargs: SimpleNamespace(),
        make_engine=make_engine,
        make_qa_log=lambda key: None,
        specialist_factory=lambda router, model: None,
        distinct=lambda *args, **kwargs: None,
        archive_dir="unused",
        read_keys=lambda: ["example-bot"],
        resolve=lambda key: bot_profile_store.Loaded(profile, 5, True, ""),
        record=lambda key, loaded: None,
        catalog=lambda: [{"key": "example-bot", "category": "orchestrator",
                          "slack_connectable": True, "state": "active"}],
        workspaces=lambda key: ["ws"],
        tokens=lambda ws, key: ("xoxb-fake", "xapp-fake"),
        make_business=lambda p, revision: bound.append((p.key, revision)) or "client",
    )
    assert results[0].created, results[0].code
    assert bound == [("example-bot", 5)]
    assert engines[0]["business_code"] == "client"
