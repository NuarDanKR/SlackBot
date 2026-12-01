"""관리 콘솔 읽기 API.

DB 없이 아카이브 MD·감사기록에서 화면 데이터를 만드는 경로를 검증한다.
특히 **권한으로 응답이 좁혀지는지**와 **내려보내면 안 되는 것이 새지 않는지**를 본다.

## fastapi 가 없으면 이 파일 전체를 건너뛴다
콘솔 백엔드는 **선택 의존성**이다(`pip install -e ".[console]"`). 봇만 돌리는 서버에는
fastapi 가 없다. 그런데 이 파일이 최상단에서 fastapi 를 import 하면 **수집 단계에서 오류가
나고 pytest 가 통째로 멈춘다.** 자동 배포(`deploy/update.sh`)는 테스트 통과를 게이트로 쓰므로,
봇과 무관한 콘솔 의존성 때문에 봇 배포가 막힌다.

`importorskip` 은 조용히 빠지는 것이 아니라 **skip 으로 보고**되므로, 콘솔을 돌리는 서버에서
의존성이 빠진 경우도 결과에 드러난다.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="콘솔 백엔드 선택 의존성 — pip install -e '.[console]'")
pytest.importorskip("httpx", reason="fastapi TestClient 가 httpx 를 쓴다")

from fastapi.testclient import TestClient

from tybot.console import app as console_app
from tybot.console import auth
from tybot.console.auth import AuthConfigurationError, Authenticator, account, hash_password

KST = timezone(timedelta(hours=9))

OWNER_PW = "owner-pass"
MEMBER_PW = "member-pass"
GUEST_PW = "guest-pass"
ACCOUNTS = [
    account("dan@taeyoung.com", hash_password(OWNER_PW), "dan", "admin"),
    account(
        "sh.kim@taeyoung.com", hash_password(MEMBER_PW), "sukhyun", "developer", ["fin"]
    ),
    account("guest@taeyoung.com", hash_password(GUEST_PW), "guest", "guest", ["fin"]),
]

DOC_FIN = """---
workspace: fin
channel: "#팀_자금(ABB540)_주간보고"
visibility: private
acl: [#팀_자금(ABB540)_주간보고]
share_with: [mgmt]
doc_count: 3
last_ingested: {stamp}
---

## 요약 (사람이 관리, 봇은 수정 금지)
- 8월 3주 기성 청구

## 원문 (자동 취합, 편집 금지)
> [{day} 09:12] 김수현: 김해외동 3차 기성 청구서 접수했습니다
> [{day} 09:31] 김수현: [첨부:변환] 기성내역_3차.xlsx (xlsx, 84KB)
> [{day} 10:15] 이순신: 결재 승인 났습니다
"""

DOC_SITE = """---
workspace: site-gimhae
channel: "#현장_김해외동(180182)_채팅방"
visibility: private
acl: [#현장_김해외동(180182)_채팅방]
doc_count: 1
last_ingested: {stamp}
---

## 원문 (자동 취합, 편집 금지)
> [{day} 08:05] 박정호: 3층 슬래브 타설 시작합니다
"""

BROKEN = """워크스페이스 표시가 없는 문서
> [2026-08-21 08:30] 정한길: 일일점검 시작합니다
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    """아카이브·감사기록·규칙 문서를 임시 폴더에 만들고 환경변수를 맞춘다."""
    archive = tmp_path / "archive"
    qa = tmp_path / "qa-log"
    harness = tmp_path / "harness"
    now = datetime.now(KST)
    day = now.date().isoformat()
    stamp = now.isoformat(timespec="minutes")

    for ws, text in (("fin", DOC_FIN), ("site-gimhae", DOC_SITE)):
        d = archive / "channels" / ws
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{ws}-채널.md").write_text(text.format(day=day, stamp=stamp), encoding="utf-8")
    broken_dir = archive / "channels" / "safety"
    broken_dir.mkdir(parents=True, exist_ok=True)
    (broken_dir / "점검.md").write_text(BROKEN, encoding="utf-8")

    (harness / "fin").mkdir(parents=True, exist_ok=True)
    (harness / "fin" / "rules.md").write_text("# 자금팀 답변 규칙\n- 금액은 원문 그대로\n", encoding="utf-8")
    (harness / "mgmt").mkdir(parents=True, exist_ok=True)
    (harness / "mgmt" / "glossary.md").write_text("# 용어 사전\n", encoding="utf-8")

    qa.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "ts": f"{day}T09:20:00+09:00",
            "workspace": "fin",
            "channel": "#팀_자금(ABB540)_주간보고",
            "user": "U1",
            "user_name": "김수현",
            "question": "기성금 얼마야?",
            "answer": "3억 2천만원입니다",
            "intent_kind": "search",
            "intent_source": "llm",
            "reason": "answered",
            "hits": 4,
            "model": "claude-sonnet-5",
            "cost_usd": 0.021,
            "elapsed_ms": 2400,
        },
        {
            "ts": f"{day}T10:05:00+09:00",
            "workspace": "site-gimhae",
            "channel": "#현장",
            "user": "U2",
            "user_name": "박정호",
            "question": "타설 언제야?",
            "answer": "8월 18일입니다",
            "intent_kind": "summary",
            "intent_source": "llm",
            "reason": "answered",
            "hits": 12,
            "model": "claude-sonnet-5",
            "cost_usd": 0.035,
            "elapsed_ms": 3100,
        },
    ]
    with (qa / f"qa-{day[:7]}.jsonl").open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    monkeypatch.setenv("ARCHIVE_DIR", str(archive))
    monkeypatch.setenv("QA_LOG_DIR", str(qa))
    monkeypatch.setenv("HARNESS_DIR", str(harness))
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ENV_SETTINGS_PATH", str(tmp_path / "state" / "config" / "managed.env"))
    monkeypatch.setenv("WORKSPACES", "fin,site-gimhae,mgmt")
    monkeypatch.setenv("WORKSPACE_LABEL_FIN", "자금팀")
    monkeypatch.setenv("WORKSPACE_LABEL_SITE_GIMHAE", "현장 김해외동(180182)")
    monkeypatch.setenv("WORKSPACE_LABEL_MGMT", "경영본부")
    monkeypatch.setenv("ROOT_WORKSPACES", "mgmt")
    monkeypatch.setenv("CROSS_WS_READ", "mgmt:fin|site-gimhae")
    monkeypatch.setenv("DAILY_COST_LIMIT_USD", "10")
    monkeypatch.delenv("COST_STATE_PATH", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    console_app.reset_state()
    auth = Authenticator(accounts=ACCOUNTS, secret="test-secret")
    console_app.app.dependency_overrides[console_app.authenticator] = lambda: auth
    yield tmp_path
    console_app.app.dependency_overrides.clear()
    console_app.reset_state()


@pytest.fixture
def client(env):
    return TestClient(console_app.app)


def _login(client, email: str, password: str) -> dict:
    """로그인하고 세션 쿠키를 헤더로 돌려준다.

    TestClient 는 쿠키를 자동으로 들고 다니지만, 테스트마다 어느 계정으로 보내는지
    분명히 보이도록 헤더를 직접 만든다.
    """
    r = client.post("/api/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    cookie = r.cookies.get("tybot_console")
    assert cookie
    client.cookies.clear()  # 다음 호출이 자동 쿠키에 기대지 않게 한다
    return {"Cookie": f"tybot_console={cookie}"}


def owner(client):
    return _login(client, "dan@taeyoung.com", OWNER_PW)


def member(client):
    return _login(client, "sh.kim@taeyoung.com", MEMBER_PW)


def guest(client):
    return _login(client, "guest@taeyoung.com", GUEST_PW)


def test_summary_review_rounds_include_workspace_scoped_schedule(client, monkeypatch):
    seen = []
    monkeypatch.setattr(console_app.summary_review_store, "rounds", lambda ws: [])

    def fake_schedule(workspaces):
        seen.append(workspaces)
        return {
            "channels": 1,
            "due": 0,
            "waiting": 1,
            "nextSendAt": "16:00",
            "timezone": "Asia/Seoul",
        }

    monkeypatch.setattr(console_app.summary_review_store, "schedule", fake_schedule)

    response = client.get("/api/summary-review/rounds", headers=member(client))

    assert response.status_code == 200
    assert response.json()["schedule"]["nextSendAt"] == "16:00"
    assert seen == [["fin"]]


# --- 인증 -----------------------------------------------------------------

def test_without_login_is_rejected(client):
    assert client.get("/api/status").status_code == 401


def test_tampered_session_is_rejected(client):
    """서명이 맞지 않는 쿠키는 거절한다 — 값을 지어내 관리자가 될 수 없어야 한다."""
    r = client.get("/api/status", headers={"Cookie": "tybot_console=ZGFu.aaaa"})
    assert r.status_code == 401
    assert "서명" in r.json()["detail"] or "올바르지 않" in r.json()["detail"]


def test_wrong_password_is_rejected(client):
    r = client.post(
        "/api/login", json={"email": "dan@taeyoung.com", "password": "틀린비번"}
    )
    assert r.status_code == 401
    # 이메일이 등록됐는지 알려 주지 않는다.
    assert r.json()["detail"] == "아이디 또는 비밀번호가 맞지 않습니다."


def test_unknown_user_gives_same_message(client):
    r = client.post("/api/login", json={"email": "nobody@example.com", "password": "아무거나"})
    assert r.status_code == 401
    assert r.json()["detail"] == "아이디 또는 비밀번호가 맞지 않습니다."


def test_login_sets_httponly_cookie(client):
    r = client.post(
        "/api/login", json={"email": "dan@taeyoung.com", "password": OWNER_PW}
    )
    assert r.status_code == 200
    raw = r.headers["set-cookie"]
    assert "HttpOnly" in raw  # 화면 스크립트가 읽지 못하게
    assert "SameSite=strict" in raw  # 다른 사이트에서 요청을 보낼 수 없게


def test_logout_clears_session(client):
    headers = owner(client)
    assert client.get("/api/me", headers=headers).status_code == 200
    client.post("/api/logout")
    # 쿠키를 지웠으므로 자동 쿠키로는 더 이상 들어갈 수 없다
    client.cookies.clear()
    assert client.get("/api/me").status_code == 401


def test_health_needs_no_token(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_me_reports_role(client):
    assert client.get("/api/me", headers=owner(client)).json()["role"] == "admin"
    m = client.get("/api/me", headers=member(client)).json()
    assert m["role"] == "developer"
    assert m["workspaces"] == ["fin"]
    assert client.get("/api/me", headers=guest(client)).json()["role"] == "guest"


def test_proxy_mode_uses_forwarded_email(env):
    console_app.app.dependency_overrides[console_app.authenticator] = lambda: Authenticator(
        mode="proxy", accounts=ACCOUNTS, secret="test-secret"
    )
    c = TestClient(console_app.app)
    r = c.get("/api/me", headers={"X-Forwarded-Email": "dan@taeyoung.com"})
    assert r.status_code == 200
    assert r.json()["role"] == "admin"
    assert c.get("/api/me", headers={"X-Forwarded-Email": "nobody@x.com"}).status_code == 401


# --- 데이터 현황 -----------------------------------------------------------

def test_status_lists_workspaces_from_archive(client):
    rows = client.get("/api/status", headers=owner(client)).json()["workspaces"]
    keys = {r["key"] for r in rows}
    assert {"fin", "site-gimhae", "mgmt", "safety"} <= keys

    fin = next(r for r in rows if r["key"] == "fin")
    assert fin["label"] == "자금팀"
    assert fin["docs"] == 1
    assert fin["rawLines"] == 3
    assert fin["lastIngestedAt"] is not None
    assert len(fin["courses"]) == 30
    assert fin["courses"][-1]["lines"] == 3  # 오늘 3줄
    assert fin["answersToday"] == 1
    assert fin["answerErrorsToday"] == 0
    assert fin["answerHealth"] == "ok"
    assert fin["errorHealth"] == "ok"

    mgmt = next(r for r in rows if r["key"] == "mgmt")
    assert mgmt["answersToday"] == 0
    assert mgmt["answerHealth"] == "unknown"
    assert mgmt["errorHealth"] == "unknown"


def test_status_marks_today_answer_errors(client, env):
    day = datetime.now(KST).date().isoformat()
    path = env / "qa-log" / f"qa-{day[:7]}.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "ts": f"{day}T11:15:00+09:00",
            "workspace": "fin",
            "reason": "runtime",
            "hits": 0,
            "elapsed_ms": 18000,
            "error": "RuntimeError",
        }, ensure_ascii=False) + "\n")

    rows = client.get("/api/status", headers=owner(client)).json()["workspaces"]
    fin = next(r for r in rows if r["key"] == "fin")
    assert fin["answersToday"] == 2
    assert fin["answerErrorsToday"] == 1
    # A failed answer with zero recorded hits is not a successful no-hit answer.
    # Counting it in both buckets makes one incident look like two conditions.
    assert fin["noHitAnswersToday"] == 0
    assert fin["slowAnswersToday"] == 1
    assert fin["answerHealth"] == "bad"
    assert fin["errorHealth"] == "bad"


def test_status_marks_a_delivered_specialist_failure_as_bad(client, env):
    day = datetime.now(KST).date().isoformat()
    path = env / "qa-log" / f"qa-{day[:7]}.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "ts": f"{day}T15:54:35+09:00",
            "workspace": "fin",
            "reason": "specialist_unavailable",
            "hits": 42,
            "elapsed_ms": 318_700,
            "final_responder": "none",
            "specialist_error_code": "specialist-timeout:external-v3",
        }, ensure_ascii=False) + "\n")

    rows = client.get("/api/status", headers=owner(client)).json()["workspaces"]
    fin = next(row for row in rows if row["key"] == "fin")
    assert fin["answerErrorsToday"] == 1
    assert fin["noHitAnswersToday"] == 0
    assert fin["answerHealth"] == "bad"
    assert fin["errorHealth"] == "bad"


def test_status_marks_broken_documents(client):
    rows = client.get("/api/status", headers=owner(client)).json()["workspaces"]
    safety = next(r for r in rows if r["key"] == "safety")
    assert safety["brokenDocs"] == 1
    assert safety["health"] == "stalled"  # 근거로 쓸 수 있는 원문이 없다


def test_connected_is_unknown_without_heartbeat(client):
    """봇 상태 파일이 없으면 '연결 끊김'이 아니라 '모름'이어야 한다."""
    rows = client.get("/api/status", headers=owner(client)).json()["workspaces"]
    assert all(r["connected"] is None for r in rows)


def test_connected_reads_bot_heartbeat(client, env):
    from tybot import heartbeat

    heartbeat.write(
        heartbeat.BotStatus(
            workspace="fin",
            connected=True,
            realtime=True,
            channels=7,
            uninvited_channels=2,
            spend_today_usd=0.62,
            limit_usd=2.0,
            started_at=heartbeat.now_iso(),
            updated_at=heartbeat.now_iso(),
        )
    )
    rows = client.get("/api/status", headers=owner(client)).json()["workspaces"]
    fin = next(r for r in rows if r["key"] == "fin")
    assert fin["connected"] is True
    assert fin["channels"] == 7
    assert fin["uninvitedChannels"] == 2
    assert fin["limitUsd"] == 2.0


def test_stale_heartbeat_is_not_trusted(client, env):
    """오래된 상태 파일을 그대로 믿으면 죽은 봇이 '연결됨'으로 보인다."""
    from tybot import heartbeat

    old = (datetime.now(KST) - timedelta(hours=2)).isoformat(timespec="seconds")
    heartbeat.write(
        heartbeat.BotStatus(
            workspace="fin",
            connected=True,
            realtime=True,
            channels=7,
            uninvited_channels=0,
            spend_today_usd=0,
            limit_usd=2.0,
            started_at=old,
            updated_at=old,
        )
    )
    rows = client.get("/api/status", headers=owner(client)).json()["workspaces"]
    fin = next(r for r in rows if r["key"] == "fin")
    assert fin["connected"] is None


def test_member_sees_only_own_workspace(client):
    rows = client.get("/api/status", headers=member(client)).json()["workspaces"]
    assert {r["key"] for r in rows} == {"fin"}


def test_guest_can_read_only_scoped_data_views(client):
    headers = guest(client)
    status = client.get("/api/status", headers=headers)
    usage = client.get("/api/usage", headers=headers)
    collected = client.get("/api/collected", headers=headers)
    assert status.status_code == usage.status_code == collected.status_code == 200
    assert {row["key"] for row in status.json()["workspaces"]} == {"fin"}
    assert {row["workspace"] for row in collected.json()["docs"]} == {"fin"}
    path = collected.json()["docs"][0]["path"]
    assert (
        client.get("/api/collected/content", params={"path": path}, headers=headers).status_code
        == 403
    )


# --- 사용량 ---------------------------------------------------------------

def test_usage_totals(client):
    u = client.get("/api/usage", headers=owner(client)).json()
    assert u["calls"] == 2
    assert u["callsToday"] == 2
    assert u["spentUsd"] == pytest.approx(0.056)
    assert u["limitUsd"] == 10.0
    assert {w["key"] for w in u["byWorkspace"]} == {"fin", "site-gimhae"}


def test_answer_views_accept_a_date_range(client, env):
    today = datetime.now(KST).date()
    previous = today - timedelta(days=1)
    path = env / "qa-log" / f"qa-{previous.isoformat()[:7]}.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "ts": f"{previous.isoformat()}T08:30:00+09:00",
            "workspace": "fin",
            "intent_kind": "search",
            "intent_source": "llm",
            "reason": "answered",
            "hits": 2,
            "model": "claude-sonnet-5",
            "cost_usd": 0.012,
            "elapsed_ms": 1200,
        }, ensure_ascii=False) + "\n")

    params = {"start": previous.isoformat(), "end": today.isoformat()}
    usage = client.get("/api/usage", params=params, headers=owner(client)).json()
    assert usage["periodStart"] == previous.isoformat()
    assert usage["periodEnd"] == today.isoformat()
    assert usage["periodDays"] == 2
    assert usage["isToday"] is False
    assert usage["calls"] == 3
    assert usage["spentUsd"] == pytest.approx(0.068)

    questions = client.get("/api/questions", params=params, headers=member(client)).json()
    assert len(questions["questions"]) == 2
    assert questions["questions"][0]["logAt"].startswith(today.isoformat())

    overview = client.get(
        "/api/dashboards/answers", params=params, headers=member(client)
    ).json()
    assert overview["calls"] == 2
    assert overview["periodStart"] == previous.isoformat()


def test_answer_date_range_is_validated(client):
    today = datetime.now(KST).date()
    response = client.get(
        "/api/usage",
        params={"start": today.isoformat(), "end": (today - timedelta(days=1)).isoformat()},
        headers=owner(client),
    )
    assert response.status_code == 422
    assert "시작일" in response.json()["detail"]


def test_usage_never_returns_question_text(client):
    """질문·답변 본문은 감사기록에 있지만 화면으로 내려보내지 않는다."""
    body = client.get("/api/usage", headers=owner(client)).text
    assert "기성금 얼마야" not in body
    assert "3억 2천만원입니다" not in body
    assert "김수현" not in body


def test_answer_quality_evidence_is_admin_only_and_audited(client, monkeypatch):
    captured = []
    monkeypatch.setattr(console_app, "_audit_event", lambda **kw: captured.append(kw))
    monkeypatch.setattr(
        console_app.reader,
        "_read_qa_records",
        lambda _days: [
            {
                "ts": "2026-09-07T09:00:00+09:00",
                "workspace": "fin",
                "question": "기성금 얼마야?",
                "hits": 4,
                "citations": ["#finance"],
                "model": "claude-sonnet-5",
                "elapsed_ms": 800,
                "error": "",
            },
            {
                "ts": "2026-09-07T10:00:00+09:00",
                "workspace": "fin",
                "question": "검색 결과가 왜 없지?",
                "hits": 0,
                "citations": [],
                "model": "claude-sonnet-5",
                "elapsed_ms": 900,
                "error": "",
            },
        ],
    )

    assert client.get("/api/diagnostics/answers/evidence", headers=member(client)).status_code == 403
    response = client.get("/api/diagnostics/answers/evidence", headers=owner(client))

    assert response.status_code == 200
    assert any(item["question"] == "기성금 얼마야?" for item in response.json()["items"]) is False
    assert response.json()["items"][0]["question"] == "검색 결과가 왜 없지?"
    assert response.json()["items"][0]["reason"] == "no_hits"
    # 정상·빠른·근거 있는 질문은 상세 원인 목록에 포함하지 않는다.
    assert all(item["hits"] == 0 or item["error"] or item["elapsedMs"] > 15_000 for item in response.json()["items"])
    assert captured and captured[0]["action"] == "read-evidence"
    assert "question" not in captured[0]["metadata"]


def test_usage_recent_includes_timestamp_for_error_log_lookup(client):
    recent = client.get("/api/usage", headers=owner(client)).json()["recent"]

    assert recent
    for row in recent:
        assert datetime.fromisoformat(row["logAt"]).tzinfo is not None


def test_usage_is_scoped_for_member(client):
    u = client.get("/api/usage", headers=member(client)).json()
    assert {w["key"] for w in u["byWorkspace"]} == {"fin"}
    assert u["callsToday"] == 1
    assert u["spentUsd"] == pytest.approx(0.021)


def test_usage_aggregates_are_scoped_too(client):
    """목록만 거르고 합계를 그대로 두면 다른 워크스페이스의 사용 패턴이 새어 나간다.

    자금팀 담당자에게는 현장 김해외동의 호출(10:05, $0.035)이 시간대별·모델별 어디에도
    섞이면 안 된다.
    """
    owner_view = client.get("/api/usage", headers=owner(client)).json()
    member_view = client.get("/api/usage", headers=member(client)).json()

    # 관리자에게는 두 워크스페이스가 모두 보인다 (대조군)
    assert owner_view["callsToday"] == 2
    assert {h["hour"] for h in owner_view["byHour"]} == {"09:00", "10:00"}

    # 담당자에게는 자기 호출 한 건만 남는다
    assert {h["hour"] for h in member_view["byHour"]} == {"09:00"}
    assert sum(h["calls"] for h in member_view["byHour"]) == 1
    assert sum(m["calls"] for m in member_view["byModel"]) == 1
    assert sum(m["costUsd"] for m in member_view["byModel"]) == pytest.approx(0.021)
    # 상한도 자기 워크스페이스 기준이어야 한다(전체 합산 상한을 그대로 주면 안 된다)
    assert member_view["limitUsd"] != owner_view["limitUsd"]


def test_usage_baseline_excludes_other_workspaces(client, env):
    """기준선(평소 대비 배수)도 자기 워크스페이스 기록에서만 나와야 한다."""
    import json as _json

    day = (datetime.now(KST) - timedelta(days=1)).date().isoformat()
    month = day[:7]
    path = env / "qa-log" / f"qa-{month}.jsonl"
    rows = [
        {
            # 자정 직후로 둔다. 기준선은 '오늘 이 시각까지 누적' 만 세므로,
            # 08:00 같은 시각을 쓰면 그 시각 이전에 돌린 빌드가 항상 깨진다.
            "ts": f"{day}T00:01:00+09:00",
            "workspace": "site-gimhae",
            "intent_kind": "search",
            "intent_source": "llm",
            "reason": "answered",
            "hits": 1,
            "model": "claude-sonnet-5",
            "cost_usd": 5.0,  # 다른 워크스페이스의 큰 지출
            "elapsed_ms": 100,
        }
    ]
    with path.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(_json.dumps(r, ensure_ascii=False) + "\n")

    member_view = client.get("/api/usage", headers=member(client)).json()
    assert member_view["baselineUsd"] == 0.0  # 자금팀은 어제 기록이 없다
    owner_view = client.get("/api/usage", headers=owner(client)).json()
    assert owner_view["baselineUsd"] == pytest.approx(5.0)


# --- 수집 문서 ------------------------------------------------------------

def test_collected_list_has_no_content(client):
    docs = client.get("/api/collected", headers=owner(client)).json()["docs"]
    assert len(docs) == 3  # 정상 2건 + 형식 오류 1건
    assert all(d["content"] is None for d in docs)
    fin = next(d for d in docs if d["workspace"] == "fin")
    assert fin["lines"] == 3
    assert fin["attachmentLines"] == 1
    assert fin["shareWith"] == ["mgmt"]


def test_collected_list_is_scoped_for_member(client):
    docs = client.get("/api/collected", headers=member(client)).json()["docs"]
    assert {d["workspace"] for d in docs} == {"fin"}


def test_member_cannot_open_document_body(client):
    docs = client.get("/api/collected", headers=member(client)).json()["docs"]
    r = client.get(
        "/api/collected/content", params={"path": docs[0]["path"]}, headers=member(client)
    )
    assert r.status_code == 403
    assert "관리자만" in r.json()["detail"]


def test_owner_opens_document_and_it_is_recorded(client):
    docs = client.get("/api/collected", headers=owner(client)).json()["docs"]
    fin = next(d for d in docs if d["workspace"] == "fin")
    r = client.get("/api/collected/content", params={"path": fin["path"]}, headers=owner(client))
    assert r.status_code == 200
    assert "김해외동 3차 기성 청구서" in r.json()["content"]

    entries = client.get("/api/collected/audit", headers=owner(client)).json()["entries"]
    assert len(entries) == 1
    assert entries[0]["email"] == "dan@taeyoung.com"
    assert entries[0]["path"] == fin["path"]


@pytest.mark.parametrize(
    "bad",
    [
        "../../../etc/passwd",
        "..\\..\\.env",
        "channels/../../.env",
        "channels/fin/../../../secrets.md",
    ],
)
def test_path_traversal_is_refused(client, bad):
    """경로는 사용자가 보내는 값이다. 아카이브 밖 파일이 열리면 안 된다."""
    r = client.get("/api/collected/content", params={"path": bad}, headers=owner(client))
    assert r.status_code == 404


def test_member_cannot_read_audit(client):
    assert client.get("/api/collected/audit", headers=member(client)).status_code == 403


# --- 봇 규칙 문서 ----------------------------------------------------------

def test_harness_files_are_listed(client):
    files = client.get("/api/harness", headers=owner(client)).json()["files"]
    assert {f["workspace"] for f in files} == {"fin", "mgmt"}
    rules = next(f for f in files if f["workspace"] == "fin")
    assert rules["kind"] == "rules"
    assert rules["title"] == "답변 규칙"
    assert "금액은 원문 그대로" in rules["content"]


def test_harness_is_scoped_for_member(client):
    files = client.get("/api/harness", headers=member(client)).json()["files"]
    assert {f["workspace"] for f in files} == {"fin"}


def test_guest_cannot_open_bot_management_apis(client):
    headers = guest(client)
    assert client.get("/api/harness", headers=headers).status_code == 403
    assert client.get("/api/health-report", headers=headers).status_code == 403
    assert client.get("/api/manifest", headers=headers).status_code == 403
    assert client.get("/api/service-logs", headers=headers).status_code == 403
    assert client.get("/api/timers", headers=headers).status_code == 403


def test_developer_can_read_redacted_service_logs(client, monkeypatch):
    monkeypatch.setattr(
        console_app.service_logs,
        "read",
        lambda *, level, limit: [{"level": level, "message": f"최근 {limit}건"}],
    )
    response = client.get(
        "/api/service-logs?level=warning&limit=100", headers=member(client)
    )
    assert response.status_code == 200
    assert response.json()["entries"] == [{"level": "warning", "message": "최근 100건"}]


def test_timer_management_is_admin_only(client, monkeypatch):
    monkeypatch.setattr(console_app.timer_manager, "snapshot", lambda: [])
    assert client.get("/api/timers", headers=owner(client)).status_code == 200
    assert client.get("/api/timers", headers=member(client)).status_code == 403
    assert client.get("/api/timers", headers=guest(client)).status_code == 403


def test_admin_can_enable_timer_with_csrf_and_audit(client, monkeypatch):
    called = {}
    monkeypatch.setattr(
        console_app.timer_manager,
        "apply",
        lambda unit, action, preset: called.update(
            unit=unit, action=action, preset=preset
        )
        or [],
    )
    monkeypatch.setattr(
        console_app.timer_manager,
        "audit",
        lambda actor, email, unit, action, preset, result: called.update(
            actor=actor, email=email, result=result
        ),
    )
    headers = owner(client)
    payload = {"unit": "tybot-collect.timer", "action": "enable"}
    assert client.put("/api/timers/action", json=payload, headers=headers).status_code == 403

    response = client.put(
        "/api/timers/action", json=payload, headers=_write_headers(headers)
    )
    assert response.status_code == 200, response.text
    assert called["unit"] == "tybot-collect.timer"
    assert called["action"] == "enable"
    assert called["email"] == "dan@taeyoung.com"
    assert called["result"] == "applied"


def test_deployment_status_is_visible_to_developers(client):
    assert client.get("/api/deployment", headers=owner(client)).status_code == 200
    assert client.get("/api/deployment", headers=member(client)).status_code == 200
    assert client.get("/api/deployment", headers=guest(client)).status_code == 403


def test_admin_can_deploy_without_approval(client, monkeypatch):
    """서버에 root 로 들어가 update.sh 를 칠 수 있는 사람이다.

    막으면 콘솔을 놔두고 SSH 로 도는 길만 열린다 — 그쪽은 기록이 남지 않는다.
    막는 대신 실행자를 남긴다.
    """
    seen = {}
    monkeypatch.setattr(
        console_app.deploy_request,
        "request_deploy",
        lambda actor, **kw: seen.update(actor=actor, **kw) or {"ok": True},
    )
    monkeypatch.setattr(
        console_app.deploy_request, "console_status", lambda: {"state": "queued"}
    )
    headers = owner(client)

    response = client.put(
        "/api/deployment/request", json={}, headers=_write_headers(headers)
    )

    assert response.status_code == 200
    assert seen["actor"], "누가 배포했는지 남아야 한다"


def test_direct_deployment_still_needs_a_write_token(client):
    """CSRF 로 남의 브라우저가 배포를 시킬 수 있으면 안 된다."""
    assert client.put("/api/deployment/request", json={}, headers=owner(client)).status_code == 403


def test_developer_cannot_deploy_without_approval(client):
    """직접 배포는 관리자만이다. 개발자는 요청→승인을 거친다."""
    response = client.put(
        "/api/deployment/request", json={}, headers=_write_headers(member(client))
    )

    assert response.status_code == 403


def test_developer_can_create_deployment_approval_request(client, monkeypatch):
    called = {}
    monkeypatch.setattr(
        console_app.deploy_approval_store,
        "create_request",
        lambda **values: called.update(values) or 17,
    )
    monkeypatch.setattr(console_app.deploy_approval_store, "list_requests", lambda _allowed: [])
    headers = member(client)
    response = client.put(
        "/api/deploy-requests",
        json={"workspace": "fin", "reason": "검색 오류 수정 배포"},
        headers=_write_headers(headers),
    )

    assert response.status_code == 200, response.text
    assert called["workspace"] == "fin"
    assert called["requester"] == "sh.kim@taeyoung.com"


def test_developer_cannot_request_deployment_for_other_workspace(client, monkeypatch):
    called = False

    def fake_create(**_values):
        nonlocal called
        called = True
        return 1

    monkeypatch.setattr(console_app.deploy_approval_store, "create_request", fake_create)
    response = client.put(
        "/api/deploy-requests",
        json={"workspace": "mgmt", "reason": "다른 조직 변경 배포"},
        headers=_write_headers(member(client)),
    )
    assert response.status_code == 403
    assert called is False


def test_admin_approval_triggers_root_runner_request(client, monkeypatch):
    called = {}
    monkeypatch.setattr(
        console_app.deploy_approval_store,
        "decide_request",
        lambda **_values: {"approved": True, "workspace": "fin"},
    )
    monkeypatch.setattr(console_app.deploy_approval_store, "list_requests", lambda _allowed: [])
    monkeypatch.setattr(
        console_app.deploy_request,
        "request_deploy",
        lambda actor, **values: called.update(actor=actor, **values) or {"ok": True},
    )
    response = client.put(
        "/api/deploy-requests/17/decision",
        json={"decision": "approve", "note": "검토 완료"},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 200, response.text
    assert called["actor"] == "dan@taeyoung.com"
    assert called["approval_id"] == 17


# --- 환경변수 설정 ---------------------------------------------------------

def _write_headers(headers: dict) -> dict:
    return {**headers, "Origin": "http://testserver", "X-TYBot-CSRF": "1"}


def _env_payload(client, headers: dict) -> dict:
    data = client.get("/api/env-settings", headers=headers).json()
    return {
        "realtimeIngest": data["realtimeIngest"],
        "autojoinChannels": data["autojoinChannels"],
        "replyInThread": data["replyInThread"],
        "defaultModel": data["defaultModel"],
    }


def test_env_settings_are_owner_only(client):
    assert client.get("/api/env-settings", headers=member(client)).status_code == 403
    assert client.get("/api/env-settings", headers=owner(client)).status_code == 200
    assert client.get("/api/env-settings", headers=guest(client)).status_code == 403


def test_env_settings_never_return_secrets(client, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN_FIN", "xoxb-secret-value")
    monkeypatch.setenv("SLACK_APP_TOKEN_FIN", "xapp-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-value")
    body = client.get("/api/env-settings", headers=owner(client)).text
    assert "xoxb-" not in body
    assert "xapp-" not in body
    assert "sk-ant-" not in body


def test_owner_saves_validated_env_overlay_and_restart_request(client, env):
    headers = owner(client)
    payload = _env_payload(client, headers)
    payload["replyInThread"] = False

    response = client.put("/api/env-settings", json=payload, headers=_write_headers(headers))
    assert response.status_code == 200, response.text
    assert "REPLY_IN_THREAD" in response.json()["changed"]

    managed = (env / "state" / "config" / "managed.env").read_text(encoding="utf-8")
    assert 'REPLY_IN_THREAD="0"' in managed
    assert 'DEFAULT_MODEL="claude-sonnet-5"' in managed
    assert "WORKSPACES=" not in managed
    assert "ROOT_WORKSPACES=" not in managed
    assert "CROSS_WS_READ=" not in managed
    assert "WORKSPACE_LABEL_" not in managed
    assert "SLACK_BOT_TOKEN" not in managed
    assert (env / "state" / "restart-request.json").is_file()

    audit = (env / "qa-log" / "env-settings.jsonl").read_text(encoding="utf-8")
    assert "REPLY_IN_THREAD" in audit
    assert "xoxb-" not in audit


def test_owner_changes_specialist_tool_time_in_console(client, env):
    headers = owner(client)
    payload = _env_payload(client, headers)
    payload["toolBudgetSeconds"] = 110

    response = client.put("/api/env-settings", json=payload, headers=_write_headers(headers))

    assert response.status_code == 200, response.text
    assert response.json()["toolBudgetSeconds"] == 110
    assert "TYBOT_SPECIALIST_TOOL_SECONDS" in response.json()["changed"]
    managed = (env / "state" / "config" / "managed.env").read_text(encoding="utf-8")
    assert 'TYBOT_SPECIALIST_TOOL_SECONDS="110"' in managed
    assert (env / "state" / "restart-request.json").is_file()


def test_console_rejects_unbounded_specialist_tool_time(client):
    headers = owner(client)
    payload = _env_payload(client, headers)
    for invalid in (0, 121):
        payload["toolBudgetSeconds"] = invalid
        response = client.put("/api/env-settings", json=payload, headers=_write_headers(headers))
        assert response.status_code == 422


def test_owner_can_select_registered_default_model(client, env):
    headers = owner(client)
    payload = _env_payload(client, headers)
    payload["defaultModel"] = "gpt-4o"

    response = client.put("/api/env-settings", json=payload, headers=_write_headers(headers))

    assert response.status_code == 200, response.text
    assert response.json()["defaultModel"] == "gpt-4o"
    managed = (env / "state" / "config" / "managed.env").read_text(encoding="utf-8")
    assert 'DEFAULT_MODEL="gpt-4o"' in managed
    assert "DEFAULT_MODEL" in response.json()["changed"]


def test_owner_cannot_select_unregistered_default_model(client):
    headers = owner(client)
    payload = _env_payload(client, headers)
    payload["defaultModel"] = "invented-model"

    response = client.put("/api/env-settings", json=payload, headers=_write_headers(headers))

    assert response.status_code == 422


def test_env_write_requires_owner_origin_and_csrf(client):
    owner_headers = owner(client)
    payload = _env_payload(client, owner_headers)
    assert client.put("/api/env-settings", json=payload, headers=owner_headers).status_code == 403
    assert (
        client.put(
            "/api/env-settings",
            json=payload,
            headers={**owner_headers, "Origin": "https://evil.example", "X-TYBot-CSRF": "1"},
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/api/env-settings", json=payload, headers=_write_headers(member(client))
        ).status_code
        == 403
    )


def test_env_save_removes_legacy_workspace_overlay_values(client, env):
    headers = owner(client)
    managed = env / "state" / "config" / "managed.env"
    managed.parent.mkdir(parents=True, exist_ok=True)
    managed.write_text(
        'WORKSPACES="pilot,mgmt"\nROOT_WORKSPACES="mgmt"\n'
        'CROSS_WS_READ="mgmt:pilot"\nWORKSPACE_LABEL_PILOT="파일럿"\n',
        encoding="utf-8",
    )
    payload = _env_payload(client, headers)
    response = client.put("/api/env-settings", json=payload, headers=_write_headers(headers))
    assert response.status_code == 200
    saved = managed.read_text(encoding="utf-8")
    assert "WORKSPACES=" not in saved
    assert "ROOT_WORKSPACES=" not in saved
    assert "CROSS_WS_READ=" not in saved
    assert "WORKSPACE_LABEL_" not in saved


# --- 문제 패킷 내려받기 ---------------------------------------------------


def _packet(monkeypatch, body="# 패킷\n\n- 문제 후보: 0건\n"):
    """보고서 생성은 따로 시험한다(test_answer_issue_export.py). 여기서 고정하는 것은
    **누가 무엇까지 받는가** 다."""
    seen = {}

    def fake_build(root, **kw):
        seen.update(kw)
        seen["root"] = root
        return body

    monkeypatch.setattr(console_app.answer_issues, "build_report", fake_build)
    return seen


def test_the_issue_packet_download_is_admin_only(client, monkeypatch):
    """화면에서 한 건씩 보는 것과 달리 이건 질문·답변이 **통째로** 나간다."""
    _packet(monkeypatch)
    assert client.get("/api/answer-issues/export", headers=owner(client)).status_code == 200
    assert client.get("/api/answer-issues/export", headers=member(client)).status_code == 403
    assert client.get("/api/answer-issues/export", headers=guest(client)).status_code == 403


def test_the_packet_comes_back_as_a_download(client, monkeypatch):
    _packet(monkeypatch, body="# 패킷 본문\n")

    response = client.get("/api/answer-issues/export", headers=owner(client))

    assert response.status_code == 200
    assert "attachment;" in response.headers["content-disposition"]
    assert "answer-issues-" in response.headers["content-disposition"]
    assert response.headers["content-type"].startswith("text/markdown")
    # 브라우저 캐시에 사내 원문이 남으면 안 된다.
    assert "no-store" in response.headers["cache-control"]
    assert response.text == "# 패킷 본문\n"


def test_the_filename_names_the_scope(client, monkeypatch):
    """여러 장을 받아 두었을 때 파일명만으로 어느 것이 무엇인지 알아야 한다."""
    _packet(monkeypatch)
    response = client.get(
        "/api/answer-issues/export?workspace=tyit", headers=owner(client)
    )
    assert "-tyit.md" in response.headers["content-disposition"]


def test_the_requested_window_reaches_the_report(client, monkeypatch):
    seen = _packet(monkeypatch)
    client.get("/api/answer-issues/export?days=30&limit=50", headers=owner(client))
    assert seen["days"] == 30
    assert seen["limit"] == 50


def test_an_absurd_window_is_refused_before_it_reads_anything(client, monkeypatch):
    """상한이 없으면 한 번의 클릭이 전체 이력을 통째로 반출한다."""
    _packet(monkeypatch)
    assert client.get("/api/answer-issues/export?days=0", headers=owner(client)).status_code == 422
    assert client.get("/api/answer-issues/export?days=400", headers=owner(client)).status_code == 422


def test_an_unscoped_admin_gets_every_workspace(client, monkeypatch):
    seen = _packet(monkeypatch)
    assert client.get("/api/answer-issues/export", headers=owner(client)).status_code == 200
    assert seen["allowed"] is None


def test_a_scoped_admin_only_gets_their_own_workspaces(client, monkeypatch):
    """범위는 보고서를 **만들기 전에** 건다 — 만든 뒤 걸러내면 분포 표와 합계에
    남의 워크스페이스가 그대로 남는다.

    지금은 관리자면 곧 전체 범위라(`auth.account`) 이 상태가 로그인으로는 안 나온다.
    그래도 고정해 둔다 — 역할 모델이 바뀌어 범위가 좁은 관리자가 생기는 날,
    이 시험이 없으면 반출만 조용히 넓은 채로 남는다.
    """
    seen = _packet(monkeypatch)
    scoped = auth.ConsoleUser(
        email="dan@taeyoung.com", name="dan", role="admin",
        workspaces=frozenset({"tyit"}), all_workspaces=False,
    )
    console_app.app.dependency_overrides[console_app.current_user] = lambda: scoped
    try:
        response = client.get("/api/answer-issues/export")
    finally:
        console_app.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert seen["allowed"] == {"tyit"}


def test_a_workspace_outside_the_scope_is_refused(client, monkeypatch):
    """되돌릴 수 없는 반출이다. 못 보는 워크스페이스를 지정하면 거절한다."""
    _packet(monkeypatch)
    scoped = auth.ConsoleUser(
        email="dan@taeyoung.com", name="dan", role="admin",
        workspaces=frozenset({"tyit"}), all_workspaces=False,
    )
    console_app.app.dependency_overrides[console_app.current_user] = lambda: scoped
    try:
        response = client.get("/api/answer-issues/export?workspace=mgmt")
    finally:
        console_app.app.dependency_overrides.clear()

    assert response.status_code == 403


def test_the_export_is_written_to_the_audit_log(client, monkeypatch):
    """되돌릴 수 없는 반출이다. 누가 언제 무엇을 받았는지 남지 않으면 답할 수 없다."""
    _packet(monkeypatch)
    events = []
    monkeypatch.setattr(console_app, "_audit_event", lambda **kw: events.append(kw))

    client.get("/api/answer-issues/export?days=14", headers=owner(client))

    assert len(events) == 1
    assert events[0]["action"] == "export-issue-packet"
    assert events[0]["actor"] == "dan@taeyoung.com"
    assert events[0]["metadata"]["days"] == 14


def test_a_failure_says_so_instead_of_downloading_the_error(client, monkeypatch):
    """오류 본문을 파일로 저장하면 사람은 열어 보고 나서야 안다."""
    def boom(root, **kw):
        raise OSError("기록을 읽지 못했습니다")

    monkeypatch.setattr(console_app.answer_issues, "build_report", boom)

    response = client.get("/api/answer-issues/export", headers=owner(client))

    assert response.status_code == 503
    assert "content-disposition" not in response.headers


# --- 워크스페이스 관리 ----------------------------------------------------


def _workspace_row() -> dict:
    return {
        "key": "tyit",
        "label": "전산팀",
        "role": "member",
        "state": "enabled",
        "error": None,
        "limit_usd": 2,
        "readable": ["mgmt"],
        "bot_token_mask": "xoxb-1234…cdef",
        "app_token_mask": "xapp-1234…cdef",
        "secret_updated_at": None,
        "secret_updated_by": "dan@taeyoung.com",
        "archive_path": "/archive/tyit",
        "created_at": None,
        "created_by": "dan@taeyoung.com",
    }


def test_workspace_management_is_admin_only(client, monkeypatch):
    monkeypatch.setattr(console_app.workspace_store, "list_workspaces", lambda: [])
    assert client.get("/api/workspaces", headers=owner(client)).status_code == 200
    assert client.get("/api/workspaces", headers=member(client)).status_code == 403
    assert client.get("/api/workspaces", headers=guest(client)).status_code == 403


def test_admin_can_save_workspace_without_returning_plain_tokens(client, monkeypatch):
    saved = {}
    monkeypatch.setattr(
        console_app.workspace_store, "save_workspace", lambda **values: saved.update(values)
    )
    monkeypatch.setattr(console_app.workspace_store, "list_workspaces", lambda: [_workspace_row()])
    headers = owner(client)
    payload = {
        "label": "전산팀",
        "role": "member",
        "state": "enabled",
        "limitUsd": 2,
        "readable": ["mgmt"],
        "botToken": "xoxb-secret-value-1234",
        "appToken": "xapp-secret-value-1234",
    }

    assert client.put("/api/workspaces/tyit", json=payload, headers=headers).status_code == 403
    response = client.put(
        "/api/workspaces/tyit", json=payload, headers=_write_headers(headers)
    )

    assert response.status_code == 200, response.text
    assert saved["actor"] == "dan@taeyoung.com"
    assert saved["key"] == "tyit"
    assert saved["bot_token"] == payload["botToken"]
    assert "secret-value" not in response.text
    assert response.json()["workspaces"][0]["botTokenMask"] == "xoxb-1234…cdef"


def _payload(**over) -> dict:
    """저장 요청 한 벌. 기본은 **현재 DB 행과 똑같은 값**이다."""
    body = {
        "label": "전산팀", "role": "member", "state": "enabled",
        "limitUsd": 2, "readable": ["mgmt"],
    }
    body.update(over)
    return body


def _save_and_get(client, monkeypatch, payload, *, rows=None):
    monkeypatch.setattr(console_app.workspace_store, "save_workspace", lambda **_v: None)
    monkeypatch.setattr(
        console_app.workspace_store, "list_workspaces", lambda: rows or [_workspace_row()]
    )
    restarts = []
    monkeypatch.setattr(console_app, "request_restart", lambda a, c: restarts.append(c))
    response = client.put(
        "/api/workspaces/tyit", json=payload, headers=_write_headers(owner(client))
    )
    assert response.status_code == 200, response.text
    return response.json(), restarts


def test_changing_only_the_limit_does_not_restart_the_bot(client, monkeypatch):
    """봇이 60초 TTL 로 다시 읽는다. 매번 재시작하면 사람은 상한을 아예 안 고친다."""
    body, restarts = _save_and_get(client, monkeypatch, _payload(limitUsd=10))

    assert restarts == []
    assert body["restartPending"] is False


def test_changing_a_token_still_restarts_the_bot(client, monkeypatch):
    body, restarts = _save_and_get(client, monkeypatch, _payload(
        botToken='xoxb-secret-value-1234', appToken='xapp-secret-value-1234',
    ))

    assert restarts == [["WORKSPACE_REGISTRY:tyit"]]
    assert body["restartPending"] is True


def test_changing_the_state_still_restarts_the_bot(client, monkeypatch):
    _, restarts = _save_and_get(client, monkeypatch, _payload(state="disabled"))
    assert restarts


def test_changing_the_readable_scope_still_restarts_the_bot(client, monkeypatch):
    _, restarts = _save_and_get(client, monkeypatch, _payload(readable=[]))
    assert restarts


def test_an_unknown_workspace_restarts_because_we_cannot_tell(client, monkeypatch):
    """모르면 필요한 쪽으로 친다 — 안 해도 될 재시작보다 안 먹는 설정이 나쁘다."""
    row = _workspace_row()
    row["key"] = "other"
    _, restarts = _save_and_get(client, monkeypatch, _payload(), rows=[row])
    assert restarts


# --- 두 겹의 상한을 한 자리에서 보여 준다 ---------------------------------
def test_the_workspace_list_carries_both_limits(client, monkeypatch):
    """워크스페이스 상한만 보여 주면, 전체 상한에서 막히는 날 원인에 닿을 수 없다."""
    monkeypatch.setenv("DAILY_COST_LIMIT_USD", "5")
    row = _workspace_row()
    row["limit_usd"] = 10
    monkeypatch.setattr(console_app.workspace_store, "list_workspaces", lambda: [row])
    monkeypatch.setattr(console_app.reader, "_spend_by_workspace_today", lambda: {"tyit": 4.5})
    monkeypatch.setattr(console_app.reader, "_spent_today_from_state", lambda a=None: 4.92)

    budget = client.get("/api/workspaces", headers=owner(client)).json()["budget"]

    assert budget["globalLimitUsd"] == 5.0
    assert budget["workspaceTotalUsd"] == 10.0
    assert budget["overcommitted"] is True
    assert budget["spentTodayUsd"] == 4.92
    assert budget["spentByWorkspace"] == {"tyit": 4.5}


def test_a_workspace_without_a_limit_is_counted_as_unset_not_as_zero(client, monkeypatch):
    """0 을 합계에 더하면 「여유 있다」 로 읽히는데, 실제로는 전체 상한을 혼자 쓴다."""
    monkeypatch.setenv("DAILY_COST_LIMIT_USD", "50")
    rows = [_workspace_row(), {**_workspace_row(), "key": "mgmt", "limit_usd": 0}]
    monkeypatch.setattr(console_app.workspace_store, "list_workspaces", lambda: rows)
    monkeypatch.setattr(console_app.reader, "_spend_by_workspace_today", lambda: {})
    monkeypatch.setattr(console_app.reader, "_spent_today_from_state", lambda a=None: 0.0)

    budget = client.get("/api/workspaces", headers=owner(client)).json()["budget"]

    assert budget["workspaceTotalUsd"] == 2.0
    assert budget["configuredCount"] == 1
    assert budget["unlimitedCount"] == 1
    assert budget["overcommitted"] is False


def test_developer_cannot_save_workspace(client, monkeypatch):
    called = False

    def fake_save(**_values):
        nonlocal called
        called = True

    monkeypatch.setattr(console_app.workspace_store, "save_workspace", fake_save)
    response = client.put(
        "/api/workspaces/tyit",
        json={"label": "전산팀"},
        headers=_write_headers(member(client)),
    )
    assert response.status_code == 403
    assert called is False


# --- 콘솔 사용자 관리 -----------------------------------------------------

def test_console_users_are_admin_only(client, monkeypatch):
    monkeypatch.setattr(console_app.account_store, "list_users", lambda: [])
    assert client.get("/api/console-users", headers=owner(client)).status_code == 200
    assert client.get("/api/console-users", headers=member(client)).status_code == 403
    assert client.get("/api/console-users", headers=guest(client)).status_code == 403


def test_admin_can_save_console_user_without_exposing_hash(client, monkeypatch):
    saved = {}

    def fake_list():
        return [
            {
                "email": "guest@taeyoung.com",
                "name": "guest",
                "role": "guest",
                "active": True,
                "workspaces": ["fin"],
                "created_at": None,
                "last_seen": None,
            }
        ]

    def fake_save(**values):
        saved.update(values)

    monkeypatch.setattr(console_app.account_store, "list_users", fake_list)
    monkeypatch.setattr(console_app.account_store, "save_user", fake_save)
    headers = owner(client)
    listing = client.get("/api/console-users", headers=headers)
    assert listing.status_code == 200
    assert "password" not in listing.text

    response = client.put(
        "/api/console-users",
        json={
            "email": "new@taeyoung.com",
            "name": "new",
            "role": "developer",
            "active": True,
            "workspaces": ["fin"],
            "password": "initial-pass-123",
        },
        headers=_write_headers(headers),
    )
    assert response.status_code == 200, response.text
    assert saved["actor_email"] == "dan@taeyoung.com"
    assert saved["role"] == "developer"


def test_developer_cannot_save_console_user(client, monkeypatch):
    called = False

    def fake_save(**_values):
        nonlocal called
        called = True

    monkeypatch.setattr(console_app.account_store, "save_user", fake_save)
    response = client.put(
        "/api/console-users",
        json={
            "email": "new@taeyoung.com",
            "name": "new",
            "role": "developer",
            "active": True,
            "workspaces": ["fin"],
            "password": "initial-pass-123",
        },
        headers=_write_headers(member(client)),
    )
    assert response.status_code == 403
    assert called is False


# --- 계정 미설정 차단 -------------------------------------------------------

def test_console_refuses_to_open_without_active_accounts():
    with pytest.raises(AuthConfigurationError):
        Authenticator(accounts=[], secret="test-secret")


def test_session_expires(monkeypatch):
    """만료된 세션은 거절한다."""
    import time as _time

    auth = Authenticator(accounts=ACCOUNTS, secret="test-secret")
    session = auth.issue(
        "dan@taeyoung.com", now=_time.time() - 13 * 3600
    )  # 12시간 유효, 13시간 전 발급
    with pytest.raises(Exception) as err:
        auth.verify(session)
    assert "만료" in str(err.value)


def test_session_from_other_secret_is_rejected():
    """다른 키로 서명한 세션은 통하지 않는다."""
    mine = Authenticator(accounts=ACCOUNTS, secret="secret-a")
    theirs = Authenticator(accounts=ACCOUNTS, secret="secret-b")
    with pytest.raises(Exception):
        mine.verify(theirs.issue("dan@taeyoung.com"))


def test_registry_workspaces_appear_in_the_shared_list(monkeypatch):
    """콘솔에서 등록한 워크스페이스가 다른 화면에 하나도 안 나왔다.

    배포 관리의 담당 워크스페이스 선택과 데이터 현황이 같은 목록을 쓴다.
    """
    from tybot.console import reader

    monkeypatch.setenv("WORKSPACES", "pilot")
    monkeypatch.setenv("WORKSPACE_LABEL_PILOT", "파일럿")
    monkeypatch.setattr(reader, "_registry_labels", lambda: {"civil": "토목"})

    labels = reader._workspace_labels()

    assert labels["civil"] == "토목"
    assert labels["pilot"] == "파일럿"


def test_db_only_workspace_list_does_not_add_legacy_pilot(monkeypatch):
    from tybot.console import reader

    monkeypatch.delenv("WORKSPACES", raising=False)
    monkeypatch.delenv("PILOT_WORKSPACE", raising=False)
    monkeypatch.setattr(reader, "_registry_labels", lambda: {"civil": "토목"})

    assert reader._workspace_labels() == {"civil": "토목"}


def test_registry_failure_does_not_empty_the_workspace_list(monkeypatch):
    """암호화 키가 없는 서버에서도 환경변수 목록은 보여야 한다.

    레지스트리를 못 읽는 것으로 화면 전체가 비면, 원인이 목록인지 데이터인지
    구분할 수 없다.
    """
    from tybot.console import reader, workspace_store

    monkeypatch.setenv("WORKSPACES", "pilot")

    def explode() -> list[dict]:
        raise workspace_store.WorkspaceStoreError("암호화 키가 없습니다")

    monkeypatch.setattr(workspace_store, "list_workspaces", explode)

    assert "pilot" in reader._workspace_labels()


def test_console_access_metadata_prefers_workspace_registry(monkeypatch):
    from tybot.console import reader, workspace_store

    monkeypatch.setenv("ROOT_WORKSPACES", "legacy")
    monkeypatch.setenv("CROSS_WS_READ", "legacy:pilot")
    monkeypatch.setattr(
        workspace_store,
        "list_workspaces",
        lambda: [
            {
                "key": "mgmt",
                "label": "경영본부",
                "role": "root",
                "state": "enabled",
                "readable": ["pilot", "tyit"],
            }
        ],
    )

    assert reader._readable_map({"mgmt", "pilot", "tyit"}) == {
        "mgmt": ["pilot", "tyit"]
    }
    assert reader._root_keys() == {"mgmt"}


def test_env_only_tokens_are_not_reported_as_missing(monkeypatch):
    """동작 중인 봇의 토큰이 '미등록' 으로 보이면 고장난 것처럼 읽힌다."""
    monkeypatch.setenv("WORKSPACES", "tyit")
    monkeypatch.setenv("SLACK_BOT_TOKEN_TYIT", "xoxb-" + "1" * 20)
    monkeypatch.setenv("SLACK_APP_TOKEN_TYIT", "xapp-" + "2" * 20)
    row = {
        "key": "tyit", "label": "전산팀", "role": "member", "state": "active",
        "limit_usd": 2, "archive_path": "/x", "created_at": None, "created_by": "-",
    }

    response = console_app._workspace_response(row, console_app._env_token_keys())

    assert response["botTokenMask"] == "환경변수 사용"
    assert response["tokenInEnv"] is True


def test_incomplete_env_token_pair_is_not_reported_as_migratable(monkeypatch):
    monkeypatch.setenv("WORKSPACES", "tyit")
    monkeypatch.setenv("SLACK_BOT_TOKEN_TYIT", "xoxb-" + "1" * 20)
    monkeypatch.delenv("SLACK_APP_TOKEN_TYIT", raising=False)

    assert "tyit" not in console_app._env_token_keys()


def test_only_admin_marks_feedback_handled(client):
    """처리 표시는 감사 기록이다. 개발자 권한으로는 남길 수 없다."""
    response = client.put(
        "/api/health-report/feedback/0123456789ab/handled",
        json={"note": "고쳤음"},
        headers=_write_headers(member(client)),
    )

    assert response.status_code == 403


def test_feedback_id_is_validated(client):
    """경로 값이 그대로 로그 파일에 들어간다. 모양을 먼저 본다."""
    response = client.put(
        "/api/health-report/feedback/..%2Fescape/handled",
        json={"note": ""},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code in {404, 422}


def test_llm_secrets_are_admin_only(client):
    """키는 콘솔에서 가린 값으로만 보인다. 개발자에게는 그것도 안 보인다."""
    assert client.get("/api/llm-secrets", headers=member(client)).status_code == 403


def test_llm_secret_write_needs_a_write_token(client):
    response = client.put(
        "/api/llm-secrets", json={"provider": "anthropic", "key": ""},
        headers=owner(client),
    )

    assert response.status_code == 403


def test_llm_secret_value_never_reaches_the_log(client, monkeypatch, caplog):
    """로그는 사람이 보고 붙여 넣는다. 키가 거기 있으면 .env 보다 나쁘다."""
    secret = "sk-ant-" + "7" * 40
    monkeypatch.setattr(
        console_app.llm_secret_store, "save_secret", lambda *a, **k: None
    )
    monkeypatch.setattr(
        console_app.llm_secret_store, "list_secrets", lambda: []
    )

    with caplog.at_level("WARNING"):
        client.put(
            "/api/llm-secrets",
            json={"provider": "anthropic", "key": secret},
            headers=_write_headers(owner(client)),
        )

    assert secret not in caplog.text


def test_lifecycle_capabilities_follow_role(client, monkeypatch):
    monkeypatch.setattr(console_app.specialist_store, "is_ready", lambda: True)
    guest_response = client.get("/api/capabilities", headers=guest(client))
    developer_response = client.get("/api/capabilities", headers=member(client))

    assert guest_response.status_code == 200
    assert guest_response.json()["specialists"] is False
    assert developer_response.json()["specialists"] is True
    assert developer_response.json()["summaryReview"] is False


def test_specialist_capability_fails_closed_without_schema(client, monkeypatch):
    monkeypatch.setattr(console_app.specialist_store, "is_ready", lambda: False)

    response = client.get("/api/capabilities", headers=member(client))

    assert response.status_code == 200
    assert response.json()["specialists"] is False


def test_questions_are_developer_only_and_workspace_scoped(client):
    assert client.get("/api/questions", headers=guest(client)).status_code == 403

    response = client.get("/api/questions", headers=member(client))
    assert response.status_code == 200
    assert {row["workspace"] for row in response.json()["questions"]} <= {"fin"}


def test_diagnostics_follow_read_and_developer_permissions(client):
    assert client.get("/api/diagnostics/archive", headers=guest(client)).status_code == 200
    assert client.get("/api/diagnostics/answers", headers=guest(client)).status_code == 403
    assert client.get("/api/diagnostics/slack", headers=member(client)).status_code == 200
    response = client.get("/api/diagnostics/commands", headers=member(client))
    assert response.status_code == 200
    assert "section" in response.json()
    assert "bot" not in response.json()


def test_archive_attachment_failures_are_workspace_scoped(client, monkeypatch):
    from types import SimpleNamespace

    from tybot import attachment_review

    def failed(workspace, name):
        return SimpleNamespace(
            workspace=workspace,
            channel_id="C1",
            file_id=f"F-{workspace}",
            name=name,
            filetype="pdf",
            status=attachment_review.DOWNLOAD_OR_EXTRACT_FAILED,
            error="converter failed",
            original_state="retained",
            conversion_state="failed",
            error_code="converter_timeout",
            retryable=True,
            permalink="https://example.slack.com/files/F1",
            staged_at="2026-09-11T01:00:00+00:00",
            object_path=None,
            conversion_failed=True,
        )

    monkeypatch.setattr(
        attachment_review,
        "scan",
        lambda archive: [failed("fin", "볼수있음.pdf"), failed("tyit", "범위밖.pdf")],
    )

    response = client.get("/api/diagnostics/archive", headers=member(client))

    assert response.status_code == 200
    items = response.json()["section"]["failedAttachments"]
    assert [item["name"] for item in items] == ["볼수있음.pdf"]
    assert "error" not in items[0]
    assert items[0]["originalState"] == "retained"
    assert items[0]["errorCode"] == "converter_timeout"
    assert items[0]["retryable"] is True


def test_admin_can_explicitly_preview_a_pii_blocked_image(client, env, monkeypatch):
    staged = env / "staging/workspaces/fin/channels/C1/attachments/F-PII"
    objects = env / "objects/workspaces/fin/channels/C1/attachments/F-PII"
    staged.mkdir(parents=True)
    objects.mkdir(parents=True)
    image = objects / "scan.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"test-image")
    (staged / "metadata.json").write_text(json.dumps({
        "schema_version": 1,
        "status": "pii_refused",
        "slack_file_id": "F-PII",
        "name": "scan.png",
        "filetype": "png",
        "mimetype": "image/png",
        "declared_size": image.stat().st_size,
        "object_path": str(image),
        "extracted": False,
        "error": "수집 제외 대상(등기부등본)",
        "staged_at": "2026-09-11T01:00:00+00:00",
    }, ensure_ascii=False), encoding="utf-8")
    audited = []
    monkeypatch.setattr(console_app, "_audit_event", lambda **event: audited.append(event))

    developer_list = client.get("/api/diagnostics/archive", headers=member(client))
    assert developer_list.status_code == 200
    item = developer_list.json()["section"]["failedAttachments"][0]
    assert item["previewable"] is False
    assert "등기부등본" in item["reason"]

    params = {"workspace": "fin", "channel_id": "C1", "file_id": "F-PII"}
    assert client.get(
        "/api/diagnostics/archive/attachment-preview", params=params, headers=member(client)
    ).status_code == 403

    admin_headers = owner(client)
    admin_list = client.get("/api/diagnostics/archive", headers=admin_headers)
    assert admin_list.json()["section"]["failedAttachments"][0]["previewable"] is True
    response = client.get(
        "/api/diagnostics/archive/attachment-preview", params=params, headers=admin_headers
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "no-store, private"
    assert response.content.startswith(b"\x89PNG")
    assert audited[0]["action"] == "preview-quarantined-image"
    assert "name" not in audited[0]["metadata"]


def test_admin_can_queue_one_exact_failed_attachment(client, monkeypatch):
    from types import SimpleNamespace

    from tybot import attachment_review, conversion_queue

    item = SimpleNamespace(
        workspace="fin", channel_id="C1", file_id="F1", name="report.pdf",
        status=attachment_review.DOWNLOAD_OR_EXTRACT_FAILED, conversion_failed=True,
        object_path=Path(__file__), sha256="abc", error_code="converter_timeout",
    )
    monkeypatch.setattr(attachment_review, "scan", lambda _archive: [item])
    queued = []
    monkeypatch.setattr(conversion_queue, "enqueue", lambda **kwargs: queued.append(kwargs) or 17)
    audited = []
    monkeypatch.setattr(console_app, "_audit_event", lambda **event: audited.append(event))

    response = client.post(
        "/api/diagnostics/archive/reprocess",
        headers=_write_headers(owner(client)),
        json={"workspace": "fin", "channel_id": "C1", "file_id": "F1"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "jobId": 17, "state": "queued"}
    assert queued[0]["force"] is True and queued[0]["original_sha256"] == "abc"
    assert audited[0]["action"] == "request-reprocess"
    assert "name" not in audited[0]["metadata"]


def test_attachment_reprocess_is_admin_only_and_pii_stays_blocked(client, monkeypatch):
    from types import SimpleNamespace

    from tybot import attachment_review, conversion_queue

    item = SimpleNamespace(
        workspace="fin", channel_id="C1", file_id="F1", name="blocked.png",
        status=attachment_review.PII_REFUSED, conversion_failed=False,
        object_path=Path(__file__), sha256="abc", error_code="pii_refused",
    )
    monkeypatch.setattr(attachment_review, "scan", lambda _archive: [item])
    monkeypatch.setattr(conversion_queue, "enqueue", lambda **_kwargs: pytest.fail("must not enqueue"))
    payload = {"workspace": "fin", "channel_id": "C1", "file_id": "F1"}

    assert client.post(
        "/api/diagnostics/archive/reprocess",
        headers=_write_headers(member(client)), json=payload,
    ).status_code == 403
    assert client.post(
        "/api/diagnostics/archive/reprocess",
        headers=_write_headers(owner(client)), json=payload,
    ).status_code == 409


def test_revision_line_backfill_counts_first_and_writes_only_on_apply(client, monkeypatch):
    """수정 메시지 대조 보정(2026-12-01). 세기만 하면 쓰지 않고, 결과에 본문이 없다."""
    from tybot.archive import revision_line_backfill as backfill

    plan = backfill.Plan(workspace="fin", fixes=[backfill.Fix("C1", "1.0", 2, "a" * 64)],
                         mismatched=1)
    monkeypatch.setattr(backfill, "scan", lambda _store, **kw: plan)
    applied: list = []
    monkeypatch.setattr(backfill, "apply", lambda p, *, actor: applied.append(actor) or 1)
    audited: list = []
    monkeypatch.setattr(console_app, "_audit_event", lambda **event: audited.append(event))
    url = "/api/diagnostics/archive/revision-lines"

    assert client.post(url, headers=_write_headers(member(client)),
                       json={"workspace": "fin"}).status_code == 403
    counted = client.post(url, headers=_write_headers(owner(client)), json={"workspace": "fin"})
    assert counted.status_code == 200
    assert counted.json()["fixable"] == 1 and counted.json()["written"] == 0
    assert applied == [] and audited == []

    done = client.post(url, headers=_write_headers(owner(client)),
                       json={"workspace": "fin", "apply": True})
    assert done.json()["written"] == 1 and done.json()["applied"] is True
    assert len(applied) == 1
    assert audited[0]["action"] == "revision-line-backfill"


def test_revision_line_backfill_needs_the_schema_first(client, monkeypatch):
    from tybot.archive import revision_line_backfill as backfill

    def _missing(_store, **_kw):
        raise backfill.LineTableMissing()

    monkeypatch.setattr(backfill, "scan", _missing)
    response = client.post("/api/diagnostics/archive/revision-lines",
                           headers=_write_headers(owner(client)), json={"workspace": "fin"})
    assert response.status_code == 409
    assert "스키마" in response.json()["detail"]


def test_specialist_registry_is_developer_only(client, monkeypatch):
    monkeypatch.setattr(console_app.specialist_store, "list_specialists", lambda: [])
    monkeypatch.setattr(console_app.specialist_store, "list_requests", lambda: [])

    assert client.get("/api/specialists", headers=guest(client)).status_code == 403
    response = client.get("/api/specialists", headers=member(client))
    assert response.status_code == 200
    assert response.json()["specialists"] == []


def test_developer_can_compare_rules_only_in_their_workspace(client, monkeypatch):
    row = {
        "key": "hermes", "name": "Hermes", "domain": "내부 문서",
        "adapter": "hermes", "state": "enabled", "workspaces": ["fin"],
    }
    result = {
        "id": "11111111-1111-1111-1111-111111111111",
        "specialist": "hermes", "workspace": "fin",
        "requester": "sh.kim@taeyoung.com", "question": "기성 현황은?",
        "currentRulesHash": "a" * 64, "draftRulesHash": "b" * 64,
        "current": {"status": "success", "answer": "현재", "costUsd": 0.01},
        "draft": {"status": "success", "answer": "변경", "costUsd": 0.01},
    }
    events = []
    monkeypatch.setattr(console_app.specialist_store, "get_specialist", lambda _key: row)
    monkeypatch.setattr(console_app.rule_test, "run", lambda *_args, **_kwargs: result)
    monkeypatch.setattr(console_app.specialist_store, "save_rule_test", lambda value: value)
    monkeypatch.setattr(console_app, "_audit_event", lambda **event: events.append(event))

    response = client.post(
        "/api/specialists/hermes/rule-test",
        headers=_write_headers(member(client)),
        json={"workspace": "fin", "question": "기성 현황은?", "draftRules": "새 규칙"},
    )
    forbidden = client.post(
        "/api/specialists/hermes/rule-test",
        headers=_write_headers(member(client)),
        json={"workspace": "mgmt", "question": "기성 현황은?", "draftRules": "새 규칙"},
    )

    assert response.status_code == 200
    assert response.json()["ruleTest"]["draft"]["answer"] == "변경"
    assert forbidden.status_code == 403
    assert events[0]["metadata"]["reason"] == "rule_test"
    assert "question" not in events[0]["metadata"]
    assert "answer" not in events[0]["metadata"]


def test_specialist_call_links_to_the_exact_qa_record(client, monkeypatch):
    monkeypatch.setattr(
        console_app.specialist_store,
        "list_calls",
        lambda **_kwargs: [{
            "id": 7,
            "at": "2026-09-11T09:00:00+09:00",
            "workspace": "fin",
            "specialist": "legal",
            "routing_reason": "법률 해석이 필요함",
            "confidence": 0.91,
            "result": "success",
            "elapsed_ms": 420,
            "cost_usd": 0.002,
            "error_code": "",
            "qa_record_id": "qa-exact-7",
            "decision_id": "decision-7",
            "task_index": 1,
            "task_kind": "analysis",
            "required_capability": "legal_analysis",
        }],
    )

    # 전문 봇을 지정하면 직접 답한 질문은 섞이지 않는다.
    response = client.get("/api/specialist-calls?specialist=legal", headers=member(client))

    assert response.status_code == 200
    assert response.json()["calls"][0]["qaRecordKey"] == "qa-exact-7"
    assert response.json()["calls"][0]["decisionId"] == "decision-7"
    assert response.json()["calls"][0]["taskIndex"] == 1
    assert response.json()["calls"][0]["requiredCapability"] == "legal_analysis"


def test_specialist_change_requires_csrf(client):
    response = client.post(
        "/api/specialists/requests",
        headers=member(client),
        json={
            "key": "hermes", "name": "Hermes", "domain": "내부 문서",
            "adapter": "hermes", "state": "draft", "workspaces": ["fin"],
        },
    )
    assert response.status_code == 403


def _imported_specialist() -> dict:
    return {
        "sourceType": "git", "sourceName": "", "bundleSha256": "",
        "repositoryUrl": "https://github.com/wkimclementia/hermes",
        "releaseRef": "v1.0.0",
        "sourceCommit": "a" * 40,
        "artifactHashes": {"contract/prompts/system.md": "b" * 64},
        "key": "hermes", "name": "Hermes", "domain": "내부 문서",
        "adapter": "hermes", "version": "1.0.0", "contractVersion": "v1",
        "rules": "근거 안에서만 답한다.",
        "checks": [{"id": "contract", "state": "pass", "detail": "검증"}],
    }


def test_developer_can_preview_specialist_git_release(client, monkeypatch):
    monkeypatch.setattr(
        console_app.specialist_git, "import_release", lambda *_args: _imported_specialist()
    )

    response = client.post(
        "/api/specialists/import-preview",
        headers=_write_headers(member(client)),
        json={"repositoryUrl": "https://github.com/wkimclementia/hermes", "release": "v1.0.0"},
    )

    assert response.status_code == 200
    assert response.json()["sourceCommit"] == "a" * 40


def test_specialist_git_preview_rejects_unregistered_adapter(client, monkeypatch):
    imported = _imported_specialist()
    imported["adapter"] = "unregistered"
    monkeypatch.setattr(console_app.specialist_git, "import_release", lambda *_args: imported)

    response = client.post(
        "/api/specialists/import-preview",
        headers=_write_headers(member(client)),
        json={"repositoryUrl": "https://github.com/org/repo", "release": "v1.0.0"},
    )

    assert response.status_code == 422


def test_specialist_git_request_is_revalidated(client, monkeypatch):
    imported = _imported_specialist()
    called = False

    def create_request(**_kwargs):
        nonlocal called
        called = True
        return 1

    monkeypatch.setattr(console_app.specialist_git, "import_release", lambda *_args: imported)
    monkeypatch.setattr(console_app.specialist_store, "create_request", create_request)
    body = {**imported, "workspaces": ["fin"], "state": "draft"}
    body.pop("checks")
    body["rules"] = "화면에서 바꾼 규칙"

    response = client.post(
        "/api/specialists/requests", headers=_write_headers(owner(client)), json=body,
    )

    assert response.status_code == 422
    assert called is False


def test_developer_can_upload_specialist_contract_zip(client, monkeypatch):
    imported = {
        **_imported_specialist(),
        "sourceType": "zip", "sourceName": "hermes-v1.0.0.zip",
        "bundleSha256": "c" * 64, "repositoryUrl": "", "releaseRef": "",
        "sourceCommit": "",
    }
    monkeypatch.setattr(console_app.specialist_zip, "import_bundle", lambda *_args: imported)
    monkeypatch.setattr(console_app.specialist_zip, "issue_receipt", lambda *_args: "receipt")

    response = client.post(
        "/api/specialists/import-upload",
        headers={
            **_write_headers(member(client)),
            "Content-Type": "application/zip",
            "X-TYBot-Filename": "hermes-v1.0.0.zip",
        },
        content=b"PK-test",
    )

    assert response.status_code == 200
    assert response.json()["uploadReceipt"] == "receipt"
    assert response.json()["sourceType"] == "zip"


def test_zip_request_rejects_changed_content(client, monkeypatch):
    imported = {
        **_imported_specialist(),
        "sourceType": "zip", "sourceName": "hermes-v1.0.0.zip",
        "bundleSha256": "c" * 64, "repositoryUrl": "", "releaseRef": "",
        "sourceCommit": "",
    }
    receipt = console_app.specialist_zip.issue_receipt(imported, "dan@taeyoung.com")
    body = {**imported, "workspaces": ["fin"], "state": "draft", "uploadReceipt": receipt}
    body.pop("checks")
    body["rules"] = "업로드 뒤 바꾼 규칙"

    response = client.post(
        "/api/specialists/requests", headers=_write_headers(owner(client)), json=body,
    )

    assert response.status_code == 422
    assert "영수증" in response.json()["detail"]


def test_zip_request_accepts_the_server_verified_contract(client, monkeypatch):
    imported = {
        **_imported_specialist(),
        "sourceType": "zip", "sourceName": "hermes-v1.0.0.zip",
        "bundleSha256": "c" * 64, "repositoryUrl": "", "releaseRef": "",
        "sourceCommit": "",
    }
    receipt = console_app.specialist_zip.issue_receipt(imported, "dan@taeyoung.com")
    body = {**imported, "workspaces": ["fin"], "state": "draft", "uploadReceipt": receipt}
    body.pop("checks")
    seen: dict = {}
    monkeypatch.setattr(
        console_app.specialist_store,
        "create_request",
        lambda **kwargs: seen.update(kwargs) or 7,
    )
    monkeypatch.setattr(console_app.specialist_store, "list_requests", lambda: [])

    response = client.post(
        "/api/specialists/requests", headers=_write_headers(owner(client)), json=body,
    )

    assert response.status_code == 200
    assert seen["proposal"]["sourceType"] == "zip"
    assert "uploadReceipt" not in seen["proposal"]


def test_developer_cannot_request_specialist_outside_workspace(client, monkeypatch):
    called = False

    def create_request(**_kwargs):
        nonlocal called
        called = True
        return 1

    monkeypatch.setattr(console_app.specialist_store, "create_request", create_request)
    response = client.post(
        "/api/specialists/requests",
        headers=_write_headers(member(client)),
        json={
            "key": "hermes", "name": "Hermes", "domain": "내부 문서",
            "adapter": "hermes", "state": "draft", "workspaces": ["tyit"],
        },
    )

    assert response.status_code == 403
    assert called is False


def test_audit_events_are_admin_only(client, monkeypatch):
    monkeypatch.setattr(console_app.audit_store, "list_events", lambda **_kwargs: [])

    assert client.get("/api/audit-events", headers=member(client)).status_code == 403
    response = client.get("/api/audit-events", headers=owner(client))
    assert response.status_code == 200
    assert response.json() == {"events": []}


# ---------------------------------------------------------------------------
# 전문 봇 등록·승인 — 개발자 요청 · 관리자 승인 · 모델 목록
# ---------------------------------------------------------------------------


def test_models_come_from_the_gateway_registry(client):
    """화면이 목록을 따로 들면 없는 모델을 고를 수 있다.

    그건 저장할 때가 아니라 **질문할 때** 실패하고(UnknownModel → 마스터 폴백),
    실패가 조용해서 「전문가가 왜 안 답하나」 로만 보인다.
    """
    from tybot.gateway.router import DEFAULT_REGISTRY

    response = client.get("/api/models", headers=owner(client))

    assert response.status_code == 200
    models = {row["model"] for row in response.json()["models"]}
    assert models <= set(DEFAULT_REGISTRY), "레지스트리에 없는 모델을 내보낸다"
    assert models, "목록이 비어 있다"


def test_models_keep_unusable_ones_visible(client):
    """키가 없는 모델을 목록에서 빼면 「왜 안 보이나」 를 알 길이 없다."""
    rows = client.get("/api/models", headers=owner(client)).json()["models"]

    assert all("usable" in row for row in rows)


def test_the_router_default_model_is_registered():
    """레지스트리에 없으면 라우팅이 **항상** 마스터로 떨어진다 — 조용히."""
    from tybot.gateway.router import DEFAULT_REGISTRY
    from tybot.specialist_router import DEFAULT_ROUTER_MODEL

    assert DEFAULT_ROUTER_MODEL in DEFAULT_REGISTRY


# 2026-09-14 오너 결정: **관리자는 자기 요청도 처리한다.**
#
# 개발자와 승인자를 나누는 것이 원칙이지만, 관리자는 서버에 들어가 SQL 을 칠 수 있다.
# 콘솔에서 막으면 그쪽으로 도는 길만 열리고 그쪽은 기록이 남지 않는다. 막는 대신
# 남긴다 — 감사 기록에 `selfDecided` 가 붙는다.
#
# 개발자(`developer`)는 그대로 다른 사람의 승인을 받는다(엔드포인트가 관리자 전용이라
# 개발자는 여기까지 오지 못한다).
def _request_row(requester: str, request_id: int = 1) -> dict:
    """`_specialist_request_response` 가 읽는 필드를 다 채운 요청 행."""
    return {
        "id": request_id,
        "specialist": "hermes",
        "proposal": {},
        "checks": [],
        "requester": requester,
        "requested_at": "2026-09-14T09:00:00+09:00",
        "state": "awaiting_approval",
        "approver": None,
        "decided_at": None,
        "note": "",
    }


def test_admin_may_decide_their_own_specialist_request(client, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(
        console_app.specialist_store,
        "decide_request",
        lambda **kw: seen.update(kw),
    )
    monkeypatch.setattr(console_app.specialist_store, "list_specialists", lambda: [])
    monkeypatch.setattr(console_app.specialist_store, "list_requests", lambda: [])

    response = client.post(
        "/api/specialists/requests/1/approve",
        json={"note": "테스트"},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 200
    assert seen["allow_self"] is True


def test_self_decision_is_recorded_in_the_audit_trail(client, monkeypatch):
    """막지 않기로 한 이상, 「이건 왜 통과됐나」 를 답할 수 있어야 한다."""
    events: list[dict] = []
    session = owner(client)   # 로그인 결과다. 이메일이 아니다.
    monkeypatch.setattr(console_app.specialist_store, "decide_request", lambda **_: None)
    monkeypatch.setattr(console_app.specialist_store, "list_specialists", lambda: [])
    monkeypatch.setattr(
        console_app.specialist_store, "list_requests",
        lambda: [_request_row("dan@taeyoung.com")],
    )
    monkeypatch.setattr(console_app.audit_store, "record", lambda **kw: events.append(kw))

    response = client.post(
        "/api/specialists/requests/1/approve",
        json={"note": "테스트"},
        headers=_write_headers(session),
    )

    assert response.status_code == 200
    done = [e for e in events if e.get("outcome") == "succeeded"]
    assert done and done[-1]["metadata"]["selfDecided"] is True


def test_another_persons_request_is_not_marked_as_self(client, monkeypatch):
    events: list[dict] = []
    monkeypatch.setattr(console_app.specialist_store, "decide_request", lambda **_: None)
    monkeypatch.setattr(console_app.specialist_store, "list_specialists", lambda: [])
    monkeypatch.setattr(
        console_app.specialist_store, "list_requests",
        lambda: [_request_row("other@taeyoung.com")],
    )
    monkeypatch.setattr(console_app.audit_store, "record", lambda **kw: events.append(kw))

    client.post(
        "/api/specialists/requests/1/approve",
        json={"note": "테스트"},
        headers=_write_headers(owner(client)),
    )

    done = [e for e in events if e.get("outcome") == "succeeded"]
    assert done and done[-1]["metadata"]["selfDecided"] is False


def test_requester_lookup_failure_does_not_block_the_decision(client, monkeypatch):
    """기록 실패가 운영을 멈추면 사람은 기록을 끄는 쪽을 택한다."""
    calls = {"n": 0}

    def _broken():
        calls["n"] += 1
        if calls["n"] == 1:
            raise console_app.specialist_store.SpecialistStoreError("DB 없음")
        return []

    monkeypatch.setattr(console_app.specialist_store, "decide_request", lambda **_: None)
    monkeypatch.setattr(console_app.specialist_store, "list_specialists", lambda: [])
    monkeypatch.setattr(console_app.specialist_store, "list_requests", _broken)
    monkeypatch.setattr(console_app.audit_store, "record", lambda **_: None)

    response = client.post(
        "/api/specialists/requests/1/approve",
        json={"note": "테스트"},
        headers=_write_headers(owner(client)),
    )
    assert response.status_code == 200


def test_admin_may_decide_their_own_deploy_request(client, monkeypatch):
    seen: dict = {}

    def _decide(**kw):
        seen.update(kw)
        return {"approved": False}

    monkeypatch.setattr(console_app.deploy_approval_store, "decide_request", _decide)
    monkeypatch.setattr(
        console_app.deploy_approval_store, "list_requests", lambda _scope: []
    )

    response = client.put(
        "/api/deploy-requests/1/decision",
        json={"decision": "reject", "note": "다시 올림"},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 200
    assert seen["allow_self"] is True


def test_admin_can_submit_a_specialist_change(client, monkeypatch):
    called = False

    def create_request(**_kwargs):
        nonlocal called
        called = True
        return 1

    monkeypatch.setattr(console_app.specialist_store, "create_request", create_request)
    monkeypatch.setattr(console_app.specialist_store, "list_requests", lambda: [])
    response = client.post(
        "/api/specialists/requests",
        headers=_write_headers(owner(client)),
        json={
            "key": "hermes", "name": "Hermes", "domain": "내부 문서",
            "adapter": "hermes", "state": "draft", "workspaces": ["fin"],
        },
    )

    assert response.status_code == 200
    assert called is True


def test_a_developer_still_needs_someone_else(client):
    """개발자는 그대로 다른 사람의 승인을 받는다."""
    response = client.post(
        "/api/specialists/requests/1/approve",
        json={"note": "테스트"},
        headers=_write_headers(member(client)),
    )

    assert response.status_code == 403


# --- 전문 봇 2단계 실행형 런타임 (2026-09-10) --------------------------------
#
# 설계: docs/design/specialist-runtime-v2.md §콘솔 API와 권한
#
# 1단계 API 와 **경로를 분리**한 이유는 상한과 검사가 다르기 때문이다. 같은
# 경로에 얹으면 한쪽 완화가 다른 쪽을 조용히 넓힌다.
def _runtime_ready(monkeypatch, ready=True):
    monkeypatch.setattr(
        console_app.specialist_runtime_store, "is_ready", lambda: ready
    )


def test_runtime_overview_is_developer_only(client, monkeypatch):
    _runtime_ready(monkeypatch)
    monkeypatch.setattr(
        console_app.specialist_runtime_store, "list_sources", lambda k="", limit=50: []
    )
    monkeypatch.setattr(
        console_app.specialist_runtime_store, "list_deployments",
        lambda k="", limit=50: [],
    )

    assert client.get("/api/specialist-runtime", headers=guest(client)).status_code == 403
    assert client.get("/api/specialist-runtime", headers=member(client)).status_code == 200


def test_runtime_says_when_the_schema_is_missing(client, monkeypatch):
    """스키마가 없는데 500 을 내면 「콘솔이 고장났다」 로 읽힌다. 무엇을
    해야 하는지 말해야 한다."""
    _runtime_ready(monkeypatch, ready=False)

    response = client.get("/api/specialist-runtime", headers=member(client))

    assert response.status_code == 503
    assert "specialist_runtime_schema.sql" in response.json()["detail"]


def test_submitting_a_source_requires_csrf(client, monkeypatch):
    _runtime_ready(monkeypatch)

    response = client.post(
        "/api/specialist-runtime/sources/git",
        headers=member(client),
        json={"key": "hermes", "repositoryUrl": "https://github.com/t/h",
              "releaseRef": "v1.0.0"},
    )

    assert response.status_code == 403


def test_a_moving_ref_is_refused_by_the_api(client, monkeypatch):
    """승인한 것과 나중에 도는 것이 달라진다."""
    _runtime_ready(monkeypatch)
    monkeypatch.setattr(
        console_app.specialist_store, "get_specialist",
        lambda key: {"workspaces": ["fin"]},
    )
    headers = owner(client)
    headers["X-TYBot-Csrf"] = client.cookies.get("tybot_csrf") or ""

    response = client.post(
        "/api/specialist-runtime/sources/git",
        headers=headers,
        json={"key": "hermes", "repositoryUrl": "https://github.com/t/h",
              "releaseRef": "main"},
    )

    assert response.status_code in (403, 422)
    if response.status_code == 422:
        assert "움직입니다" in response.json()["detail"]


def test_disable_and_rollback_are_admin_only(client, monkeypatch):
    _runtime_ready(monkeypatch)

    for path in ("disable", "rollback"):
        response = client.post(
            f"/api/specialist-runtime/specialists/hermes/{path}",
            headers=member(client), json={"note": ""},
        )
        assert response.status_code == 403, path


def test_the_runtime_api_path_is_separate_from_stage_one():
    """상한과 검사가 다르다. 같은 경로에 얹으면 한쪽 완화가 다른 쪽을 넓힌다."""
    paths = {
        getattr(route, "path", "") for route in console_app.app.routes
    }
    runtime = {p for p in paths if p.startswith("/api/specialist-runtime")}

    assert runtime, "실행형 경로가 없다"
    for path in runtime:
        assert not path.startswith("/api/specialists/"), path


def test_the_console_shows_the_deployed_contract_version(client, monkeypatch):
    """`specialist_bot.version` 은 **승인한 것**이고, 파일 버전은 **지금 도는 것**이다.

    둘이 갈리면 승인 밖에서 프롬프트가 바뀐 것인데, 나란히 보이지 않으면 오류
    없이 지나간다. `prompt_version()` 은 만들어 두고 아무도 안 읽던 함수였다 —
    만들고 안 잇는 것이 우리가 가장 자주 겪은 고장이다.
    """
    monkeypatch.setattr(
        console_app.specialist_store, "list_specialists",
        lambda: [{
            "key": "hermes", "name": "Hermes", "domain": "내부 문서",
            "adapter": "hermes", "state": "enabled", "version": "1",
            "workspaces": ["fin"], "artifact_hashes": {},
        }],
    )
    monkeypatch.setattr(console_app.specialist_store, "list_requests", lambda: [])
    monkeypatch.setattr(console_app.specialist_store, "adapters", lambda: [])

    row = client.get("/api/specialists", headers=member(client)).json()["specialists"][0]

    from tybot.specialist_adapters import prompt_version

    assert row["version"] == "1", "승인 버전"
    # 계약 파일의 버전은 올라간다. **숫자를 못 박지 않는다** — 여기서 고정하면
    # 계약을 고칠 때마다 무관한 테스트가 깨지고, 정작 보려던 것(승인 버전과
    # 배포 버전이 **다르게** 보이는가)은 안 보인다.
    assert row["deployedVersion"] == prompt_version("hermes")
    assert row["deployedVersion"] != row["version"], "갈린 것이 보여야 한다"


def test_an_unreadable_version_does_not_break_the_list():
    """버전 하나 때문에 전문 봇 목록이 통째로 안 뜨면 그게 더 나쁘다."""
    assert console_app._deployed_prompt_version("없는어댑터") == ""
    assert console_app._deployed_prompt_version("") == ""


def test_the_console_shows_declared_and_contract_execution_mode(client, monkeypatch):
    """DB 가 `tools` 인데 실제로는 `prompt` 로 돌던 일이 있었다(2026-09-13).

    오류가 나지 않아서 몇 주 동안 아무도 몰랐다. 둘을 같은 화면에 두면 갈린
    순간이 눈에 보인다 — 그게 이 필드가 있는 유일한 이유다.
    """
    monkeypatch.setattr(
        console_app.specialist_store, "list_specialists",
        lambda: [{
            "key": "hermes", "name": "Hermes", "domain": "내부 문서",
            "adapter": "hermes", "state": "enabled", "version": "1",
            "execution_mode": "prompt", "rules": "",
            "workspaces": ["fin"], "artifact_hashes": {},
        }],
    )
    monkeypatch.setattr(console_app.specialist_store, "list_requests", lambda: [])
    monkeypatch.setattr(console_app.specialist_store, "adapters", lambda: [])

    row = client.get("/api/specialists", headers=member(client)).json()["specialists"][0]

    assert row["executionMode"] == "prompt", "DB 가 선언한 것"
    assert row["contractExecutionMode"] == "tools", "계약이 말하는 것"
    assert row["executionMode"] != row["contractExecutionMode"], "갈린 것이 보여야 한다"
    assert "internal_document_qa" in row["capabilities"]
    assert row["supportsVisual"] is True
    assert row["rulesSource"] == "file"


def test_console_rules_source_says_which_one_actually_runs(client, monkeypatch):
    """DB 규칙이 파일 계약보다 우선한다. 파일만 고치고 안 바뀌는 상황을 구별한다."""
    monkeypatch.setattr(
        console_app.specialist_store, "list_specialists",
        lambda: [{
            "key": "hermes", "name": "Hermes", "domain": "내부 문서",
            "adapter": "hermes", "state": "enabled", "version": "1",
            "execution_mode": "tools", "rules": "콘솔에서 넣은 규칙",
            "workspaces": ["fin"], "artifact_hashes": {},
        }],
    )
    monkeypatch.setattr(console_app.specialist_store, "list_requests", lambda: [])
    monkeypatch.setattr(console_app.specialist_store, "adapters", lambda: [])

    row = client.get("/api/specialists", headers=member(client)).json()["specialists"][0]

    assert row["rulesSource"] == "console"


# --- 채널 관리 (2026-09-15) -----------------------------------------------------
#
# 옛날에 만든 채널은 담당자가 없어 `/채널 수정` 이 안 된다. 담당자가 없으면 검토자도
# 못 정하고, 그러면 첨부 검수 DM 도 안 간다. 표에서 한 번에 정한다.
def _channel_rows(monkeypatch, rows=None, totals=None, candidates=None):
    from tybot.console.channel_admin import ChannelRow

    rows = rows if rows is not None else [
        ChannelRow(workspace="tyit", workspace_label="전산팀",
                   channel_id="C1", channel="#팀-전산_ABB155-주간보고")
    ]
    monkeypatch.setattr(
        console_app.channel_admin, "snapshot",
        lambda *a, **k: (rows, totals or {"channels": len(rows), "missingOwner": 1,
                                          "missingReviewer": 1, "activeMissingOwner": 0}),
    )
    monkeypatch.setattr(
        console_app.channel_admin, "owner_candidates",
        lambda: candidates if candidates is not None else [
            {"workspace": "tyit", "slackUser": "U1", "name": "단라운", "org": "전산팀"}
        ],
    )
    return rows


def test_channel_grid_lists_channels(client, monkeypatch):
    _channel_rows(monkeypatch)
    response = client.get("/api/channels", headers=owner(client))
    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["missingOwner"] == 1
    assert body["rows"][0]["channel"] == "#팀-전산_ABB155-주간보고"
    assert body["rows"][0]["needsOwner"] is True
    assert body["candidates"][0]["slackUser"] == "U1"


def test_channel_grid_is_admin_only(client, monkeypatch):
    """채널 목록 자체가 조직 구조를 드러낸다(원칙 3)."""
    _channel_rows(monkeypatch)
    assert client.get("/api/channels", headers=member(client)).status_code == 403


def test_channel_grid_says_which_piece_is_missing(client, monkeypatch):
    """조용히 빈 표를 주면 「채널이 없다」 로 읽힌다."""
    def _broken(*_a, **_k):
        raise RuntimeError("검토자 DB 없음")

    monkeypatch.setattr(console_app.channel_admin, "snapshot", _broken)
    response = client.get("/api/channels", headers=owner(client))
    assert response.status_code == 503
    assert "검토자 DB 없음" in response.json()["detail"]


def test_bulk_owner_assignment(client, monkeypatch):
    seen: dict = {}

    def _assign(_store, targets, owner_id, *, actor, overwrite):
        seen.update(targets=targets, owner=owner_id, actor=actor, overwrite=overwrite)
        return console_app.channel_admin.AssignResult(changed=["#a"])

    _channel_rows(monkeypatch)
    monkeypatch.setattr(console_app.channel_admin, "owner_store", lambda: object())
    monkeypatch.setattr(console_app.channel_admin, "is_known_user", lambda _u: True)
    monkeypatch.setattr(
        console_app.channel_admin, "channel_names", lambda: {("tyit", "C1"): "#a"}
    )
    monkeypatch.setattr(console_app.channel_admin, "assign_owner", _assign)

    response = client.post(
        "/api/channels/owner",
        json={"owner": "U1", "channels": ["tyit:C1"]},
        headers=_write_headers(owner(client)),
    )
    assert response.status_code == 200
    assert seen["targets"] == [("tyit", "C1", "#a")]
    assert seen["overwrite"] is False
    assert response.json()["result"]["changed"] == ["#a"]


def test_unknown_owner_is_refused(client, monkeypatch):
    """오타가 그대로 저장되면 그 채널은 계속 아무도 못 고친다."""
    _channel_rows(monkeypatch)
    monkeypatch.setattr(console_app.channel_admin, "is_known_user", lambda _u: False)
    monkeypatch.setattr(console_app.channel_admin, "channel_names", lambda: {})

    response = client.post(
        "/api/channels/owner",
        json={"owner": "UZZZZ", "channels": ["tyit:C1"]},
        headers=_write_headers(owner(client)),
    )
    assert response.status_code == 422
    assert "사번" in response.json()["detail"]


def test_malformed_channel_key_is_refused(client, monkeypatch):
    _channel_rows(monkeypatch)
    monkeypatch.setattr(console_app.channel_admin, "is_known_user", lambda _u: True)
    monkeypatch.setattr(console_app.channel_admin, "channel_names", lambda: {})

    response = client.post(
        "/api/channels/owner",
        json={"owner": "U1", "channels": ["채널ID없음"]},
        headers=_write_headers(owner(client)),
    )
    assert response.status_code == 422


def test_owner_assignment_is_admin_only(client, monkeypatch):
    _channel_rows(monkeypatch)
    response = client.post(
        "/api/channels/owner",
        json={"owner": "U1", "channels": ["tyit:C1"]},
        headers=_write_headers(member(client)),
    )
    assert response.status_code == 403


def test_lock_conflict_is_reported_not_swallowed(client, monkeypatch):
    """조용히 덮어쓰면 다른 쪽 변경이 사라지고, 화면에는 성공으로 보인다."""
    from tybot.channel_management import ChannelOwnerBusy

    def _busy(*_a, **_k):
        raise ChannelOwnerBusy("다른 작업이 쓰는 중입니다.")

    _channel_rows(monkeypatch)
    monkeypatch.setattr(console_app.channel_admin, "owner_store", lambda: object())
    monkeypatch.setattr(console_app.channel_admin, "is_known_user", lambda _u: True)
    monkeypatch.setattr(console_app.channel_admin, "channel_names", lambda: {})
    monkeypatch.setattr(console_app.channel_admin, "assign_owner", _busy)

    response = client.post(
        "/api/channels/owner",
        json={"owner": "U1", "channels": ["tyit:C1"]},
        headers=_write_headers(owner(client)),
    )
    assert response.status_code == 409


def test_assignment_is_audited(client, monkeypatch):
    """나중에 「이 사람이 왜 담당자인가」 를 답할 수 있어야 한다."""
    events: list[dict] = []
    _channel_rows(monkeypatch)
    monkeypatch.setattr(console_app.channel_admin, "owner_store", lambda: object())
    monkeypatch.setattr(console_app.channel_admin, "is_known_user", lambda _u: True)
    monkeypatch.setattr(console_app.channel_admin, "channel_names", lambda: {})
    monkeypatch.setattr(
        console_app.channel_admin, "assign_owner",
        lambda *a, **k: console_app.channel_admin.AssignResult(changed=["#a"]),
    )
    monkeypatch.setattr(console_app.audit_store, "record", lambda **kw: events.append(kw))

    client.post(
        "/api/channels/owner",
        json={"owner": "U1", "channels": ["tyit:C1"]},
        headers=_write_headers(owner(client)),
    )
    done = [e for e in events if e.get("category") == "channel"]
    assert done and done[-1]["target_id"] == "U1"
    assert done[-1]["metadata"]["changed"] == 1


def test_channel_collection_job_starts_for_known_channels(client, monkeypatch):
    _channel_rows(monkeypatch)
    seen = {}

    def _start(mode, targets, *, actor):
        seen.update(mode=mode, targets=targets, actor=actor)
        return {"id": "a" * 32, "status": "queued", "mode": mode}

    monkeypatch.setattr(console_app.collection_jobs, "start", _start)
    response = client.post(
        "/api/channels/collection-jobs",
        json={"mode": "history", "channels": ["tyit:C1"]},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 202
    assert seen["mode"] == "history"
    assert seen["targets"] == [("tyit", "C1")]


def test_channel_collection_job_rejects_unknown_channels(client, monkeypatch):
    _channel_rows(monkeypatch)
    monkeypatch.setattr(
        console_app.collection_jobs,
        "start",
        lambda *args, **kwargs: pytest.fail("unknown channel must not start a process"),
    )

    response = client.post(
        "/api/channels/collection-jobs",
        json={"mode": "files", "channels": ["tyit:C999"]},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 422


def test_channel_collection_jobs_are_admin_only(client, monkeypatch):
    _channel_rows(monkeypatch)
    assert (
        client.get("/api/channels/collection-jobs/latest", headers=member(client)).status_code
        == 403
    )


def test_channel_review_job_starts_for_a_known_channel_with_reviewers(
    client, monkeypatch
):
    from tybot.console.channel_admin import ChannelRow

    _channel_rows(
        monkeypatch,
        rows=[
            ChannelRow(
                workspace="tyit",
                workspace_label="전산팀",
                channel_id="C1",
                channel="#주간보고",
                reviewers=["U1"],
            )
        ],
    )
    seen = {}

    def _start(targets, *, actor, resend=False, **rest):
        seen.update(targets=list(targets), actor=actor, resend=resend, **rest)
        return {"id": "a" * 32, "status": "queued"}

    monkeypatch.setattr(console_app.review_jobs, "start", _start)
    response = client.post(
        "/api/channels/review-jobs",
        json={"channel": "tyit:C1"},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 202
    assert seen["targets"] == [("tyit", "C1")]
    assert seen["resend"] is False


def test_channel_review_job_accepts_several_channels_at_once(client, monkeypatch):
    """채널마다 작업을 따로 띄우면 「한 번에 하나」 잠금에 걸려 두 번째가 거절된다."""
    from tybot.console.channel_admin import ChannelRow

    _channel_rows(
        monkeypatch,
        rows=[
            ChannelRow(
                workspace="tyit",
                workspace_label="전산팀",
                channel_id="C1",
                channel="#주간보고",
                reviewers=["U1"],
            ),
            ChannelRow(
                workspace="mgmt",
                workspace_label="경영",
                channel_id="C2",
                channel="#경영보고",
                reviewers=["U2"],
            ),
        ],
    )
    seen = {}

    def _start(targets, *, actor, resend=False, **rest):
        seen.update(targets=list(targets), resend=resend, **rest)
        return {"id": "a" * 32, "status": "queued"}

    monkeypatch.setattr(console_app.review_jobs, "start", _start)
    response = client.post(
        "/api/channels/review-jobs",
        json={"channels": ["tyit:C1", "mgmt:C2"], "resend": True},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 202
    assert seen["targets"] == [("tyit", "C1"), ("mgmt", "C2")]
    assert seen["resend"] is True


def test_channel_review_job_refuses_the_whole_batch_when_one_channel_is_unknown(
    client, monkeypatch
):
    """모르는 채널을 조용히 빼면 운영자는 그 채널에도 보낸 줄 안다."""
    from tybot.console.channel_admin import ChannelRow

    _channel_rows(
        monkeypatch,
        rows=[
            ChannelRow(
                workspace="tyit",
                workspace_label="전산팀",
                channel_id="C1",
                channel="#주간보고",
                reviewers=["U1"],
            )
        ],
    )
    monkeypatch.setattr(
        console_app.review_jobs,
        "start",
        lambda *args, **kwargs: pytest.fail("unknown channel must not start a job"),
    )

    response = client.post(
        "/api/channels/review-jobs",
        json={"channels": ["tyit:C1", "tyit:C9"]},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 422


def test_channel_review_job_refuses_a_channel_without_reviewers(client, monkeypatch):
    _channel_rows(monkeypatch)
    monkeypatch.setattr(
        console_app.review_jobs,
        "start",
        lambda *args, **kwargs: pytest.fail("must not start without a reviewer"),
    )

    response = client.post(
        "/api/channels/review-jobs",
        json={"channel": "tyit:C1"},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 422
    assert "검토자" in response.json()["detail"]


def test_channel_review_jobs_are_admin_only(client):
    assert (
        client.get("/api/channels/review-jobs/latest", headers=member(client)).status_code
        == 403
    )


def test_channel_api_is_registered_before_the_static_frontend(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setenv("CONSOLE_DIST", str(tmp_path))

    console_app.mount_frontend()

    channel_index = next(
        index for index, route in enumerate(console_app.app.routes)
        if getattr(route, "path", None) == "/api/channels"
    )
    frontend_index = max(
        index for index, route in enumerate(console_app.app.routes)
        if getattr(route, "name", None) == "console"
    )
    assert channel_index < frontend_index


def test_generate_only_runs_for_a_channel_without_reviewers(client, monkeypatch):
    """검토자 지정은 채널마다 업무 협의라 몇 주가 걸린다. 그동안 후보 생성까지
    멈춰 있을 이유가 없다 — 생성은 사람에게 아무것도 보내지 않는다(B-62)."""
    from tybot.console.channel_admin import ChannelRow

    _channel_rows(
        monkeypatch,
        rows=[
            ChannelRow(
                workspace="tyit",
                workspace_label="전산팀",
                channel_id="C1",
                channel="#주간보고",
                reviewers=[],
            )
        ],
    )
    seen = {}

    def _start(targets, *, actor, **rest):
        seen.update(targets=list(targets), **rest)
        return {"id": "a" * 32, "status": "queued"}

    monkeypatch.setattr(console_app.review_jobs, "start", _start)
    response = client.post(
        "/api/channels/review-jobs",
        json={"channels": ["tyit:C1"], "generateOnly": True},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 202
    assert seen["targets"] == [("tyit", "C1")]
    assert seen["generate_only"] is True


def test_sending_still_requires_a_reviewer(client, monkeypatch):
    """후보 생성만 열어 준 것이다. 보내는 회차의 권한 경계는 그대로다."""
    _channel_rows(monkeypatch)
    monkeypatch.setattr(
        console_app.review_jobs,
        "start",
        lambda *args, **kwargs: pytest.fail("must not send without a reviewer"),
    )

    response = client.post(
        "/api/channels/review-jobs",
        json={"channels": ["tyit:C1"], "generateOnly": False},
        headers=_write_headers(owner(client)),
    )

    assert response.status_code == 422
    assert "검토자" in response.json()["detail"]


# --- 배포가 화면에 닿았는지 화면에서 본다 (WC-02) ------------------------------
#
# 2026-10-12: nginx 가 손으로 띄운 5일 된 프로세스를 가리키고 있었다. 배포는
# 성공으로 끝났고 파일도 새것이었는데 화면은 옛 코드였고, 찾는 데 서버에서
# `ps` 를 봐야 했다. 응답하는 프로세스가 **자기가 무엇인지 말하면** 바로 보인다.


def test_the_health_probe_says_which_build_is_answering(client, tmp_path, monkeypatch):
    """응답한 프로세스가 **자기 배포 커밋과 포트**를 말한다."""
    marker = tmp_path / ".deployed-commit"
    marker.write_text("dad503c7e2aef1b403ffc12f2a4bb1abfd00f5ba\n", encoding="utf-8")
    monkeypatch.setenv("TYBOT_APP_DIR", str(tmp_path))

    body = client.get("/api/health").json()

    assert body["ok"] is True
    assert body["deployedCommit"] == "dad503c"
    assert "startedAt" in body
    assert body["pid"] > 0


def test_an_unknown_build_is_not_reported_as_fine(client, tmp_path, monkeypatch):
    """커밋을 못 읽었으면 **모른다고 한다.** 빈 값을 「최신」 으로 읽으면 안 된다."""
    monkeypatch.setenv("TYBOT_APP_DIR", str(tmp_path / "없는곳"))

    body = client.get("/api/health").json()

    assert body["deployedCommit"] == ""


# --- 거절 사유를 말한다 (WC-02 후속, 2026-10-12) ------------------------------
#
# nginx 를 앞에 두자 모든 쓰기가 403 이 됐다. 메시지는 「허용되지 않은 화면에서
# 보낸 변경 요청입니다」 뿐이었고, 그걸로는 무엇을 어디에 넣어야 하는지 알 수 없다.
#
# 실제로 두 번 헤맸다 — nginx 가 Host 에서 포트를 떼는 것(`$host`)과,
# CONSOLE_ALLOWED_ORIGINS 에 콜론을 하나 더 친 오타(`::8788`). 둘 다 **받은
# Origin 과 기대한 값을 보여 줬으면** 그 자리에서 끝났다.


def test_a_rejected_origin_says_what_it_saw_and_what_to_set(client):
    """거절은 하되 **고칠 방법**을 같이 준다."""
    body = client.put(
        "/api/workspaces/tec",
        json={"label": "프로젝트금융"},
        headers={**owner(client), "Origin": "http://218.234.43.115:8788",
                 "X-TYBot-CSRF": "1"},
    ).json()
    detail = body["detail"]

    assert "http://218.234.43.115:8788" in detail, "받은 Origin 을 안 알려 줍니다"
    assert "CONSOLE_ALLOWED_ORIGINS" in detail, "어디에 넣어야 하는지 안 알려 줍니다"


def test_a_missing_origin_is_told_apart_from_a_wrong_one(client):
    """Origin 이 **없는 것**과 **다른 것**은 고치는 방법이 다르다."""
    body = client.put(
        "/api/workspaces/tec",
        json={"label": "프로젝트금융"},
        headers={**owner(client), "X-TYBot-CSRF": "1"},
    ).json()

    assert "Origin" in body["detail"]
    assert "CONSOLE_ALLOWED_ORIGINS" not in body["detail"], (
        "Origin 이 없는 것은 허용 목록 문제가 아닙니다"
    )


def test_channel_grid_period_is_passed_and_checked(client, monkeypatch):
    """기간 버튼(7·30일). 다른 값은 받지 않는다 — 화면에 없는 기간이 숫자로 나오면 안 된다."""
    seen = []
    _channel_rows(monkeypatch)
    rows_fn = console_app.channel_admin.snapshot
    monkeypatch.setattr(console_app.channel_admin, "snapshot",
                        lambda *a, **k: seen.append(k.get("period")) or rows_fn())
    assert client.get("/api/channels?period=7", headers=owner(client)).json()["period"] == 7
    assert client.get("/api/channels", headers=owner(client)).json()["period"] is None
    assert seen == [7, None]
    assert client.get("/api/channels?period=5", headers=owner(client)).status_code == 422


def test_collected_docs_counts_only_lines_inside_the_period(env):
    from tybot.console import reader

    full = {d["channel"]: d for d in reader.collected_docs()}
    week = {d["channel"]: d for d in reader.collected_docs(since=reader.period_cutoff(7))}
    later = {d["channel"]: d for d in reader.collected_docs(since="2999-01-01 00:00")}
    fin = "#팀_자금(ABB540)_주간보고"
    assert full[fin]["lines"] == 3 and full[fin]["attachmentLines"] == 1
    assert full[fin]["attachments"] == 1 and full[fin]["messages"] == 2
    assert full[fin]["attachmentKinds"] == {"document": 1, "image": 0, "canvas": 0, "other": 0}
    assert later[fin]["messages"] == 0 and later[fin]["attachments"] == 0
    assert week[fin]["lines"] == 3 and week[fin]["attachmentLines"] == 1 and week[fin]["documents"] == 1
    assert later[fin]["lines"] == 0 and later[fin]["attachmentLines"] == 0 and later[fin]["documents"] == 0
    assert reader._in_period("2026-11-05 09:12", "2026-11-01 00:00")
    assert not reader._in_period("", "2026-11-01 00:00")
    assert not reader._in_period("11/05 09:12", "2026-11-01 00:00")


def test_admin_chooses_console_or_bot_deploy(client, monkeypatch):
    """배포 관리의 버튼 둘. 범위는 고정 값 둘 중 하나로만 넘어간다."""
    seen = []
    monkeypatch.setattr(console_app.deploy_request, "request_deploy",
                        lambda actor, **kw: seen.append(kw.get("scope")) or {"ok": True})
    monkeypatch.setattr(console_app.deploy_request, "console_status", lambda: {"state": "queued"})
    headers = _write_headers(owner(client))
    assert client.put("/api/deployment/request", json={"scope": "console"}, headers=headers).status_code == 200
    assert client.put("/api/deployment/request", json={"scope": "bot"}, headers=headers).status_code == 200
    assert client.put("/api/deployment/request", json={}, headers=headers).status_code == 200
    assert seen == ["console", "all", "all"]
    assert client.put("/api/deployment/request", json={"scope": "root"}, headers=headers).status_code == 422


def test_specialist_calls_can_be_split_by_bot(client, monkeypatch):
    """봇 분류 상태에서 TYBot·VIPBot 호출을 가른다."""
    seen: list[dict] = []

    def fake(**kwargs):
        seen.append(kwargs)
        return [{
            "id": 8, "at": "2026-11-16T09:00:00+09:00", "workspace": "mgmt", "specialist": "hermes",
            "routing_reason": "", "confidence": None, "result": "success", "elapsed_ms": 1,
            "cost_usd": 0, "error_code": "", "qa_record_id": "", "decision_id": "",
            "task_index": 0, "task_kind": "", "required_capability": "", "bot": "vipbot",
        }]

    monkeypatch.setattr(console_app.specialist_store, "list_calls", fake)
    response = client.get("/api/specialist-calls?bot=VIPBot", headers=member(client))

    assert response.status_code == 200
    assert seen[0]["bot"] == "vipbot"
    assert response.json()["calls"][0]["bot"] == "vipbot"


def test_specialist_calls_include_direct_answers(client, monkeypatch):
    """VIPBot·TYBot 이 직접 답한 질문도 봇 분류 상태에 그 봇으로 나온다."""
    call = {
        "id": 9, "at": datetime(2026, 11, 19, 11, 8, tzinfo=UTC), "workspace": "tyit",
        "specialist": "hermes", "routing_reason": "", "confidence": 0.8, "result": "success",
        "elapsed_ms": 1, "cost_usd": 0, "error_code": "", "qa_record_id": "c" * 32,
        "decision_id": "", "task_index": 0, "task_kind": "", "required_capability": "", "bot": "vipbot",
    }
    monkeypatch.setattr(console_app.specialist_store, "list_calls", lambda **_kw: [call])
    direct = {
        "id": "qa:" + "d" * 32, "at": datetime(2026, 11, 19, 11, 9, tzinfo=UTC),
        "workspace": "tyit", "specialist": "", "result": "direct", "qaRecordKey": "d" * 32, "bot": "vipbot",
    }
    seen: list[dict] = []
    monkeypatch.setattr(console_app.answer_records, "direct_answer_rows",
                        lambda **kw: seen.append(kw) or [direct])

    calls = client.get("/api/specialist-calls", headers=member(client)).json()["calls"]
    assert [c["result"] for c in calls] == ["direct", "success"]      # 시각순
    assert seen[0]["exclude_keys"] == {"c" * 32}

    only = client.get("/api/specialist-calls?result=direct", headers=member(client)).json()["calls"]
    assert [c["result"] for c in only] == ["direct"]
    hermes = client.get("/api/specialist-calls?specialist=hermes", headers=member(client)).json()["calls"]
    assert [c["result"] for c in hermes] == ["success"]
