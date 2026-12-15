"""B-113 — 파일 탭 복구본의 야간 자동 재확인(파일 목록만, 비용 없음, 기본 켬, DB 정책으로 끔).

- 확인된 삭제·공유 철회만 근거에서 뺀다. 내려받기·메시지 기록 조회·LLM 은 없다
- 한 회차 상한과 재개 상태(`.file-recheck.json`), KST 02시 뒤 하루 한 번
- 정책은 DB(`archiver_workspace_runtime.file_recheck_enabled·file_freshness_days`)가 정본이다

합성 데이터만 쓴다.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.test_backfill_runner import Jobs, Membership
from tests.test_channel_files_scope import ROW, Tab, _file, _run, env  # noqa: F401
from tests.test_channel_files_sweep import CHANNEL
from tybot.archive import file_freshness, file_recheck, file_recheck_policy
from tybot.archive.backfill_runner import BackfillRunner

#: 2026-12-15 03:00 KST(= 12-14 18:00 UTC) — 02시 뒤.
NIGHT = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)
#: 2026-12-15 01:00 KST — 02시 전.
EARLY = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)


class PolicyJobs(Jobs):
    def __init__(self, *, enabled=True, days=30):
        super().__init__(None)
        self.row = {"file_recheck_enabled": enabled, "file_freshness_days": days}
        self.noted: list[str] = []

    def file_recheck_policy(self, workspace):
        return dict(self.row)

    def note_file_recheck(self, workspace, code):
        self.noted.append(code)


def _runner(env, slack, jobs=None):  # noqa: F811
    return BackfillRunner("mgmt", slack, env.collector, jobs or PolicyJobs(), Membership([ROW]))


def _recovered(env, slack):  # noqa: F811
    _run(env, slack, kind="channel_files")
    return next(env.root.glob(f"mgmt/{CHANNEL}__*"))


def test_a_file_deleted_in_slack_leaves_the_evidence_overnight_without_downloads(env):  # noqa: F811
    slack = Tab([_file("F0KEEP0001")])
    base = _recovered(env, slack)
    downloads = list(env.downloads)
    slack.files = []  # 사람이 Slack 에서 지웠다
    slack.history_calls = 0
    jobs = PolicyJobs()

    result = _runner(env, slack, jobs).recheck_files(now=NIGHT)

    assert result["state"] == "finished" and result["gone"] == 1
    assert file_freshness.read(base, "F0KEEP0001")["state"] == "gone"
    assert env.downloads == downloads and slack.history_calls == 0  # 목록만 읽었다
    assert jobs.noted == ["ok"]
    # 같은 날 두 번 돌지 않는다.
    assert _runner(env, slack, jobs).recheck_files(now=NIGHT) == {"state": "done_today"}


def test_a_present_file_is_reconfirmed(env):  # noqa: F811
    slack = Tab([_file("F0KEEP0001")])
    base = _recovered(env, slack)
    file_freshness.record_path(base, "F0KEEP0001").unlink()  # 배포 전 복구본(기록 없음)

    result = _runner(env, slack).recheck_files(now=NIGHT)

    assert result["confirmed"] == 1
    assert file_freshness.read(base, "F0KEEP0001")["state"] == "present"
    assert file_freshness.verdict(base, "F0KEEP0001") == ""


def test_the_db_policy_can_turn_it_off(env):  # noqa: F811
    slack = Tab([_file("F0KEEP0001")])
    base = _recovered(env, slack)
    slack.files = []

    result = _runner(env, slack, PolicyJobs(enabled=False)).recheck_files(now=NIGHT)

    assert result == {"state": "disabled"}
    assert file_freshness.read(base, "F0KEEP0001")["state"] == "present"


def test_it_waits_for_the_night(env):  # noqa: F811
    slack = Tab([_file("F0KEEP0001")])
    _recovered(env, slack)

    assert _runner(env, slack).recheck_files(now=EARLY) == {"state": "not_yet"}


def test_a_failed_listing_changes_nothing_and_retries_until_the_daily_limit(env):  # noqa: F811
    slack = Tab([_file("F0KEEP0001"), _file("F0KEEP0002")], pages=2)
    base = _recovered(env, slack)
    slack.fail_page = 2
    jobs = PolicyJobs()

    for _attempt in range(file_recheck.MAX_FAILURES_PER_DAY):
        result = _runner(env, slack, jobs).recheck_files(now=NIGHT)
        assert result["failed"] == 1 and result["gone"] == 0
    assert result["state"] == "finished"  # 그날은 넘긴다
    assert file_freshness.read(base, "F0KEEP0001")["state"] == "present"
    assert jobs.noted[-1] == "partial"


def test_each_tick_has_a_cap_and_resumes(env, monkeypatch):  # noqa: F811
    slack = Tab([_file("F0KEEP0001")])
    _recovered(env, slack)
    # 두 번째 복구본 채널(수집 대상이 아니라 오늘은 건너뛴다).
    other = env.root / "mgmt" / "C0FILES0002__other" / "file-inventory"
    other.mkdir(parents=True)
    (other / "F0OTHER001.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(file_recheck, "MAX_CHANNELS_PER_TICK", 1)
    runner = _runner(env, slack)

    first = file_recheck.tick(
        slack,
        runner.membership,
        env.collector,
        "mgmt",
        policy=file_recheck_policy.FileRecheckPolicy(),
        now=NIGHT,
        max_channels=1,
    )
    second = file_recheck.tick(
        slack,
        runner.membership,
        env.collector,
        "mgmt",
        policy=file_recheck_policy.FileRecheckPolicy(),
        now=NIGHT,
        max_channels=1,
    )

    assert first["state"] == "progress" and first["channels"] == 1
    assert second["state"] == "finished" and second["skipped"] == 1
    state = json.loads((env.root / "mgmt" / file_recheck.STATE_NAME).read_text("utf-8"))
    assert state["done"] == [CHANNEL, "C0FILES0002"]


def test_the_archiver_loop_rechecks_when_the_queue_is_idle():
    from tybot import archiving_bot

    stop = threading.Event()
    calls = []

    class Runner:
        workspace = "mgmt"

        def run_once(self):
            return False

        def recheck_files(self):
            calls.append(1)
            stop.set()

    archiving_bot._backfill_loop(Runner(), stop, 5)

    assert calls == [1]


def test_the_policy_defaults_to_on_and_a_month():
    policy = file_recheck_policy.from_row(None)
    assert policy.enabled is True and policy.freshness_days == 30
    assert file_recheck_policy.from_row(
        {"file_recheck_enabled": False, "file_freshness_days": 999}
    ) == file_recheck_policy.FileRecheckPolicy(enabled=False, freshness_days=365, source="db")


def test_the_console_sets_the_policy_with_a_reason_and_bounds():
    from tests.test_supervisor_admin import FakeRepo, _runtime
    from tybot.console import supervisor_admin

    class Repo(FakeRepo):
        def __init__(self):
            super().__init__(_runtime())
            self.policy = None

        def file_recheck_policy(self, workspace):
            return self.policy

        def save_file_recheck(self, workspace, enabled, days, actor):
            self.policy = {"file_recheck_enabled": enabled, "file_freshness_days": days}
            return 1

    repo = Repo()
    actor = supervisor_admin.Actor("dan", "야간 재확인 끔")
    assert supervisor_admin.runtime_detail("tyit", repo)["fileRecheck"]["enabled"] is True

    detail = supervisor_admin.set_file_recheck("tyit", False, 30, actor, repo, audit_repo=repo)

    assert (
        detail["fileRecheck"]["enabled"] is False and detail["fileRecheck"]["freshnessDays"] == 30
    )
    assert repo.audit[-1]["field"] == "file_recheck"
    with pytest.raises(supervisor_admin.AdminRefused):
        supervisor_admin.set_file_recheck("tyit", True, 0, actor, repo, audit_repo=repo)


def test_the_schema_keeps_the_policy_people_owned():
    import re

    sql = (
        Path(__file__).resolve().parents[1] / "deploy/sql/archiver_supervisor_schema.sql"
    ).read_text(encoding="utf-8")
    for column in (
        "file_recheck_enabled",
        "file_freshness_days",
        "file_recheck_at",
        "file_recheck_code",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {column} " in sql, column
    flat = re.sub(r"'\s*'", "", " ".join(sql.split()))
    grant = re.search(r"GRANT UPDATE \(([^)]*)\) ON TABLE archiver_workspace_runtime", flat).group(
        1
    )
    assert "file_recheck_at" in grant and "file_recheck_code" in grant
    assert "file_recheck_enabled" not in grant and "file_freshness_days" not in grant
    assert "BETWEEN 1 AND 365" in sql
