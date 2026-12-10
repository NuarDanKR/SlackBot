#!/usr/bin/env python3
"""답변 품질이 언제부터 왜 나빠졌는지 서버에서 본다(진단 — 콘솔 「답변 품질」 과 같은 집계).

    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/diag_answer_quality.py --weeks 8

세 가지를 나란히 놓는다. 질문·답변 본문은 출력하지 않는다.

1. 주별 결말 — 답함·근거 없음·전문 봇 실패·근거 0건 비율, 지연, 피드백
2. 수집 신선도 — 워크스페이스별 가장 최근 원문 파일 날짜(수집이 멈추면 「옛 자료로 답한다」)
3. 요약 생산 — 주별 승인 요약 항목·digest 행 수(DB 가 있으면). 요약이 0 인 주와 품질이
   떨어진 주가 겹치는지 본다
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

KST = timezone(timedelta(hours=9))


def _print_weeks(title: str, rows: list[dict]) -> None:
    print(f"\n== {title} ==")
    print(
        "주(월)       질문  답함%  근거없음%  전문봇실패%  0건%  길잡이%  p50ms  p90ms  비용$  틀림 못찾음"
    )
    for r in rows:
        rate = r["rates"]
        fb = r["feedback"]
        print(
            f"{r['week']}  {r['questions']:4d}  {rate['answered']:5.1f}  {rate['noEvidence']:8.1f}"
            f"  {rate['specialistFailed']:10.1f}  {rate['zeroHits']:4.1f}  {rate['guided']:6.1f}"
            f"  {r['latencyMs']['p50']:5d}  {r['latencyMs']['p90']:5d}  {r['costUsd']:6.2f}"
            f"  {fb['negative']:4d} {fb['missing']:6d}"
        )
    worst = [r for r in rows if r["topSpecialistErrors"]]
    if worst:
        print("전문 봇 실패 코드(주별 상위):")
        for r in worst:
            print(f"  {r['week']}  {r['topSpecialistErrors']}")


def _freshness(archive: Path) -> None:
    print("\n== 수집 신선도(워크스페이스별 최근 원문 파일) ==")
    newest: dict[str, float] = defaultdict(float)
    patterns = ("workspaces/*/channels/*/raw/*.md", "*/*/archive/raw/*.md")
    for pattern in patterns:
        for path in archive.glob(pattern):
            parts = path.relative_to(archive).parts
            ws = parts[1] if parts[0] == "workspaces" else parts[0]
            try:
                newest[ws] = max(newest[ws], path.stat().st_mtime)
            except OSError:
                continue
    if not newest:
        print("  원문 파일을 찾지 못했습니다 — ARCHIVE_DIR 를 확인하세요:", archive)
        return
    now = datetime.now(KST)
    for ws, stamp in sorted(newest.items()):
        at = datetime.fromtimestamp(stamp, KST)
        age = (now - at).total_seconds() / 3600
        flag = "  [경고] 24시간 넘게 새 원문 없음" if age > 24 else ""
        print(f"  {ws:12s} {at:%Y-%m-%d %H:%M}  ({age:.0f}시간 전){flag}")


def _summaries(weeks: int) -> None:
    print("\n== 요약 생산(주별) ==")
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        print("  DATABASE_URL 이 없어 건너뜁니다.")
        return
    import psycopg

    since = date.today() - timedelta(days=7 * weeks)
    queries = {
        "승인 요약 항목": "SELECT date_trunc('week', approved_at)::date AS w, count(*) FROM approved_summary_item"
        " WHERE approved_at >= %s GROUP BY 1 ORDER BY 1",
        "일일 digest": "SELECT date_trunc('week', created_at)::date AS w, count(*) FROM channel_day_digest"
        " WHERE created_at >= %s GROUP BY 1 ORDER BY 1",
        "검토 대기 후보": "SELECT date_trunc('week', created_at)::date AS w, count(*) FROM summary_review_candidate"
        " WHERE created_at >= %s AND state = 'pending' GROUP BY 1 ORDER BY 1",
    }
    with psycopg.connect(url) as conn:
        for label, sql in queries.items():
            try:
                with conn.cursor() as cur:
                    cur.execute(sql, (since,))
                    rows = cur.fetchall()
            except Exception as exc:  # noqa: BLE001 - 진단은 표 하나 없어도 나머지를 보인다
                conn.rollback()
                print(f"  {label}: 조회 실패 ({type(exc).__name__}) — 표가 없거나 권한 없음")
                continue
            body = ", ".join(f"{w}:{n}" for w, n in rows) or "없음"
            print(f"  {label}: {body}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--weeks", type=int, default=8)
    args = ap.parse_args(argv)

    from tybot.envfile import load_env_file

    load_env_file()
    from tybot import answer_quality

    qa = Path(os.getenv("QA_LOG_DIR", "./qa-log"))
    vip = Path(os.getenv("VIPBOT_QA_LOG_DIR", "/var/lib/tybot-vipbot/qa"))
    _print_weeks(f"TYBot ({qa})", answer_quality.weekly(qa, weeks=args.weeks))
    if vip.is_dir():
        _print_weeks(f"VIPBot ({vip})", answer_quality.weekly(vip, weeks=args.weeks))
    _freshness(Path(os.getenv("ARCHIVE_DIR", "./archive")))
    _summaries(args.weeks)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
