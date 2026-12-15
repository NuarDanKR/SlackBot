"""매일 새벽 변환 재점검 — 「바뀐 것만」 다시 연다 (B-89).

## 무엇을 다시 여나

야간 배치(`drain_conversion_queue.py --nightly`)는 네 갈래를 본다.

1. **일시 실패** — 변환기 crash·timeout 처럼 `retryable` 로 남은 것. 전부터 하던 일이다
2. **판정이 바뀐 실패** — 그때는 「미지원」·「암호」·「손상」·「빈 출력」 이었지만
   그 판정을 내린 변환기가 지금과 다르다. 같은 변환기로 다시 돌리면 결과가 같으므로
   **변환기가 바뀐 것만** 연다
3. **구버전 성공** — 성공했지만 옛 변환기로 읽은 것. 새 판으로 나란히 다시 읽는다
4. **rhwp 위임 미완료** — HWP 를 변환 앱에 넘겼는데 그 PDF 가 아직 안 들어온 것.
   TYBot 이 직접 변환하지 않는다(위임 중에 변환하면 같은 문서가 두 벌의 근거가
   된다). **세어서 알리기만** 한다

## 다시 열지 않는 것

- `pii_refused` — 정책 제외다. 변환기가 바뀌어도 사람이 막은 것을 기계가 풀지 않는다
- `original_changed`·`original_missing` — 원본이 다르거나 없다. 다시 돌릴 대상이 없다
- 같은 변환기가 내린 영구 판정 — 몇 번을 돌려도 같다

이 모듈은 **판정만** 한다. 큐 쓰기·파일 읽기는 호출부(스크립트)가 하므로 DB 없이
시험할 수 있다.
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

from . import conversion_policy as _policy

#: 변환기가 바뀌어도 다시 열지 않는 코드. 정책 제외와 원본 문제다.
NEVER_REOPEN = frozenset({"pii_refused", "original_changed", "original_missing"})

#: 같은 변환기라면 결과가 같은 영구 판정. **변환기가 바뀌었을 때만** 연다.
VERDICT_CODES = frozenset({"unsupported", "encrypted", "corrupt", "empty_output"})

#: 판정이 바뀌어 다시 여는 작업의 사유 코드. 큐 정책상 재시도 가능 코드다.
CHANGED_CODE = "converter_changed"

#: rhwp 에 넘긴 뒤 PDF 가 들어오기를 기다리는 시간. 넘으면 「미완료」 로 센다.
#: 운영 값은 DB 정본(`conversion_policy`)에서 온다. 여기 있는 것은 기본값이다.
DEFAULT_RHWP_GRACE = timedelta(hours=_policy.DEFAULT_RHWP_GRACE_HOURS)

#: 한 밤에 「판정 변경」·「구버전」 으로 새로 올리는 작업 상한. 소급은 비용이 드는
#: 작업이고, 변환기 판을 올린 첫날 밤에 수천 건이 한꺼번에 몰리면 그 밤이 장애가 된다.
#: 남은 것은 다음 밤에 이어진다 — 큐 키에 변환기 판이 들어가 같은 일을 두 번 하지 않는다.
#: 운영 값은 DB 정본에서 온다(B-89 후속).
DEFAULT_RECHECK_LIMIT = _policy.DEFAULT_RECHECK_LIMIT

#: 마지막 야간 실행 결과. staging 밑에 두는 이유는 변환 서비스가 쓸 수 있는 곳이
#: staging·archive 둘뿐이기 때문이다(`tybot-convert-nightly.service` ReadWritePaths).
REPORT_NAME = "convert-nightly-last.json"
#: 야간 회차가 만든 **PDF 쪽 Vision 소급 계획**(B-80 경로로 넘길 좌표). 보내지 않는다.
VISION_HANDOFF_NAME = "vision-handoff-last.json"
#: Vision 넘김의 상태. 이 서비스는 **계획만** 만든다 — 호출·예약·비용은 B-80 소급
#: (`vision_pdf_backfill.py`, 정책 표 `archiver_vision_policy`·콘솔 승인)이 맡는다.
VISION_PLAN_ONLY = "plan_only"
VISION_PLAN_FAILED = "plan_failed"

#: 야간 큐 처리 결과 중 **실패로 세지 않는** 것. 제외·부분 변환은 고칠 실패가 아니다.
#: - `hwp_not_collected`: HWP/HWPX 는 수집 대상이 아니다(오너 결정 2026-12-14). rhwp PDF 가 근거다
#: - `partial_conversion`: 현재 변환기로 다시 읽었지만 일부 쪽만 읽혔다. 못 읽은 쪽은
#:   로컬 재변환이 아니라 B-80 Vision 소급 대상이다(`vision_handoff`)
NOT_FAILURES = frozenset({"hwp_not_collected", "partial_conversion"})


def recheck_limit(policy: _policy.ConversionPolicy) -> int:
    """정책의 한 밤 소급 상한. 0 은 「소급하지 않음」 이다.

    정책을 **모르면 0** 이다. 미리보기에서도 모르는 상한으로 소급 분량을 세면, 사람은
    그 숫자를 실제 계획으로 읽는다.
    """
    return policy.recheck_limit if policy.known else 0


def rhwp_grace(policy: _policy.ConversionPolicy) -> timedelta:
    return timedelta(hours=policy.rhwp_grace_hours)


def verdict_changed(
    *,
    status: str,
    error_code: str,
    recorded_version: str,
    current_version: str,
    convertible_now: bool,
) -> bool:
    """이 영구 판정을 지금 변환기로 다시 내려 볼 만한가.

    - 「미지원」 은 **지금 변환할 수 있으면** 연다. 그때 변환기가 이 형식을
      다루지 않았다는 뜻이고(또는 rhwp 위임이 꺼졌다), 지금은 다룬다
    - 나머지 판정은 **기록된 변환기 판이 지금과 다를 때만** 연다. 판이 기록되지
      않은 옛 metadata 는 열지 않는다 — 무엇이 바뀌었는지 모르는데 다시 돌리면
      「바뀐 것만」 이 아니라 「전부」 가 된다
    """
    code = (error_code or "").strip()
    if code in NEVER_REOPEN or status == "pii_refused":
        return False
    if status == "unsupported" or code == "unsupported":
        return convertible_now
    if code not in VERDICT_CODES:
        return False
    if not convertible_now:
        return False
    recorded = (recorded_version or "").strip()
    return bool(recorded) and recorded != current_version


def _stem(name: str) -> str:
    """파일 이름의 비교용 줄기. 확장자·대소문자·유니코드 정규화 차이를 지운다."""
    base = PurePosixPath(unicodedata.normalize("NFC", name or "").strip()).stem
    return base.casefold().strip()


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class PendingDelegation:
    """PDF 가 아직 안 들어온 rhwp 위임 원본. **좌표만** 담는다 — 파일 이름은 담지 않는다."""

    workspace: str
    channel_id: str
    file_id: str
    staged_at: str


def pending_delegations(items, *, now: datetime, grace: timedelta) -> list[PendingDelegation]:
    """rhwp 에 넘긴 HWP 중 같은 채널에 같은 이름의 PDF 가 아직 없는 것.

    **대조는 이름 줄기로 한다.** rhwp 는 `보고서.hwp` 를 `보고서.pdf` 로 올린다.
    원본과 PDF 를 잇는 좌표가 Slack 에 없어서 이것이 가진 가장 좁은 단서다. 그래서
    이 결과는 **알림**에만 쓰고 근거·권한 판정에는 쓰지 않는다. 이름을 바꿔 올린
    경우는 미완료로 보일 수 있다 — 놓치는 것보다 사람이 한 번 보는 쪽이 낫다.

    받은 지 `grace` 가 안 된 것은 세지 않는다. 앱이 변환하는 중이다.
    """
    pdf_stems: set[tuple[str, str, str]] = set()
    delegated = []
    for item in items:
        if getattr(item, "delegated", False):
            delegated.append(item)
        elif (item.filetype or "").lower() == "pdf":
            pdf_stems.add((item.workspace, item.channel_id, _stem(item.name)))
    out = []
    for item in delegated:
        staged = _parse_time(getattr(item, "staged_at", "") or "")
        if staged is not None and now - staged < grace:
            continue
        if (item.workspace, item.channel_id, _stem(item.name)) in pdf_stems:
            continue
        out.append(
            PendingDelegation(
                workspace=item.workspace,
                channel_id=item.channel_id,
                file_id=item.file_id,
                staged_at=getattr(item, "staged_at", "") or "",
            )
        )
    return out


@dataclass
class NightlyReport:
    """야간 한 회차의 운영 지표. 본문·파일 이름·사람 정보는 넣지 않는다."""

    started_at: str = ""
    finished_at: str = ""
    retry_candidates: int = 0
    retry_enqueued: int = 0
    changed_candidates: int = 0
    changed_enqueued: int = 0
    outdated_candidates: int = 0
    outdated_enqueued: int = 0
    recheck_limit: int = DEFAULT_RECHECK_LIMIT
    #: 이 회차가 본 변환 정책(`ConversionPolicy.to_json`). 출처·상태가 화면에 보인다.
    policy: dict = field(default_factory=dict)
    #: apply 를 거절한 사유. 비어 있으면 거절하지 않았다.
    blocked_reason: str = ""
    deferred_to_next_night: int = 0
    excluded_policy: int = 0
    original_missing: int = 0
    rhwp_delegated: int = 0
    rhwp_pending: int = 0
    rhwp_pending_files: list[dict] = field(default_factory=list)
    #: HWP/HWPX 수집 제외(오너 결정 2026-12-14) — 소급·재시도 대상에서 빠진 staging 기록 수.
    excluded_hwp: int = 0
    processed: int = 0
    succeeded: int = 0
    failed: int = 0
    #: 큐에서 잡았지만 HWP 제외로 닫은 작업(실패 아님).
    excluded_jobs: int = 0
    #: 다시 읽었지만 일부 쪽만 읽힌 작업(실패 아님) — Vision 소급 계획으로 넘긴다.
    partial: int = 0
    #: 실패 작업의 큐 코드별 수, 세부 원인(`external_convert.DETAIL_CODES`)별 수.
    failed_by_code: dict = field(default_factory=dict)
    failed_by_detail: dict = field(default_factory=dict)
    #: 부분 변환 PDF 의 B-80 Vision 소급 계획(숫자·고정 코드만). 보내지 않는다.
    vision_handoff: dict = field(default_factory=dict)
    exit_code: int = 0

    @property
    def success_rate(self) -> float | None:
        """재처리 성공률. 처리한 것이 없으면 **모른다**(None) — 0% 로 적지 않는다."""
        return round(self.succeeded / self.processed, 4) if self.processed else None

    def to_json(self) -> dict:
        data = asdict(self)
        data["success_rate"] = self.success_rate
        return data


def report_path(archive_dir: str | Path) -> Path:
    """`attachment_review.staging_root` 의 형제 자리. 그 밑(`workspaces`)은 스캔 대상이다."""
    return Path(archive_dir).parent / "staging" / "_reports" / REPORT_NAME


def write_report(archive_dir: str | Path, report: NightlyReport) -> Path:
    """원자적으로 쓴다. 반쯤 쓴 파일을 콘솔이 읽으면 「0건」 으로 보인다."""
    path = report_path(archive_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(report.to_json(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)
    return path


def vision_handoff_path(archive_dir: str | Path) -> Path:
    return report_path(archive_dir).with_name(VISION_HANDOFF_NAME)


def plan_vision_handoff(archive_dir: str | Path, *, scan=None, plan=None) -> tuple[dict, list[dict]]:
    """부분 변환·실패 PDF 의 **미확인 쪽**을 B-80 Vision 소급 계획으로 묶는다. `(지표, 좌표)`.

    야간 재점검은 현재 변환기 판으로 이미 읽은 `partial` PDF 를 다시 열지 않는다
    (`outdated_backfill` 은 판이 같은 것을 건너뛰고, `nightly_backfill` 은 실패만 본다).
    로컬 재변환으로는 같은 쪽이 다시 비기 때문이다. 그 쪽들은 B-80 경로(`vision_candidates`)가
    다룬다 — 여기서는 **좌표와 쪽 수만** 센다. 모델을 부르지 않고, 예약하지 않는다.
    """
    from .archive import vision_candidates

    plans = (plan or vision_candidates.plan)(archive_dir)
    by_code: dict[str, int] = {}
    coords: list[dict] = []
    pages = 0
    for item in plans:
        by_code[item.code] = by_code.get(item.code, 0) + 1
        if not item.eligible:
            continue
        pages += len(item.pages)
        coords.append({
            "workspace": item.workspace,
            "channel_id": item.channel_id,
            "file_id": item.file_id,
            "pages": [p.page for p in item.pages],
        })
    stats = {
        "state": VISION_PLAN_ONLY,
        "documents": len(plans),
        "eligible_documents": len(coords),
        "eligible_pages": pages,
        "by_code": dict(sorted(by_code.items())),
    }
    return stats, coords


def write_vision_handoff(archive_dir: str | Path, coords: list[dict], *, at: str) -> Path:
    """B-80 소급이 읽는 좌표 목록(파일 이름·본문 없음). 원자적으로 쓴다."""
    path = vision_handoff_path(archive_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"generated_at": at, "files": coords}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)
    return path


def read_vision_handoff(archive_dir: str | Path) -> list[dict]:
    try:
        data = json.loads(vision_handoff_path(archive_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    files = data.get("files") if isinstance(data, dict) else None
    return [f for f in files or () if isinstance(f, dict) and f.get("file_id")]


#: 세부 코드를 기록하기 전(2026-12-15 이전)의 실패를 진단할 때 쓰는 **추정** 규칙. staging
#: `error` 문장(변환기 메시지)에서 고른다. 추정임을 결과에 밝힌다(`source=inferred`).
_LEGACY_DETAIL_HINTS = (
    ("암호", "pdf_encrypted"),
    ("OCR 변환기 미설치", "ocr_unavailable"),
    ("본문을 얻지 못했다", "no_text_extracted"),
    ("텍스트를 찾지 못했다", "no_text_extracted"),
    ("검색 가능한 텍스트가 없습니다", "no_text_extracted"),
    ("빈 파일", "empty_file"),
    ("변환 대상이 아니다", "unsupported_type"),
    ("미설치", "dependency_missing"),
    ("초과했습니다", "tool_timeout"),
    ("code=converter_crashed", "tool_crashed"),
    ("비정상 종료", "tool_exit_nonzero"),
    ("결과가 없습니다", "tool_empty_output"),
    ("본문이 없습니다", "tool_empty_output"),
    ("출력 없음", "tool_empty_output"),
    ("출력 문서 없음", "tool_empty_output"),
    ("실행하지 못했습니다", "tool_start_failed"),
    ("worker", "worker_unavailable"),
    ("구조", "structure_invalid"),
    ("손상", "structure_invalid"),
)


def infer_detail(error_text: str) -> str:
    text = str(error_text or "")
    for hint, code in _LEGACY_DETAIL_HINTS:
        if hint in text:
            return code
    return "unclassified"


def failure_breakdown(archive_dir: str | Path, *, code: str = "conversion_failed", scan=None) -> dict:
    """staging 실패 기록을 세부 원인별로 센다(서버 진단). 파일 이름·본문은 돌려주지 않는다.

    `error_detail` 이 기록된 것(이 변경 이후)은 `recorded`, 옛 기록은 `error` 문장에서
    고른 `inferred` 로 따로 센다 — 추정을 사실처럼 섞지 않는다.
    """
    from .attachment_review import scan as _scan

    recorded: dict[str, int] = {}
    inferred: dict[str, int] = {}
    files: list[dict] = []
    for item in (scan or _scan)(archive_dir):
        if not item.conversion_failed or (code and item.error_code != code):
            continue
        try:
            meta = json.loads(item.meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
        detail = str(meta.get("error_detail") or "")
        if detail:
            recorded[detail] = recorded.get(detail, 0) + 1
            source = "recorded"
        else:
            detail = infer_detail(str(meta.get("error") or ""))
            inferred[detail] = inferred.get(detail, 0) + 1
            source = "inferred"
        files.append({
            "workspace": item.workspace, "channel_id": item.channel_id, "file_id": item.file_id,
            "filetype": item.filetype, "detail": detail, "source": source,
        })
    return {
        "code": code,
        "recorded": dict(sorted(recorded.items())),
        "inferred": dict(sorted(inferred.items())),
        "files": files[:200],
    }


def read_report(archive_dir: str | Path) -> dict | None:
    try:
        return json.loads(report_path(archive_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


__all__ = [
    "CHANGED_CODE",
    "DEFAULT_RECHECK_LIMIT",
    "DEFAULT_RHWP_GRACE",
    "NEVER_REOPEN",
    "NOT_FAILURES",
    "VERDICT_CODES",
    "VISION_PLAN_ONLY",
    "NightlyReport",
    "PendingDelegation",
    "failure_breakdown",
    "infer_detail",
    "pending_delegations",
    "plan_vision_handoff",
    "read_report",
    "read_vision_handoff",
    "recheck_limit",
    "report_path",
    "rhwp_grace",
    "verdict_changed",
    "vision_handoff_path",
    "write_report",
    "write_vision_handoff",
]
