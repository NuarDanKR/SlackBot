#!/usr/bin/env python3
"""TYBot·VIPBot 일일·주간 보고 DM 이 왜 안 갔는지 서버에서 본다(읽기 전용 진단).

    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/diag_report_dm.py --days 14

콘솔 「보고 단계 현황」(`GET /api/org-reports/funnel`, WC-35)과 같은 함수(`report_funnel.funnel`)를
쓰고, 그 앞에 정책 표·전달 상태·digest 원장을 수량으로 덧붙인다.

**읽기만 한다.** 정책을 켜거나 큐에 넣거나 Slack·모델을 부르지 않는다(DB 연결은 끝에 rollback).
사람 이름·사번·Slack ID·보고 본문을 출력하지 않는다 — 개수·상태·고정 코드·조직 코드만.
타이머 상태는 `systemctl is-enabled/is-active`(권한 불필요)로 읽는다.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

KST = timezone(timedelta(hours=9))


def _systemctl(verb: str, unit: str) -> str:
    try:
        got = subprocess.run(
            ["systemctl", verb, unit], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return (
        (got.stdout or got.stderr).strip().splitlines()[0]
        if (got.stdout or got.stderr)
        else "unknown"
    )


def timers() -> dict:
    from tybot.report_funnel import TIMERS

    out = {}
    for unit in TIMERS:
        enabled = _systemctl("is-enabled", unit)
        out[unit] = {
            "enabled": enabled == "enabled",
            "state": enabled,
            "active": _systemctl("is-active", unit),
        }
    return out


SECTIONS = {
    "report_policy": "SELECT kind, enabled, to_char(local_time, 'HH24:MI') AS local_time, weekday,"
    " to_char(updated_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI') AS updated_kst"
    " FROM report_policy ORDER BY kind",
    "perspective_policy": "SELECT perspective, enabled, kinds,"
    " to_char(updated_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI') AS updated_kst"
    " FROM perspective_policy ORDER BY perspective",
    "perspective_recipient(수)": "SELECT perspective, count(*) AS n FROM perspective_recipient"
    " GROUP BY perspective ORDER BY perspective",
    "org_report(최근, 종류·기간별 수)": "SELECT kind, period_start::text AS period,"
    " (org_code LIKE 'view:%%') AS vip, count(*) AS reports, sum(item_count) AS items"
    " FROM org_report WHERE created_at >= %(since)s"
    " GROUP BY 1, 2, 3 ORDER BY 2 DESC, 1, 3",
    "org_report_delivery(최근, 상태·오류 코드별 수)": "SELECT r.kind, r.period_start::text AS period,"
    " d.channel, d.status, d.error_code, count(*) AS n"
    " FROM org_report_delivery d JOIN org_report r ON r.id = d.report_id"
    " WHERE d.created_at >= %(since)s"
    " GROUP BY 1, 2, 3, 4, 5 ORDER BY 2 DESC, 1, 3, 4",
    "digest_run(최근)": "SELECT kind, state, error_code, since_day::text AS since_day,"
    " to_char(started_at AT TIME ZONE 'Asia/Seoul', 'MM-DD HH24:MI') AS started_kst,"
    " to_char(finished_at AT TIME ZONE 'Asia/Seoul', 'MM-DD HH24:MI') AS finished_kst,"
    " made, deferred_budget FROM digest_run WHERE started_at >= %(since)s"
    " ORDER BY started_at DESC LIMIT 40",
    "digest 행(최근, 기간별 수)": "SELECT 'day' AS t, day::text AS period, count(*) AS n"
    " FROM channel_day_digest WHERE stale_at IS NULL AND day >= %(since)s::date GROUP BY 2"
    " UNION ALL SELECT 'week', week_start::text, count(*) FROM channel_week_digest"
    " WHERE stale_at IS NULL AND week_start >= %(since)s::date - 7 GROUP BY 2 ORDER BY 1, 2 DESC",
}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=14, help="최근 며칠의 보고·전달·원장을 볼지")
    ap.add_argument("--json", action="store_true", help="JSON 한 덩어리로 출력")
    args = ap.parse_args(argv)

    from tybot.envfile import load_env_file

    load_env_file()
    url = os.getenv("DATABASE_URL", "").strip()
    archive = os.getenv("ARCHIVE_DIR", "").strip()
    if not url:
        print("DATABASE_URL 이 없습니다(TYBOT_ENV_FILE 확인).", file=sys.stderr)
        return 2

    import psycopg

    from tybot import report_funnel

    now = datetime.now(KST)
    since = now - timedelta(days=args.days)
    out: dict = {"now": now.isoformat(timespec="minutes"), "timers": timers(), "tables": {}}
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        for title, sql in SECTIONS.items():
            try:
                with conn.cursor() as cur:
                    cur.execute(sql, {"since": since})
                    out["tables"][title] = [
                        {
                            k: (
                                v
                                if isinstance(v, (int, float, bool, list)) or v is None
                                else str(v)
                            )
                            for k, v in r.items()
                        }
                        for r in cur.fetchall()
                    ]
            except Exception as exc:  # noqa: BLE001 - 표가 없으면(스키마 미적용) 그 칸만 오류
                conn.rollback()
                out["tables"][title] = {"error": type(exc).__name__}
        got = report_funnel.funnel(
            conn,
            archive,
            now,
            # systemctl 이 답하지 않은 타이머는 넘기지 않는다 → `timer_unknown`(꺼짐으로 읽지 않는다)
            timers={
                u: {"enabled": v["enabled"]}
                for u, v in out["timers"].items()
                if v["state"] != "unknown"
            },
            vip_workspaces=True,
            tybot_workspaces=True,
        )
        conn.rollback()
    labels = got.pop("reasons", {})
    out["funnel"] = got
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1, sort_keys=True))
        return 0
    print(f"== 진단 시각 {out['now']} ==")
    print("\n== 타이머 ==")
    for unit, v in out["timers"].items():
        print(f"  {unit:32s} is-enabled={v['state']:10s} is-active={v['active']}")
    for title, rows in out["tables"].items():
        print(f"\n== {title} ==")
        if isinstance(rows, dict):
            print(f"  (읽지 못함: {rows['error']})")
            continue
        if not rows:
            print("  (없음)")
        for r in rows:
            print("  " + "  ".join(f"{k}={v}" for k, v in r.items()))
    print("\n== 단계 현황(콘솔 WC-35 와 같은 계산) ==")
    if got.get("error"):
        print(f"  (계산 실패: {got['error']})")
    print(
        f"  VIPBot 연결 워크스페이스 수={got.get('vipWorkspaces')}"
        f" · TYBot 워크스페이스 수={got.get('tybotWorkspaces')}"
    )
    for lane in got.get("pipelines", []):
        blocked = lane.get("blocked") or "-"
        print(
            f"\n  [{lane['bot']} {lane['kind']}] 기간={lane.get('periodStart', '?')}"
            f" 막힘={blocked} {labels.get(blocked, '')}"
        )
        for code, n in sorted(lane.get("reasons", {}).items()):
            print(f"    {code:22s} {n:4d}  {labels.get(code, '')}")
        for stage, value in lane.get("stages", {}).items():
            print(f"    · {stage}: {json.dumps(value, ensure_ascii=False, sort_keys=True)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
