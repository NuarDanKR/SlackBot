"""F — 주별 답변 품질 지표. 결말 코드와 숫자만 세고, 본문은 읽지 않는다."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from tybot import answer_quality
from tybot.archive.store import begin_search_trail, note_search_path, search_stats, search_trail

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 10)  # 수요일 — 이번 주 월요일은 12-07


def _write(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
    )


def _qa(ts: str, reason: str, **extra) -> dict:
    row = {"ts": ts, "workspace": "tyit", "intent_kind": "search", "reason": reason, "hits": 3}
    row.update(extra)
    return row


def test_weeks_split_outcomes_and_skip_non_business_questions(tmp_path):
    _write(tmp_path / "qa-2026-11.jsonl", [_qa("2026-11-30T10:00:00+09:00", "answered")])
    _write(
        tmp_path / "qa-2026-12.jsonl",
        [
            _qa(
                "2026-12-08T10:00:00+09:00",
                "answered",
                coverage="partial",
                search_path=["or", "digest_guide"],
                elapsed_ms=1200,
                cost_usd=0.01,
            ),
            _qa("2026-12-08T11:00:00+09:00", "no_hits", hits=0, elapsed_ms=800),
            _qa(
                "2026-12-09T09:00:00+09:00",
                "specialist_unavailable",
                specialist_error_code="timeout",
            ),
            _qa("2026-12-09T09:30:00+09:00", "answered", intent_kind="smalltalk"),
        ],
    )
    with (tmp_path / "qa-2026-12.jsonl").open("a", encoding="utf-8") as f:
        f.write("{broken\n")
    rows = answer_quality.weekly(tmp_path, weeks=2, today=TODAY)
    assert [r["week"] for r in rows] == ["2026-11-30", "2026-12-07"]
    assert rows[0]["questions"] == 1 and rows[0]["answered"] == 1
    cur = rows[1]
    assert cur["questions"] == 3  # 인사는 분모에서 뺀다
    assert (cur["answered"], cur["partial"], cur["noEvidence"], cur["specialistFailed"]) == (
        1,
        1,
        1,
        1,
    )
    assert cur["zeroHits"] == 1 and cur["guided"] == 1
    assert cur["topSpecialistErrors"] == {"timeout": 1}
    assert cur["rates"]["answered"] == pytest.approx(33.3)
    assert cur["latencyMs"]["p50"] in (800, 1200)
    assert cur["costUsd"] == pytest.approx(0.01)


def test_feedback_is_counted_and_retracted(tmp_path):
    _write(
        tmp_path / "feedback-2026-12.jsonl",
        [
            {
                "ts": "2026-12-08T10:00:00+09:00",
                "workspace": "tyit",
                "kind": "negative",
                "action": "added",
            },
            {
                "ts": "2026-12-08T10:01:00+09:00",
                "workspace": "tyit",
                "kind": "negative",
                "action": "removed",
            },
            {
                "ts": "2026-12-08T10:02:00+09:00",
                "workspace": "tyit",
                "kind": "missing",
                "action": "submitted",
            },
        ],
    )
    fb = answer_quality.weekly(tmp_path, weeks=1, today=TODAY)[0]["feedback"]
    assert fb == {"positive": 0, "negative": 0, "missing": 1, "correction": 0}


def test_workspace_scope_hides_other_workspaces(tmp_path):
    _write(
        tmp_path / "qa-2026-12.jsonl",
        [
            _qa("2026-12-08T10:00:00+09:00", "answered"),
            _qa("2026-12-08T10:00:00+09:00", "answered", workspace="mgmt"),
        ],
    )
    assert answer_quality.weekly(tmp_path, weeks=1, today=TODAY)[0]["questions"] == 2
    scoped = answer_quality.weekly(tmp_path, weeks=1, workspaces=frozenset({"TYIT"}), today=TODAY)
    assert scoped[0]["questions"] == 1


def test_weeks_are_clamped_and_missing_logs_give_empty_rows(tmp_path):
    rows = answer_quality.weekly(tmp_path / "none", weeks=999, today=TODAY)
    assert len(rows) == answer_quality.MAX_WEEKS
    assert all(r["questions"] == 0 and r["rates"]["answered"] == 0.0 for r in rows)


def test_guide_marks_keep_the_path_and_stats_paired():
    begin_search_trail()
    note_search_path("approved_guide")
    assert search_trail() == ["approved_guide"]
    assert len(search_stats()) == 1


def test_answer_engine_marks_both_guides():
    src = (ROOT / "src/tybot/answer.py").read_text(encoding="utf-8")
    for mark in answer_quality.GUIDE_MARKS:
        assert f'note_search_path("{mark}")' in src


def _user(all_workspaces: bool, role: str = "admin"):
    from tybot.console.auth import ConsoleUser

    return ConsoleUser(
        email="owner@example.com",
        name="운영자",
        role=role,
        workspaces=frozenset({"tyit"}),
        all_workspaces=all_workspaces,
    )


def _endpoint(tmp_path):
    from tybot.console import quality_routes
    from tybot.console.app import _require_admin

    router = quality_routes.build_router(
        current_user=lambda: None,
        require_admin=_require_admin,
        qa_dir=lambda: tmp_path,
        vip_qa_dir=lambda: tmp_path / "vip",
    )
    return next(r.endpoint for r in router.routes if r.path == "/api/quality/weekly")


def test_route_scopes_partial_admins_and_keeps_vipbot_for_full_admins(tmp_path):
    from fastapi import HTTPException

    _write(
        tmp_path / "qa-2026-12.jsonl",
        [
            _qa("2026-12-08T10:00:00+09:00", "answered"),
            _qa("2026-12-08T10:00:00+09:00", "answered", workspace="mgmt"),
        ],
    )
    get = _endpoint(tmp_path)
    full = get(bot="tybot", weeks=1, user=_user(True))
    assert full["scope"] == "all"
    partial = get(bot="tybot", weeks=1, user=_user(False))
    assert partial["scope"] == "workspaces"
    assert sum(w["questions"] for w in partial["weeks"]) <= sum(
        w["questions"] for w in full["weeks"]
    )
    with pytest.raises(HTTPException) as caught:
        get(bot="vipbot", weeks=1, user=_user(False))
    assert caught.value.status_code == 403
    with pytest.raises(HTTPException):
        get(bot="tybot", weeks=1, user=_user(True, role="viewer"))


def test_route_is_registered_in_the_console():
    src = (ROOT / "src/tybot/console/app.py").read_text(encoding="utf-8")
    assert "quality_routes.build_router(" in src


def test_diag_script_runs_without_a_database(tmp_path, monkeypatch, capsys):
    import importlib.util

    _write(tmp_path / "qa-2026-12.jsonl", [_qa("2026-12-08T10:00:00+09:00", "answered")])
    monkeypatch.setenv("QA_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("VIPBOT_QA_LOG_DIR", str(tmp_path / "novip"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("TYBOT_ENV_FILE", str(tmp_path / "missing.env"))
    # 실제 env 파일을 os.environ 에 싣지 않는다 — 다음 테스트로 새어 나간다
    monkeypatch.setattr("tybot.envfile.load_env_file", lambda *a, **k: None)
    spec = importlib.util.spec_from_file_location(
        "diag_aq", ROOT / "scripts/diag_answer_quality.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main(["--weeks", "2"]) == 0
    out = capsys.readouterr().out
    assert "TYBot" in out and "DATABASE_URL 이 없어" in out
