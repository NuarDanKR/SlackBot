"""Slack 사람 메시지를 아카이브 v2의 일자별 원문 MD에 저장한다.

신규 경로는 ``workspaces/<workspace>/channels/<channel-id>__<name>/raw/YYYY-MM-DD.md``다.
봇 출력은 저장하지 않고, 원문은 기존 라인을 보존한 채 뒤에만 추가한다.

**운영 루트에서는 이 옛 배치를 만들지 않는다**(B-99). 운영 루트의 쓰기는 Archiver
배치(`channel_directory`·`dm_directory`)만 받고, 기본 경로로 떨어지면
`LegacyLayoutRefused` 로 거절한다 — `is_live_archive_root` 참조.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ..channels import parse as parse_channel
from ..lock import archive_write_lock
from ..sensitive_mask import mask_sensitive
from .store import (
    RAW_HEADING_RE,
    RAW_LINE_RE,
    SLACK_TS_RE,
    SYNTHETIC_ID_PREFIX,
    SchemaError,
    split_stamp,
    validate,
)

KST = timezone(timedelta(hours=9))

# 예전 키워드 목록. **판정에 쓰지 않는다** — `pii_screen` 이 대신한다.
#
# 지우지 않고 남기는 이유는 진단 도구가 「무엇을 위험 용어로 보는가」 를 읽기
# 때문이다. 이 목록으로 차단하던 시절에 일정표가 통째로 막혔다(설계 §2.1).
PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\d{6}\s*[-–]\s*[1-4]\d{6}"), "주민등록번호 형식"),
    (re.compile(r"등기부\s*등본"), "등기부등본"),
    (re.compile(r"계약자\s*명단"), "계약자 명단"),
    (re.compile(r"주민(등록)?번호"), "주민번호 언급"),
]


class ArchiveRefused(ValueError):
    """아카이브 금지 대상."""


class LegacyLayoutRefused(ArchiveRefused):
    """운영 루트에 옛 배치(`<root>/workspaces/...`)를 만들려는 쓰기(B-99).

    Archiver 는 운영 루트에 `workspaces/<ws>` 가 있으면 기동을 거부한다
    (`archiving_bot.archive_root`). 2026-11-20 Master 의 DM 한 건이 그 디렉터리를
    만들었고, 다음 재시작에서 그 워크스페이스 수집이 통째로 멈췄다.

    줄 단위 거절(`IngestResult.refused`)로 돌려주지 않는 이유: 그 칸은 「이 줄은
    민감정보라 뺐다」 는 뜻이고 부르는 쪽 대부분이 경고 한 줄로 넘긴다. 이 거절은
    **쓰기 경로 자체가 틀렸다**는 뜻이라 조용히 넘어가면 안 된다.

    메시지에는 고정 코드와 워크스페이스 키만 싣는다 — 채널 이름·사람·본문은 없다.
    """

    code = "legacy-layout-live-root"


@dataclass(frozen=True)
class IncomingMessage:
    """Slack 원문 1건."""

    ts: datetime
    speaker: str
    text: str
    is_bot: bool = False
    dedupe_key: str | None = None
    # Slack 메시지 ts. 그 메시지 하나를 여는 permalink 를 만들 수 있는 유일한 값이다.
    # 첨부 목록·캔버스처럼 메시지가 아닌 줄에는 없고, 없으면 채널 링크로 내려간다.
    source_ts: str = ""


def screen(text: str) -> str | None:
    """줄 단위 PII 검사. 제외 대상이면 사유 반환, 아니면 None.

    **직접 식별자만 본다**(`pii_screen.screen_line`). 예전에는 `등기부등본` 이라는
    일반 명사도 같은 수준으로 막아서, 사람이 "등기부등본 제출 예정" 이라고 **말한
    것**까지 아카이브에서 사라졌다. 줄 하나로는 문서인지 언급인지 알 수 없다.

    문서 전체의 유형 판정은 `pii_screen.screen_document()` 가 파일명과 추출문을
    함께 보고 한다. 이 함수는 호환을 위해 남는 얇은 wrapper 다.
    """
    from ..pii_screen import screen_line

    return screen_line(text)


def _slugify(value: str) -> str:
    s = value.lstrip("#").strip()
    return re.sub(r"[^0-9A-Za-z가-힣()_\-]+", "_", s).strip("_") or "unnamed"


def _stable_channel_id(channel: str, channel_id: str | None) -> str:
    if channel_id:
        cleaned = re.sub(r"[^0-9A-Za-z_-]+", "_", channel_id).strip("_")
        if cleaned:
            return cleaned
    digest = hashlib.sha256(channel.encode("utf-8")).hexdigest()[:12]
    # 접두사는 `store.SYNTHETIC_ID_PREFIX` 하나뿐이다 —
    # 신원 판정이 그 값을 보고 「진짜 ID 가 아니다」 로 다룬다.
    return f"{SYNTHETIC_ID_PREFIX}{digest}"


def channel_dir(
    root: Path | str,
    workspace: str,
    channel: str,
    channel_id: str | None = None,
) -> Path:
    """채널 ID가 같은 기존 디렉터리를 재사용해 이름 변경에도 경로를 유지한다."""
    base = Path(root) / "workspaces" / _slugify(workspace) / "channels"
    stable_id = _stable_channel_id(channel, channel_id)
    existing = sorted(base.glob(f"{stable_id}__*")) if base.is_dir() else []
    if existing:
        return existing[0]
    return base / f"{stable_id}__{_slugify(channel)}"


def dm_channel(user_id: str) -> str:
    """DM 문서의 `channel` 값. **사람마다 다르다.**

    모든 DM 이 같은 이름을 쓰면 검색 색인(`raw_line.channel`)에서 한 사람의 질의가
    다른 사람 DM 줄을 후보로 끌어올린다. 최종 판정은 `visible_docs()` 가 다시
    하므로 새지는 않지만, **판정 하나에만 기대는 구조를 만들지 않는다**(B-57 §3).
    """
    return f"DM:{_slugify(user_id)}"


def dm_dir(root: Path | str, workspace: str, user_id: str) -> Path:
    """DM 원문 디렉터리. 채널과 **다른 가지**에 둔다.

    경로를 나누는 이유는 「기본 제외」를 경로로 보장하기 위해서다. 채널을 훑는
    기존 소비자(콘솔 목록·채널 헬스·조직 매핑·요약 검토)는 한 줄도 고치지 않아도
    개인 기록을 보지 않는다.
    """
    return Path(root) / "workspaces" / _slugify(workspace) / "dm" / _slugify(user_id)


def is_live_archive_root(root: Path | str, workspace: str | None = None) -> bool:
    """`root` 가 **운영 아카이브 루트**인가(B-99).

    둘 중 하나면 운영 루트로 본다.

    1. 환경의 `ARCHIVE_DIR` 과 같은 디렉터리다 — Master·타이머·수동 스크립트가 모두
       이 값으로 운영 루트를 찾고, Archiver 도 같은 값을 읽는다(`_live_archive_root`).
    2. 그 워크스페이스의 새 배치(`<root>/<workspace>/`)가 이미 있다 — Archiver 가 쓰는
       루트다. `ARCHIVE_DIR` 없이 `--archive` 로 운영 경로를 직접 준 수동 실행도 잡힌다.
       한 워크스페이스가 두 배치를 동시에 갖는 것이 바로 Archiver 가 거부하는 상태다.

    판정이 틀리는 방향은 「운영 루트인데 아니라고 본다」 쪽만 위험하므로, 확인할 수
    없는 경로(해석 실패)는 운영 루트로 본다.
    """
    try:
        resolved = Path(root).expanduser().resolve()
    except OSError:
        return True
    configured = (os.environ.get("ARCHIVE_DIR") or "").strip()
    if configured:
        try:
            if Path(configured).expanduser().resolve() == resolved:
                return True
        except OSError:
            return True
    if workspace:
        key = str(workspace).strip()
        if key and key not in {".", ".."} and "/" not in key and "\\" not in key:
            candidate = resolved / key
            if candidate.is_dir() and not candidate.is_symlink():
                return True
    return False


def legacy_layout_refusal(root: Path | str, workspace: str) -> str | None:
    """옛 배치 쓰기를 거절해야 하면 **고정 코드**, 아니면 None.

    쓰기 전에 미리 물어볼 수 있게 따로 둔다 — 수집 잡이 Slack 을 읽고 나서 거절당하면
    rate limit 만 쓰고 버린다.
    """
    return LegacyLayoutRefused.code if is_live_archive_root(root, workspace) else None


def doc_path(
    root: Path | str,
    workspace: str,
    channel: str,
    *,
    channel_id: str | None = None,
    day: date | None = None,
    dm_user: str | None = None,
) -> Path:
    day = day or datetime.now(KST).date()
    base = (
        dm_dir(root, workspace, dm_user)
        if dm_user
        else channel_dir(root, workspace, channel, channel_id)
    )
    return base / "raw" / f"{day.isoformat()}.md"


def _new_doc(
    workspace: str,
    channel: str,
    channel_id: str,
    source_date: date,
    visibility: str,
    acl: list[str],
    share_with: list[str],
    imported_from: str | None,
    dm_user: str | None = None,
) -> str:
    acl_s = "[" + ", ".join(acl) + "]"
    share_s = "[" + ", ".join(share_with) + "]"
    spec = parse_channel(channel)
    org_lines = ""
    if spec:
        org_lines = f"org_kind: {spec.kind}\n"
        if spec.org_code:
            org_lines += f"org_code: {spec.org_code}\n"
        org_lines += f"org_name: {spec.org_name}\n"
    import_line = f'imported_from: "{imported_from}"\n' if imported_from else ""
    # DM 은 조직이 없다. 조직 줄을 억지로 채우면 개인 기록이 조직 트리에 붙는다.
    if dm_user:
        org_lines = ""
    dm_line = f"dm_user: {dm_user}\n" if dm_user else ""
    return (
        "---\n"
        "schema_version: 2\n"
        f"workspace: {workspace}\n"
        f'channel: "{channel}"\n'
        f"channel_id: {channel_id}\n"
        f"{dm_line}"
        f"source_date: {source_date.isoformat()}\n"
        f"visibility: {visibility}\n"
        f"acl: {acl_s}\n"
        f"share_with: {share_s}\n"
        f"{import_line}"
        f"{org_lines}"
        "doc_count: 0\n"
        "last_ingested: \n"
        "---\n\n"
        "## 원문 (자동 취합, 편집 금지)\n"
    )


_MASK_TYPES_RE = re.compile(r"^mask_types:\s*\[(?P<v>[^\]]*)\]\s*$", re.MULTILINE)
_MASK_REVISION_RE = re.compile(r"^mask_revision:\s*(?P<v>\S*)\s*$", re.MULTILINE)


def _merge_mask_frontmatter(body: str, counts: dict[str, int], revision: str) -> str:
    """`masked` · `mask_types` · `mask_revision` 을 프론트매터에 **합친다.**

    문서는 날마다 덧붙으므로 덮어쓰면 안 된다. 어제 가린 유형이 오늘 회차에
    없다고 지우면 「이 문서에 가린 것이 있나」 가 거짓이 된다 — 그 값을 보고
    원문을 신뢰할지 정하는 쪽이 있다.

    횟수는 적지 않는다. 날마다 더해 봐야 운영에 쓸 곳이 없고, 어느 날 몇 건이
    가려졌는지는 그 자체로 원문 추정의 단서가 된다.
    """
    types = sorted({code for code in counts if counts[code]})
    if not types:
        return body
    found = _MASK_TYPES_RE.search(body)
    if found:
        existing = [t.strip() for t in found.group("v").split(",") if t.strip()]
        merged = ", ".join(sorted(set(existing) | set(types)))
        body = body[: found.start()] + f"mask_types: [{merged}]" + body[found.end() :]
    else:
        merged = ", ".join(types)
        body = body.replace(
            "doc_count:",
            f"masked: true\nmask_types: [{merged}]\nmask_revision: {revision}\n"
            "doc_count:",
            1,
        )
        return body
    spot = _MASK_REVISION_RE.search(body)
    if spot and revision:
        body = body[: spot.start()] + f"mask_revision: {revision}" + body[spot.end() :]
    if "\nmasked:" not in body:
        body = body.replace("doc_count:", "masked: true\ndoc_count:", 1)
    return body


def format_line(msg: IncomingMessage) -> str:
    """원문 한 줄. Slack 메시지 ts 는 **시각 칸 안에** 적는다.

    본문 뒤에 붙이면 우리가 덧붙인 글자가 원문 텍스트의 일부가 되고, 그 뒤로
    검색·요약·인용이 전부 그 글자를 원문으로 읽는다(원칙 1 — 원문 보존).
    """
    ts = msg.ts.astimezone(KST).strftime("%Y-%m-%d %H:%M")
    stamp = f"{ts}|{msg.source_ts}" if SLACK_TS_RE.match(msg.source_ts or "") else ts
    text = msg.text.replace("\n", " ").strip()
    return f"> [{stamp}] {msg.speaker}: {text}"


def stored_text(text: str) -> str:
    """`ingest` 가 **파일에 남기는 본문 모양**. revision 대조용이다.

    `ingest` 는 본문을 가리고(B-86) → 줄바꿈을 접고(`format_line`) → 접힌 줄을
    한 번 더 가린다. 원문 해시(`body_sha256`)는 Slack 이 준 그대로라 여러 줄이거나
    가린 값이 있으면 파일 줄과 맞지 않는다. reader 가 맞춰 볼 값은 이 모양이어야
    한다(`archive_message_revision_line`).

    `ingest` 의 순서를 바꾸면 여기도 같이 바꾼다. 두 곳이 갈리면 고친 문장이 다시
    근거에서 빠진다 — 그래서 테스트가 실제로 쓴 파일 줄과 견준다.
    """
    masked = mask_sensitive(text)
    body = masked.text if masked.masked else text
    body = body.replace("\n", " ").strip()
    again = mask_sensitive(body)
    return (again.text if again.masked else body).strip()


def _has_coordinate(line: str) -> bool:
    """Slack 좌표를 달고 있는 줄인가. 좌표가 없으면 신원이 시각·화자·본문뿐이다."""
    m = RAW_LINE_RE.match((line or "").strip())
    return bool(m and split_stamp(m.group("ts"))[1])


def dedupe_line(line: str) -> str:
    """중복 판정용 키. **좌표가 있으면 좌표가 그 메시지의 신원이다.**

    좌표를 떼고 보면 같은 분·같은 사람·같은 글자인 **두 메시지가 한 줄로 합쳐진다.**
    짧은 말일수록 흔하다 — 「네」, 「확인했습니다」 는 한 회의에서 몇 번이고 나온다.
    합쳐진 쪽은 오류를 내지 않는다. 사람이 두 번 말한 것이 한 번으로 남을 뿐이고,
    그 차이는 원문을 직접 세기 전에는 안 보인다(절대 원칙 1).

    좌표가 없는 줄은 **옛 키 모양 그대로** 돌려준다. 좌표를 남기기 전에 쌓인 줄이
    있고, 그 줄의 키가 바뀌면 이미 있는 원문이 전부 다시 들어온다. 좌표 있는 줄과
    없는 줄을 잇는 다리는 `legacy_dedupe_line()` 이 따로 놓는다.
    """
    m = RAW_LINE_RE.match((line or "").strip())
    if not m:
        return (line or "").strip()
    stamp, message_ts = split_stamp(m.group("ts"))
    speaker = m.group("speaker").strip()
    text = m.group("text").strip()
    if message_ts:
        return f"> [{stamp}|{message_ts}] {speaker}: {text}"
    return f"> [{stamp}] {speaker}: {text}"


def legacy_dedupe_line(line: str) -> str:
    """좌표를 **뗀** 키. 좌표 있는 줄과 없는 줄을 잇는 다리다.

    같은 메시지가 좌표 있는 것과 없는 것으로 두 번 쌓이는 것을 막는다. 이 다리는
    옛 줄이 사라지는 날 저절로 걷힌다.
    """
    m = RAW_LINE_RE.match((line or "").strip())
    if not m:
        return (line or "").strip()
    stamp, _ = split_stamp(m.group("ts"))
    return f"> [{stamp}] {m.group('speaker').strip()}: {m.group('text').strip()}"


@dataclass
class IngestResult:
    path: Path
    written: int
    skipped_bot: int
    refused: list[tuple[str, str]]
    paths: tuple[Path, ...] = field(default_factory=tuple)
    #: 가린 민감정보의 **유형별 횟수**(B-86). 원문 조각은 담지 않는다.
    mask_counts: dict[str, int] = field(default_factory=dict)
    #: 어느 정책으로 가렸나. 비어 있으면 가릴 것이 없었다는 뜻이다.
    mask_revision: str = ""


def ingest(
    root: Path | str,
    *,
    workspace: str,
    channel: str,
    messages: list[IncomingMessage],
    channel_id: str | None = None,
    visibility: str = "private",
    acl: list[str] | None = None,
    share_with: list[str] | None = None,
    imported_from: str | None = None,
    dm_user: str | None = None,
    channel_directory: Path | None = None,
    dm_directory: Path | None = None,
) -> IngestResult:
    """원문을 KST 날짜별 파일에 추가한다. 검증 실패 시 어떤 파일도 쓰지 않는다.

    `dm_user` 를 주면 **그 사람의 DM 작업공간**에 쌓는다(B-57). 경로·권한이
    채널과 다르고, 그 외 검사(PII·중복·형식)는 전부 같은 것을 지난다 — 새 입구를
    만들면서 검사를 새로 짜면 그 입구만 헐거워진다.

    `dm_directory` 는 Archiver 의 개인별 경로다(B-68, `shadow_paths.dm_archive_dir`).
    `channel_directory` 와 **같은 칸을 쓰지 않는다** — 하나로 두면 채널 경로에
    `dm_user` 를 얹거나 그 반대가 되는 호출이 생기고, 그때 개인 기록이 채널을 훑는
    글롭에 걸린다. 그 사고는 오류를 내지 않는다.
    """
    # **이 판정이 먼저다.** 뒤에 두면 둘 다 준 호출이 「경로가 루트 밖」 이라는
    # 엉뚱한 사유로 막히고, 부른 사람은 경로를 고치려 든다.
    if channel_directory is not None and dm_directory is not None:
        raise ValueError("a document is either a channel or a DM, not both")
    if channel_directory is not None and (
        dm_user or not Path(channel_directory).resolve().is_relative_to(Path(root).resolve())
    ):
        raise ValueError("channel directory must be inside the archive root")
    if channel_directory is None and dm_directory is None:
        # **옛 배치 기본 경로**(`channel_dir`·`dm_dir`)다. 운영 루트에서는 쓰지 않는다
        # (B-99). 오프라인 도구·시험이 별도 루트에 쓰는 것은 그대로 둔다.
        code = legacy_layout_refusal(root, workspace)
        if code:
            raise LegacyLayoutRefused(
                f"{code}: refusing legacy workspaces/ layout under the live archive root"
                f" (ws={_slugify(workspace)}, kind={'dm' if dm_user else 'channel'});"
                " pass channel_directory/dm_directory for the Archiver layout"
            )
    if dm_directory is not None:
        # DM 디렉터리는 **그 사람이 특정될 때만** 쓴다. `dm_user` 가 없으면 문서에
        # `dm_user:` 가 안 들어가고, 그 문서는 경로만 개인 공간이고 권한은 채널
        # 문서처럼 판정된다(`can_access` 의 DM 분기가 그 값을 본다).
        if not dm_user:
            raise ValueError("dm directory requires dm_user")
        # **「루트 안」 으로는 부족하다.** 그 조건만 보면 채널 디렉터리를 넘겨도
        # 통과하고, 그러면 개인 문서가 채널을 훑는 글롭 아래에 쌓인다. 경로를
        # 여기서 다시 만들어 **똑같은지** 본다 — 부르는 쪽이 어떻게 만들었든
        # 규칙은 `shadow_paths` 하나다.
        from .shadow_paths import ShadowPathError, dm_archive_dir

        try:
            expected = dm_archive_dir(root, workspace, dm_user, channel_id or "")
        except ShadowPathError as exc:
            raise ValueError(f"dm directory is not a private DM path: {exc}") from exc
        if Path(dm_directory) != expected:
            raise ValueError(
                "dm directory must be exactly <root>/<workspace>/dm/<dm_user>/archive"
            )
    with archive_write_lock(root):
        return _ingest_locked(
            root,
            workspace=workspace,
            channel=channel,
            channel_id=channel_id,
            messages=messages,
            visibility=visibility,
            acl=acl,
            share_with=share_with,
            imported_from=imported_from,
            dm_user=dm_user,
            channel_directory=channel_directory,
            dm_directory=dm_directory,
        )


def _ingest_locked(
    root: Path | str,
    *,
    workspace: str,
    channel: str,
    channel_id: str | None,
    messages: list[IncomingMessage],
    visibility: str,
    acl: list[str] | None,
    share_with: list[str] | None,
    imported_from: str | None,
    dm_user: str | None = None,
    channel_directory: Path | None = None,
    dm_directory: Path | None = None,
) -> IngestResult:
    stable_id = _stable_channel_id(channel, channel_id)
    directory = channel_directory or dm_directory or (
        dm_dir(root, workspace, dm_user)
        if dm_user
        else channel_dir(root, workspace, channel, stable_id)
    )
    raw_dir = directory / "raw"
    existing_texts: dict[Path, str] = {
        path: path.read_text(encoding="utf-8") for path in sorted(raw_dir.glob("*.md"))
    }
    all_existing = "\n".join(existing_texts.values())
    existing_lines = all_existing.splitlines()
    #: 좌표까지 포함한 키. 좌표가 있는 줄은 이것으로만 가린다.
    seen = {dedupe_line(ln) for ln in existing_lines}
    #: 좌표를 뗀 키. **좌표가 없는 줄**을 가릴 때만 쓴다 — 그 줄에는 자기를
    #: 가리킬 좌표가 없으므로 시각·화자·본문이 유일한 신원이다.
    seen_plain = {legacy_dedupe_line(ln) for ln in existing_lines}
    existing_dedupe_keys = {
        m.dedupe_key
        for m in messages
        if m.dedupe_key and f"[수집키:{m.dedupe_key}]" in all_existing
    }

    grouped: dict[date, list[str]] = {}
    refused: list[tuple[str, str]] = []
    mask_counts: dict[str, int] = {}
    mask_revision = ""
    skipped_bot = 0
    for message in messages:
        if message.is_bot:
            skipped_bot += 1
            continue
        if message.dedupe_key in existing_dedupe_keys:
            continue
        # **가린 뒤에 보관한다**(B-86, 2026-11-10 오너 결정).
        #
        # 전에는 민감정보가 있으면 그 줄을 버렸다. 버린 줄은 근거에서 사라지고
        # 봇은 「자료가 없다」 고 답했다 — 사람은 그것을 봇의 고장으로 읽었다.
        #
        # 순서가 중요하다. `format_line` **전에** 가린다. 뒤에 가리면 평문이
        # 한 번은 줄 문자열이 되고, 그 문자열은 dedupe 키·로그·예외 메시지로
        # 새어 나갈 수 있다.
        masked = mask_sensitive(message.text)
        if masked.masked:
            message = replace(message, text=masked.text)
            for code, count in masked.counts.items():
                mask_counts[code] = mask_counts.get(code, 0) + count
            mask_revision = masked.revision
        # 가리고도 직접 식별자가 남으면 **가릴 수 없는 모양**이다. 그때는 예전처럼
        # 제외한다 — 못 가린 것을 보관하는 것이 이 작업의 목적이 아니다.
        reason = screen(message.text)
        if reason:
            refused.append((message.speaker, reason))
            continue
        line = format_line(message)
        # **줄이 완성된 뒤 한 번 더 본다.**
        #
        # `format_line` 은 줄바꿈을 공백으로 접는다. 접히면서 떨어져 있던 숫자가
        # 붙어 한 값이 될 수 있고, 그러면 마스킹이 지나간 뒤에 민감정보가 생긴다.
        # 어떤 조합이 그렇게 되는지 전부 세는 대신, **파일에 들어갈 그 문자열**을
        # 검사한다 — 세다가 하나 빠뜨리면 그 하나가 평문으로 남는다.
        collapsed = mask_sensitive(line)
        if collapsed.masked:
            line = collapsed.text
            for code, count in collapsed.counts.items():
                mask_counts[code] = mask_counts.get(code, 0) + count
            mask_revision = collapsed.revision
        key = dedupe_line(line)
        plain = legacy_dedupe_line(line)
        # 좌표가 있으면 좌표가 신원이다. 좌표를 떼고 비교하면 같은 분의 다른
        # 메시지가 한 줄로 합쳐진다.
        #
        # 좌표가 없으면 가릴 근거가 시각·화자·본문뿐이다. 그래서 좌표 있는 줄과도
        # 견준다 — 소급이 좌표 없이 같은 줄을 다시 보낼 수 있고, 그때 이미 좌표를
        # 달고 들어와 있는 줄과 두 벌이 되면 안 된다.
        if (key if _has_coordinate(line) else plain) in (
            seen if _has_coordinate(line) else seen_plain
        ):
            continue
        seen.add(key)
        seen_plain.add(plain)
        grouped.setdefault(message.ts.astimezone(KST).date(), []).append(line)

    fallback_day = messages[0].ts.astimezone(KST).date() if messages else datetime.now(KST).date()
    fallback_path = directory / "raw" / f"{fallback_day.isoformat()}.md"
    if not grouped:
        return IngestResult(
            fallback_path, 0, skipped_bot, refused,
            mask_counts=dict(mask_counts), mask_revision=mask_revision,
        )

    stamp = datetime.now(KST).strftime("%Y-%m-%dT%H:%M+09:00")
    pending: dict[Path, str] = {}
    for day, lines in sorted(grouped.items()):
        path = directory / "raw" / f"{day.isoformat()}.md"
        text = existing_texts.get(path) or _new_doc(
            workspace,
            channel,
            stable_id,
            day,
            visibility,
            acl or [],
            share_with or [],
            imported_from,
            dm_user,
        )
        body = text.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
        body = re.sub(
            r"^last_ingested:.*$", f"last_ingested: {stamp}", body, count=1, flags=re.MULTILINE
        )
        # 콜백 대신 직접 자른다. 루프 변수를 참조하는 람다는 늦게 불릴 때
        # 값이 어긋날 수 있어(ruff B023) 애초에 만들지 않는다.
        counted = re.search(r"^doc_count:\s*(\d+)\s*$", body, flags=re.MULTILINE)
        if counted:
            body = (
                body[: counted.start()]
                + f"doc_count: {int(counted.group(1)) + len(lines)}"
                + body[counted.end() :]
            )
        # 이 문서에 **가린 것이 있다**는 사실을 남긴다(B-86).
        #
        # 유형과 정책 판만 적는다. 가린 값도, 몇 번째 줄이었는지도 적지 않는다 —
        # 줄 번호가 있으면 그 줄만 들어내 원문 추정을 시작할 수 있다.
        #
        # **지우지 않고 합친다.** 문서는 날마다 덧붙으므로, 오늘 가릴 것이
        # 없었다고 어제의 기록을 지우면 「이 문서에 가린 것이 있나」 가 거짓이 된다.
        if mask_counts:
            body = _merge_mask_frontmatter(body, mask_counts, mask_revision)
        validate(body, path=str(path))
        if not RAW_HEADING_RE.search(body):
            raise SchemaError(f"{path}: '## 원문' 섹션 유실")
        pending[path] = body

    for path, body in pending.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    paths = tuple(pending)
    return IngestResult(
        paths[-1],
        sum(map(len, grouped.values())),
        skipped_bot,
        refused,
        paths,
        mask_counts=dict(mask_counts),
        mask_revision=mask_revision,
    )
