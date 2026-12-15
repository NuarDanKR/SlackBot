"""파일 복구본의 **최신성 기록** — 메시지 좌표 없는 첨부를 영구 근거로 두지 않는다(B-113).

## 왜 따로 두나

메시지에 붙어 들어온 첨부는 그 메시지의 수정·삭제가 원문 raw·revision 표에 남고,
`attachment_reader.iter_evidence` 가 그 좌표(`message_ts`)로 첨부를 근거에서 뺀다.

채널 **파일 탭**에서 복구한 파일(`file_recovery.recover`)에는 그 좌표가 없다. 그대로 두면
사람이 파일을 지우거나 채널 공유를 거둬도 봇은 그 파일을 계속 「최신 근거」 로 쓴다.

## 무엇을 기록하나

복구 영수증이 있는 파일마다 derived 기록 하나(`<채널>/file-inventory/freshness/<F>.json`).

- `state` — `present`(이 채널 파일 목록에서 마지막으로 확인됨) · `gone`(끝까지 읽은 목록에서
  사라짐 = 삭제 또는 이 채널 공유 철회)
- `checked_at` — 마지막 확인 시각(UTC ISO). 오래되면 「확인 안 됨」 으로 근거에서 내린다
- `created` — 파일이 올라온 시각(epoch 초). 기간 소급이 「그 기간 목록에 없었다」 로 판정할
  수 있는지 가리는 데 쓴다. 모르면 기간 소급은 사라졌다고 판정하지 않는다
- `share_ts` — 이 채널 공유 메시지 ts 가 **정확히 하나**일 때만. 둘 이상·없음은 빈 값

원문 raw MD·원본 metadata 는 고치지 않는다 — 이 기록과 복구 영수증만 derived 다.

## 읽는 쪽 규칙(`gate`)

복구 영수증(`file-inventory/<F>.json`)이 있는 정본만 본다. 메시지로 들어온 첨부는 영수증이
없으므로 이 규칙을 지나지 않는다 — 그쪽은 메시지 좌표로 이미 걸러진다.

| 기록 | 판정 |
|---|---|
| `gone` | **근거 아님**(`file_unshared_or_deleted`) — 확인된 삭제·공유 철회뿐이다 |
| 없음·깨짐 | 근거(QA 에 `freshness_unverified` 「주의」) |
| `present` 이고 확인이 정책 일수(`file_freshness_days`, 기본 30)보다 오래됨 | 근거(같은 「주의」) |
| `present` 이고 최근 | 근거 |

**확인 못 한 것을 지운 것으로 다루지 않는다**(2026-12-15 사용자 지시). 과거 자료를 쉽게 찾는
것이 Slack 을 쓰는 이유다 — 배포 직후 기록이 없는 옛 복구본이 근거에서 빠지면 안 된다.
확인은 Archiver 가 매일 밤 파일 목록만 읽어 따라잡는다(`file_recheck`). 「오래됨」 은 그 자동
재확인이 실패하고 있다는 신호일 뿐이다.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA = "tybot.file-freshness.v1"
PRESENT = "present"
GONE = "gone"
STATES = frozenset({PRESENT, GONE})

#: 읽는 쪽이 근거에서 뺀 이유(고정 낱말). `attachment_reader.REJECT_*` 와 같은 자리에서 센다.
REJECT_GONE = "file_unshared_or_deleted"
REJECT_UNVERIFIED = "file_freshness_unverified"

#: 확인이 정책 일수보다 오래되면 「주의」(근거에서 빼지 않는다). 일수는 DB 정책이 정본이다
#: (`file_recheck_policy`, 기본 30일).
_FILE_ID = re.compile(r"F[A-Z0-9]+")


def max_age(workspace: str = "") -> timedelta:
    from .file_recheck_policy import current

    return timedelta(days=current(workspace).freshness_days)


def inventory_dir(base: Path) -> Path:
    return Path(base) / "file-inventory"


def receipt_path(base: Path, file_id: str) -> Path:
    return inventory_dir(base) / f"{file_id}.json"


def record_path(base: Path, file_id: str) -> Path:
    return inventory_dir(base) / "freshness" / f"{file_id}.json"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def channel_share_ts(raw: dict, channel_id: str) -> list[str]:
    """파일 정보의 공유 기록에서 **이 채널** 공유 메시지 ts 들(중복 없이, 정렬).

    `shares.public|private.<채널>[].ts` 만 본다. 다른 채널 공유는 세지 않는다 — Slack ts 는
    채널을 가로질러 같은 값이 나올 수 있다.
    """
    out: set[str] = set()
    shares = raw.get("shares") if isinstance(raw, dict) else None
    if not isinstance(shares, dict):
        return []
    for visibility in ("public", "private"):
        entries = (shares.get(visibility) or {}).get(channel_id) or []
        for entry in entries if isinstance(entries, list) else ():
            ts = str((entry or {}).get("ts") or "") if isinstance(entry, dict) else ""
            if re.fullmatch(r"\d{9,}\.\d{6}", ts):
                out.add(ts)
    return sorted(out)


def unique_share_ts(raw: dict, channel_id: str) -> str:
    """이 채널 공유 메시지 ts 가 **정확히 하나**일 때만 그 값. 아니면 빈 문자열."""
    found = channel_share_ts(raw, channel_id)
    return found[0] if len(found) == 1 else ""


def read(base: Path, file_id: str) -> dict | None:
    if not _FILE_ID.fullmatch(str(file_id or "")):
        return None
    path = record_path(base, file_id)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("schema") != SCHEMA
        or value.get("file_id") != file_id
        or value.get("state") not in STATES
    ):
        return None
    return value


def write(
    base: Path,
    file_id: str,
    channel_id: str,
    state: str,
    *,
    checked_at: str = "",
    created: int = 0,
    share_ts: str = "",
    source: str = "",
) -> dict:
    """기록을 새로 쓴다(원자적 교체). `created` 를 모르면(0) 이전 값을 지킨다."""
    if state not in STATES or not _FILE_ID.fullmatch(str(file_id or "")):
        raise ValueError("invalid freshness record")
    previous = read(base, file_id) or {}
    value = {
        "schema": SCHEMA,
        "file_id": file_id,
        "channel_id": channel_id,
        "state": state,
        "checked_at": checked_at or now_iso(),
        "created": int(created or previous.get("created") or 0),
        "share_ts": share_ts if state == PRESENT else "",
        "source": source,
    }
    if state == GONE:
        value["gone_at"] = previous.get("gone_at") or value["checked_at"]
    path = record_path(base, file_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)
    return value


def _parse(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def channel_base(source_path: Path | None) -> Path | None:
    """정본 경로(`<채널>/archive/attachments/<F>/<rev>.md`)에서 채널 디렉터리."""
    if source_path is None:
        return None
    parents = Path(source_path).parents
    if len(parents) < 4 or parents[1].name != "attachments" or parents[2].name != "archive":
        return None
    return parents[3]


def is_recovered(base: Path | None, file_id: str) -> bool:
    """파일 탭 복구 영수증이 있는가 — 메시지 좌표 없이 들어온 정본인가."""
    if base is None or not _FILE_ID.fullmatch(str(file_id or "")):
        return False
    return receipt_path(base, file_id).is_file()


def verdict(base: Path, file_id: str, *, now: datetime | None = None) -> str:
    """복구본 하나의 상태 — `gone` 이면 `REJECT_GONE`, 확인 없음·오래됨이면 `REJECT_UNVERIFIED`
    (「주의」 일 뿐 근거에서 빼는 사유가 아니다), 최근 확인이면 빈 문자열."""
    record = read(base, file_id)
    if record is None:
        return REJECT_UNVERIFIED
    if record["state"] == GONE:
        return REJECT_GONE
    checked = _parse(str(record.get("checked_at") or ""))
    workspace = Path(base).parent.name
    if checked is None or (now or datetime.now(UTC)) - checked > max_age(workspace):
        return REJECT_UNVERIFIED
    return ""


def status(doc, *, now: datetime | None = None) -> str:
    """첨부 정본(`AttachmentDoc`·`ArchiveDoc`)이 복구본이면 `verdict`, 아니면 빈 문자열."""
    base = channel_base(getattr(doc, "source_path", None) or getattr(doc, "path", None))
    file_id = str(getattr(doc, "file_id", "") or "")
    if not file_id and base is not None:
        file_id = Path(getattr(doc, "source_path", None) or doc.path).parent.name
    if not is_recovered(base, file_id):
        return ""
    return verdict(base, file_id, now=now)


def gate(doc, *, now: datetime | None = None) -> str:
    """근거에서 뺄 사유 — **확인된 삭제·공유 철회만**(`REJECT_GONE`). 확인 없음·오래됨은 빼지 않는다."""
    base = channel_base(getattr(doc, "source_path", None))
    file_id = str(getattr(doc, "file_id", "") or "")
    if not is_recovered(base, file_id):
        return ""
    record = read(base, file_id)
    return REJECT_GONE if record is not None and record["state"] == GONE else ""
