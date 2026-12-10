#!/usr/bin/env python3
"""요약 golden eval — Hermes 요약과 내부 요약을 같은 원문으로 비교한다 (B-106).

서버 진단 스크립트다(장애 조사·절체 확인은 서버에서 한다 — CLAUDE.md).

    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/summary_golden_eval.py --bot tybot --limit 30
    ... --bot vipbot --limit 20

QA 로그의 Hermes 요약을 기준으로, 그 답변이 읽은 원문 좌표를 다시 열어 내부 경로로
요약한다. **Hermes 는 부르지 않는다.** 내부 요약 호출은 실제 모델 비용이 든다 —
`--limit` 으로 표본 수를, `--max-cost-usd` 로 이번 실행 상한을 정한다(기본 $3).

결과는 수치뿐이다. 질문·원문·요약 본문은 출력하지도 저장하지도 않는다.
무엇을 재는지는 `tybot.summary_eval` 모듈 설명에 있다.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__ and __doc__.splitlines()[0])
    parser.add_argument("--bot", choices=("tybot", "vipbot"), required=True)
    parser.add_argument("--limit", type=int, default=30, help="표본 수(기본 30)")
    parser.add_argument("--workspace", default="", help="워크스페이스 하나로 좁힌다")
    parser.add_argument("--qa-dir", default="", help="기본: QA_LOG_DIR / VIPBOT_QA_LOG_DIR")
    parser.add_argument("--max-cost-usd", type=float, default=3.0, help="이번 실행 비용 상한")
    parser.add_argument("--out", default="", help="수치 JSON 을 쓸 경로(선택)")
    args = parser.parse_args()

    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from tybot import summary_eval
    from tybot.answer import AnswerEngine
    from tybot.archive.store import ArchiveStore
    from tybot.bot_profile import builtin
    from tybot.envfile import load_env_file
    from tybot.gateway.router import Router
    from tybot.paths import archive_dir

    load_env_file()
    profile = builtin(args.bot)
    if args.qa_dir:
        qa_dir = Path(args.qa_dir)
    elif args.bot == "vipbot":
        qa_dir = Path(os.getenv("VIPBOT_QA_LOG_DIR", "/var/lib/tybot-vipbot/qa"))
    else:
        qa_dir = Path(os.getenv("QA_LOG_DIR", "./qa-log"))
    prompts = None
    if args.bot == "vipbot":
        from tybot.vip_profile import load_profile

        prompts = load_profile().prompts

    store = ArchiveStore(archive_dir())
    # 이번 실행만의 상한. 운영 비용 파일(cost_state_path)을 건드리지 않는다.
    router = Router.from_default_registry(
        daily_limit_usd=args.max_cost_usd,
        default_model=profile.summary_model,
        # 다른 모델로 넘어가면 비교가 무의미하다. profile 의 요약 모델 하나로만 돈다.
        fallback_models=(),
    )

    def engine_factory():
        counter = summary_eval._CountingRouter(router)
        engine = AnswerEngine(
            store,
            counter,
            prompts=prompts,
            summary_engine="internal",
            summary_model=profile.summary_model,
        )
        return engine, counter

    rows = []
    compared = 0
    for sample in summary_eval.hermes_summaries(qa_dir):
        if args.workspace and sample.workspace != args.workspace:
            continue
        row = summary_eval.compare(sample, store=store, engine_factory=engine_factory)
        rows.append(row)
        if not row.skipped:
            compared += 1
        # --limit 은 QA 행 수가 아니라 **실제 비교 완료 표본 수**다. 좌표를 못 연 표본은
        # 비용을 쓰지 않고 건너뛰며, 뒤의 표본을 계속 찾는다.
        if compared >= args.limit:
            break

    summary = summary_eval.aggregate(rows)
    ok, why = summary_eval.passes(summary, min_compared=args.limit)
    summary["bot"] = args.bot
    summary["summary_model"] = profile.summary_model
    summary["pass"] = ok
    summary["fail_reasons"] = why
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(
            json.dumps(
                {"summary": summary, "rows": [r.__dict__ for r in rows]},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
