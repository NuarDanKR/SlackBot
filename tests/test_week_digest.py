"""B-107 주간 digest — 입력은 그 주의 원문이고, 항목은 원문 좌표를 문다.

지키는 것(CLAUDE.md 원칙 1 조건 4 — 세대 상한 2 · 단일 채널):

- 주간은 일일 digest 문장이 아니라 **원문 줄**을 읽는다
- 여러 날을 이어도 `[L n]` 과 원문 좌표가 어긋나지 않는다
- 같은 원문이면 다시 만들지 않고(지문), 원문이 바뀌면 새 행 + 이전 행 stale
- 예산에 닿으면 멈추고 넘긴다
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from tybot import channel_digest as cd
from tybot import channel_digest_batch as batch
from tybot import channel_digest_build as build
from tybot import channel_week_digest as week
from tybot.evidence_refs import ARCHIVE_LINE, EvidenceRef

ROOT = Path(__file__).resolve().parents[1]
WS, CH, CHANNEL = "mgmt", "C0PLAN0001", "#팀-기획_abb110-경영계획수립"
MONDAY = date(2026, 11, 9)


def _ref(day: date, n: int) -> EvidenceRef:
    return EvidenceRef(
        kind=ARCHIVE_LINE,
        workspace=WS,
        channel_id=CH,
        document_path=f"workspaces/mgmt/channels/C0PLAN0001__x/raw/{day.isoformat()}.md",
        line_no=n,
        source_ts=f"10:0{n}",
        content_hash=f"{day.day % 10}{n}" * 32,
    )


def _day(day: date, *lines: str) -> cd.DayInput:
    return cd.DayInput(
        workspace=WS,
        channel_id=CH,
        channel=CHANNEL,
        day=day,
        lines=tuple(lines),
        source_files=(cd.SourceFile(f"raw/{day.isoformat()}.md", "a" * 64, len(lines)),),
        line_refs=tuple(_ref(day, i) for i in range(1, len(lines) + 1)),
    )


MON = _day(MONDAY, "2026-11-09 09:00 담당: 기성 청구 준비", "2026-11-09 10:00 담당: 서류 확인")
WED = _day(date(2026, 11, 11), "2026-11-11 14:00 담당: 기성금 3억 청구 완료")
NEXT_MON = _day(date(2026, 11, 16), "2026-11-16 09:00 담당: 다음 주 일")


def test_weeks_start_on_monday_and_the_last_complete_week_is_last_week():
    assert week.week_start(date(2026, 11, 15)) == MONDAY  # 일요일
    assert week.last_complete_week(date(2026, 11, 16)) == MONDAY  # 월요일엔 지난주
    assert week.last_complete_week(date(2026, 11, 20)) == MONDAY


def test_the_prompt_speaks_of_a_week_not_a_day():
    assert "<한 주>" in week.WEEK_PROMPT and "<하루>" not in week.WEEK_PROMPT
    assert "lines" in week.WEEK_PROMPT and "합계" in week.WEEK_PROMPT


def test_merging_keeps_lines_and_coordinates_in_step():
    merged = week.merge_week([NEXT_MON, WED, MON], MONDAY)
    assert merged.day == MONDAY
    assert [r.document_path[-13:-3] for r in merged.line_refs] == [
        "2026-11-09",
        "2026-11-09",
        "2026-11-11",
    ]
    assert len(merged.lines) == len(merged.line_refs) == 3
    assert "3억" in merged.lines[2]
    assert week.merge_week([NEXT_MON], MONDAY) is None


def test_a_day_whose_coordinates_do_not_line_up_is_left_out():
    broken = cd.DayInput(
        workspace=WS,
        channel_id=CH,
        channel=CHANNEL,
        day=date(2026, 11, 10),
        lines=("2026-11-10 담당: 좌표 없는 줄",),
        line_refs=(),
    )
    merged = week.merge_week([MON, broken], MONDAY)
    assert all("좌표 없는" not in line for line in merged.lines)


def test_a_week_item_inherits_the_coordinate_of_the_day_it_came_from():
    merged = week.merge_week([MON, WED], MONDAY)
    raw = json.dumps(
        {
            "body": "기성 청구 진행",
            "terms": ["기성"],
            "sections": {"figures": [{"text": "기성금 3억 청구 완료", "lines": ["L3"]}]},
        },
        ensure_ascii=False,
    )
    draft, code = build.check_output(raw, cd.render_input(merged).text, merged)
    assert code == ""
    saved = build.sections_json(merged, draft)
    assert saved["figures"][0]["refs"] == [_ref(date(2026, 11, 11), 1).to_json()]


def test_the_week_fingerprint_never_equals_a_day_fingerprint():
    merged = week.merge_week([MON], MONDAY)
    assert week.revision(merged, model="m") != cd.revision(MON, model="m")


class _Router:
    def __init__(self):
        self.calls = []

    def complete(self, messages, **kw):
        self.calls.append(messages)
        return SimpleNamespace(
            text=json.dumps(
                {
                    "body": "기성 청구 진행",
                    "terms": ["기성"],
                    "sections": {"figures": [{"text": "기성금 3억 청구", "lines": ["L3"]}]},
                },
                ensure_ascii=False,
            ),
            model="m",
            provider="p",
            cost_usd=0.01,
            input_tokens=900,
            output_tokens=100,
        )


class _Cursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.log.append((" ".join(sql.split()), params))

    def fetchall(self):
        return list(self.conn.current)


class _Conn:
    def __init__(self, current=()):
        self.log, self.current, self.commits = [], current, 0

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        self.commits += 1


def _days(monkeypatch, days):
    monkeypatch.setattr(cd, "collect_channel_days", lambda root, ws, ch: list(days))


def test_the_model_reads_original_lines_under_the_week_prompt(monkeypatch):
    _days(monkeypatch, [MON, WED])
    router, conn = _Router(), _Conn()
    stats = week.run_weekly(
        conn,
        "/a",
        router,
        channels=[(WS, CH)],
        starts=[MONDAY],
        model="m",
        max_calls=10,
        budget=None,
        stats=batch.RunStats(),
    )
    assert (stats.made, stats.weeks_made, conn.commits) == (1, 1, 1)
    system, user = router.calls[0]
    assert system.content == week.WEEK_PROMPT
    assert (
        "<한 주>" in user.content
        and "[L3] 2026-11-11 14:00 담당: 기성금 3억 청구 완료" in user.content
    )
    insert = next(p for s, p in conn.log if s.startswith("INSERT INTO channel_week_digest"))
    assert insert[3] == MONDAY
    assert json.loads(insert[7])["figures"][0]["refs"][0]["document_path"].endswith("2026-11-11.md")
    assert insert[12].startswith("week:")
    assert any(s.startswith("UPDATE channel_week_digest SET stale_at") for s, _ in conn.log)


def test_an_unchanged_week_is_not_rebuilt(monkeypatch):
    _days(monkeypatch, [MON, WED])
    rev = week.revision(week.merge_week([MON, WED], MONDAY), model="m")
    router = _Router()
    stats = week.run_weekly(
        _Conn(current=[{"week_start": MONDAY, "revision": rev}]),
        "/a",
        router,
        channels=[(WS, CH)],
        starts=[MONDAY],
        model="m",
        max_calls=10,
        budget=None,
        stats=batch.RunStats(),
    )
    assert router.calls == [] and stats.unchanged == 1 and stats.made == 0


def test_the_budget_stops_the_week_before_calling(monkeypatch):
    _days(monkeypatch, [MON, WED])
    router = _Router()
    budget = SimpleNamespace(allows=lambda estimate: False, spend=lambda *a: None)
    stats = week.run_weekly(
        _Conn(),
        "/a",
        router,
        channels=[(WS, CH)],
        starts=[MONDAY],
        model="m",
        max_calls=10,
        budget=budget,
        stats=batch.RunStats(),
    )
    assert router.calls == [] and stats.deferred_budget == 1


def test_the_weekly_module_never_reads_daily_digest_text():
    src = (ROOT / "src/tybot/channel_week_digest.py").read_text(encoding="utf-8")
    assert "FROM channel_day_digest" not in src


def test_the_schema_and_nightly_unit():
    sql = (ROOT / "deploy/sql/auto_digest_schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS channel_week_digest" in sql
    assert "extract(isodow FROM week_start) = 1" in sql
    assert "GRANT UPDATE (stale_at, stale_reason) ON channel_week_digest TO tybot_digest" in sql
    assert "GRANT SELECT ON channel_week_digest TO tyslackai" in sql
    unit = (ROOT / "deploy/tybot-channel-digest.service").read_text(encoding="utf-8")
    assert "--weekly" in unit
