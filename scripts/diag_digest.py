#!/usr/bin/env python3
"""자동 digest 가 돌고 있는지 서버에서 본다(진단 — 콘솔 `GET /api/digest/health` 와 같은 숫자).

    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/diag_digest.py
    # 기간·JSON
    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/diag_digest.py --days 14 --json

보는 것(숫자만 — 본문·채널 이름·사람 이름은 읽지도 찍지도 않는다):
- 실행 종류별 마지막 성공·마지막 상태(nightly · report_day · backfill · manual)
- 가장 최근 일일·주간 digest 시각
- 어제 기준 채널 수: 처리됨 · 원문 없음(건너뜀) · 미완(원문은 있는데 digest 없음)
- 소급 잔량, 최근 N일 비용·토큰·캐시 적중률(지문 일치로 호출 생략), stale 수

DB 는 읽기만 한다(Master `DATABASE_URL`). 타이머가 켜져 있는지는 systemd 에 묻는다:
    systemctl is-enabled tybot-channel-digest.timer; systemctl list-timers 'tybot-*digest*'

종료 코드: 0 정상 · 2 설정 오류 · 3 경고(마지막 nightly 성공이 36시간보다 오래됨·미완 채널 있음)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

EXIT_OK, EXIT_CONFIG, EXIT_WARN = 0, 2, 3
#: 밤 배치는 매일 04:10 — 36시간이면 한 번을 건너뛴 것이다.
STALE_NIGHTLY = timedelta(hours=36)


#: 이 거절률(만듦 + 거절 중 거절)을 넘으면 경고한다. 12-22·23 은 89% 였다.
REJECT_RATE_WARN = 0.3


def warnings(snap: dict, now: datetime) -> list[str]:
    out = []
    last = (snap.get("runs", {}).get("nightly") or {}).get("lastSuccessAt")
    if not last:
        out.append("nightly 성공 기록이 없습니다 — 타이머가 켜져 있는지 확인")
    elif now - datetime.fromisoformat(last) > STALE_NIGHTLY:
        out.append(f"마지막 nightly 성공이 오래됐습니다: {last}")
    if (snap.get("channels") or {}).get("pending"):
        out.append(f"어제 digest 가 없는 채널 {snap['channels']['pending']}개(원문은 있음)")
    window = snap.get("window") or {}
    rate = window.get("rejectRate")
    if rate is not None and rate >= REJECT_RATE_WARN:
        out.append(
            f"거절률 {rate * 100:.0f}% — 사유 {window.get('rejectedByCode') or {}} "
            "(build_channel_digests.py --explain-rejects 로 세부 확인)"
        )
    if snap.get("errors"):
        out.append("읽지 못한 표: " + ", ".join(snap["errors"]))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="자동 digest 운영 현황(숫자만)")
    ap.add_argument("--days", type=int, default=7, help="비용·캐시 적중률을 볼 기간(일)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not 1 <= args.days <= 90:
        print("--days 는 1~90 입니다.", file=sys.stderr)
        return EXIT_CONFIG

    from tybot.envfile import load_env_file

    load_env_file()
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        print("DATABASE_URL 이 없습니다.", file=sys.stderr)
        return EXIT_CONFIG
    archive = os.getenv("ARCHIVE_DIR", "").strip()
    root = archive if archive and Path(archive).is_dir() else None

    import psycopg

    from tybot import digest_health
    from tybot.channel_digest import KST
    from tybot.channel_digest_batch import today_kst

    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        snap = digest_health.snapshot(conn, root, today=today_kst(), days=args.days)
        conn.rollback()
    warn = warnings(snap, datetime.now(KST))
    if args.json:
        print(json.dumps({**snap, "warnings": warn}, ensure_ascii=False))
        return EXIT_WARN if warn else EXIT_OK

    print(f"== 자동 digest 현황 · {snap['today']} (최근 {snap['windowDays']}일)")
    for kind, r in snap["runs"].items():
        print(
            f"  {kind:<10} 마지막 성공 {r['lastSuccessAt'] or '-'} · "
            f"마지막 {r['lastState'] or '-'} {r['lastErrorCode']}"
        )
    latest = snap["latest"]
    print(f"  최근 일일 digest {latest['dailyCreatedAt'] or '-'} (날 {latest['dailyDay'] or '-'})")
    print(
        f"  최근 주간 digest {latest['weeklyCreatedAt'] or '-'} (주 {latest['weeklyWeek'] or '-'})"
    )
    ch = snap.get("channels") or {}
    if ch:
        print(
            f"  {ch['day']} 채널 {ch['active']}개: 처리 {ch['processed']} · 원문 없음 "
            f"{ch['skippedNoSource']} · 미완 {ch['pending']}"
            + ("" if ch.get("sourceChecked") else " (ARCHIVE_DIR 없음 — 원문 없음·미완 구분 안 됨)")
        )
    w = snap["window"]
    rate = "-" if w["cacheHitRate"] is None else f"{w['cacheHitRate'] * 100:.1f}%"
    print(
        f"  실행 {w['runs']}회 {w['runStates']} · 만듦 {w['made']} · 지문 같아 생략 "
        f"{w['unchanged']} (캐시 적중 {rate}) · 거절 {w['rejected']} · 예산 이월 "
        f"{w['deferredBudget']} · 상한 {w['skippedOverCap']}"
    )
    if w.get("rejected"):
        reject_rate = "-" if w.get("rejectRate") is None else f"{w['rejectRate'] * 100:.1f}%"
        print(f"  거절률 {reject_rate} · 사유 {w.get('rejectedByCode') or {}}")
    print(f"  토큰 입력 {w['inputTokens']:,} · 출력 {w['outputTokens']:,} · 비용 ${w['costUsd']}")
    for pool, v in sorted(snap["ledger"].items()):
        print(f"  원장 {pool:<11} ${v['costUsd']} · {v['calls']}회")
    b = snap.get("batchBudget") or {}
    if b:
        print(f"  오늘 batch 풀 ${b['spentTodayUsd']} / 상한 ${b['capUsd']}")
    print(f"  소급 잔량 {snap['backfill']['remaining']} {snap['backfill']['counts']}")
    for name, s in snap["stale"].items():
        print(f"  stale {name}: 새 판 대기 {s['waiting']} · stale 행 {s['staleRows']}")
    for line in warn:
        print(f"! {line}")
    return EXIT_WARN if warn else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
