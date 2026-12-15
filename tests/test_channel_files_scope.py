"""B-113 단계 B 보완 — 파일 탭 단계의 범위·상한·사유·재개·rhwp 예외·최신성.

1. 미리보기도 파일 탭을 같은 범위·상한으로 세고, 실제 실행은 그 범위를 넘지 않는다
2. 기간 지정 메시지 소급은 그 기간에 올라온 파일만 — 채널 전체 파일 복구는 별도 종류
3. 대기가 있으면 succeeded 가 아니다. 의도적 제외·권한 확인 실패·일시적 장애는 다른 사유
4. 제외·실패 파일이 앞자리를 계속 차지하지 않는다(원장·재시도 상한)
5. 승인된 rhwp 앱의 PDF 는 메시지 수집과 같은 판정으로 받는다. 앱 ID 가 불확실하면 안 받는다
6. 복구본의 삭제·공유 철회·확인 오래됨이 검색·모델 입력·EvidenceRef 에서 빠진다

합성 데이터만 쓴다.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from tests.test_backfill_runner import Jobs, Membership
from tests.test_channel_files_sweep import CHANNEL, NAME, PDF, Slack, env  # noqa: F401
from tybot import attachment_lane_eval as lane_eval
from tybot import conversion_policy
from tybot.access import RequestContext
from tybot.archive import file_freshness, file_sweep, file_tab, files
from tybot.archive.backfill_runner import BackfillRunner
from tybot.archive.store import ArchiveStore

ROW = {
    "channel_id": CHANNEL,
    "channel_name": NAME,
    "membership": "joined",
    "operator_hold": False,
    "mode": "active",
}
APP = "A0RHWP0001"
BASE_TS = 1764000000


def _file(file_id: str, *, created: int = BASE_TS, **over) -> dict:
    raw = dict(
        PDF,
        id=file_id,
        created=created,
        name=f"합성 {file_id}.pdf",
        permalink=f"https://example.slack.com/files/UHUMAN0001/{file_id}/report",
    )
    raw.update(over)
    return raw


class Tab(Slack):
    """파일 탭 + 메시지 기록 + Slack 장애를 흉내 낸다."""

    def __init__(self, files_=(), *, info_fail=(), messages=None, history=None, **kw):
        super().__init__(files_, **kw)
        self.info_fail = set(info_fail)
        self.messages = list(messages or [])  # 메시지 기록 소급이 보는 것
        self.history = dict(history or {})  # 공유 메시지 ts → 메시지
        self.history_calls = 0
        self.list_calls: list[dict] = []

    def conversations_history(self, **kwargs):
        self.history_calls += 1
        ts = kwargs.get("latest")
        if ts and ts == kwargs.get("oldest"):
            msg = self.history.get(ts)
            return {"messages": [msg] if msg else []}
        return {"messages": self.messages, "response_metadata": {"next_cursor": ""}}

    def files_list(self, **kwargs):
        self.list_calls.append(dict(kwargs))
        return super().files_list(**kwargs)

    def files_info(self, *, file):
        if file in self.info_fail:
            raise RuntimeError("ratelimited")
        return super().files_info(file=file)

    def users_info(self, *, user):
        return {"user": {"id": user, "is_bot": user in self.bots}}


def _runner(env, slack, **job):  # noqa: F811
    row = {
        "id": 9,
        "workspace": "mgmt",
        "channel_id": CHANNEL,
        "dry_run": False,
        "from_ts": "",
        "to_ts": "",
        **job,
    }
    jobs = Jobs(row)
    return BackfillRunner("mgmt", slack, env.collector, jobs, Membership([ROW])), jobs


def _run(env, slack, **job):  # noqa: F811
    runner, jobs = _runner(env, slack, **job)
    assert runner.run_once()
    return jobs.finished[2]


def _canonical(env, file_id):  # noqa: F811
    return list(env.root.glob(f"mgmt/*/archive/attachments/{file_id}/*.md"))


@pytest.fixture
def cap(monkeypatch):
    def set_cap(n):
        monkeypatch.setattr(file_sweep, "FILE_SWEEP_MAX", n)

    return set_cap


# --- 1. 미리보기 = 실제 실행의 범위·상한 -------------------------------------------


def test_the_preview_counts_file_tab_candidates_with_the_same_cap(env, cap):  # noqa: F811
    cap(2)
    bot = _file("F0BOT00001", user="UBOT000001")
    slack = Tab([_file(f"F0HUMAN00{i}") for i in range(5)] + [bot], bots={"UBOT000001"})

    result = _run(env, slack, dry_run=True)

    counts = result["file_counts"]
    assert env.downloads == []  # 미리보기는 내려받지 않는다
    assert counts["dry_run"] is True
    assert counts["candidates"] == 6 and counts["selected"] == 2 and counts["over_cap"] == 3
    assert counts["excluded"] == 1 and counts["reasons"] == {"excluded_bot_output": 1}
    assert result["found"] == 6 and result["refused"] == 1
    assert not list(env.root.glob("mgmt/*/file-inventory/**/*.json"))  # 원장도 안 쓴다


def test_the_apply_never_exceeds_what_the_preview_selected(env, cap):  # noqa: F811
    cap(2)
    slack = Tab([_file(f"F0HUMAN00{i}") for i in range(5)])

    result = _run(env, slack, file_limit=1)

    assert len(env.downloads) == 1
    assert result["file_counts"]["selected"] == 1 and result["file_counts"]["over_cap"] == 4
    # 남은 파일이 있으면 succeeded 가 아니다.
    assert result["state"] == "partial" and result["error_code"] == "files_over_cap"


def test_the_apply_ignores_files_uploaded_after_the_preview_started(env):  # noqa: F811
    old, new = _file("F0OLD00001", created=BASE_TS), _file("F0NEW00001", created=BASE_TS + 600)
    slack = Tab([old, new])

    _run(env, slack, file_until_ts=f"{BASE_TS + 60}.000000", file_limit=5)

    assert env.downloads == ["F0OLD00001"]


def test_the_console_pins_the_apply_to_the_preview_scope():
    from tests.test_supervisor_admin import FakeRepo, _job, _runtime
    from tybot.console import supervisor_admin

    started = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    preview = _job(
        id=5, from_ts="", to_ts="", started_at=started, file_counts={"selected": 7, "over_cap": 3}
    )
    repo = FakeRepo(_runtime(), jobs=[preview])
    actor = supervisor_admin.Actor("dan", "파일 탭 복구")

    out = supervisor_admin.request_backfill(
        "tyit",
        actor,
        repo,
        channel_id="C1",
        dry_run=False,
        audit_repo=repo,
    )

    job = out["job"]
    assert job["file_limit"] == 7
    assert job["file_until_ts"] == f"{started.timestamp():.6f}"
    assert job["kind"] == "messages"


# --- 2. 기간 소급과 채널 전체 파일 복구를 나눈다 ---------------------------------------


def test_a_short_range_backfill_only_takes_files_uploaded_in_that_range(env):  # noqa: F811
    inside = _file("F0INSIDE01", created=BASE_TS + 100)
    before = _file("F0BEFORE01", created=BASE_TS - 86400 * 30)
    unknown = _file("F0NOTIME01", created=0)
    slack = Tab([inside, before, unknown])

    result = _run(env, slack, from_ts=f"{BASE_TS}.000000", to_ts=f"{BASE_TS + 3600}.000000")

    assert env.downloads == ["F0INSIDE01"]  # 채널 전체 파일로 번지지 않는다
    assert result["file_counts"]["listed"] == 1
    assert result["file_counts"]["scope"]["bounded"] is True
    # Slack 에도 같은 범위를 넘긴다.
    assert slack.list_calls[0]["ts_from"] == str(BASE_TS)


def test_channel_file_recovery_is_its_own_job_kind_without_message_history(env):  # noqa: F811
    slack = Tab([_file("F0TABONLY1")])

    result = _run(env, slack, kind="channel_files")

    assert slack.history_calls == 0  # 메시지 기록은 읽지 않는다
    assert env.downloads == ["F0TABONLY1"] and result["state"] == "succeeded"


def test_an_unknown_job_kind_fails_closed(env):  # noqa: F811
    slack = Tab([_file("F0TABONLY1")])

    result = _run(env, slack, kind="everything")

    assert result["state"] == "failed" and result["error_code"] == "unknown_job_kind"
    assert env.downloads == []


def test_the_console_keeps_the_two_kinds_apart():
    from tests.test_supervisor_admin import FakeRepo, _job, _runtime
    from tybot.console import supervisor_admin

    preview = _job(id=5, from_ts="", to_ts="", file_counts={"selected": 2})
    repo = FakeRepo(_runtime(), jobs=[preview])
    actor = supervisor_admin.Actor("dan", "파일 탭 복구")

    with pytest.raises(supervisor_admin.AdminRefused):
        supervisor_admin.request_backfill(
            "tyit", actor, repo, channel_id="C1", kind="whatever", audit_repo=repo
        )
    # 메시지 소급 미리보기로 채널 파일 복구를 실행할 수 없다.
    with pytest.raises(supervisor_admin.AdminRefused, match="미리보기"):
        supervisor_admin.request_backfill(
            "tyit",
            actor,
            repo,
            channel_id="C1",
            dry_run=False,
            kind="channel_files",
            audit_repo=repo,
        )
    queued = supervisor_admin.request_backfill(
        "tyit", actor, repo, channel_id="C1", kind="channel_files", audit_repo=repo
    )
    assert queued["job"]["kind"] == "channel_files" and queued["job"]["dry_run"] is True
    assert repo.audit[-1]["field"] == "channel_files_dry_run"


# --- 3. 대기는 succeeded 가 아니다 · 사유를 나눈다 -------------------------------------


def test_pending_conversion_keeps_the_job_partial(env, monkeypatch):  # noqa: F811
    from tybot import pii_screen

    monkeypatch.setattr(
        pii_screen, "screen_document", lambda *a, **k: pii_screen.ScreenResult(True, "fixture", ())
    )
    result = _run(env, Tab([_file("F0BLOCKED1")]))

    assert result["state"] == "partial" and result["error_code"] == "files_pending"
    assert result["file_counts"]["reasons"] == {"not_searchable": 1}
    assert result["file_counts"]["pending"] == 1 and result["written"] == 0


def test_each_kind_of_not_collecting_has_its_own_fixed_reason(env, monkeypatch):  # noqa: F811
    real_download = files.download_bytes

    def download(f, *a, **k):
        if f.id == "F0DLFAIL01":
            raise files.DownloadError("fixture download failure")
        return real_download(f, *a, **k)

    monkeypatch.setattr(files, "download_bytes", download)
    slack = Tab(
        [
            _file("F0BOT00001", user="UBOT000001"),
            _file("F0HWP00001", name="합성 업무보고.hwp", filetype="hwp"),
            _file("F0UNSHARE1", groups=[]),
            _file("F0SLACK001"),
            _file("F0DLFAIL01"),
            _file("F0GOOD0001"),
        ],
        bots={"UBOT000001"},
        info_fail={"F0SLACK001"},
    )

    result = _run(env, slack)

    reasons = result["file_counts"]["reasons"]
    assert reasons == {
        "excluded_bot_output": 1,
        "excluded_hwp": 1,
        "permission_unconfirmed": 1,
        "slack_error": 1,
        "download_failed": 1,
    }
    assert result["refused"] == 2 and result["written"] == 1
    assert result["state"] == "partial" and result["error_code"] == "files_failed"
    assert set(reasons) <= file_tab.ALL


# --- 4. 제외·실패가 앞자리를 계속 차지하지 않는다 ---------------------------------------


def test_excluded_bot_files_do_not_take_the_cap(env, cap):  # noqa: F811
    cap(1)
    bots = [_file(f"F0BOT0000{i}", user="UBOT000001") for i in range(3)]
    slack = Tab([*bots, _file("F0GOOD0001")], bots={"UBOT000001"})

    result = _run(env, slack)

    assert env.downloads == ["F0GOOD0001"]
    assert result["file_counts"]["reasons"] == {"excluded_bot_output": 3}


def test_failed_files_go_behind_fresh_ones_and_stop_after_the_retry_limit(env, cap):  # noqa: F811
    cap(2)
    failing = ["F0FAIL0001", "F0FAIL0002"]
    good = ["F0GOOD0001", "F0GOOD0002"]
    slack = Tab([_file(f) for f in failing + good], info_fail=set(failing))

    first = _run(env, slack)
    assert first["file_counts"]["reasons"] == {"slack_error": 2} and env.downloads == []

    second = _run(env, slack)
    assert env.downloads == good  # 처음 보는 파일이 앞이다
    assert second["written"] == 2

    for _ in range(file_sweep.MAX_ATTEMPTS):
        last = _run(env, slack)
    assert last["file_counts"]["reasons"] == {"retry_exhausted": 2}
    assert last["file_counts"]["selected"] == 0
    assert last["state"] == "partial"  # 영구 실패는 숨기지 않는다


def test_a_transient_failure_recovers_on_the_next_run(env):  # noqa: F811
    slack = Tab([_file("F0FLAKY001")], info_fail={"F0FLAKY001"})
    assert _run(env, slack)["state"] == "partial"

    slack.info_fail.clear()
    again = _run(env, slack)

    assert again["state"] == "succeeded" and env.downloads == ["F0FLAKY001"]
    ledger = list(env.root.glob("mgmt/*/file-inventory/sweep/*.json"))
    assert ledger == []  # 성공하면 원장이 걷힌다


# --- 5. 승인된 rhwp 앱의 PDF ----------------------------------------------------------


def _rhwp(file_id="F0RHWP0001", *, shares=None, app=APP, message_files=None):
    share_ts = f"{BASE_TS + 300}.000100"
    raw = _file(
        file_id,
        user="URHWPBOT01",
        created=BASE_TS + 300,
        name="합성 업무보고.pdf",
        shares={"private": {CHANNEL: shares if shares is not None else [{"ts": share_ts}]}},
    )
    message = {
        "ts": share_ts,
        "bot_id": "B0RHWP0001",
        "user": "URHWPBOT01",
        "subtype": "bot_message",
        "text": "변환했습니다",
        "files": message_files
        if message_files is not None
        else [{"id": file_id, "name": "합성 업무보고.pdf", "filetype": "pdf"}],
    }
    if app:
        message["app_id"] = app
    return raw, {share_ts: message}, share_ts


def _approve(*ids):
    conversion_policy.set_override(conversion_policy.from_db(app_ids=list(ids)))


def test_an_approved_rhwp_pdf_is_collected_with_converter_provenance(env):  # noqa: F811
    _approve(APP)
    raw, history, share_ts = _rhwp()
    slack = Tab([raw], bots={"URHWPBOT01"}, history=history)

    result = _run(env, slack)

    assert env.downloads == ["F0RHWP0001"] and result["written"] == 1
    meta = json.loads(
        next(env.root.glob("mgmt/*/staging/F0RHWP0001/metadata.json")).read_text(encoding="utf-8")
    )
    assert meta["converter_origin"]["approved"] is True
    assert meta["converter_origin"]["app_id"] == APP
    assert "human_upload_confirmed" not in meta  # 사람 업로드로 위장하지 않는다
    assert meta["origin_message_ts"] == share_ts


@pytest.mark.parametrize(
    "case,reason",
    [
        ("unapproved", "excluded_bot_output"),
        ("two_shares", "excluded_converter_unverified"),
        ("no_app_id", "excluded_converter_unverified"),
        ("other_file", "excluded_converter_unverified"),
    ],
)
def test_an_unprovable_converter_pdf_is_not_collected(env, case, reason):  # noqa: F811
    _approve("A0OTHER001" if case == "unapproved" else APP)
    kwargs = {
        "two_shares": {
            "shares": [{"ts": f"{BASE_TS + 300}.000100"}, {"ts": f"{BASE_TS + 900}.000100"}]
        },
        "no_app_id": {"app": ""},
        "other_file": {"message_files": [{"id": "F0ELSE0001", "name": "x.pdf"}]},
    }.get(case, {})
    raw, history, _ = _rhwp(**kwargs)
    slack = Tab([raw], bots={"URHWPBOT01"}, history=history)

    result = _run(env, slack)

    assert env.downloads == [] and not _canonical(env, "F0RHWP0001")
    assert result["file_counts"]["reasons"] == {reason: 1}


def test_the_preview_reports_the_converter_verdict_without_downloading(env):  # noqa: F811
    _approve(APP)
    raw, history, _ = _rhwp(app="")
    slack = Tab([raw], bots={"URHWPBOT01"}, history=history)

    result = _run(env, slack, dry_run=True)

    assert env.downloads == []
    assert result["file_counts"]["reasons"] == {"excluded_converter_unverified": 1}


def test_our_own_bot_pdf_is_never_a_converter_candidate(env):  # noqa: F811
    _approve(APP)
    raw, history, _ = _rhwp()
    raw["user"] = "UARCHIVER"
    slack = Tab([raw], history=history)

    result = _run(env, slack)

    assert env.downloads == [] and result["file_counts"]["reasons"] == {"excluded_bot_output": 1}


# --- 6. 복구본의 최신성 ---------------------------------------------------------------


def _answer(env, config, question="합성 F0KEEP0001 공정보고 내용을 정리해"):  # noqa: F811
    store = ArchiveStore(env.root)
    engine, capture = lane_eval._engine(store, config)
    ctx = RequestContext(workspace="mgmt", channels=frozenset({f"#{NAME}"}))
    ans = engine.answer(question, ctx)
    return store, ctx, ans, lane_eval._evidence_lines(capture)


def _paths(ans):
    return {ref.document_path for ref in ans.evidence_refs}


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
@pytest.mark.parametrize("how", ["deleted", "unshared"])
def test_a_deleted_or_unshared_recovered_file_leaves_the_model_input(env, config, how):  # noqa: F811
    keep = _file("F0KEEP0001", name="합성 F0KEEP0001 공정보고.pdf")
    slack = Tab([keep])
    _run(env, slack, kind="channel_files")
    store, ctx, ans, lines = _answer(env, config)
    assert any("F0KEEP0001" in p for p in _paths(ans))
    assert any("| 골조 | 45.0% | 43.2% |" in ln for ln in lines)

    if how == "deleted":
        slack.files = []
    else:
        keep["groups"] = []  # 이 채널 공유 철회 — 이 채널 파일 목록에서도 빠진다
        slack.files = []
    result = _run(env, slack, kind="channel_files", dry_run=True)
    assert result["file_counts"]["freshness"]["gone"] == 1  # 미리보기는 세기만 한다
    _run(env, slack, kind="channel_files")

    store, ctx, ans, lines = _answer(env, config)
    assert not any("F0KEEP0001" in p for p in _paths(ans))
    assert not any("| 골조 | 45.0% | 43.2% |" in ln for ln in lines)
    assert store.attachment_files(ctx) == []
    record = file_freshness.read(next(env.root.glob(f"mgmt/{CHANNEL}__*")), "F0KEEP0001")
    assert record["state"] == "gone"


def _channel_message(env, base):  # noqa: F811
    """그 채널의 사람 메시지 한 줄(보이는 채널 범위를 만든다)."""
    from tybot.archive import writer

    writer.ingest(
        env.root, workspace="mgmt", channel=f"#{NAME}", channel_id=CHANNEL, acl=[f"#{NAME}"],
        messages=[writer.IncomingMessage(datetime(2026, 11, 20, 1, tzinfo=UTC), "담당자", "확인")],
        channel_directory=base / "archive",
    )


def _input_and_trace(env, config):  # noqa: F811
    """모델 입력·EvidenceRef 와 QA `fileTrace` 를 함께 본다."""
    from tybot import evidence_lanes

    evidence_lanes.begin_lane_trail()
    _store, _ctx, ans, lines = _answer(env, config)
    trail = evidence_lanes.with_file_sources(evidence_lanes.lane_trail(), ans.evidence_refs)
    traces = [t[evidence_lanes.FILE_TRACE] for t in trail if evidence_lanes.FILE_TRACE in t]
    return ans, lines, traces[-1] if traces else {}


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
@pytest.mark.parametrize("record", ["missing", "stale"])
def test_an_unconfirmed_recovered_file_stays_evidence_and_is_only_flagged(env, config, record):  # noqa: F811
    """배포 직후(최신성 기록 0개)·재확인 실패로 오래된 복구본도 **근거에 남는다**(2026-12-15 지시).

    확인 못 한 것을 지운 것으로 다루지 않는다. 답변 본문에 경고를 붙이지 않고, QA 「주의」
    (`fileTrace.unverified`)로만 남긴다.
    """
    _run(env, Tab([_file("F0KEEP0001", name="합성 F0KEEP0001 공정보고.pdf")]), kind="channel_files")
    base = next(env.root.glob(f"mgmt/{CHANNEL}__*"))
    if record == "missing":
        file_freshness.record_path(base, "F0KEEP0001").unlink()  # 이번 변경 전 복구본의 모양
        assert not list(base.glob("file-inventory/freshness/*.json"))
    else:
        old = (datetime.now(UTC) - timedelta(days=31)).isoformat(timespec="seconds")
        file_freshness.write(base, "F0KEEP0001", CHANNEL, file_freshness.PRESENT, checked_at=old)

    ans, lines, trace = _input_and_trace(env, config)

    assert any("| 골조 | 45.0% | 43.2% |" in ln for ln in lines)
    assert any("F0KEEP0001" in p for p in _paths(ans))
    assert "확인 안 됨" not in ans.text and "공유 상태" not in ans.text
    assert trace["unverified"] == ["F0KEEP0001"]
    assert all(row["fileId"] != "F0KEEP0001" for row in trace["excluded"])


def test_a_fresh_recovered_file_is_not_flagged(env):  # noqa: F811
    _run(env, Tab([_file("F0KEEP0001", name="합성 F0KEEP0001 공정보고.pdf")]), kind="channel_files")

    _ans, _lines, trace = _input_and_trace(env, "tybot")

    assert "F0KEEP0001" in trace["input"] and trace["unverified"] == []


def test_the_check_period_comes_from_the_db_policy_not_env(env, monkeypatch):  # noqa: F811
    from tybot.archive import file_recheck_policy as policy

    monkeypatch.setenv("TYBOT_FILE_FRESHNESS_DAYS", "1")  # 더는 읽지 않는다
    _run(env, Tab([_file("F0KEEP0001", name="합성 F0KEEP0001 공정보고.pdf")]), kind="channel_files")
    base = next(env.root.glob(f"mgmt/{CHANNEL}__*"))
    old = (datetime.now(UTC) - timedelta(days=20)).isoformat(timespec="seconds")
    file_freshness.write(base, "F0KEEP0001", CHANNEL, file_freshness.PRESENT, checked_at=old)

    assert file_freshness.verdict(base, "F0KEEP0001") == ""  # 기본 30일 안
    policy.set_override({"mgmt": policy.FileRecheckPolicy(freshness_days=7, source="db")})
    try:
        assert file_freshness.verdict(base, "F0KEEP0001") == file_freshness.REJECT_UNVERIFIED
    finally:
        policy.set_override(None)


def test_a_ranged_sweep_does_not_tombstone_files_outside_its_range(env):  # noqa: F811
    keep = _file("F0KEEP0001", created=BASE_TS)
    slack = Tab([keep])
    _run(env, slack, kind="channel_files")
    slack.files = []  # 목록에서 사라졌지만, 아래 기간 밖이다

    result = _run(
        env,
        slack,
        kind="channel_files",
        from_ts=f"{BASE_TS + 86400}.000000",
        to_ts=f"{BASE_TS + 90000}.000000",
    )

    # 기간 밖 복구본은 판정하지 않는다(「모름」 으로만 센다).
    assert result["file_counts"]["freshness"] == {"confirmed": 0, "gone": 0, "unknown": 1}
    record = file_freshness.read(next(env.root.glob(f"mgmt/{CHANNEL}__*")), "F0KEEP0001")
    assert record["state"] == "present"


def test_message_attachments_are_not_subject_to_the_recovery_gate(tmp_path):
    from types import SimpleNamespace

    path = tmp_path / "mgmt" / f"{CHANNEL}__board" / "archive" / "attachments" / "F1" / "r.md"
    doc = SimpleNamespace(source_path=path, file_id="F1")
    assert file_freshness.gate(doc) == ""  # 영수증 없음 = 메시지로 들어온 첨부


def test_a_zero_file_apply_still_rechecks_freshness_without_downloading(env):  # noqa: F811
    from tests.test_supervisor_admin import FakeRepo, _job, _runtime
    from tybot.console import supervisor_admin

    slack = Tab([_file("F0KEEP0001")])
    _run(env, slack, kind="channel_files")
    slack.files = []
    # 미리보기가 0건을 골라도 실제 실행은 줄 선다 — 최신성 확인만 한다.
    repo = FakeRepo(_runtime(), jobs=[_job(id=5, from_ts="", to_ts="", kind="channel_files",
                                           file_counts={"selected": 0})])
    queued = supervisor_admin.request_backfill(
        "tyit", supervisor_admin.Actor("dan", "최신성 확인"), repo, channel_id="C1",
        dry_run=False, kind="channel_files", audit_repo=repo,
    )["job"]
    assert queued["file_limit"] == 0

    result = _run(env, slack, kind="channel_files", file_limit=0)

    assert env.downloads == ["F0KEEP0001"]  # 처음 복구 때 한 번뿐
    assert result["file_counts"]["freshness"]["gone"] == 1
    base = next(env.root.glob(f"mgmt/{CHANNEL}__*"))
    assert file_freshness.read(base, "F0KEEP0001")["state"] == "gone"


def test_an_unverifiable_converter_pdf_stays_excluded_after_the_retry_limit(env):  # noqa: F811
    _approve(APP)
    raw, history, _ = _rhwp(app="")
    slack = Tab([raw], bots={"URHWPBOT01"}, history=history)

    for _ in range(file_sweep.MAX_ATTEMPTS + 1):
        last = _run(env, slack)

    assert last["file_counts"]["reasons"] == {"excluded_converter_unverified": 1}
    assert last["file_counts"]["selected"] == 0 and last["state"] == "succeeded"
    assert env.downloads == []
