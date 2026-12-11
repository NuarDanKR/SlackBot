"""B-111 첨부 우선 lane 회귀 평가를 돌려 숫자만 출력한다(개발 PC·서버 공통, DB 불필요).

    python scripts/attachment_lane_eval.py            # 표
    python scripts/attachment_lane_eval.py --json     # 기계가 읽는 모양

사례는 합성이다(`tests/fixtures/attachment_lane_eval/cases.json`). 운영 아카이브를 읽지 않는다.
"""

from __future__ import annotations

import argparse
import json
import sys

from tybot.attachment_lane_eval import as_rows, run_suite, summarize


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", default=None, help="사례 표 경로(기본: 저장소 합성 세트)")
    parser.add_argument("--json", action="store_true", help="JSON 으로 출력")
    parser.add_argument("--repeat", type=int, default=1, help="시간 측정 반복 횟수(최솟값 사용)")
    args = parser.parse_args(argv)

    runs = [run_suite(args.cases) for _ in range(max(1, args.repeat))]
    results = runs[0]
    for other in runs[1:]:
        for kept, again in zip(results, other, strict=True):
            kept.elapsed_ms = min(kept.elapsed_ms, again.elapsed_ms)
    by_config = {
        config: summarize([r for r in results if r.config == config])
        for config in dict.fromkeys(r.config for r in results)
    }
    if args.json:
        json.dump(
            {"cases": as_rows(results), "summary": by_config},
            sys.stdout,
            ensure_ascii=False,
            indent=2,
        )
        sys.stdout.write("\n")
        return 0
    head = (
        f"{'config':7} {'case':28} {'in':>4} {'att':>4} {'chat':>4} "
        f"{'gold':>6} {'chatGold':>8} {'first':>10} {'ms':>6}"
    )
    print(head)
    for r in results:
        print(
            f"{r.config:7} {r.case_id:28} {r.input_lines:4d} {r.attachment_lines:4d} "
            f"{r.chat_lines:4d} {r.gold_found:>2d}/{r.gold_total:<3d} "
            f"{r.gold_chat_found:>3d}/{r.gold_chat_total:<4d} {r.first_kind:>10} {r.elapsed_ms:6d}"
        )
    for config, summary in by_config.items():
        print(f"[{config}] " + json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
