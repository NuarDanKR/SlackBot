#!/usr/bin/env python3
"""예전 revision 에 파일 줄 해시를 채운다. 콘솔 「진단 > 아카이브」 가 같은 일을 한다.

    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/backfill_revision_lines.py --workspace tec
    ... --workspace tec --apply        # 실제로 남긴다

기본은 **세기만** 한다. 무엇을 왜 채우는지는
`tybot.archive.revision_line_backfill` 모듈 설명에 있다.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__ and __doc__.splitlines()[0])
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--channel", default="", help="채널 ID 하나로 좁힌다")
    parser.add_argument("--archive", default=None, help="기본: ARCHIVE_DIR")
    parser.add_argument("--apply", action="store_true", help="실제로 남긴다")
    parser.add_argument("--actor", default="cli", help="감사용 실행자")
    parser.add_argument(
        "--include-dm", action="store_true",
        help="DM 개인 기록도 채운다(콘솔은 DM 을 열지 않는다). DM 좌표는 출력하지 않는다",
    )
    args = parser.parse_args()

    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from tybot.archive import revision_line_backfill as backfill
    from tybot.archive.store import ArchiveStore
    from tybot.envfile import load_env_file
    from tybot.paths import archive_dir

    load_env_file()
    if not os.getenv("DATABASE_URL"):
        print("DATABASE_URL 이 없습니다. revision 표를 볼 수 없어 아무것도 하지 않습니다.")
        return 2

    store = ArchiveStore(args.archive or archive_dir())
    try:
        plan = backfill.scan(
            store, workspace=args.workspace.strip().lower(), channel_id=args.channel.strip(),
            include_dm=args.include_dm,
        )
    except backfill.LineTableMissing as exc:
        print(exc)
        return 2
    summary = plan.summary()
    print(f"맞지 않던 좌표: {summary['mismatched']}건")
    print(f"채울 수 있음: {summary['fixable']}건 (그중 DM {summary['dmFixable']}건)")
    print(f"채울 수 없음: {summary['unresolved']}건 {summary['unresolvedReasons'] or ''}")
    for item in summary["samples"]:
        print(f"  · {item['channelId']} {item['messageTs']}")

    if not args.apply:
        print("\n세기만 했습니다. 실제로 남기려면 --apply 를 붙여 다시 실행하세요.")
        return 0
    written = backfill.apply(plan, actor=args.actor)
    print(f"\n남긴 줄 해시: {written}건 (이미 있던 것은 그대로 둠)")
    print("다음 색인 주기에 고친 문장이 검색에 다시 잡힙니다. 원문 MD 는 건드리지 않았습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
