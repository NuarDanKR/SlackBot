"""표가 섞였을 수 있는 **옛 이미지 전사**를 찾고, 그 파일만 새 판으로 다시 보낸다 (2026-12-15).

전사 규칙을 표마다 나누도록 바꿔도(`image_transcript`, 프롬프트 2026-12-15.1) 이미 잘못
전사된 이미지는 저절로 바로잡히지 않는다. 판을 올리면서 옛 판을 「처리함」 으로 두었으므로
(`image_description.EQUIVALENT_PROMPT_REVISIONS`) 자동 배치는 그 사진을 다시 보내지 않는다.
**전체 아카이브 일괄 재호출은 하지 않는다.** 사람이 범위를 정해 이 모듈로 요청한 파일만 간다.

## 미리보기 — 읽기 전용, 본문 없음

워크스페이스(필수)·채널(선택)의 이미지마다 **가장 새 전사 revision** 하나를 읽어
`image_transcript.table_risk_codes` 로 판정한다. 밖으로 나가는 것은 파일 ID·채널·판·사유
코드·개수뿐이다. 본문은 판정에만 쓰고 출력·로그·감사에 넣지 않는다.

| 코드 | 뜻 | 재처리 대상 |
|---|---|---|
| `cell_count_mismatch` | 이어진 ` \\| ` 줄 덩어리 안에서 셀 수가 헤더와 다르다 | 예 |
| `key_value_cell_in_row` | 숫자 행에 `이름: 값` 셀이 붙었다(옆 표 항목의 전형) | 예 |
| `multiple_titles_in_one_row` | 표 제목 둘이 한 줄에 붙었다(좌우 표) | 예 |
| `table_without_boundary` | 옛 판 표(경계 표시 없음). 행·열은 맞았을 수 있다 | 파일 지목 시만 |

## 재처리 요청 — 범위 필수 · dry-run 기본 · 비용 상한

B-102 재처리 경로(`image_description_retry` 표 → 다음 15분 배치가 회차를 실어 예약)를
**그대로** 쓴다. 표 행을 넣을 뿐 모델을 부르지 않는다. 예약 때 정책 ON·현재 ACL·정본
해시·무료 한도·일일 호출 상한을 전부 다시 본다(`ImageDescriptionStore.reserve`).

- 채널은 필수. 한 번에 `MAX_FILES` 파일까지. 넘으면 범위를 좁히라고 거절한다
- 기본은 dry-run — 고를 파일 수·예상 호출 수·오늘 남은 호출 수만 센다
- apply 는 남은 일일 호출 수보다 많이 고르면 거절한다
- 회차는 B-102 와 같은 상한(2)을 나눠 쓴다. 다 썼으면 `limit_reached`
- 새 결과는 **새 revision**(새 판)으로 쌓이고 옛 전사·감사 기록은 그대로 남는다.
  검색 투영은 가장 새 revision 을 쓴다
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field

from .image_transcript import REPROCESS_CODES, RISK_NO_BOUNDARY, table_risk_codes

#: 한 요청이 고를 수 있는 파일 수. 넘으면 범위를 좁히게 한다(비용 상한).
MAX_FILES = 20
#: 미리보기가 한 번에 읽는 이미지 수.
PREVIEW_LIMIT = 2000
#: B-102 스키마의 회차 상한과 같은 값.
MAX_GENERATION = 2

_WORKSPACE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CHANNEL = re.compile(r"^[CG][A-Z0-9]{8,31}$")
_FILE = re.compile(r"^F[A-Z0-9]{8,31}$")
_ACTOR = re.compile(r"^[A-Za-z0-9._%+@-]{1,254}$")


class ReprocessError(RuntimeError):
    """본문 없는 고정 코드."""


@dataclass(frozen=True)
class PreviewItem:
    channel_id: str
    file_id: str
    prompt_revision: str
    codes: tuple[str, ...]

    @property
    def eligible(self) -> bool:
        return bool(set(self.codes) & REPROCESS_CODES)

    def to_json(self) -> dict:
        return {
            "channelId": self.channel_id,
            "fileId": self.file_id,
            "promptRevision": self.prompt_revision,
            "codes": list(self.codes),
            "eligible": self.eligible,
        }


@dataclass(frozen=True)
class RequestPlan:
    workspace: str
    channel_id: str
    applied: bool
    selected: tuple[str, ...] = ()
    skipped: dict[str, str] = field(default_factory=dict)
    daily_calls: int | None = None
    calls_today: int = 0

    @property
    def remaining_calls(self) -> int | None:
        if self.daily_calls is None:
            return None
        return max(0, self.daily_calls - self.calls_today)

    def to_json(self) -> dict:
        return {
            "workspace": self.workspace,
            "channelId": self.channel_id,
            "applied": self.applied,
            "selected": list(self.selected),
            "estimatedCalls": len(self.selected),
            "skipped": dict(self.skipped),
            "dailyCalls": self.daily_calls,
            "callsToday": self.calls_today,
            "remainingCalls": self.remaining_calls,
        }


def _check_scope(workspace: str, channel_id: str = "", *, channel_required: bool = False) -> None:
    if not _WORKSPACE.fullmatch(workspace or ""):
        raise ReprocessError("workspace_invalid")
    if channel_required and not channel_id:
        raise ReprocessError("channel_required")
    if channel_id and not _CHANNEL.fullmatch(channel_id):
        raise ReprocessError("channel_invalid")


def preview(connection, workspace: str, *, channel_id: str = "") -> list[PreviewItem]:
    """위험 모양이 있는 이미지 목록. **본문은 돌려주지 않는다.**"""
    _check_scope(workspace, channel_id)
    where = "workspace=%s"
    params: tuple = (workspace,)
    if channel_id:
        where += " AND channel_id=%s"
        params = (workspace, channel_id)
    with connection.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (channel_id, file_id) channel_id, file_id, prompt_revision, body "
            "FROM archiver_image_transcript_revision WHERE "
            + where
            + " ORDER BY channel_id, file_id, created_at DESC LIMIT %s",
            (*params, PREVIEW_LIMIT),
        )
        rows = cur.fetchall()
    items: list[PreviewItem] = []
    for row in rows:
        codes = table_risk_codes(str(row.get("body") or ""))
        if not codes:
            continue
        items.append(
            PreviewItem(
                channel_id=str(row["channel_id"]),
                file_id=str(row["file_id"]),
                prompt_revision=str(row.get("prompt_revision") or ""),
                codes=codes,
            )
        )
    return items


def summary(items: list[PreviewItem]) -> dict:
    """사유 코드별 개수·채널별 개수. 화면 머리와 CLI 요약에 쓴다."""
    by_code: dict[str, int] = {}
    by_channel: dict[str, int] = {}
    for item in items:
        for code in item.codes:
            by_code[code] = by_code.get(code, 0) + 1
        by_channel[item.channel_id] = by_channel.get(item.channel_id, 0) + 1
    return {
        "images": len(items),
        "eligible": sum(1 for item in items if item.eligible),
        "byCode": by_code,
        "byChannel": by_channel,
    }


def _calls_today(connection, workspace: str) -> tuple[int | None, int]:
    """(워크스페이스 일일 호출 상한, 오늘 쓴 호출 수). 정책을 못 읽으면 상한은 None."""
    daily: int | None = None
    try:
        from .image_description_store import ImageDescriptionStore

        _policy, config, _sources = ImageDescriptionStore(connection).effective_policy(workspace)
        value = config.get("daily_calls")
        daily = value if type(value) is int else None
    except Exception:  # noqa: BLE001 - 상한을 모르면 apply 를 막는다(아래)
        daily = None
    with connection.cursor() as cur:
        cur.execute(
            """SELECT count(*) AS calls FROM archiver_image_description_job
            WHERE workspace=%s AND (created_at AT TIME ZONE 'Asia/Seoul')::date =
                  (clock_timestamp() AT TIME ZONE 'Asia/Seoul')::date""",
            (workspace,),
        )
        used = int((cur.fetchone() or {}).get("calls") or 0)
    return daily, used


def request(
    connection,
    workspace: str,
    channel_id: str,
    *,
    file_ids=(),
    actor: str = "",
    apply: bool = False,
) -> RequestPlan:
    """그 채널의 위험 이미지(또는 지목한 파일)만 재처리 대기로 세운다. 기본은 dry-run.

    지목한 파일은 `table_without_boundary`(옛 판 표)만 있어도 고른다. 지목하지 않으면
    `REPROCESS_CODES` 에 걸린 이미지만 고른다.
    """
    _check_scope(workspace, channel_id, channel_required=True)
    wanted = tuple(dict.fromkeys(str(f).strip() for f in file_ids or () if str(f).strip()))
    if any(not _FILE.fullmatch(f) for f in wanted):
        raise ReprocessError("file_invalid")
    if apply and not _ACTOR.fullmatch(actor or ""):
        raise ReprocessError("actor_invalid")
    items = {item.file_id: item for item in preview(connection, workspace, channel_id=channel_id)}
    skipped: dict[str, str] = {}
    if wanted:
        chosen = []
        for fid in wanted:
            item = items.get(fid)
            if item is None:
                skipped[fid] = "no_table_risk"
            elif item.eligible or RISK_NO_BOUNDARY in item.codes:
                chosen.append(fid)
            else:
                skipped[fid] = "no_table_risk"
    else:
        chosen = [fid for fid, item in sorted(items.items()) if item.eligible]
    if len(chosen) > MAX_FILES:
        raise ReprocessError("too_many_files")
    selected: list[str] = []
    pending: list[tuple[str, int, str]] = []
    with connection.cursor() as cur:
        for fid in chosen:
            cur.execute(
                "SELECT message_ts FROM image_status_notice "
                "WHERE workspace=%s AND channel_id=%s AND file_id=%s "
                "ORDER BY updated_at DESC LIMIT 1",
                (workspace, channel_id, fid),
            )
            notice = cur.fetchone()
            if not notice:
                skipped[fid] = "no_status_notice"
                continue
            cur.execute(
                "SELECT generation, job_id FROM image_description_retry "
                "WHERE workspace=%s AND channel_id=%s AND file_id=%s",
                (workspace, channel_id, fid),
            )
            rows = cur.fetchall()
            if any(not str(r.get("job_id") or "") for r in rows):
                skipped[fid] = "already_pending"
                continue
            generation = max((int(r["generation"]) for r in rows), default=0) + 1
            if generation > MAX_GENERATION:
                skipped[fid] = "limit_reached"
                continue
            selected.append(fid)
            pending.append((fid, generation, str(notice["message_ts"])))
    daily, used = _calls_today(connection, workspace)
    plan = RequestPlan(
        workspace=workspace,
        channel_id=channel_id,
        applied=False,
        selected=tuple(selected),
        skipped=skipped,
        daily_calls=daily,
        calls_today=used,
    )
    if not apply or not selected:
        return plan
    if plan.remaining_calls is None:
        raise ReprocessError("daily_calls_unconfigured")
    if len(selected) > plan.remaining_calls:
        raise ReprocessError("daily_calls_insufficient")
    with connection.transaction(), connection.cursor() as cur:
        for fid, generation, message_ts in pending:
            cur.execute(
                """INSERT INTO image_description_retry
                (workspace, channel_id, file_id, generation, message_ts, source, requested_by)
                VALUES (%s, %s, %s, %s, %s, 'console', %s)""",
                (workspace, channel_id, fid, generation, message_ts, actor),
            )
    return RequestPlan(
        workspace=workspace,
        channel_id=channel_id,
        applied=True,
        selected=plan.selected,
        skipped=skipped,
        daily_calls=daily,
        calls_today=used,
    )


def _connect():
    import psycopg

    from ..console.vision_dsn import resolve_vision_database_url

    return psycopg.connect(
        resolve_vision_database_url(), autocommit=True, row_factory=psycopg.rows.dict_row
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tybot.archive.image_table_reprocess",
        description="표가 섞였을 수 있는 옛 이미지 전사 미리보기·재처리 요청(본문 없음)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    pv = sub.add_parser("preview", help="읽기 전용 미리보기")
    pv.add_argument("--workspace", required=True)
    pv.add_argument("--channel", default="")
    rq = sub.add_parser("request", help="재처리 요청(기본 dry-run)")
    rq.add_argument("--workspace", required=True)
    rq.add_argument("--channel", required=True)
    rq.add_argument("--file", action="append", default=[])
    rq.add_argument("--apply", action="store_true")
    rq.add_argument("--actor", default="")
    args = parser.parse_args(argv)
    try:
        with _connect() as conn:
            if args.command == "preview":
                items = preview(conn, args.workspace, channel_id=args.channel)
                out = {"summary": summary(items), "items": [i.to_json() for i in items]}
            else:
                plan = request(
                    conn,
                    args.workspace,
                    args.channel,
                    file_ids=args.file,
                    actor=args.actor,
                    apply=args.apply,
                )
                out = plan.to_json()
                if plan.applied:
                    from ..console import audit_store

                    audit_store.record(
                        actor=args.actor,
                        category="image-description",
                        action="image_table_reprocess_request",
                        target_type="channel",
                        target_id=args.channel,
                        workspace=args.workspace,
                        metadata={"files": len(plan.selected), "source": "cli"},
                    )
    except ReprocessError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


__all__ = [
    "MAX_FILES",
    "PreviewItem",
    "ReprocessError",
    "RequestPlan",
    "main",
    "preview",
    "request",
    "summary",
]


if __name__ == "__main__":
    sys.exit(main())
