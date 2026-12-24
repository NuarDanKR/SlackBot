#!/usr/bin/env python3
"""채널×일 다이제스트 만들기 (B-93 2단계). 기본은 **세기만** 한다(dry-run).

서버(운영):
    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/build_channel_digests.py
    # 분량을 본 뒤 실제로 만들기
    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/build_channel_digests.py --apply

범위:
    기본은 최근 3일(오늘 제외). 소급은 --since/--until 로 정하고, 먼저 dry-run 으로
    호출 수·추정 토큰을 본 뒤 --apply 한다. --max-calls 가 한 번 실행의 상한이다.

대상은 기본이 **수집 중(active)인 전 채널**이다(B-107). --bot vipbot 처럼 봇 이름을 주면
그 봇의 근거 채널(`bot_source_channel`)만 본다. --channel 로 좁힐 수 있지만 대상 밖으로
넓힐 수는 없다.

소급 큐(B-107): --backfill 이면 최근 범위를 만든 뒤 콘솔이 넣어 둔 소급 작업(채널×날짜)을
최신 날짜부터 처리한다. 예산 풀(batch) 상한에 닿으면 멈추고 남은 것은 다음 회차로 넘긴다.
실행마다 `digest_run` 에 수량·토큰·비용을 남기고, 다른 실행이 돌고 있으면 실행하지 않는다.

주간(B-107): --weekly 면 끝난 가장 최근 주(월~일)의 채널×주 digest 도 만든다. 입력은 그 주의
원문이다(일일 digest 아님). 지문이 같으면 다시 만들지 않으므로 매일 밤 돌려도 주에 한 번 부른다.

VIP 근거 채널 먼저(2026-12-24): 경영진 「팀별 중요사항」 의 재료라 호출 상한·예산에 밀리지 않게
VIP 근거 채널의 주간(--weekly)을 맨 먼저, 일일·재시도도 그 채널 날을 앞에 세운다. 만드는 것은
같고 순서만 다르다.

재시도(2026-12-23): 기본 범위(--since 없음)면 범위 앞 `RETRY_DAYS`(7)일 중 **현재 digest 가
없는 날**(거절됐거나 못 만든 날)도 범위 뒤에 붙여 다시 부른다. 예산·--max-calls 안에서만.

거절 진단(2026-12-23): 실행 끝에 거절률과 「코드:위치:숫자 모양」 상위 묶음을 한 줄로 찍는다.
--explain-rejects 면 거절 건마다 채널 ID·날짜·코드·위치·stop_reason·숫자 모양을 찍는다 —
본문과 숫자 값은 찍지 않는다(모양은 `9,999억` 처럼 숫자를 9 로 가린다).

종료 코드: 0 정상(일부 거절 포함 — 거절률은 출력·`digest_run`·콘솔 진단에 보인다) ·
2 입력/설정 오류 · 3 **전부 거절**(만든 것 0 · 거절 3건 이상 — 체계적 고장) · 4 다른 실행 중
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tybot import channel_digest_batch as batch
from tybot.envfile import load_env_file

EXIT_OK, EXIT_INPUT, EXIT_REJECTED, EXIT_BUSY = 0, 2, 3, 4
#: 「전부 거절」 을 실패로 볼 최소 거절 수. 한두 날 거절은 평소 일이다.
ALL_REJECTED_MIN = 3


def exit_code(stats) -> int:
    """일부 거절은 정상 회차다(거절률로 보인다). 만든 것 없이 다 떨어졌을 때만 실패로 낸다 —
    모델·프롬프트·검사가 체계적으로 어긋났다는 뜻이라 systemd 실패로 보여야 한다."""
    if stats is None:
        return EXIT_OK
    rejected = sum(stats.rejected.values())
    if stats.made == 0 and rejected >= ALL_REJECTED_MIN:
        return EXIT_REJECTED
    return EXIT_OK


#: 앞에 세울 채널의 봇 — 경영진 보고(VIPBot 팀별 중요사항)의 근거 채널(2026-12-24).
PRIORITY_BOT = "vipbot"


def priority_channels(conn, channels) -> frozenset:
    """대상 중 VIP 근거 채널. 못 읽으면 빈 집합(순서만 그대로 — 만드는 것은 같다)."""
    try:
        got = set(batch.source_channels(conn, PRIORITY_BOT))
    except Exception as exc:  # noqa: BLE001 - 순서 힌트일 뿐이다
        conn.rollback()
        print(f"VIP 근거 채널을 읽지 못해 순서를 그대로 둡니다: {type(exc).__name__}", file=sys.stderr)
        return frozenset()
    return frozenset(c for c in channels if c in got)


def merge_stats(a, b):
    """두 실행 통계를 더한다(앞 주간 + 뒤 일일). 세부 목록은 이어 붙인다."""
    a.made += b.made
    a.unchanged += b.unchanged
    a.rejected.update(b.rejected)
    a.dropped_items.update(b.dropped_items)
    a.skipped_over_cap += b.skipped_over_cap
    a.deferred_budget += b.deferred_budget
    a.cost_usd += b.cost_usd
    a.input_tokens += b.input_tokens
    a.output_tokens += b.output_tokens
    a.weeks_made += b.weeks_made
    for key, weeks in b.backfill_weeks.items():
        a.backfill_weeks.setdefault(key, set()).update(weeks)
    a.reject_details.extend(b.reject_details[: max(0, batch.REJECT_DETAILS_MAX - len(a.reject_details))])
    return a


def _date(value: str) -> date:
    return date.fromisoformat(value)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="채널×일 다이제스트 (기본 dry-run)")
    ap.add_argument(
        "--bot",
        default=batch.ACTIVE_SCOPE,
        help="대상 범위. active(기본) = 수집 중인 전 채널, 봇 이름 = 그 봇의 근거 채널",
    )
    ap.add_argument("--channel", action="append", default=[], help="채널 ID 로 좁히기(여러 번)")
    ap.add_argument("--since", type=_date, help="시작일 YYYY-MM-DD (KST)")
    ap.add_argument("--until", type=_date, help="종료일 YYYY-MM-DD (KST, 포함)")
    ap.add_argument("--apply", action="store_true", help="실제로 만든다(LLM 비용 발생)")
    ap.add_argument("--max-calls", type=int, default=batch.DEFAULT_MAX_CALLS)
    ap.add_argument("--backfill", action="store_true", help="소급 큐도 처리한다(--apply 와 함께)")
    ap.add_argument(
        "--weekly", action="store_true", help="끝난 최근 주의 주간 digest 도 만든다(--apply 와 함께)"
    )
    ap.add_argument("--kind", choices=("nightly", "manual"), default="nightly", help="원장 종류")
    ap.add_argument("--actor", default="timer", help="원장에 남길 실행자")
    ap.add_argument("--json", action="store_true")
    ap.add_argument(
        "--explain-rejects",
        action="store_true",
        help="거절 건마다 코드·위치·숫자 모양을 찍는다(본문·값 없음, --apply 와 함께)",
    )
    ap.add_argument(
        "--no-retry", action="store_true", help="범위 앞 「digest 없는 날」 재시도를 끈다"
    )
    args = ap.parse_args(argv)

    load_env_file()
    archive = os.getenv("ARCHIVE_DIR", "").strip()
    if not archive or not Path(archive).is_dir():
        print("ARCHIVE_DIR 이 없거나 디렉터리가 아닙니다.", file=sys.stderr)
        return EXIT_INPUT
    since, until = batch.nightly_window(batch.today_kst())
    retry_from = (
        None if (args.since or args.no_retry) else batch.retry_since(batch.today_kst())
    )
    since = args.since or since
    until = args.until or until
    if since > until:
        print("--since 가 --until 보다 늦습니다.", file=sys.stderr)
        return EXIT_INPUT
    if not 1 <= args.max_calls <= 5000:
        print("--max-calls 는 1~5000 입니다.", file=sys.stderr)
        return EXIT_INPUT

    try:
        dsn = batch.resolve_dsn()
    except batch.DigestDsnError as exc:
        print(f"다이제스트 DB 접속 정보 문제: {exc.code}", file=sys.stderr)
        return EXIT_INPUT

    import psycopg

    from tybot import digest_jobs

    busy = False
    with psycopg.connect(dsn, row_factory=psycopg.rows.dict_row) as conn:
        channels = batch.source_channels(conn, args.bot)
        if args.channel:
            wanted = set(args.channel)
            channels = [c for c in channels if c[1] in wanted]
        first = priority_channels(conn, channels)
        the_plan = batch.plan(
            conn, archive, channels, since=since, until=until, retry_since=retry_from,
            priority=first,
        )
        report = {"since": since.isoformat(), "until": until.isoformat(), **the_plan.to_json()}
        stats = None
        if args.apply and not digest_jobs.try_lock(conn):
            busy = True
        elif args.apply:
            try:
                state = os.getenv("STATE_DIR", "/var/lib/tybot")
                router = batch.build_router(
                    cost_state_path=str(Path(state) / "channel-digest-cost.json")
                )
                budget = digest_jobs.Budget.load(conn, batch.today_kst(), "batch")
                run_id = digest_jobs.start_run(
                    conn, kind=args.kind, actor=args.actor, since=since, until=until,
                    channels=report["channels"], planned_calls=the_plan.calls,
                )
                outcome_state, error = "done", ""
                try:
                    stats = batch.RunStats(unchanged=0)
                    if args.weekly and first:
                        # 경영진 보고(월 07:30 주간)의 재료가 먼저다(2026-12-24). 일일·소급이 호출
                        # 상한·예산을 다 쓰면 주간은 아예 돌지 않았다. 지문이 같으면 호출 0회이고,
                        # 뒤의 나머지 채널 주간은 이 채널들을 다시 보지 않는다.
                        from tybot import channel_week_digest as week

                        stats = week.run_weekly(
                            conn, archive, router, channels=[c for c in channels if c in first],
                            starts=[week.last_complete_week(batch.today_kst())],
                            model=batch.DIGEST_MODEL, max_calls=args.max_calls, budget=budget,
                            stats=stats,
                        )
                    left = args.max_calls - (stats.made + sum(stats.rejected.values()))
                    if left > 0 and not stats.deferred_budget:
                        day_stats = batch.run(
                            conn, the_plan, router, max_calls=left, budget=budget
                        )
                        stats = merge_stats(stats, day_stats)
                    elif stats.deferred_budget:
                        stats.deferred_budget += the_plan.calls
                    else:
                        stats.skipped_over_cap += the_plan.calls
                    left = args.max_calls - (stats.made + sum(stats.rejected.values()))
                    if args.backfill and left > 0 and not stats.deferred_budget:
                        stats = batch.run_backfill(
                            conn, archive, router, run_id=run_id, max_calls=left,
                            budget=budget, stats=stats,
                            allowed=set(batch.source_channels(conn, batch.ACTIVE_SCOPE)),
                        )
                    left = args.max_calls - (stats.made + sum(stats.rejected.values()))
                    if args.weekly and left > 0 and not stats.deferred_budget:
                        from tybot import channel_week_digest as week

                        # 앞에서 본 VIP 채널은 뺀다 — 거절된 주를 같은 밤에 두 번 부르지 않는다.
                        rest = [c for c in channels if c not in first]
                        stats = week.run_weekly(
                            conn, archive, router, channels=rest,
                            starts=[week.last_complete_week(batch.today_kst())],
                            model=batch.DIGEST_MODEL, max_calls=left, budget=budget,
                            stats=stats,
                        )
                        # 주간 소급(B-107): 이번에 소급한 날이 속한 끝난 주만, 그 채널만.
                        # 지문이 같으면 다시 부르지 않으므로 이미 만든 주는 호출 0회다.
                        for key, weeks in sorted(stats.backfill_weeks.items()):
                            left = args.max_calls - (
                                stats.made + sum(stats.rejected.values())
                            )
                            if left <= 0 or stats.deferred_budget:
                                break
                            starts = week.backfill_starts(weeks, batch.today_kst())
                            if starts:
                                stats = week.run_weekly(
                                    conn, archive, router, channels=[key], starts=starts,
                                    model=batch.DIGEST_MODEL, max_calls=left,
                                    budget=budget, stats=stats,
                                )
                    if stats.deferred_budget:
                        outcome_state = "deferred_budget"
                except Exception as exc:
                    conn.rollback()
                    outcome_state, error = "failed", type(exc).__name__.lower()[:64]
                    stats = stats or batch.RunStats()
                    raise
                finally:
                    digest_jobs.finish_run(
                        conn, run_id, stats or batch.RunStats(), state=outcome_state,
                        error_code=error,
                    )
                report["run"] = {
                    **stats.to_json(),
                    "reject_rate": stats.reject_rate,
                    "reject_summary": stats.reject_summary(),
                }
                if args.explain_rejects:
                    report["reject_details"] = stats.reject_details
                report["run_id"] = run_id
                report["budget"] = {"cap_usd": budget.limit, "spent_usd": round(budget.used, 4)}
            finally:
                digest_jobs.unlock(conn)

    if busy:
        print("다른 digest 실행이 돌고 있어 이번에는 실행하지 않습니다.", file=sys.stderr)
        return EXIT_BUSY
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"범위 {report['since']} ~ {report['until']} · 채널 {report['channels']}개")
        print(f"  원문 있는 날 {report['days_seen']} · 변경 없음 {report['unchanged']}")
        print(
            f"  만들 날(LLM 호출) {report['calls']} · 추정 입력 토큰 {report['est_input_tokens']:,}"
        )
        print(
            f"  그중 첨부 있는 날 {report['attachment_days']} · "
            f"첨부 본문 추정 토큰 {report['est_attachment_tokens']:,} · "
            f"digest 없는 앞날 재시도 {report['retry_days']}"
        )
        if stats is None:
            print("  (dry-run — 만들려면 --apply)" if not args.apply else "  만들 것이 없습니다")
        else:
            run = report["run"]
            print(
                f"  만듦 {run['made']} · 거절 {run['rejected'] or 0} · "
                f"주간 {run['weeks_made']} · "
                f"상한으로 미룸 {run['skipped_over_cap']} · 예산 이월 {run['deferred_budget']} · "
                f"비용 ${run['cost_usd']}"
            )
            if stats.rejected:
                rate = stats.reject_rate
                print(
                    f"  거절률 {rate:.0%} ({sum(stats.rejected.values())}/{stats.calls}) · "
                    f"세부 {stats.reject_summary()}"
                )
            if run["dropped_items"]:
                print(f"  버린 항목·문장 {run['dropped_items']}")
    if args.explain_rejects and stats is not None and not args.json:
        for d in stats.reject_details:
            print("  거절 " + json.dumps(d, ensure_ascii=False, sort_keys=True))
    code = exit_code(stats)
    if code == EXIT_REJECTED:
        print("모델 호출이 전부 거절됐습니다(만든 것 0).", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
