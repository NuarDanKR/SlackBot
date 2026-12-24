#!/usr/bin/env python3
"""VIPBot 「팀별 중요사항」(exec_teams) 한 기간의 단계별 상태(읽기 전용 진단, 2026-12-24).

    # 일일(기간 = 그날 하루. 화요일 07:30 보고의 기간은 월요일)
    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/diag_exec_teams.py --kind daily --date 2026-12-22
    # 주간(기간 = 그 주 월요일 — 주 안의 아무 날을 줘도 된다)
    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/diag_exec_teams.py --kind weekly --date 2026-12-21

`--date` 가 없으면 지금 회차의 기간(일일 = 어제, 주간 = 끝난 주)이다. 콘솔
`GET /api/perspective-reports/exec-teams/status` 와 같은 함수(`exec_team_watch.status`)다.

보는 것: 타이머 켜짐 · 정책(exec_teams 켜짐·종류·회차 시각·보충 막힘) · 밤 digest·VIP 보충 실행 ·
VIP 근거 채널 digest 준비(등록·수집 중·원문 있음·digest 있음·빠짐·항목 있는 팀) · 받는 사람 수 ·
보고 행 · 전달 상태·오류 코드 · 감시 기록(알린 코드) · 판정 코드.

**읽기만 한다**(끝에 rollback). Slack·모델을 부르지 않는다. 사람 이름·사번·Slack ID·채널 이름·
보고 본문을 출력하지 않는다 — 수량·상태·고정 코드·시각뿐.

종료 코드: 0 이상 없음 · 2 설정 오류 · 3 판정 코드 있음
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

EXIT_OK, EXIT_CONFIG, EXIT_FOUND = 0, 2, 3
TIMERS = ("tybot-org-report.timer", "tybot-channel-digest.timer")


def timers() -> dict:
    """`systemctl is-enabled`(권한 불필요). 못 읽으면 enabled=False·state=unknown."""
    out = {}
    for unit in TIMERS:
        try:
            got = subprocess.run(
                ["systemctl", "is-enabled", unit],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            state = (
                (got.stdout or got.stderr).strip().splitlines()[0]
                if (got.stdout or got.stderr)
                else ""
            )
        except (OSError, subprocess.TimeoutExpired):
            state = ""
        out[unit] = {"enabled": state == "enabled", "state": state or "unknown"}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="팀별 중요사항 한 기간 단계별 상태(읽기 전용)")
    ap.add_argument("--kind", choices=("daily", "weekly"), required=True)
    ap.add_argument("--date", type=date.fromisoformat, help="기간(일일=그날, 주간=그 주의 아무 날)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    from tybot.envfile import load_env_file

    load_env_file()
    url = os.getenv("DATABASE_URL", "").strip()
    archive = os.getenv("ARCHIVE_DIR", "").strip()
    if not url or not archive:
        print("DATABASE_URL·ARCHIVE_DIR 이 필요합니다.", file=sys.stderr)
        return EXIT_CONFIG

    import psycopg

    from tybot import exec_team_watch as watch
    from tybot.channel_digest import KST
    from tybot.report_funnel import _vip_workspaces

    now = datetime.now(KST)
    start = watch.period_start(args.kind, now, args.date)
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        got = watch.status(
            conn, archive, args.kind, start, now, vip_workspaces=_vip_workspaces(), timers=timers()
        )
        conn.rollback()
    if args.json:
        print(json.dumps(got, ensure_ascii=False, sort_keys=True, default=str))
    else:
        for line in watch.status_lines(got):
            print(line)
    return EXIT_FOUND if got["codes"] else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
