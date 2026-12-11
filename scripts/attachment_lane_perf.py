"""B-111 첨부 lane 검색 성능 측정 — 합성 아카이브로 숫자만 출력한다(개발 PC·서버 공통, DB 불필요).

    python scripts/attachment_lane_perf.py                       # 채널 30 × 첨부 100(3,000장)
    python scripts/attachment_lane_perf.py --channels 3 --per 20 # 작은 범위

합성 아카이브는 임시 디렉터리에 만들고 지운다. 운영 아카이브를 읽지 않는다.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from tybot import attachment_lane_perf as perf


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channels", type=int, default=30)
    parser.add_argument("--per", type=int, default=100, help="채널당 첨부 수")
    parser.add_argument("--repeat", type=int, default=4)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        perf.build(root, channels=args.channels, attachments_per_channel=args.per)
        result = perf.measure(root, channels=args.channels, repeat=args.repeat)
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
