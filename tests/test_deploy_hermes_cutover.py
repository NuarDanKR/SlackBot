"""B-106 Hermes 요약 런타임 절체 — 배포 순서가 계약이다.

필수 순서(배포 차단 결함 수정, 2026-12-11):
1. 새 코드 설치(install.sh) 2. bot_profile 스키마 적용(apply-schema.sh)
3. `bot_profile_store --migrate-internal --apply --require-internal`
4. tybot·vipbot 이 none/internal/migrated — 남은 migrate·오류 없음
5. TYBot 재시작 뒤 `bot_profile_runtime` 이 load_ok 이고 내부 요약(`--verify-runtime`)
6. 그 뒤에만 hermes-rpc-shared·hermes-rpc@* 를 disable --now
7. 이전·기동 검증이 실패하면 Hermes RPC 는 살아 있고 배포는 실패로 끝난다
8. hermes-archiver@*(PF 직접 Hermes)는 자동 종료하지 않는다
"""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tybot import bot_profile
from tybot import bot_profile_store as store

ROOT = Path(__file__).resolve().parents[1]
INSTALL = (ROOT / "deploy/install.sh").read_text(encoding="utf-8")
UPDATE = (ROOT / "deploy/update.sh").read_text(encoding="utf-8")
RETIRE = (ROOT / "deploy/retire-hermes-summary.sh").read_text(encoding="utf-8")


def _code(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


# --- 순서 ---------------------------------------------------------------------------


def test_install_never_stops_hermes_before_the_profile_migration():
    code = _code(INSTALL)
    assert "retire_hermes_summary_runtime" not in code
    assert "retire-hermes-summary" not in code
    assert not [ln for ln in code.splitlines() if "disable" in ln and "hermes" in ln]


def test_update_runs_install_schema_migration_restart_verify_then_retire_in_order():
    code = _code(UPDATE)
    steps = [
        'bash "$SRC/deploy/install.sh"',
        'bash "$APP/deploy/apply-schema.sh"',
        "--migrate-internal --apply --require-internal",
        "systemctl restart tybot\n",
        "--verify-runtime --since",
        "retire-hermes-summary.sh",
    ]
    at = [code.index(step) for step in steps]
    assert at == sorted(at), dict(zip(steps, at, strict=True))
    assert code.count("retire-hermes-summary.sh") == 1
    # 재시작 기준 시각은 재시작 **직전**에 잡는다 — 옛 프로세스의 기록을 새 것으로 읽지 않게.
    assert code.index("RESTART_SINCE=") < code.index("systemctl restart tybot\n")


def test_retirement_is_only_reached_after_a_passing_verification():
    code = _code(UPDATE)
    block = code[
        code.index("if ((HERMES_VERIFIED)); then") : code.index("retire-hermes-summary.sh")
    ]
    assert "TYBOT_HERMES_CUTOVER_VERIFIED=1" in block
    assert 'if [[ -z "$HERMES_CUTOVER_FAILED" ]]; then' in code
    # 절체가 막히면 배포는 실패로 끝난다(콘솔이 성공으로 보이지 않게).
    tail = code[code.index('if [[ -n "$HERMES_CUTOVER_FAILED" ]]; then') :]
    assert "exit 6" in tail.split("\nfi", 1)[0]


def test_the_retire_script_refuses_to_run_on_its_own_and_spares_pf_hermes():
    code = _code(RETIRE)
    assert 'TYBOT_HERMES_CUTOVER_VERIFIED:-0}" != "1"' in code
    assert "hermes-archiver" not in code
    assert "hermes-privacy-manifest" not in code
    assert "pf-hermes-console" not in code
    for unit in ("hermes-rpc-shared.service", "hermes-rpc@?*.service"):
        assert unit in code


# --- 셸 실행: 가짜 systemctl·sudo 로 절체 토막을 실제로 돌린다 ---------------------------


def _bash():
    bash = shutil.which("bash")
    if not bash:
        return None
    try:
        ok = subprocess.run(
            [bash, "-c", "echo ok"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        ).stdout.strip()
    except Exception:
        return None
    return bash if ok == "ok" else None


def _cutover_block() -> str:
    start = UPDATE.index("PROFILE_CLI=(")
    end = UPDATE.index("# B-99 2단계: Archiver 유닛을")
    return UPDATE[start:end]


def _run_cutover(tmp_path, *, migrate_rc: int, verify_rc: int):
    bash = _bash()
    if bash is None:
        pytest.skip("bash 가 없다")
    app = tmp_path / "app"
    (app / "deploy").mkdir(parents=True)
    calls = tmp_path / "calls.log"
    (app / "deploy/retire-hermes-summary.sh").write_text(
        f"echo \"retire verified=$TYBOT_HERMES_CUTOVER_VERIFIED\" >> '{calls.as_posix()}'\n",
        encoding="utf-8",
        newline="\n",
    )
    script = (
        f"""set -euo pipefail
APP='{app.as_posix()}'
log() {{ echo "$*" >> '{calls.as_posix()}'; }}
sleep() {{ :; }}
systemctl() {{ echo "systemctl $*" >> '{calls.as_posix()}'; }}
sudo() {{
  case " $* " in
    *" --migrate-internal "*) echo "migrate $*" >> '{calls.as_posix()}'; echo '{{"steps":[]}}'; return {migrate_rc} ;;
    *" --verify-runtime "*) echo "verify" >> '{calls.as_posix()}'; echo '{{"ok":false}}'; return {verify_rc} ;;
  esac
  return 9
}}
"""
        + _cutover_block()
        + '\necho "failed=$HERMES_CUTOVER_FAILED" >> '
        + f"'{calls.as_posix()}'\n"
    )
    path = tmp_path / "cutover.sh"
    path.write_text(script, encoding="utf-8", newline="\n")
    run = subprocess.run(
        [bash, path.as_posix()],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert run.returncode == 0, run.stderr
    return calls.read_text(encoding="utf-8").splitlines()


def test_a_verified_cutover_restarts_then_retires(tmp_path):
    lines = _run_cutover(tmp_path, migrate_rc=0, verify_rc=0)
    order = [
        ln.split()[0]
        for ln in lines
        if ln.split()[0] in {"migrate", "systemctl", "verify", "retire"}
    ]
    assert order == ["migrate", "systemctl", "verify", "retire"]
    assert "retire verified=1" in lines and "failed=" in lines


def test_a_failed_migration_keeps_hermes_alive(tmp_path):
    lines = _run_cutover(tmp_path, migrate_rc=3, verify_rc=0)
    assert not [ln for ln in lines if ln.startswith("retire")]
    assert not [ln for ln in lines if ln == "verify"]
    assert "systemctl restart tybot" in lines  # 새 코드는 뜬다 — 옛 specialist 판으로도 요약된다
    assert "failed=profile 이전 실패" in lines


def test_a_failed_runtime_verification_keeps_hermes_alive(tmp_path):
    lines = _run_cutover(tmp_path, migrate_rc=0, verify_rc=3)
    assert not [ln for ln in lines if ln.startswith("retire")]
    assert lines.count("verify") == 12  # 1분 동안 다시 본다
    assert "failed=기동 검증 실패" in lines


# --- 검증 함수 ----------------------------------------------------------------------


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _FakeConn:
    def __init__(self, runtime, revisions=None):
        self.runtime, self.revisions = runtime, revisions or {}

    def execute(self, sql, params=()):
        if "FROM bot_profile_runtime" in sql:
            return _Rows(self.runtime)
        if "FROM bot_profile_revision" in sql:
            body = self.revisions.get(tuple(params))
            return _Rows([{"body": body}] if body else [])
        raise AssertionError(sql)


def _row(key, *, rev=0, ok=True, error="", fresh=True):
    return {
        "bot_key": key,
        "loaded_revision": rev,
        "load_ok": ok,
        "load_error": error,
        "fresh": fresh,
    }


def _specialist(key="tybot"):
    raw = copy.deepcopy(bot_profile.TYBOT if key == "tybot" else bot_profile.VIPBOT)
    raw["summary_engine"] = "specialist"
    return raw


@pytest.mark.parametrize(
    ("rows", "revisions", "ok", "states"),
    [
        ([_row("tybot")], {}, True, {"tybot": "ok"}),
        ([], {}, False, {"tybot": "not_loaded"}),
        ([_row("tybot", fresh=False)], {}, False, {"tybot": "not_loaded"}),
        ([_row("tybot", ok=False, error="db_unavailable")], {}, False, {"tybot": "load_failed"}),
        (
            [_row("tybot", rev=3, error=store.LEGACY_SPECIALIST_ROLLOUT)],
            {},
            False,
            {"tybot": "legacy_specialist"},
        ),
        (
            [_row("tybot", rev=3)],
            {("tybot", 3): _specialist()},
            False,
            {"tybot": "specialist_engine"},
        ),
        ([_row("tybot", rev=4)], {}, False, {"tybot": "revision_missing"}),
        # VIPBot 은 재시작 뒤 기록을 남겼을 때만 본다 — 남겼으면 같은 기준.
        ([_row("tybot"), _row("vipbot", fresh=False)], {}, True, {"tybot": "ok"}),
        (
            [_row("tybot"), _row("vipbot", rev=2)],
            {("vipbot", 2): _specialist("vipbot")},
            False,
            {"tybot": "ok", "vipbot": "specialist_engine"},
        ),
    ],
)
def test_runtime_verification_states(rows, revisions, ok, states):
    got = store.verify_runtime(since="2026-12-11T00:00:00Z", conn=_FakeConn(rows, revisions))
    assert got["ok"] is ok
    assert {b["key"]: b["state"] for b in got["bots"]} == states


def test_migration_is_complete_only_without_leftover_migrate():
    step = store.MigrationStep
    assert store.migration_complete([step("tybot", "none", 0), step("vipbot", "migrated", 1, 2)])
    assert store.migration_complete([step("tybot", "internal", 2)])
    assert not store.migration_complete([step("tybot", "migrate", 1, 2)])


def test_cli_exit_codes_gate_the_deploy(monkeypatch, capsys):
    monkeypatch.setattr("tybot.envfile.load_env_file", lambda: "")
    monkeypatch.setattr(
        store, "migrate_internal", lambda **kw: [store.MigrationStep("tybot", "migrate", 1, 2)]
    )
    assert store._main(["--migrate-internal", "--apply", "--require-internal"]) == 3
    monkeypatch.setattr(
        store, "migrate_internal", lambda **kw: [store.MigrationStep("tybot", "migrated", 1, 2)]
    )
    assert store._main(["--migrate-internal", "--apply", "--require-internal"]) == 0

    def broken(**kw):
        raise store.BotProfileError("revision-missing", "tybot:9")

    monkeypatch.setattr(store, "migrate_internal", broken)
    assert store._main(["--migrate-internal", "--apply", "--require-internal"]) == 1

    monkeypatch.setattr(store, "verify_runtime", lambda **kw: {"ok": False, "bots": []})
    assert store._main(["--verify-runtime", "--since", "2026-12-11T00:00:00Z"]) == 3
    monkeypatch.setattr(
        store,
        "verify_runtime",
        lambda **kw: {"ok": True, "bots": [{"key": "tybot", "state": "ok"}]},
    )
    assert store._main(["--verify-runtime", "--since", "2026-12-11T00:00:00Z"]) == 0
    assert store._main(["--verify-runtime"]) == 2

    def unreadable(**kw):
        raise store.StoreUnavailable(store.TABLE_MISSING)

    monkeypatch.setattr(store, "verify_runtime", unreadable)
    assert (
        store._main(["--verify-runtime", "--since", "2026-12-11T00:00:00Z"]) == 3
    )  # 모르면 막는다
    capsys.readouterr()


_DSN = os.getenv("TEST_DATABASE_URL") or os.getenv("TYBOT_SCHEMA_TEST_DSN")


@pytest.mark.skipif(not _DSN, reason="전용 시험 DB 가 없다")
def test_on_a_disposable_database_verification_follows_the_runtime_record():
    """**폐기 가능한 전용 DB 에서만.** 옛 specialist 판 → 이전 → 재시작 기록 → 검증."""
    import psycopg

    sql = (ROOT / "deploy/sql/bot_profile_schema.sql").read_text(encoding="utf-8")
    schema = "b106_cutover_test"
    with psycopg.connect(_DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        conn.execute(f"CREATE SCHEMA {schema}")
        try:
            conn.execute(f"SET search_path TO {schema}")
            conn.execute(sql)
            rev = store.save_draft(
                _specialist(), key="tybot", actor="a", reason="옛 판", expected_latest=0, conn=conn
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
            since = conn.execute("SELECT now() AS t").fetchone()["t"]
            # 옛 프로세스 기록(재시작 전)은 새 것으로 읽지 않는다.
            conn.execute(
                "INSERT INTO bot_profile_runtime (bot_key, loaded_revision, load_ok, load_error,"
                " loaded_at) VALUES ('tybot', %s, true, '', now() - interval '1 hour')",
                (rev,),
            )
            assert store.verify_runtime(since=since, conn=conn)["bots"][0]["state"] == "not_loaded"
            # 이전 전에 재시작하면 specialist 판으로 뜬다 → 막힌다.
            conn.execute(
                "UPDATE bot_profile_runtime SET loaded_at = now(), load_error = %s",
                (store.LEGACY_SPECIALIST_ROLLOUT,),
            )
            assert store.verify_runtime(since=since, conn=conn)["ok"] is False
            steps = store.migrate_internal(apply=True, conn=conn)
            assert store.migration_complete(steps)
            new_rev = next(s.new_revision for s in steps if s.key == "tybot")
            conn.execute(
                "UPDATE bot_profile_runtime SET loaded_revision = %s, load_error = '',"
                " loaded_at = now()",
                (new_rev,),
            )
            got = store.verify_runtime(since=since, conn=conn)
            assert got == {"ok": True, "bots": [{"key": "tybot", "state": "ok"}]}
        finally:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
