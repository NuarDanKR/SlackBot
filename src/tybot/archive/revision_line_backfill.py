"""예전 revision 에 **파일 줄 해시**를 채운다 (2026-12-01).

## 왜 필요한가

수집기는 수정된 메시지의 해시를 Slack 이 준 본문 그대로 남겼다(`body_sha256`).
파일에는 가공한 줄이 들어간다 — 줄바꿈은 공백으로 접히고, 민감정보는 가려진다.
reader 는 파일 줄을 그 해시와 맞춰 보는데, 여러 줄이거나 가린 값이 있으면
**절대 맞지 않는다.** 그래서 고친 문장이 문서를 읽을 때마다 근거에서 빠졌고
로그에는 「revision 본문이 원문과 맞지 않는다」 만 남았다.

새로 들어오는 수정은 수집기가 파일 줄 해시를 함께 남긴다(`revision_store.record_line`).
이 모듈은 그 전에 쌓인 행을 위한 것이다.

## 무엇을 채우나

reader 가 **지금 감추는** 좌표 중, 최신 revision 이 `change` 이고 그 revision 이
기록한 파일(`doc_path`)에 `[수정 후]` 줄이 있는 것만. 그 파일의 **마지막**
`[수정 후]` 줄을 최신 revision 의 본문으로 본다 — 수집기는 파일에 쓴 뒤에만
revision 을 남기므로 그 줄이 가장 나중에 쓴 것이다.

채우지 않는 것은 `unresolved` 로 센다. 사람이 이유를 볼 수 있어야 한다.

## 안전

- `archive_message_revision` 은 **고치지 않는다**(append-only). 옆 표에 INSERT 만 한다
- 원문 MD 는 읽기만 한다
- 본문은 어디에도 남기지 않는다. 결과에는 좌표와 개수만 든다
- 먼저 센다(`scan`). 쓰는 것(`apply`)은 따로 부른다
- **DM 은 기본으로 보지 않는다.** DM 은 본인만의 기록이고 exec·root 도 예외가
  아니다(DM 작업공간 결정, 2026-09-18). 콘솔은 DM 을 열지 않는다. 서버 CLI 가
  `--include-dm` 을 줄 때만 세고 채우며, 그때도 DM 좌표는 결과 표본에 넣지 않는다
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import revision_reader
from .revision_store import body_digest, record_line

#: 사람이 이유를 볼 수 있게 한 단어로 적는다.
REASON_NO_RECORD = "no_record"  # 표시줄은 있는데 DB 기록이 없다
REASON_NOT_CHANGE = "latest_not_change"  # 최신이 create 인데 표시줄이 섞였다
REASON_LINE_MISSING = "line_missing"  # 기록된 파일에 [수정 후] 줄이 없다


@dataclass(frozen=True)
class Fix:
    channel_id: str
    message_ts: str
    revision_no: int
    line_sha256: str
    #: DM 좌표. 채우기는 하지만 사람에게 보이는 표본에는 넣지 않는다.
    dm: bool = False


@dataclass
class Plan:
    workspace: str
    channel_id: str = ""
    #: reader 가 감추던 좌표 수(삭제·redact 제외).
    mismatched: int = 0
    fixes: list[Fix] = field(default_factory=list)
    unresolved: list[tuple[str, str, str]] = field(default_factory=list)

    def summary(self, *, sample: int = 10) -> dict:
        reasons: dict[str, int] = {}
        for _, _, reason in self.unresolved:
            reasons[reason] = reasons.get(reason, 0) + 1
        return {
            "workspace": self.workspace,
            "channelId": self.channel_id,
            "mismatched": self.mismatched,
            "fixable": len(self.fixes),
            "unresolved": len(self.unresolved),
            "unresolvedReasons": reasons,
            "dmFixable": sum(1 for fix in self.fixes if fix.dm),
            "samples": [
                {"channelId": fix.channel_id, "messageTs": fix.message_ts}
                for fix in [fix for fix in self.fixes if not fix.dm][:sample]
            ],
        }


@dataclass(frozen=True)
class _Latest:
    revision_no: int
    kind: str
    body_sha256: str
    line_sha256: str
    doc_path: str

    def as_reader(self) -> revision_reader.LatestRevision:
        return revision_reader.LatestRevision(self.kind, self.body_sha256, self.line_sha256)


def _rel(path, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except (TypeError, ValueError):
        return ""


def scan(
    store, *, workspace: str, channel_id: str = "", fetch=None, include_dm: bool = False
) -> Plan:
    """채울 것을 센다. **아무것도 쓰지 않는다.**

    `include_dm` 은 서버 CLI 만 준다. 콘솔은 DM 을 열지 않는다(모듈 설명 참고).

    `fetch(workspace, coordinates)` 는 `{(channel_id, message_ts): _Latest}` 를
    돌려준다. 테스트가 갈아 끼운다.
    """
    plan = Plan(workspace=workspace, channel_id=channel_id)
    fetch = fetch or fetch_latest
    root = Path(store.root)
    seen: set[tuple[str, str]] = set()
    for doc in store.audit_docs(dm_scope="*" if include_dm else ""):
        if str(doc.workspace or "") != workspace:
            continue
        is_dm = bool(getattr(doc, "dm_user", None))
        if is_dm and not include_dm:
            # 저장소가 DM 을 섞어 주더라도 여기서 한 번 더 막는다.
            continue
        doc_channel = str(doc.channel_id or "")
        if channel_id and doc_channel != channel_id:
            continue
        groups: dict[str, list] = {}
        for line in doc.raw_lines:
            ts = str(getattr(line, "message_ts", "") or "")
            if ts:
                groups.setdefault(ts, []).append(line)
        marked = {
            ts: members
            for ts, members in groups.items()
            if (doc_channel, ts) not in seen
            and any(revision_reader.strip_marker(str(m.text or ""))[0] for m in members)
        }
        if not marked:
            continue
        latest = fetch(workspace, [(doc_channel, ts) for ts in marked])
        for ts, members in marked.items():
            seen.add((doc_channel, ts))
            _plan_one(
                plan, root, doc_channel, ts, members, latest.get((doc_channel, ts)), dm=is_dm
            )
    return plan


def _plan_one(
    plan: Plan, root: Path, channel_id: str, ts: str, members, latest, *, dm: bool = False
) -> None:
    if latest is None:
        plan.mismatched += 1
        plan.unresolved.append((channel_id, ts, REASON_NO_RECORD))
        return
    if latest.kind in ("delete", "redact"):
        return
    # reader 와 **같은 함수**로 판정한다. 여기서 따로 정하면 둘이 갈린다.
    visible = revision_reader.visible_lines(
        members,
        workspace=plan.workspace,
        channel_id=channel_id,
        lookup=lambda *_: latest.as_reader(),
    )
    if visible:
        return
    plan.mismatched += 1
    if latest.kind != "change":
        plan.unresolved.append((channel_id, ts, REASON_NOT_CHANGE))
        return
    current = [
        line
        for line in members
        if revision_reader.strip_marker(str(line.text or ""))[0] == revision_reader.CURRENT_MARKER
        and _rel(line.source_path, root) == latest.doc_path
    ]
    if not current:
        plan.unresolved.append((channel_id, ts, REASON_LINE_MISSING))
        return
    last = max(current, key=lambda line: int(line.lineno))
    body = revision_reader.strip_marker(str(last.text or ""))[1]
    digest = body_digest(body)
    if not digest:
        plan.unresolved.append((channel_id, ts, REASON_LINE_MISSING))
        return
    plan.fixes.append(Fix(channel_id, ts, latest.revision_no, digest, dm=dm))


def fetch_latest(workspace: str, coordinates) -> dict:
    """좌표별 최신 revision 과 파일 줄 해시. 줄 표가 없으면 **거절**한다.

    표 없이 세면 채울 곳이 없는 계획이 나온다 — 스키마부터 적용해야 한다.
    """
    from ..console.workspace_store import _connect

    wanted = sorted({ts for _, ts in coordinates if ts})
    if not wanted:
        return {}
    with _connect() as conn, conn.cursor() as cur:
        if not revision_reader._has_line_table(cur):
            raise LineTableMissing()
        cur.execute(
            """
            SELECT DISTINCT ON (r.channel_id, r.message_ts)
                   r.channel_id, r.message_ts, r.revision_no, r.kind,
                   r.body_sha256, r.doc_path, l.line_sha256
              FROM archive_message_revision r
              LEFT JOIN archive_message_revision_line l
                ON l.workspace = r.workspace AND l.channel_id = r.channel_id
               AND l.message_ts = r.message_ts AND l.revision_no = r.revision_no
             WHERE r.workspace = %s AND r.message_ts = ANY(%s)
             ORDER BY r.channel_id, r.message_ts, r.revision_no DESC
            """,
            (workspace, wanted),
        )
        rows = cur.fetchall()
    return {
        (str(row["channel_id"]), str(row["message_ts"])): _Latest(
            int(row["revision_no"]),
            str(row["kind"]),
            str(row["body_sha256"] or ""),
            str(row["line_sha256"] or ""),
            str(row["doc_path"] or ""),
        )
        for row in rows
    }


class LineTableMissing(RuntimeError):
    def __init__(self) -> None:
        super().__init__("archive_message_revision_line 표가 없습니다. 스키마를 먼저 적용하세요.")


def apply(plan: Plan, *, actor: str, connect=None) -> int:
    """계획대로 INSERT 한다. 이미 있으면 그대로 둔다. 새로 남긴 수를 돌려준다."""
    if not plan.fixes:
        return 0
    if connect is None:
        from ..console.workspace_store import _connect as connect
    written = 0
    with connect() as conn, conn.cursor() as cur:
        if not revision_reader._has_line_table(cur):
            raise LineTableMissing()
        for fix in plan.fixes:
            if record_line(
                cur,
                workspace=plan.workspace,
                channel_id=fix.channel_id,
                message_ts=fix.message_ts,
                revision_no=fix.revision_no,
                line_sha256=fix.line_sha256,
                source="backfill",
                recorded_by=actor,
            ):
                written += 1
    return written


__all__ = [
    "REASON_LINE_MISSING",
    "REASON_NOT_CHANGE",
    "REASON_NO_RECORD",
    "Fix",
    "LineTableMissing",
    "Plan",
    "apply",
    "fetch_latest",
    "scan",
]
