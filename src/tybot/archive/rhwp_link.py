"""rhwp 변환 PDF 와 위임 HWP 원본의 관계 — **확정될 때만** 잇는다(B-111 2단계).

## 무엇을 잇나

사람이 `보고서.hwp` 를 올리면 TYBot 은 직접 변환하지 않고 `[첨부:변환앱위임]` 으로 원본만
보관한다. 승인된 rhwp Slack 앱이 같은 채널에 `보고서.pdf` 를 올리고, Archiver 는 그 PDF
**파일만** 받는다(`converter_bots.converted_document_message`). 근거는 PDF 의 변환본이다.

사람은 그 문서를 자기가 올린 이름(「보고서.hwp 내용」)으로 묻는다. 그 질문이 PDF 정본을
찾으려면 둘의 관계를 알아야 하는데, Slack 은 PDF 에 원본 HWP 의 좌표를 주지 않는다.

## 그래서 좁게 잇는다

다음이 **전부** 맞을 때만 「연결됨」 이다. 하나라도 어긋나면 잇지 않는다.

1. PDF 가 **승인된 rhwp 앱**에서 왔다 — 수집 입구가 DB 변환 정책(`conversion_policy`)
   으로 App ID 를 확인해 staging metadata 에 `converter_origin.approved` 를 남긴 것만.
   앱 이름·사용자 이름은 보지 않는다. 사람이 올린 PDF 는 이름이 같아도 변환본이 아니다
2. 같은 워크스페이스·같은 채널
3. 이름 줄기가 같다 — `conversion_recheck._stem` 과 **같은 정규화**(확장자·대소문자·NFC)
4. 시간 관계 — PDF 는 HWP 뒤(시계 오차 `CLOCK_SKEW` 허용)이고 `LINK_WINDOW` 안이며, 그
   사이에 같은 줄기의 다른 rhwp PDF 가 없다(그 PDF 가 그 HWP 의 응답이다)
5. 위 조건을 만족하는 HWP 후보가 **정확히 하나**다. 없으면 `unmatched`, 둘 이상이면
   `ambiguous` — 임의로 고르지 않는다

삭제된 메시지에 붙은 HWP·PDF 는 후보가 아니다(`removed`).

## 근거·권한과의 관계

이 관계는 **별칭**만 연다 — 「보고서.hwp」 로 물었을 때 연결된 `보고서.pdf` 정본을 고를 수
있게. 근거로 쓰는 것은 여전히 PDF 정본이고, 그 정본은 요청자의 현재 권한·최신 revision·
삭제·변환 상태 거르기를 그대로 지난다(`attachment_reader.iter_evidence`). HWP 원본 자체는
근거가 아니다.

관계는 staging metadata 만 읽어 **매번 같은 규칙으로 다시 계산한다.** 수집 입구가 남기는
`converter_link` 는 그 시점의 기록(감사용)이고, 답변은 그 기록을 믿지 않는다 — 뒤에 같은
이름의 HWP 가 올라오거나 메시지가 지워지면 관계가 바뀌기 때문이다. 원문 raw MD 는 건드리지
않는다.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

from ..conversion_policy import RHWP_GRACE_RANGE, STATE_DB
from ..conversion_recheck import _parse_time
from ..conversion_recheck import _stem as stem
from .converter_bots import CONVERTED_TYPES, DELEGATED_CODE, DELEGATED_TYPES, POLICY_UNKNOWN_CODE

#: 관계 판정 방식과 판. 규칙을 바꾸면 판을 올린다 — 기록된 관계가 어느 규칙에서 나왔는지
#: 되짚을 수 있어야 한다.
METHOD = "same_channel_stem_v1"
REVISION = 1

#: PDF 가 HWP 를 따라올 수 있는 가장 긴 시간. 변환 정책이 「기다린다」 고 말할 수 있는
#: 가장 긴 값(`rhwp_grace_hours` 상한)과 같다 — 정책이 아직 기다리는 중이라고 하는 PDF 를
#: 여기서 「관계 없음」 으로 자르면 두 판정이 엇갈린다.
LINK_WINDOW = timedelta(hours=RHWP_GRACE_RANGE[1])
#: Slack 메시지 시각과 staging 시각이 섞일 때의 오차. PDF 가 이만큼 먼저 찍혀도 HWP 뒤로 본다.
CLOCK_SKEW = timedelta(minutes=2)

LINKED = "linked"
#: PDF 쪽: 같은 줄기의 위임 HWP 가 없다.
UNMATCHED = "unmatched"
#: 양쪽: 후보가 둘 이상이다.
AMBIGUOUS = "ambiguous"
#: HWP 쪽: 아직 rhwp PDF 가 없다.
WAITING = "waiting"

#: 위임 원본으로 보는 사유 코드. 정책을 몰라 미룬 것도 rhwp 를 기다리는 원본이다.
DELEGATED_CODES = frozenset({DELEGATED_CODE, POLICY_UNKNOWN_CODE})

#: staging metadata 의 provenance 칸 이름. `files.stage_attachments` 가 쓴다.
ORIGIN_KEY = "converter_origin"
LINK_KEY = "converter_link"


def _suffix(name: str) -> str:
    return PurePosixPath(str(name or "")).suffix.lstrip(".").lower()


def filetype_of(item) -> str:
    """확장자 우선(Slack `filetype` 은 `binary` 로 오기도 한다)."""
    return _suffix(getattr(item, "name", "")) or str(getattr(item, "filetype", "") or "").lower()


def is_delegated(item) -> bool:
    """rhwp 에 변환을 넘긴 HWP/HWPX 원본."""
    return (
        filetype_of(item) in DELEGATED_TYPES
        and str(getattr(item, "error_code", "") or "") in DELEGATED_CODES
    )


def is_rhwp_pdf(item) -> bool:
    """승인된 rhwp 앱이 올린 PDF 라는 provenance 가 있는가. **이름으로 추측하지 않는다.**"""
    return (
        filetype_of(item) in CONVERTED_TYPES
        and getattr(item, "converter_approved", False) is True
        and bool(str(getattr(item, "converter_app_id", "") or ""))
    )


def moment(item) -> datetime | None:
    """비교에 쓰는 시각. Slack 메시지 시각이 먼저, 없으면 staging 시각. 모르면 None."""
    ts = str(getattr(item, "message_ts", "") or "")
    if ts:
        try:
            return datetime.fromtimestamp(float(ts), tz=UTC)
        except (OverflowError, ValueError):
            pass
    return _parse_time(str(getattr(item, "staged_at", "") or ""))


def _key(item) -> tuple[str, str, str]:
    return (
        str(getattr(item, "workspace", "") or ""),
        str(getattr(item, "channel_id", "") or ""),
        str(getattr(item, "file_id", "") or ""),
    )


def _removed(item, removed) -> bool:
    ts = str(getattr(item, "message_ts", "") or "")
    return (
        bool(ts)
        and (
            str(getattr(item, "workspace", "") or ""),
            str(getattr(item, "channel_id", "") or ""),
            ts,
        )
        in removed
    )


@dataclass(frozen=True)
class Link:
    """한 파일의 관계 판정. 좌표만 든다 — 본문은 없다."""

    state: str
    #: 연결된 상대(연결됨일 때만). PDF 쪽이면 HWP, HWP 쪽이면 PDF.
    other: object | None = None
    candidates: int = 0


@dataclass
class Relations:
    """보이는 staging 항목 전체의 관계. 키는 `(workspace, channel_id, file_id)`."""

    by_pdf: dict[tuple[str, str, str], Link] = field(default_factory=dict)
    by_hwp: dict[tuple[str, str, str], Link] = field(default_factory=dict)
    #: 관계 판정에 든 위임 원본(삭제 제외). 같은 이름의 **최신** 원본을 고를 때 쓴다.
    hwps: list = field(default_factory=list)

    def of_pdf(self, item) -> Link | None:
        return self.by_pdf.get(_key(item))

    def of_hwp(self, item) -> Link | None:
        return self.by_hwp.get(_key(item))

    def newest_hwp(self, item) -> bool:
        """같은 채널·같은 이름의 위임 원본 중 가장 최근 것인가.

        사람이 같은 이름으로 다시 올렸으면 새 판이다. 새 판의 PDF 가 아직 없을 때 옛 판의
        PDF 를 그 이름의 본문으로 내면 낡은 내용을 조용히 답한다 — 그래서 별칭은 최신
        원본에 연결된 PDF 만 연다(`source_names`). 시각을 모르면 최신으로 보지 않는다.
        """
        at = moment(item)
        if at is None:
            return False
        name = _name_key(item)
        return not any(
            other is not item
            and _name_key(other) == name
            and (seen := moment(other)) is not None
            and seen > at
            for other in self.hwps
        )

    def source_names(self) -> dict[tuple[str, str, str], str]:
        """연결이 확정된 rhwp PDF → 원본 HWP 이름. 별칭은 이것만 쓴다.

        같은 이름의 원본이 다시 올라왔다면 **최신 원본에 연결된 PDF 만** 남는다.
        """
        return {
            key: str(getattr(link.other, "name", "") or "")
            for key, link in self.by_pdf.items()
            if link.state == LINKED and link.other is not None and self.newest_hwp(link.other)
        }


def _name_key(item) -> tuple[str, str, str, str]:
    name = str(getattr(item, "name", "") or "")
    return (
        str(getattr(item, "workspace", "") or ""),
        str(getattr(item, "channel_id", "") or ""),
        stem(name),
        _suffix(name),
    )


def is_removed(item, removed) -> bool:
    """삭제된 메시지에 붙은 항목인가(`removed` = {(workspace, channel_id, message_ts)})."""
    return _removed(item, removed)


def _hwp_candidates(pdf, hwps, pdfs) -> list:
    at = moment(pdf)
    if at is None:
        return []
    out = []
    for hwp in hwps:
        start = moment(hwp)
        if start is None or at < start - CLOCK_SKEW or at - start > LINK_WINDOW:
            continue
        # 그 사이에 다른 rhwp PDF 가 있으면 이 HWP 의 응답은 그 PDF 다.
        answered = any(
            other is not pdf
            and (seen := moment(other)) is not None
            and start - CLOCK_SKEW <= seen < at
            for other in pdfs
        )
        if not answered:
            out.append(hwp)
    return out


def resolve(items: Iterable, *, removed=frozenset()) -> Relations:
    """staging 항목들에서 rhwp PDF ↔ 위임 HWP 관계를 판정한다.

    `items` 는 `attachment_review.Attachment` 모양(또는 같은 속성을 가진 것)이다.
    `removed` 는 삭제된 메시지 좌표 `{(workspace, channel_id, message_ts)}`.
    """
    groups: dict[tuple[str, str, str], tuple[list, list]] = {}
    for item in items or ():
        if _removed(item, removed):
            continue
        if is_delegated(item):
            side = 0
        elif is_rhwp_pdf(item):
            side = 1
        else:
            continue
        key = (
            str(getattr(item, "workspace", "") or ""),
            str(getattr(item, "channel_id", "") or ""),
            stem(str(getattr(item, "name", "") or "")),
        )
        if not key[2]:
            continue
        groups.setdefault(key, ([], []))[side].append(item)

    out = Relations()
    for hwps, pdfs in groups.values():
        out.hwps.extend(hwps)
        claimed: dict[tuple[str, str, str], list] = {}
        contested: set[tuple[str, str, str]] = set()
        for pdf in pdfs:
            candidates = _hwp_candidates(pdf, hwps, pdfs)
            if len(candidates) == 1:
                out.by_pdf[_key(pdf)] = Link(LINKED, candidates[0], 1)
                claimed.setdefault(_key(candidates[0]), []).append(pdf)
            elif candidates:
                out.by_pdf[_key(pdf)] = Link(AMBIGUOUS, None, len(candidates))
                contested.update(_key(c) for c in candidates)
            else:
                out.by_pdf[_key(pdf)] = Link(UNMATCHED, None, 0)
        for hwp in hwps:
            mine = claimed.get(_key(hwp), [])
            if len(mine) == 1 and _key(hwp) not in contested:
                out.by_hwp[_key(hwp)] = Link(LINKED, mine[0], 1)
            elif mine or _key(hwp) in contested:
                out.by_hwp[_key(hwp)] = Link(AMBIGUOUS, None, len(mine) or 2)
                for pdf in mine:
                    # 한 HWP 를 두 PDF 가 가리키면 어느 쪽도 확정이 아니다.
                    if len(mine) > 1:
                        out.by_pdf[_key(pdf)] = Link(AMBIGUOUS, None, len(mine))
            else:
                out.by_hwp[_key(hwp)] = Link(WAITING, None, 0)
    return out


def link_record(link: Link | None) -> dict:
    """staging metadata 에 남기는 관계 기록. 좌표·이름·판정 방식뿐이다."""
    record = {
        "method": METHOD,
        "revision": REVISION,
        "state": link.state if link is not None else UNMATCHED,
        "candidates": link.candidates if link is not None else 0,
    }
    other = link.other if link is not None else None
    if link is not None and link.state == LINKED and other is not None:
        record["source_file_id"] = str(getattr(other, "file_id", "") or "")
        record["source_name"] = str(getattr(other, "name", "") or "")
    return record


def staged_siblings(staging_dir, workspace: str, channel_id: str, *, exclude: str = "") -> list:
    """한 채널 staging 의 항목들(`attachment_review.Attachment`). 수집 입구의 관계 기록용."""
    from pathlib import Path

    from .. import attachment_review

    base = Path(staging_dir)
    if not base.is_dir():
        return []
    out = []
    for meta_path in sorted(base.glob("*/metadata.json")):
        if meta_path.parent.name == exclude:
            continue
        meta = attachment_review._read_meta(meta_path)
        if isinstance(meta, dict):
            out.append(attachment_review._from_meta(meta, meta_path, workspace, channel_id))
    return out


def visible(staged, scopes) -> list:
    """보이는 채널(`scopes` = {(workspace, channel_id)})의 항목만. 권한 밖은 관계에도 안 든다."""
    return [
        item
        for item in staged or ()
        if (str(getattr(item, "workspace", "") or ""), str(getattr(item, "channel_id", "") or ""))
        in scopes
    ]


def origin_record(app_id: str, *, policy, workspace: str, channel_id: str, now: str) -> dict:
    """수집 입구가 본 변환 앱 provenance. **DB 정책에서 승인된 App ID 만** `approved` 다.

    옛 설정(`legacy`)에서 읽은 앱 ID 는 PDF 수집은 허용해도(전환 기간) 변환본 관계의
    근거로는 쓰지 않는다 — 정본이 DB 로 옮겨 간 뒤의 신뢰는 DB 에서만 나온다.
    """
    app = str(app_id or "").strip().upper()
    approved = bool(app) and policy.state == STATE_DB and app in policy.app_ids
    return {
        "schema": 1,
        "app_id": app,
        "approved": approved,
        "policy_state": policy.state,
        "policy_revision": policy.revision,
        "workspace": workspace,
        "channel_id": channel_id,
        "verified_at": now,
    }


#: 과거 PDF 의 provenance 를 나중에 확인한 방식. metadata 에 처음부터 남긴 것과 구별한다.
LEGACY_METHOD = "legacy_reconcile_v1"


def reconcile_legacy(
    archive_dir, *, lookup_app_id, policy=None, apply: bool = False, now: str = ""
) -> dict:
    """provenance 없이 들어온 **과거** PDF 중 rhwp 변환본을 derived 사이드카로 확인한다.

    원문 raw 와 staging metadata 는 고치지 않는다. 확인된 것만 그 PDF staging 폴더에
    `converter_origin.json`(`attachment_review.CONVERTER_ORIGIN_SIDECAR`)을 쓴다.

    셋이 **전부** 맞아야 쓴다.

    1. 같은 채널·같은 이름 줄기의 위임 HWP 가 **정확히 하나**다(없거나 둘 이상이면 건드리지 않는다)
    2. `lookup_app_id(workspace, channel_id, message_ts)` 가 돌려준 그 메시지의 App ID 가
       **DB 변환 정책**에서 승인된 값이다 — 이름·발화자로 추측하지 않는다
    3. 그 PDF 에 메시지 좌표(`origin_message_ts`)가 있다(없으면 무엇을 확인할지 모른다)

    관계(어느 HWP 인가)는 여기서 정하지 않는다 — 사이드카는 provenance 만이고, 관계는
    `resolve` 가 시간 조건까지 다시 본다. `apply=False` 면 세기만 한다. 돌려주는 값은 숫자뿐이다.
    """
    from pathlib import Path

    from .. import attachment_review
    from ..conversion_policy import current

    policy = policy or current()
    counts = {
        "candidates": 0,
        "approved": 0,
        "written": 0,
        "skippedNoHwp": 0,
        "skippedAmbiguousHwp": 0,
        "skippedNoMessage": 0,
        "skippedNotApproved": 0,
        "skippedLookupFailed": 0,
        "policyState": policy.state,
    }
    if policy.state != STATE_DB:
        return counts
    staged = attachment_review.scan(archive_dir)
    hwps: dict[tuple[str, str, str], int] = {}
    for item in staged:
        if is_delegated(item):
            key = (item.workspace, item.channel_id, stem(item.name))
            hwps[key] = hwps.get(key, 0) + 1
    for item in staged:
        if filetype_of(item) not in CONVERTED_TYPES or item.converter_app_id:
            continue
        counts["candidates"] += 1
        found = hwps.get((item.workspace, item.channel_id, stem(item.name)), 0)
        if not found:
            counts["skippedNoHwp"] += 1
            continue
        if found > 1:
            counts["skippedAmbiguousHwp"] += 1
            continue
        if not item.message_ts:
            counts["skippedNoMessage"] += 1
            continue
        try:
            app = str(lookup_app_id(item.workspace, item.channel_id, item.message_ts) or "")
        except Exception:  # noqa: BLE001 - 한 건의 조회 실패가 나머지를 막지 않는다
            counts["skippedLookupFailed"] += 1
            continue
        app = app.strip().upper()
        if not app or app not in policy.app_ids:
            counts["skippedNotApproved"] += 1
            continue
        counts["approved"] += 1
        if not apply:
            continue
        record = origin_record(
            app,
            policy=policy,
            workspace=item.workspace,
            channel_id=item.channel_id,
            now=now or datetime.now(UTC).isoformat(timespec="seconds"),
        )
        record.update(method=LEGACY_METHOD, slack_file_id=item.file_id, file_name=item.name)
        sidecar = Path(item.meta_path).parent / attachment_review.CONVERTER_ORIGIN_SIDECAR
        tmp = sidecar.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(sidecar)
        counts["written"] += 1
    return counts


__all__ = [
    "AMBIGUOUS",
    "CLOCK_SKEW",
    "DELEGATED_CODES",
    "LEGACY_METHOD",
    "LINKED",
    "LINK_KEY",
    "LINK_WINDOW",
    "METHOD",
    "ORIGIN_KEY",
    "REVISION",
    "UNMATCHED",
    "WAITING",
    "Link",
    "Relations",
    "filetype_of",
    "is_delegated",
    "is_removed",
    "is_rhwp_pdf",
    "link_record",
    "moment",
    "origin_record",
    "reconcile_legacy",
    "resolve",
    "staged_siblings",
    "stem",
    "visible",
]
