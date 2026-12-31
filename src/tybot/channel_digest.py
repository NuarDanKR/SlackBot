"""채널×일 다이제스트 — 입력 수집과 지문 (B-93 2단계 §7-1).

설계: `docs/design/channel-day-digest.md`.

다이제스트는 **검색 길잡이**다. 그 문장은 답변 근거·출처로 나가지 않고, 질문이
다이제스트와 맞으면 그 (채널, 날짜)의 **원문**을 현재 권한으로 다시 연다(원칙 1·3).

이 모듈은 아직 아무것도 쓰지 않는다. 하는 일은 셋이다.

1. 채널 디렉터리에서 **하루치 입력**을 모은다 — 그날 일자 MD 의 사람 발언 줄과,
   그날 메시지에 붙은 첨부 정본(최신 revision, 쓸 수 있는 것만)
2. 입력의 **지문**(`revision`)을 만든다. 일자 파일 해시·첨부 revision·프롬프트 판·모델을
   합친 값이라, 같은 입력이면 다시 만들지 않고 원문이 바뀌면 다른 값이 된다
3. LLM 에 줄 입력 본문을 만든다(상한 안에서, 자르면 자른다고 적는다)

DM(`workspaces/<ws>/dm/…`)은 대상이 아니다. 그 사람 한 명의 기록이고 본인 DM 에서만
근거가 된다(dm-workspace 설계) — 채널 길잡이에 섞으면 그 경계가 흐려진다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

from .archive import attachment_reader, file_freshness
from .archive.store import load_doc

_log = logging.getLogger("tybot.channel_digest")

#: 하루의 경계는 한국 시간이다. 일자 MD 파일명도 KST 날짜다.
KST = timezone(timedelta(hours=9))

#: 프롬프트·입력 규칙의 판. 바꾸면 모든 지문이 바뀌어 다시 만든다.
#: 2026-12-09.1 (B-107): 섹션 요약 + 항목별 원문 좌표. 입력 줄에 `[L n]`·`[A n]` 번호가 붙는다.
#: 2026-12-24.1: 확인필요(`check`) 섹션 — 검토·대조 지적을 현안에서 떼어 낸다(오너 결정). 판을 올려도
#: 밤 배치는 최근 `NIGHTLY_DAYS` 일과 끝난 최근 주만 다시 만든다 — 옛 digest 는 그대로 근거로 남는다.
#: 2026-12-31.1: 항목마다 대상(현장·사업·문서 이름)을 밝힌다 — 따로 읽어도 맥락이 서게(사용자 요청).
PROMPT_REVISION = "2026-12-31.1"

#: 첨부 다루기 규칙의 판(2026-12-17). **첨부가 있는 날의 지문에만** 들어간다 — 첨부 없는 날은
#: 입력·출력 규칙이 그대로라 다시 만들 까닭이 없다(전 채널×전 날 재생성 비용을 막는다).
#: 2026-12-17.1: 첨부 표시 줄의 크기·형식·링크·ID 를 걷고, 본문이 있는 첨부를 `→ 본문 [A n]` 으로
#: 잇고, rhwp PDF 를 원본 HWP 가 공유된 날에 묶는다. 파일 크기·형식 항목은 버린다.
ATTACHMENT_RULES_REVISION = "2026-12-17.1"

#: 첨부 한 개에서 입력으로 넣는 앞부분 상한(글자).
ATTACHMENT_EXCERPT_CHARS = 6_000
#: 하루치 첨부 본문 합계 상한(글자). 넘으면 뒤 첨부는 본문 없이 이름만 남는다 — 대화 줄이
#: 첨부에 밀려 잘리지 않게 한다.
ATTACHMENTS_DAY_MAX_CHARS = 30_000
#: 하루 입력 전체 상한(글자). 넘으면 뒤를 자르고 「잘림」 을 적는다.
DAY_INPUT_MAX_CHARS = 60_000

#: 원문 첨부 표시 줄(`files.FileRef.describe`). 크기·형식·원본 링크·file ID 는 요약 재료가 아니다 —
#: 그대로 두면 모델이 「파일 크기 103KB」 를 금액·수치 항목으로 쓴다(2026-12-17 실제로 그랬다).
_MARKER = re.compile(
    r"\[첨부:(?P<state>[^\]\n]{1,40})\] (?P<name>[^\n]+?)"
    r" \((?:[^()\n]{0,40}, )?\d+KB\)"
    r"(?: · <[^>|\n]*\|원본 파일>)?"
    r"(?: · id:(?P<fid>[A-Za-z0-9]{2,40}))?"
)
#: 원격 파일 표시(`(gdrive)` 처럼 종류만 있다).
_MARKER_EXTERNAL = re.compile(
    r"\[첨부:(?P<state>[^\]\n]{1,40})\] (?P<name>[^\n]+?) \((?P<kind>[a-z_]{1,30})\)"
    r"(?: · <[^>|\n]*\|원본 파일>)?"
    r"(?: · id:(?P<fid>[A-Za-z0-9]{2,40}))?"
)
#: 옛 raw 의 본문 머리 「…(이하 생략, 원본 103KB)」 — 크기 숫자를 걷는다.
_CUT_SIZE = re.compile(r"…\(이하 생략, 원본 \d+KB\)")
_HAS_MARKER = re.compile(r"\[첨부:")

_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")


@dataclass(frozen=True)
class SourceFile:
    """일자 원문 MD 한 개의 좌표. `path` 는 아카이브 루트 기준 POSIX 경로."""

    path: str
    sha256: str
    lines: int

    def to_json(self) -> dict:
        return {"path": self.path, "sha256": self.sha256, "lines": self.lines}


@dataclass(frozen=True)
class SourceAttachment:
    """그날 메시지에 붙은 첨부 정본 한 개의 좌표."""

    path: str
    file_id: str
    revision: str
    sha256: str

    def to_json(self) -> dict:
        return {
            "path": self.path,
            "file_id": self.file_id,
            "revision": self.revision,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class DayInput:
    """한 채널의 하루치 입력. 다이제스트 하나가 묶는 범위가 정확히 이것이다."""

    workspace: str
    channel_id: str
    channel: str
    day: date
    lines: tuple[str, ...] = ()
    attachments: tuple[tuple[str, str], ...] = ()  # (파일명, 본문 앞부분)
    source_files: tuple[SourceFile, ...] = ()
    source_attachments: tuple[SourceAttachment, ...] = ()
    #: `lines` 와 같은 순서의 원문 좌표(B-107). 섹션 항목이 `[L n]` 으로 가리키면
    #: 이 좌표를 물려받는다 — digest 가 근거가 되는 유일한 길이다(원칙 1).
    line_refs: tuple = ()
    #: `attachments` 와 같은 순서의 첨부 좌표(`AttachmentRef`).
    attachment_refs: tuple = ()

    @property
    def empty(self) -> bool:
        return not self.lines and not any(text.strip() for _, text in self.attachments)


def day_of_message_ts(value: str) -> date | None:
    """Slack 메시지 ts(epoch 초) → KST 날짜. 모양이 틀리면 `None`."""
    try:
        seconds = float(str(value or "").strip())
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return datetime.fromtimestamp(seconds, tz=UTC).astimezone(KST).date()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _raw_files(root: Path, workspace: str, channel_id: str) -> list[Path]:
    """그 채널의 일자 원문 MD. 아카이브 배치가 두 가지라 둘 다 본다(`ArchiveStore._files`).

    - `workspaces/<ws>/channels/<채널ID>__<이름>/raw/YYYY-MM-DD.md` (수집기 v2)
    - `<ws>/<채널ID>__<이름>/archive/raw/YYYY-MM-DD.md` (Archiver)

    DM(`workspaces/<ws>/dm/…`)은 어느 쪽 모양에도 걸리지 않는다 — 그 사람 한 명의 기록이고
    본인 DM 에서만 근거가 된다(dm-workspace 설계). 채널 길잡이에 섞지 않는다.
    """
    found = list(root.glob(f"workspaces/{workspace}/channels/{channel_id}__*/raw/*.md"))
    found += list(root.glob(f"{workspace}/{channel_id}__*/archive/raw/*.md"))
    return sorted(p for p in found if _DAY_FILE.match(p.name))


def _attachment_files(root: Path, workspace: str, channel_id: str) -> list[Path]:
    found: list[Path] = []
    for pattern in (
        f"workspaces/{workspace}/channels/{channel_id}/attachments/**/*.md",
        f"workspaces/{workspace}/channels/{channel_id}__*/attachments/**/*.md",
        f"{workspace}/{channel_id}__*/archive/attachments/**/*.md",
    ):
        found.extend(root.glob(pattern))
    return sorted(set(found))


def _rhwp_sources(root: Path, workspace: str, channel_id: str, removed) -> dict:
    """확정된 rhwp 관계 — `PDF file_id → 원본 HWP staging 항목`(이 채널만, B-113).

    `archive.rhwp_link` 와 **같은 규칙**(승인된 앱 provenance·같은 채널·이름 줄기·시간·유일)으로
    다시 계산한다. 이름만으로 잇지 않는다. staging 을 못 읽으면 관계가 없다 — 모르면 잇지 않는다.
    같은 이름의 HWP 가 다시 올라왔으면 최신 원본에 연결된 PDF 만 잇는다(`newest_hwp`).
    """
    from . import attachment_review
    from .archive import rhwp_link

    try:
        staged = rhwp_link.staged_siblings(
            attachment_review.staging_root(root) / workspace / "channels" / channel_id
            / "attachments",
            workspace,
            channel_id,
        )
        for shadow in sorted(root.glob(f"{workspace}/{channel_id}__*/staging")):
            staged += rhwp_link.staged_siblings(shadow, workspace, channel_id)
        relations = rhwp_link.resolve(staged, removed=removed)
    except Exception:  # noqa: BLE001 - 관계를 못 열면 잇지 않을 뿐 입력은 만든다
        _log.warning("rhwp 관계를 읽지 못했다 ws=%s", workspace, exc_info=True)
        return {}
    return {
        key[2]: link.other
        for key, link in relations.by_pdf.items()
        if link.state == rhwp_link.LINKED
        and link.other is not None
        and relations.newest_hwp(link.other)
    }


def _clean_line(line: str, ids: dict[str, int], names: dict[str, int]) -> str:
    """첨부 표시 줄에서 크기·형식·링크·ID 를 걷고, 본문이 있으면 `→ 본문 [A n]` 을 붙인다.

    `ids` 는 file ID(원본 HWP ID 포함) → 첨부 번호, `names` 는 그날 **하나뿐인** 이름 → 번호다.
    ID 가 없는 옛 줄만 이름으로 맞춘다. 원문 좌표(`line_refs`)는 원래 줄로 만든 것이라 그대로다.
    """

    def swap(m: re.Match) -> str:
        name = m.group("name").strip()
        fid = m.group("fid") or ""
        index = ids.get(fid) if fid else names.get(name)
        out = f"[첨부:{m.group('state')}] {name}"
        return out + (f" → 본문 [A{index}]" if index else "")

    line = _MARKER_EXTERNAL.sub(swap, line)
    line = _MARKER.sub(swap, line)
    return _CUT_SIZE.sub("…(이하 생략)", line)


def collect_channel_days(root: Path | str, workspace: str, channel_id: str) -> list[DayInput]:
    """채널 하나의 날짜별 입력. 날짜 오름차순.

    - 일자 원문: 사람 발언 줄만 있다(봇 발언은 아카이브에 쌓지 않는다 — 원칙 1). 첨부 표시
      줄의 크기·형식·링크는 걷는다(`_clean_line`) — 요약 재료가 아니다
    - 첨부: 파일마다 최신 revision 하나, 쓸 수 있는 것만. 날짜는 첨부가 붙은 **메시지
      ts** 의 KST 날짜다. ts 가 없는 첨부는 날짜를 정할 수 없어 넣지 않는다 — 엉뚱한 날에
      묶이면 그날 원문에 없는 내용이 된다
    - HWP/HWPX 정본은 쓰지 않는다(B-113). 본문은 확정된 rhwp PDF 정본에서만 오고, 그 PDF 는
      사람이 원본을 공유한 날에 묶인다(관계가 없으면 PDF 자기 메시지 날)
    - 첨부 본문은 한 개 `ATTACHMENT_EXCERPT_CHARS`, 하루 `ATTACHMENTS_DAY_MAX_CHARS` 까지
    - 파일 머리의 workspace·channel_id 가 요청과 다르면 넣지 않는다. 경로만 믿으면 잘못
      놓인 파일 하나가 다른 채널 길잡이에 섞인다(원칙 3)
    """
    from .archive.converter_bots import DELEGATED_TYPES
    from .archive.rhwp_link import filetype_of
    from .evidence_refs import ARCHIVE_LINE, AttachmentRef, EvidenceRef, content_hash

    root = Path(root)
    by_day: dict[date, dict] = {}

    def slot(day: date) -> dict:
        return by_day.setdefault(
            day,
            {"lines": [], "files": [], "atts": [], "texts": [], "refs": [], "arefs": [],
             "cands": []},
        )

    channel = ""
    removed: set[tuple[str, str, str]] = set()
    for path in _raw_files(root, workspace, channel_id):
        doc = load_doc(path)
        if doc.workspace != workspace or (doc.channel_id or "") != channel_id:
            continue
        for ts in getattr(doc, "removed_message_ts", ()) or ():
            removed.add((workspace, channel_id, str(ts)))
        day = date.fromisoformat(_DAY_FILE.match(path.name).group(1))
        channel = channel or doc.channel
        entry = slot(day)
        rel = _rel(path, root)
        for line in doc.raw_lines:
            entry["lines"].append(f"{line.ts} {line.speaker}: {line.text}")
            entry["refs"].append(
                EvidenceRef(
                    kind=ARCHIVE_LINE,
                    workspace=workspace,
                    channel_id=channel_id,
                    document_path=rel,
                    line_no=int(line.lineno or 0),
                    source_ts=str(line.ts or ""),
                    content_hash=content_hash(line.ts, line.speaker, line.text),
                    message_ts=str(getattr(line, "message_ts", "") or ""),
                )
            )
        entry["files"].append(
            SourceFile(path=_rel(path, root), sha256=_sha256(path), lines=len(doc.raw_lines))
        )

    loaded = []
    for path in _attachment_files(root, workspace, channel_id):
        doc = attachment_reader.load(path)
        if doc is not None and doc.workspace == workspace and doc.channel_id == channel_id:
            loaded.append(doc)
    current = attachment_reader.current_by_file(loaded)
    sources = (
        _rhwp_sources(root, workspace, channel_id, removed)
        if any(filetype_of(d) == "pdf" for d in current)
        else {}
    )
    for doc in current:
        if not doc.usable or doc.source_path is None:
            continue
        if filetype_of(doc) in DELEGATED_TYPES:
            # HWP/HWPX 정본은 근거 재료가 아니다(B-113) — 본문은 rhwp PDF 정본에서만 온다.
            continue
        if file_freshness.gate(doc):
            # 파일 탭 복구본(rhwp PDF 포함)이 삭제·공유 철회됐거나 확인이 오래됐다(B-113).
            continue
        if (workspace, channel_id, doc.message_ts) in removed:
            continue
        origin = sources.get(doc.file_id)
        origin_ts = str(getattr(origin, "message_ts", "") or "") if origin is not None else ""
        day = day_of_message_ts(origin_ts) or day_of_message_ts(doc.message_ts)
        if day is None:
            continue
        channel = channel or doc.channel
        slot(day)["cands"].append((origin_ts or doc.message_ts, doc, origin))

    out = []
    for day, entry in sorted(by_day.items()):
        used = 0
        ids: dict[str, int] = {}
        name_hits: dict[str, list[int]] = {}
        for _ts, doc, origin in sorted(entry["cands"], key=lambda c: (c[0], c[1].file_id)):
            room = max(0, min(ATTACHMENT_EXCERPT_CHARS, ATTACHMENTS_DAY_MAX_CHARS - used))
            text = (doc.text or "")[:room]
            used += len(text)
            label = doc.name or doc.file_id
            origin_name = str(getattr(origin, "name", "") or "") if origin is not None else ""
            if origin_name:
                label = f"{label} — {origin_name} 의 변환본"
            entry["texts"].append((label, text))
            entry["arefs"].append(
                AttachmentRef(workspace=workspace, channel_id=channel_id, file_id=doc.file_id)
            )
            entry["atts"].append(
                SourceAttachment(
                    path=_rel(doc.source_path, root),
                    file_id=doc.file_id,
                    revision=doc.revision,
                    sha256=doc.sha256 or _sha256(doc.source_path),
                )
            )
            if not text.strip():
                continue  # 본문이 입력에 안 들어간 첨부는 `→ 본문` 으로 가리키지 않는다
            index = len(entry["texts"])
            ids[doc.file_id] = index
            name_hits.setdefault(doc.name, []).append(index)
            if origin is not None:
                ids[str(getattr(origin, "file_id", "") or "")] = index
                if origin_name:
                    name_hits.setdefault(origin_name, []).append(index)
        ids.pop("", None)
        names = {n: hits[0] for n, hits in name_hits.items() if n and len(hits) == 1}
        out.append(
            DayInput(
                workspace=workspace,
                channel_id=channel_id,
                channel=channel,
                day=day,
                lines=tuple(_clean_line(line, ids, names) for line in entry["lines"]),
                attachments=tuple(entry["texts"]),
                source_files=tuple(entry["files"]),
                source_attachments=tuple(entry["atts"]),
                line_refs=tuple(entry["refs"]),
                attachment_refs=tuple(entry["arefs"]),
            )
        )
    return out


_MARK_REF = re.compile(r"→ 본문 \[A(\d{1,5})\]")


def shift_attachment_marks(line: str, offset: int) -> str:
    """`→ 본문 [A n]` 의 번호를 `offset` 만큼 민다(주간처럼 여러 날 첨부를 이어 붙일 때)."""
    if not offset:
        return line
    return _MARK_REF.sub(lambda m: f"→ 본문 [A{int(m.group(1)) + offset}]", line)


def has_attachments(day_input: DayInput) -> bool:
    """첨부가 있는 날인가 — 정본이 있거나, 원문에 첨부 표시 줄이 있다."""
    return bool(day_input.source_attachments) or any(
        _HAS_MARKER.search(line) for line in day_input.lines
    )


def revision(day_input: DayInput, *, model: str, prompt_revision: str = PROMPT_REVISION) -> str:
    """입력 지문. 원문 좌표·해시·프롬프트 판·모델이 같으면 같은 값이다.

    본문을 직접 해시하지 않고 **파일 해시**를 쓴다 — 지문만 보고도 「어느 원문이 바뀌었나」
    를 `source_files` 와 대조해 설명할 수 있어야 한다.
    """
    payload = {
        "workspace": day_input.workspace,
        "channel_id": day_input.channel_id,
        "day": day_input.day.isoformat(),
        "files": sorted((f.path, f.sha256) for f in day_input.source_files),
        "attachments": sorted(
            (a.file_id, a.revision, a.sha256) for a in day_input.source_attachments
        ),
        "prompt": prompt_revision,
        "model": model,
    }
    if has_attachments(day_input):
        # 첨부 규칙 판은 첨부가 있는 날만 — 없는 날의 지문은 전과 같은 값이다.
        payload["attachment_rules"] = ATTACHMENT_RULES_REVISION
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def prompt_label(day_input: DayInput, prompt_revision: str = PROMPT_REVISION) -> str:
    """저장 행의 `prompt_revision` 칸. 첨부 규칙이 든 날은 그 판을 함께 적는다(추적용)."""
    if has_attachments(day_input):
        return f"{prompt_revision}+att:{ATTACHMENT_RULES_REVISION}"
    return prompt_revision


def digest_id(day_input: DayInput, rev: str) -> str:
    """행 식별자. 같은 (채널, 날짜, 지문)이면 같은 값 — 재실행이 중복 행을 만들지 않는다."""
    key = f"{day_input.workspace}|{day_input.channel_id}|{day_input.day.isoformat()}|{rev}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class RenderedInput:
    text: str
    truncated: bool = False
    chars: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)


def render_input(day_input: DayInput, *, max_chars: int = DAY_INPUT_MAX_CHARS) -> RenderedInput:
    """LLM 에 줄 하루치 본문. 상한을 넘으면 **자른다고 적고** 자른다."""
    # 줄마다 번호를 붙인다(B-107). 섹션 항목이 그 번호로 원문을 가리키고, 저장 때 번호가
    # 원문 좌표로 바뀐다. `L`·`A` 뒤 숫자는 숫자 검사(`_NUMBER_RE`)에 걸리지 않는다 —
    # 앞이 영문자이기 때문이다. 그래서 번호가 「입력에 있는 숫자」 로 새지 않는다.
    parts: list[str] = [f"[대화 {len(day_input.lines)}줄]"]
    parts.extend(f"[L{i}] {line}" for i, line in enumerate(day_input.lines, start=1))
    for i, (name, text) in enumerate(day_input.attachments, start=1):
        if text.strip():
            parts.append(f"\n[A{i}] [첨부: {name}]")
            parts.append(text.strip())
    body = "\n".join(parts)
    if len(body) <= max_chars:
        return RenderedInput(text=body, chars=len(body))
    cut = body[:max_chars].rstrip()
    note = f"(입력이 {len(body)}자라 앞 {max_chars}자만 넣었습니다)"
    return RenderedInput(text=f"{cut}\n{note}", truncated=True, chars=len(body), notes=(note,))


__all__ = [
    "ATTACHMENTS_DAY_MAX_CHARS",
    "ATTACHMENT_EXCERPT_CHARS",
    "ATTACHMENT_RULES_REVISION",
    "DAY_INPUT_MAX_CHARS",
    "KST",
    "PROMPT_REVISION",
    "DayInput",
    "RenderedInput",
    "SourceAttachment",
    "SourceFile",
    "collect_channel_days",
    "day_of_message_ts",
    "digest_id",
    "has_attachments",
    "prompt_label",
    "render_input",
    "revision",
    "shift_attachment_marks",
]
