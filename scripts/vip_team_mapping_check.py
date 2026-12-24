#!/usr/bin/env python3
"""VIPBot 근거 채널이 「팀별 중요사항」 의 어느 팀(또는 채널별 행)에 실리는지와 못 싣는 사유(읽기 전용 진단).

    sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env \\
        /opt/tybot/.venv/bin/python /opt/tybot/scripts/vip_team_mapping_check.py

보고와 **같은 함수**(`exec_team_report.resolve`)로 채널 → 팀을 정한다. 이름은 아카이브 원문 머리,
없으면 근거 채널 등록 때 적힌 이름. 사유:

- `no_name`           — 아카이브 원문도 등록 이름도 없다
- `no_code`           — 이름에 조직 코드도, 조직표의 팀·본부 이름도 없다 → **채널별로 표시**한다
                        (2026-12-24 오너 결정 — 채널 이름이 곧 프로젝트 이름. 워크스페이스 표시
                        이름 아래 채널 하나가 한 행). 못 묶은 채널로 세지 않는다
- `code_not_in_chart` — 이름 속 코드가 활성 태영 조직표에 없다(오타·폐지·계열사) → 싣지 않는다
- `ambiguous`         — 코드·이름이 둘 이상의 조직에 맞는다

`수집 중 아님` 은 묶여도 digest 가 없어 그 팀이 늘 「내용 없음」 으로 보인다는 뜻이다.

**읽기만 한다**(DB 는 끝에 rollback). 채널 이름·본문·사람은 출력하지 않는다 — 개수·조직 코드·
워크스페이스·채널 ID·고정 사유 코드만.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def build(conn, root, *, active=None) -> dict:
    """진단 결과 — 이름 없이 코드·ID·개수만."""
    from tybot import bot_access
    from tybot import channel_digest_batch as batch
    from tybot import exec_team_report as teams
    from tybot import perspective_report as pr

    sources = bot_access.source_channels(conn, bot=pr.BOT)
    active = batch.active_channels(conn) if active is None else active
    tree = teams.team_tree(conn)
    got = teams.resolve(conn, root, sources, active, tree)
    mapped = [r for r in got if r.team]
    per_channel = [r for r in got if not r.team and r.reason == teams.NO_CODE]
    unmapped = [r for r in got if not r.team and r.reason != teams.NO_CODE]
    by_how: dict[str, int] = {}
    for r in mapped:
        by_how[r.how] = by_how.get(r.how, 0) + 1
    by_reason: dict[str, int] = {}
    for r in unmapped:
        by_reason[r.reason] = by_reason.get(r.reason, 0) + 1
    team_rows: dict[str, dict] = {}
    for r in mapped:
        row = team_rows.setdefault(r.team.code, {"team": r.team.code, "channels": 0, "active": 0})
        row["channels"] += 1
        row["active"] += int(r.active)
    return {
        "sources": len(got),
        "active": sum(1 for r in got if r.active),
        "mapped": len(mapped),
        "perChannel": len(per_channel),
        "unmapped": len(unmapped),
        "byHow": dict(sorted(by_how.items())),
        "byReason": dict(sorted(by_reason.items())),
        "teams": [team_rows[k] for k in sorted(team_rows, key=lambda c: teams.order_key((c,)))],
        # 팀에 안 묶여도 채널 하나가 한 행으로 보이는 채널(워크스페이스 묶음)
        "perChannelChannels": [
            {"workspace": r.workspace, "channelId": r.channel_id, "active": r.active}
            for r in per_channel
        ],
        "unmappedChannels": [
            {
                "workspace": r.workspace,
                "channelId": r.channel_id,
                "reason": r.reason,
                "codes": list(r.codes),
                "active": r.active,
            }
            for r in unmapped
        ],
        # 규칙 밖 이름으로 겨우 묶인 채널 — 이름을 규칙대로 고치면 좋다
        "fallbackChannels": [
            {
                "workspace": r.workspace,
                "channelId": r.channel_id,
                "how": r.how,
                "org": r.org_code,
                "team": r.team.code,
                "active": r.active,
            }
            for r in mapped
            if r.how != teams.BY_RULE
        ],
    }


def format_lines(report: dict) -> list[str]:
    lines = [
        f"VIP 근거 채널 {report['sources']}개 · 수집 중 {report['active']}개 · "
        f"팀에 묶임 {report['mapped']}개 · 채널별로 표시 {report['perChannel']}개 · "
        f"못 묶음 {report['unmapped']}개",
        "  묶은 방법: " + (", ".join(f"{k} {v}" for k, v in report["byHow"].items()) or "없음"),
        "  못 묶은 사유: "
        + (", ".join(f"{k} {v}" for k, v in report["byReason"].items()) or "없음"),
        f"보고에 보일 팀 {len(report['teams'])}곳(팀 코드 · 근거 채널 수 · 수집 중):",
    ]
    for t in report["teams"]:
        tail = "" if t["active"] else " — 수집 중인 채널 없음(늘 「내용 없음」)"
        lines.append(f"  {t['team']} 채널 {t['channels']} 수집 중 {t['active']}{tail}")
    lines.append(
        f"채널별로 표시 {len(report['perChannelChannels'])}개"
        "(이름에 조직 코드·조직 이름 없음 — 워크스페이스 아래 채널 이름 그대로):"
    )
    for r in report["perChannelChannels"]:
        tail = "" if r["active"] else " (수집 중 아님 — 늘 「내용 없음」)"
        lines.append(f"  {r['workspace']}:{r['channelId']} 채널별로 표시{tail}")
    lines.append(f"못 묶은 채널 {len(report['unmappedChannels'])}개(보고에 싣지 않음):")
    for r in report["unmappedChannels"]:
        codes = f" 코드={','.join(r['codes'])}" if r["codes"] else ""
        tail = "" if r["active"] else " (수집 중 아님)"
        lines.append(f"  {r['workspace']}:{r['channelId']} {r['reason']}{codes}{tail}")
    lines.append(f"규칙 밖 이름으로 묶은 채널 {len(report['fallbackChannels'])}개(이름 정비 권장):")
    for r in report["fallbackChannels"]:
        tail = "" if r["active"] else " (수집 중 아님)"
        lines.append(
            f"  {r['workspace']}:{r['channelId']} {r['how']} 조직={r['org']} 팀={r['team']}{tail}"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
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

    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        try:
            report = build(conn, archive or None)
        finally:
            conn.rollback()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("\n".join(format_lines(report)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
