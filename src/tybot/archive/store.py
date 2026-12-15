"""로컬 MD 아카이브 읽기/검색.

환각방지 2겹: 색인이 아니라 **원문 라인**을 반환한다. 답변은 이 라인만 근거로 한다.
v1 평면 파일과 v2 ``workspaces/<ws>/channels/<id>__<name>/raw/<date>.md``를 함께 읽는다.
"""
from __future__ import annotations

import functools
import logging
import os
import re
import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from ..access import RequestContext, can_access
from . import revision_reader

logger = logging.getLogger("tybot.archive.store")
_legacy_warning_counts: dict[Path, int] = {}
_legacy_warning_lock = threading.Lock()

# --- 검색 경로 추적 (B-93: QA 기록에 검색 경로를 남긴다) ---------------------
#
# 한 질문이 `search()` 를 거치며 **어느 경로로 근거를 찾았는지**를 질문별로 모은다.
# 값은 프로세스 전체 계수기가 아니라 ContextVar 에 둔다 — 봇은 질문을 동시에 처리하므로
# 전역 계수기를 전후로 비교하면 다른 질문의 검색이 섞여 들어온다. `begin_search_trail()`
# 을 부르지 않은 호출(콘솔·배치·시험)은 아무것도 모으지 않는다.
#
# 값(코드뿐이다. 질문·본문·경로는 넣지 않는다):
#   exhaustive       보이는 문서 전부를 훑었다(전수 — 줄 수 문턱 이하이거나 VIPBot)
#   index            DB 색인 후보에서 근거를 찾았다
#   scan_no_index    색인을 읽지 못해 파일을 훑었다(장애·미색인)
#   scan_index_empty 색인 후보에서 쓸 줄이 0건이라 파일을 다시 훑었다
#
# 경로와 짝으로 **검색마다 두 숫자**를 남긴다(`search_stats`). 15만 줄 문턱을 숫자로
# 조정하려면 「몇 줄을 볼 때 검색이 몇 ms 걸렸나」가 필요한데, QA 기록의 `elapsed_ms` 는
# 분류·답변 LLM 시간이 섞여 있어 검색만 떼어 볼 수 없다.
#   visible_lines  이 검색이 볼 수 있던 채널 원문 줄 수(질문자 권한·채널 범위 적용 후)
#   ms             `search()` 한 번의 걸린 시간(밀리초, 파일 재훑기 포함)
# 두 목록은 같은 순서·같은 길이다(검색 1회 = 경로 1개 = 숫자 1쌍).
SEARCH_TRAIL_MAX = 16
_search_trail: ContextVar[list[str] | None] = ContextVar(
    "tybot_search_trail", default=None
)
_search_stats: ContextVar[list[dict[str, int]] | None] = ContextVar(
    "tybot_search_stats", default=None
)


# 요약(`AnswerEngine.summarize`)은 `search()` 를 거치지 않고 **기간 스캔**으로 줄을 모은 뒤
# 채널마다 최근 N줄(`max_lines_per_channel`, 기본 60)로 자른다. 그 N 에는 근거가 문서에 없어서
# 얼마나 잘리는지 숫자가 필요하다. 같은 메모장 수명(`begin_search_trail`)을 쓴다.
#   visible_lines    요약이 볼 수 있던 원문 줄 수(권한·워크스페이스 필터 적용 후)
#   window_lines     기간·주제어로 거른 뒤 후보 줄 수
#   used_lines       채널당 상한을 적용한 뒤 실제로 쓴 줄 수(잘린 줄 = window - used)
#   channels         후보 줄이 있던 채널 수
#   capped_channels  그중 상한에 걸려 잘린 채널 수
#   ms               이 스캔만 걸린 시간(밀리초, LLM 제외)
_summary_stats: ContextVar[list[dict[str, int]] | None] = ContextVar(
    "tybot_summary_stats", default=None
)
SUMMARY_STAT_KEYS = (
    "visible_lines", "window_lines", "used_lines", "channels", "capped_channels", "ms",
)


def begin_search_trail() -> None:
    """지금 실행 중인 질문의 검색 경로 메모장을 새로 연다(이전 값은 버린다)."""
    _search_trail.set([])
    _search_stats.set([])
    _summary_stats.set([])


def summary_stats() -> list[dict[str, int]]:
    """요약 스캔마다의 숫자(`SUMMARY_STAT_KEYS`). 메모장을 열지 않았으면 빈 목록."""
    return [dict(item) for item in (_summary_stats.get() or [])]


def note_summary_scan(**counts: int) -> None:
    """요약 기간 스캔 한 번의 숫자를 남긴다. 메모장이 없거나 상한이면 아무것도 안 한다."""
    stats = _summary_stats.get()
    if stats is None or len(stats) >= SEARCH_TRAIL_MAX:
        return
    stats.append({key: max(0, int(counts.get(key, 0))) for key in SUMMARY_STAT_KEYS})


def search_trail() -> list[str]:
    """이 질문이 지금까지 거친 검색 경로(순서대로). 메모장을 열지 않았으면 빈 목록."""
    return list(_search_trail.get() or [])


def search_stats() -> list[dict[str, int]]:
    """검색마다의 `{"visible_lines", "ms"}`(경로와 같은 순서). 메모장을 열지 않았으면 빈 목록."""
    return [dict(item) for item in (_search_stats.get() or [])]


def note_search_path(path: str) -> None:
    """검색 밖 단계(요약 길잡이 등)가 근거를 보탰다고 경로에 남긴다.

    경로와 숫자 목록(`search_stats`)은 같은 순서로 짝을 이룬다 — 같은 함수로 남겨 짝을 지킨다
    (줄 수·시간은 0). 상한도 같다.
    """
    _note_search_path(path, 0)


def _timed_search(fn):
    """`search()` 가 끝날 때 방금 남긴 숫자 쌍에 걸린 시간을 채운다.

    검색 한 번은 숫자 쌍을 **많아야 하나** 남긴다(토큰이 없어 일찍 돌아오면 0개). 메모장이
    없거나 상한에 막혀 안 남겼으면 아무것도 하지 않는다.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        stats = _search_stats.get()
        before = len(stats) if stats is not None else 0
        started = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            if stats is not None and len(stats) > before:
                stats[before]["ms"] = round((time.perf_counter() - started) * 1000)

    return wrapper


def _note_search_path(path: str, visible_lines: int = 0) -> None:
    trail = _search_trail.get()
    if trail is not None and len(trail) < SEARCH_TRAIL_MAX:
        trail.append(path)
        stats = _search_stats.get()
        if stats is not None:
            # ms 는 `search()` 가 끝날 때 채운다. 그 전에 예외로 끝나도 0 으로 남는다.
            stats.append({"visible_lines": max(0, int(visible_lines)), "ms": 0})


def _legacy_changed(root: Path, count: int) -> bool:
    with _legacy_warning_lock:
        key = root.resolve()
        previous = _legacy_warning_counts.get(key, 0)
        _legacy_warning_counts[key] = count
        return bool(count and previous != count)

FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
RAW_HEADING_RE = re.compile(r"^##\s*원문", re.MULTILINE)
SUMMARY_HEADING_RE = re.compile(r"^##\s*요약", re.MULTILINE)
# > [2026-08-12 09:15] 홍길동: 내용
# > [2026-08-12 09:15|1758012345.123456] 홍길동: 내용  ← Slack 메시지 좌표를 함께 적은 줄
RAW_LINE_RE = re.compile(r"^>\s*\[(?P<ts>[^\]]+)\]\s*(?P<speaker>[^:]+):\s*(?P<text>.*)$")

# Slack 메시지 ts(`1758012345.123456`). 이 모양이 아니면 좌표로 쓰지 않는다 —
# 사람이 손으로 적은 값이 permalink 로 나가면 열리지 않는 링크가 출처가 된다.
SLACK_TS_RE = re.compile(r"\A\d{1,12}\.\d{1,8}\Z")


def split_stamp(value: str) -> tuple[str, str]:
    """`2026-09-16 14:23|1758012345.123456` → (표시 시각, Slack 메시지 ts).

    좌표는 **시각 칸 안에** 적는다. 본문 뒤에 붙이면 그 문자열이 원문 텍스트의
    일부가 되고, 검색·요약·인용이 전부 우리가 덧붙인 글자를 원문으로 읽는다
    (원칙 1 — 원문 보존).

    좌표가 없는 옛 줄은 그대로 통과한다. 수집 시점 이전 원문에는 없다.
    """
    head, _, tail = (value or "").partition("|")
    ts = tail.strip()
    return head.strip(), ts if SLACK_TS_RE.match(ts) else ""

# 만들어 낸 channel_id 의 접두사. `writer._stable_channel_id()` 가 Slack ID 를 모를 때
# 붙인다. **여기서 다시 적는 이유는 순환 import 때문이다** — `writer` 가 이 모듈을
# 쓰므로 반대 방향으로 끌어올 수 없다. 값이 갈리면 같은 채널이 다시 둘로 갈리므로
# `tests/test_originals.py` 가 양쪽이 같은지 본다.
SYNTHETIC_ID_PREFIX = "legacy-"


def is_synthetic_channel_id(value: str | None) -> bool:
    """Slack 이 준 ID 가 아니라 우리가 만든 자리표시자인가.

    이 값을 신원으로 쓰면 같은 채널의 v1·v2 문서가 서로 다른 채널이 되고,
    출처가 두 줄 나오고 **권한 메타가 따로 계산된다**(2026-09-07 실제 발생).
    """
    return bool(value) and str(value).startswith(SYNTHETIC_ID_PREFIX)
# 검색어 토큰 규칙은 `search_index.TOKEN_RE` 하나뿐이다.
# 여기에 또 적으면 색인 후보와 파일 스캔이 다른 토큰으로 찾게 되고,
# 그건 에러가 아니라 **같은 질문에 다른 답**으로 나타난다.


def workspace_from_path(path: Path, root: Path | str) -> str:
    """원문 경로에서 워크스페이스 키를 얻는다.

    **깨진 문서의 유일한 단서**다. 프론트매터를 못 읽으면 그 파일이 어느
    워크스페이스 것인지 경로밖에 말해 주지 않고, `unknown` 으로 떨어지면 콘솔에서
    어디를 찾아야 할지 알 수 없다.

    | 모양 | 워크스페이스 |
    |---|---|
    | `workspaces/<ws>/…` · `channels/<ws>/…` | 두 번째 칸 |
    | `<ws>/<채널ID>__<이름>/archive/…` | **첫 칸** |
    | `<ws>/dm/<사용자>/archive/…` | **첫 칸** |
    """
    try:
        parts = path.relative_to(Path(root)).parts
    except ValueError:
        return "unknown"
    if len(parts) >= 2 and parts[0] in {"channels", "workspaces"}:
        return parts[1]
    # 새 구조는 워크스페이스가 **맨 앞**이다. 두 번째 칸으로 그 구조임을 가린다 —
    # 아무 두 칸짜리 경로나 워크스페이스로 읽으면 루트에 떨어진 파일이 가짜
    # 워크스페이스를 만든다.
    if len(parts) >= 2 and (parts[1] == "dm" or "__" in parts[1]):
        return parts[0]
    return "unknown"


@dataclass(frozen=True)
class RawLine:
    """원문 한 줄. 편집 금지 대상."""

    ts: str
    speaker: str
    text: str
    lineno: int
    source_path: Path | None = None
    # Slack 메시지 ts. 있으면 이 줄 하나를 가리키는 permalink 를 만들 수 있다.
    # 수집 경로가 남기지 못한 옛 줄은 빈 문자열이고, 그때는 채널 링크로 내려간다.
    message_ts: str = ""


@dataclass
class ArchiveDoc:
    path: Path
    workspace: str
    channel: str
    visibility: str
    acl: frozenset[str]
    # 이 문서를 넘길 다른 워크스페이스 목록(선택). 비어 있으면 동등 워크스페이스로 안 나간다.
    share_with: frozenset[str]
    last_ingested: str | None
    channel_id: str | None = None
    schema_version: int = 1
    # 값이 있으면 **봇과의 DM 원문**이다. 그 사람 한 명의 작업공간이므로
    # 채널 멤버십이 아니라 본인 여부로 열린다(설계 dm-workspace.md §2).
    dm_user: str | None = None
    # 채널명에서 뽑은 조직 정보(선택). 조직 트리 연결·개편 추적에 쓴다.
    org_code: str | None = None
    org_kind: str | None = None
    org_name: str | None = None
    raw_lines: list[RawLine] = field(default_factory=list)
    # 이 채널에서 **삭제된 메시지 좌표**(`message_ts`). `revision_reader.apply` 가
    # 채운다. 그 메시지에 붙어 있던 첨부 정본은 별도 문서라 원문 줄과 함께 빠지지
    # 않는다 — 첨부 reader 가 이 값을 보고 뺀다.
    removed_message_ts: frozenset[str] = frozenset()

    @property
    def title(self) -> str:
        return self.channel or self.path.stem


@dataclass(frozen=True)
class SearchHit:
    doc: ArchiveDoc
    line: RawLine
    score: int

    def citation(self, *, with_workspace: bool = False) -> str:
        """출처 문자열 (4겹: 출처 강제).

        채널명이 아니라 **조직 이름**으로 보인다 — `[전산팀]공지`. 예전에는
        `[tyit]#팀-전산_abb155-공지` 였는데, 그건 사람이 아니라 우리가 만든
        키라서 출처만 보고 어느 조직 자료인지 알 수 없었다.

        다른 워크스페이스 자료는 **끝에 밝힌다.** 앞자리는 조직이 가져갔지만
        「이건 우리 자료가 아니다」 를 지우면 안 된다(원칙 4).

        보관·삭제된 채널을 근거로 켠 경우에는 `(보관 채널)` 이 붙는다(B-51).
        **조용히 섞지 않는다** — 사람이 출처를 눌러도 채널이 없을 수 있다.
        """
        from ..channel_lifecycle import mark_for
        from ..channels import source_label

        date = self.line.ts.split()[0] if self.line.ts else ""
        source = self.line.source_path or self.doc.path
        tail = f" ({self.doc.workspace})" if with_workspace else ""
        if getattr(self.doc, "dm_user", None):
            # DM 은 조직이 없다. 채널명을 그대로 보이면 `DM:U0BR…` 라는 내부 키가
            # 사람에게 나간다 — 출처는 사람이 읽고 확인하러 갈 수 있어야 한다(원칙 2).
            return f"[DM]나와의 대화{tail}, 📄{source.name}({date})"
        tail += mark_for(self.doc.workspace, self.doc.channel_id, self.doc.channel)
        return f"{source_label(self.doc.channel)}{tail}, 📄{source.name}({date})"


class SchemaError(ValueError):
    """프론트매터/구조 위반. 게시 전 형식 검사에서 사용."""


def _strip_comment(line: str) -> str:
    """인라인 주석 제거. 채널명의 '#'(따옴표/대괄호 안)은 주석이 아니다."""
    quote: str | None = None
    depth = 0
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth = max(0, depth - 1)
        elif ch == "#" and depth == 0 and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def _parse_scalar(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def parse_frontmatter(text: str) -> dict[str, str | list[str]]:
    """의존성 없는 최소 YAML 파서. `key: value` 와 `key: [a, b]` 만 지원."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        raise SchemaError("프론트매터(--- ... ---)가 없다")
    out: dict[str, str | list[str]] = {}
    for raw in m.group(1).splitlines():
        line = _strip_comment(raw).rstrip()
        if not line.strip() or ":" not in line:
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            out[key.strip()] = [_parse_scalar(p) for p in inner.split(",") if p.strip()]
        else:
            out[key.strip()] = _parse_scalar(value)
    return out


REQUIRED_FIELDS = ("workspace", "channel", "visibility", "acl")


def validate(text: str, *, path: str = "<memory>") -> dict[str, str | list[str]]:
    """게시 전 형식 검사. 실패 시 SchemaError — 호출측이 그날 취합을 롤백한다."""
    fm = parse_frontmatter(text)
    missing = [k for k in REQUIRED_FIELDS if k not in fm]
    if missing:
        raise SchemaError(f"{path}: 프론트매터 필수 필드 누락 {missing}")
    if fm.get("visibility") not in ("public", "private"):
        raise SchemaError(f"{path}: visibility 는 public|private 만 허용")
    version = str(fm.get("schema_version") or "1")
    if version not in {"1", "2"}:
        raise SchemaError(f"{path}: 지원하지 않는 schema_version {version}")
    if version == "2":
        missing_v2 = [key for key in ("channel_id", "source_date") if not fm.get(key)]
        if missing_v2:
            raise SchemaError(f"{path}: v2 필수 필드 누락 {missing_v2}")
    if not RAW_HEADING_RE.search(text):
        raise SchemaError(f"{path}: '## 원문' 섹션 없음")
    return fm


def _raw_section(text: str) -> tuple[str, int]:
    """(원문 섹션 본문, 시작 라인 오프셋). 요약 섹션은 근거로 쓰지 않는다."""
    m = RAW_HEADING_RE.search(text)
    if not m:
        return "", 0
    start = m.end()
    offset = text.count("\n", 0, start)
    rest = text[start:]
    nxt = re.search(r"^##\s", rest, re.MULTILINE)
    return (rest[: nxt.start()] if nxt else rest), offset


def load_doc(path: Path) -> ArchiveDoc:
    text = path.read_text(encoding="utf-8")
    fm = validate(text, path=str(path))
    acl_raw = fm.get("acl") or []
    acl = frozenset(acl_raw if isinstance(acl_raw, list) else [acl_raw])
    sw_raw = fm.get("share_with") or []
    share_with = frozenset(sw_raw if isinstance(sw_raw, list) else [sw_raw])
    body, offset = _raw_section(text)
    lines: list[RawLine] = []
    for i, ln in enumerate(body.splitlines(), start=offset + 1):
        m = RAW_LINE_RE.match(ln.strip())
        if m:
            stamp, message_ts = split_stamp(m.group("ts"))
            lines.append(
                RawLine(
                    ts=stamp,
                    speaker=m.group("speaker").strip(),
                    text=m.group("text").strip(),
                    lineno=i,
                    source_path=path,
                    message_ts=message_ts,
                )
            )
    return ArchiveDoc(
        path=path,
        workspace=str(fm["workspace"]),
        channel=str(fm["channel"]),
        visibility=str(fm.get("visibility", "private")),
        acl=acl,
        share_with=share_with,
        last_ingested=str(fm.get("last_ingested")) if fm.get("last_ingested") else None,
        channel_id=str(fm["channel_id"]) if fm.get("channel_id") else None,
        schema_version=int(str(fm.get("schema_version") or "1")),
        dm_user=str(fm["dm_user"]) if fm.get("dm_user") else None,
        raw_lines=lines,
        org_code=str(fm["org_code"]) if fm.get("org_code") else None,
        org_kind=str(fm["org_kind"]) if fm.get("org_kind") else None,
        org_name=str(fm["org_name"]) if fm.get("org_name") else None,
    )


#: 원문 MD 캐시가 들고 있을 **원본 파일 바이트** 상한의 기본값.
#:
#: 메모리에 올라간 모양은 파일보다 크다 — 실측 **2.43 배**(합성 7MB → 상주 16.9MB).
#: 줄 하나가 `RawLine` 객체 하나가 되기 때문이다. 그래서 상한을 「파일 바이트」로
#: 세고 배수는 여기 적어 둔다. 128MiB 면 상주 약 **311MiB** 다.
#:
#: 첨부 캐시(`attachment_reader.DEFAULT_CACHE_MB`, 192MiB → 상주 약 478MiB)와
#: `MemoryHigh` 를 **같이** 봐야 한다. 둘을 따로 올리면 유닛 상한에 먼저 닿아
#: 조용히 느려진다(회수 압력). 계산은 검증 문서에 적었다.
DEFAULT_ARCHIVE_CACHE_MB = 128

#: 파일 바이트 → 상주 바이트 실측 배수. 상한을 고를 때 쓰라고 남긴다.
ARCHIVE_RESIDENT_RATIO = 2.43

#: 없어진 파일을 치우려고 존재 확인을 도는 주기(넣은 횟수 기준).
#: 바이트 상한이 이미 무한 증가를 막으므로 이건 **빨리 돌려주기** 용이다.
SWEEP_EVERY = 512

#: 「상한보다 크다」 를 기억해 둘 경로 수. 이력도 무한히 쌓이면 안 된다.
OVERSIZE_HISTORY = 256


def _archive_cache_bytes() -> int:
    raw = (os.getenv("TYBOT_ARCHIVE_CACHE_MB") or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_ARCHIVE_CACHE_MB
    except ValueError:
        value = DEFAULT_ARCHIVE_CACHE_MB
    return max(0, value) * 1024 * 1024


@dataclass(frozen=True)
class RawCacheStats:
    """원문 캐시의 누적 계수. 경로와 원문은 감사 범위에 넣지 않는다."""

    lookups: int
    hits: int
    misses: int
    invalidations: int
    evictions: int
    bypasses: int


class RawCache:
    """원문 MD 파싱 결과를 **파일 지문**으로 기억한다. 상한은 바이트다.

    ## 왜 바꿨나 (2026-11-02 OOM 후속)

    예전 상한은 **개수 4096** 이었고, 넘쳤을 때 치우는 것은 **없어진 파일뿐**이었다.
    살아 있는 원문이 4096개 이하면 **파일이 아무리 커도 전부 상주**한다. 이번
    OOM 의 직접 원인은 첨부였지만 같은 계열의 위험이 여기 남아 있었다.

    개수로 막으면 「몇 개인가」 를 세는데 메모리는 「몇 바이트인가」 로 쓰인다.
    둘이 어긋나는 쪽이 늘 사고다.

    ## 상한보다 큰 파일 한 장은 들고 있지 않는다

    「마지막 한 장은 남긴다」 로 두면 그 한 장이 상한을 무시하고 상주한다 —
    상한을 둔 이유가 큰 파일인데 그 경우에만 상한이 꺼지는 꼴이다. 돌려주기는
    한다. **근거는 사라지지 않고**, 다음 호출이 그 파일만 다시 읽을 뿐이다.

    ## 형식 위반은 사유 문자열로 계속 캐시한다

    문자열은 길이가 곧 비용이라 따로 센다. 큰 파일이 깨졌을 때도 **사유는
    캐시된다** — 안 그러면 호출마다 그 큰 파일을 다시 열어 다시 거절한다.

    ## 같은 파일을 둘이 동시에 파싱하지 않는다

    캐시가 채워지기 전에 두 요청이 같은 파일을 만나면 둘 다 헛걸음하고 같은
    본문이 **두 벌** 올라간다. 경로마다 문을 두어 먼저 온 쪽만 만든다.

    ## 경로를 로그에 넣지 않는다

    상한 초과는 **건수와 바이트만** 남긴다. 아카이브 경로에는 채널명이 들어 있고,
    채널명은 조직 이름이다. 어느 파일인지는 `oversize` 로 **메모리에서만** 본다 —
    로그는 장애 때 통째로 퍼 날라지는 자리다.
    """

    def __init__(self, max_bytes: int | None = None) -> None:
        self._max = _archive_cache_bytes() if max_bytes is None else max(0, max_bytes)
        self._lock = threading.Lock()
        # path -> (지문, 비용 바이트, ArchiveDoc | str)
        self._items: dict[Path, tuple[tuple[int, int], int, object]] = {}
        self._bytes = 0
        self._puts = 0
        self._gates: dict[Path, list] = {}
        #: 상한보다 커서 못 넣은 경로 → 지문. **지문만** 둔다(본문은 없다).
        self.oversize: dict[Path, tuple[int, int]] = {}
        self._oversize_logged = 0
        self._lookups = 0
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._evictions = 0
        self._bypasses = 0

    @property
    def held_bytes(self) -> int:
        with self._lock:
            return self._bytes

    @property
    def held_files(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def gates_open(self) -> int:
        with self._lock:
            return len(self._gates)

    @property
    def stats(self) -> RawCacheStats:
        with self._lock:
            return RawCacheStats(
                lookups=self._lookups,
                hits=self._hits,
                misses=self._misses,
                invalidations=self._invalidations,
                evictions=self._evictions,
                bypasses=self._bypasses,
            )

    # -- 상한 ------------------------------------------------------------
    @staticmethod
    def _cost(result: object, size: int) -> int:
        """이 항목이 쥐는 비용. 파싱 결과는 파일 크기, 사유 문자열은 길이."""
        return len(result) if isinstance(result, str) else size

    def _put(self, path: Path, fingerprint: tuple[int, int], result: object) -> None:
        cost = self._cost(result, fingerprint[1])
        sweep = False
        with self._lock:
            old = self._items.pop(path, None)
            if old is not None:
                self._bytes -= old[1]
            if self._max <= 0 or cost > self._max:
                self._bypasses += 1
                if self._max > 0 and self.oversize.get(path) != fingerprint:
                    self.oversize[path] = fingerprint
                    self._note_oversize(cost)
                return
            self.oversize.pop(path, None)
            self._items[path] = (fingerprint, cost, result)
            self._bytes += cost
            self._puts += 1
            # dict 는 삽입 순서를 지키므로 맨 앞이 가장 오래 안 쓴 것이다.
            # 방금 넣은 것 자체가 상한 안이라 이 고리는 반드시 멈춘다.
            while self._bytes > self._max and self._items:
                oldest = next(iter(self._items))
                if oldest == path:
                    break
                self._bytes -= self._items.pop(oldest)[1]
                self._evictions += 1
            sweep = self._puts % SWEEP_EVERY == 0
        if sweep:
            self._sweep_missing()

    def _note_oversize(self, cost: int) -> None:
        """상한 초과를 **건수와 바이트로만** 알린다. 경로는 넣지 않는다."""
        while len(self.oversize) > OVERSIZE_HISTORY:
            self.oversize.pop(next(iter(self.oversize)))
        self._oversize_logged += 1
        logger.warning(
            "원문 %d개가 캐시 상한보다 커서 캐시되지 않는다 "
            "(이번 %d bytes > 상한 %d) — TYBOT_ARCHIVE_CACHE_MB 로 올린다",
            self._oversize_logged, cost, self._max,
        )

    def _drop(self, paths) -> None:
        with self._lock:
            for path in paths:
                entry = self._items.pop(path, None)
                if entry is not None:
                    self._bytes -= entry[1]
                    self._invalidations += 1
                self.oversize.pop(path, None)

    def _sweep_missing(self) -> None:
        """없어진 파일의 자리를 돌려준다. 바이트 상한과 별개로 **빨리** 치운다."""
        with self._lock:
            paths = list(self._items)
        gone = [p for p in paths if not p.exists()]
        if gone:
            self._drop(gone)

    def prune(self, keep) -> None:
        """지금 보이는 파일 밖의 항목 중 **없어진 것**을 치운다.

        보이지 않는다고 지우지 않는다 — DM 은 요청마다 범위가 달라서, 안 보이는
        것을 지우면 매 호출이 서로의 캐시를 무효로 만든다.
        """
        keep = set(keep)
        with self._lock:
            extra = [p for p in self._items if p not in keep]
        gone = [p for p in extra if not p.exists()]
        if gone:
            self._drop(gone)

    # -- 경로별 문 --------------------------------------------------------
    @contextmanager
    def _gate(self, path: Path):
        with self._lock:
            gate = self._gates.get(path)
            if gate is None:
                gate = self._gates[path] = [threading.Lock(), 0]
            gate[1] += 1
        gate[0].acquire()
        try:
            yield
        finally:
            gate[0].release()
            with self._lock:
                gate[1] -= 1
                if gate[1] <= 0:
                    self._gates.pop(path, None)

    def _peek(self, path: Path, fingerprint: tuple[int, int]):
        with self._lock:
            entry = self._items.get(path)
            if entry is None:
                return None
            if entry[0] != fingerprint:
                # 지문이 달라졌다. 자리를 바로 돌려준다 — 어차피 못 쓴다.
                self._bytes -= self._items.pop(path)[1]
                self._invalidations += 1
                return None
            self._items[path] = self._items.pop(path)
            return entry

    def get(self, path: Path, fingerprint: tuple[int, int], build):
        """캐시된 파싱 결과. 없으면 `build()` — 같은 경로는 한 번만 만든다."""
        with self._lock:
            self._lookups += 1
        entry = self._peek(path, fingerprint)
        if entry is not None:
            with self._lock:
                self._hits += 1
            return entry[2]
        with self._gate(path):
            # 문 앞에서 기다리는 동안 앞사람이 채웠을 수 있다. 다시 본다 —
            # 이 재확인이 없으면 문은 순서만 세울 뿐 중복 파싱을 못 막는다.
            entry = self._peek(path, fingerprint)
            if entry is not None:
                with self._lock:
                    self._hits += 1
                return entry[2]
            with self._lock:
                self._misses += 1
            result = build()
            self._put(path, fingerprint, result)
            return result


#: `_scan` 이 중간에 들고 있을 후보 배수. 최종 상한의 몇 배까지 쥐고 있다가
#: `_rank` 로 추린다. 넉넉히 두는 이유는 추리는 비용을 자주 치르지 않기 위해서고,
#: 묶어 두는 이유는 흔한 낱말 하나가 아카이브 전체를 객체로 만들기 때문이다.
SCAN_KEEP_FACTOR = 64

#: 「이 첨부 경로는 색인에 있다」 를 기억하는 시간(초)과 상한(B-111 P0-7). 0줄은 기억하지 않는다.
INDEXED_SEEN_TTL_S = 60.0
INDEXED_SEEN_MAX = 200_000


class _RelPaths:
    """한 번의 조회 안에서 쓰는 경로 변환 표.

    줄마다 `rel_path()` 를 부르면 **같은 파일 경로 문자열이 줄 수만큼 새로
    만들어진다.** 한 질문이 검색을 수십 번 하면 그 쓰레기도 수십 배가 된다
    (2026-11-02 OOM). 파일 수는 줄 수보다 훨씬 적으므로 파일 단위로 기억한다.
    """

    __slots__ = ("_root", "_seen")

    def __init__(self, root: Path) -> None:
        self._root = root
        self._seen: dict[Path, str] = {}

    def of(self, path: Path) -> str:
        from ..search_index import rel_path

        got = self._seen.get(path)
        if got is None:
            got = self._seen[path] = rel_path(path, self._root)
        return got


@dataclass
class SearchLanes:
    """lane 별 검색 결과(B-111). 채팅 원문과 첨부 본문을 **따로** 줄 세운 두 목록과 숫자.

    두 목록은 각각 `limit` 까지다. `merged()` 는 예전 한 순위표와 같은 규칙으로 합친 것이고,
    답변 엔진은 두 목록을 질문 유형대로 다시 합친다(`evidence_lanes.arrange`). 숫자(`stats`)
    에는 본문·경로를 넣지 않는다 — QA 기록으로 간다.
    """

    limit: int = 20
    per_document: int = 0
    preferred_workspaces: frozenset[str] = frozenset()
    chat: list[SearchHit] = field(default_factory=list)
    attachments: list[SearchHit] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    def _ranked(self, hits: list[SearchHit]) -> list[SearchHit]:
        return ArchiveStore._rank(
            hits,
            self.limit,
            preferred_workspaces=self.preferred_workspaces,
            per_document=self.per_document,
        )

    def set_chat(self, hits: list[SearchHit]) -> None:
        self.stats["chatCandidates"] = len(
            {(str(h.line.source_path or h.doc.path), h.line.lineno) for h in hits}
        )
        self.chat = self._ranked(hits)

    def set_attachments(self, hits: list[SearchHit]) -> None:
        self.stats["attachmentCandidates"] = len(
            {(str(h.line.source_path or h.doc.path), h.line.lineno) for h in hits}
        )
        self.attachments = self._ranked(hits)

    def note_rejected(self, reasons) -> None:
        if not reasons:
            return
        merged = dict(self.stats.get("attachmentRejectedByReason") or {})
        for code, count in reasons.items():
            merged[code] = merged.get(code, 0) + int(count)
        self.stats["attachmentRejectedByReason"] = dict(sorted(merged.items()))

    def without(self, drop) -> int:
        """`drop(hit)` 이 참인 줄을 두 lane 에서 뺀다. 뺀 수를 돌려준다."""
        before = len(self.chat) + len(self.attachments)
        self.chat = [h for h in self.chat if not drop(h)]
        self.attachments = [h for h in self.attachments if not drop(h)]
        return before - len(self.chat) - len(self.attachments)

    def merged(self, limit: int | None = None) -> list[SearchHit]:
        """예전 `search()` 결과 — 두 lane 을 한 순위로(점수 → 최근순, 문서당 상한)."""
        return ArchiveStore._rank(
            [*self.chat, *self.attachments],
            self.limit if limit is None else limit,
            preferred_workspaces=self.preferred_workspaces,
            per_document=self.per_document,
        )


#: 내용 정리·요약 요청에서 지목 문서가 여는 첫머리 줄 수(`named_attachment_hits`). 구조 구간
#: 상한(`evidence_lanes.DOC_EXPAND_MAX`)과 같다 — 근거 자리를 문서 하나가 다 먹지 않게.
NAMED_DIGEST_OPENING_LINES = 24


@dataclass
class NamedAttachments:
    """질문이 이름으로 지목한 첨부의 본문 줄과, 본문을 못 쓴 지목 파일(B-111)."""

    hits: list[SearchHit] = field(default_factory=list)
    found: list[str] = field(default_factory=list)
    unresolved: list[tuple[str, str]] = field(default_factory=list)
    #: `unresolved` 와 같은 순서의 **고정 코드**(`evidence_lanes.UNRESOLVED_LABELS` 키).
    #: 로그·QA 는 이것만 싣는다 — 파일 이름·사람 낱말은 싣지 않는다.
    unresolved_codes: list[str] = field(default_factory=list)
    docs_read: int = 0
    #: 확정된 rhwp 관계로 「보고서.hwp → 보고서.pdf」 별칭을 연 정본 수(B-111 2단계).
    rhwp_alias_docs: int = 0


def _rhwp_aliases(root, scopes, removed) -> tuple[list | None, dict[tuple[str, str, str], str]]:
    """보이는 채널의 확정된 rhwp 관계 — `(workspace, channel_id, PDF file_id) → 원본 HWP 이름`.

    staging 을 못 읽으면 별칭이 없다(관계를 모르면 잇지 않는다). 첫 값은 읽은 staging 항목 —
    같은 질문의 미확인 사유 판정이 다시 훑지 않게 돌려준다.
    """
    from .. import attachment_review
    from . import rhwp_link

    try:
        staged = attachment_review.scan(root)
    except Exception:  # 별칭을 못 열어도 이름 그대로 찾는다
        logger.warning("rhwp 관계를 읽지 못했다", exc_info=True)
        return None, {}
    relations = rhwp_link.resolve(rhwp_link.visible(staged, scopes), removed=removed)
    return staged, relations.source_names()


#: 파일 탭 복구본의 최신성 확인이 오래돼 근거에서 뺀 파일의 표시(B-113, `file_freshness`).
FRESHNESS_UNVERIFIED_LABEL = "공유 상태 확인 안 됨(콘솔 파일 복구로 다시 확인)"


def _recovered_unverified(item) -> bool:
    """staging 항목이 파일 탭 복구본이고 최신성이 「확인 안 됨」 인가."""
    from . import file_freshness

    meta_path = getattr(item, "meta_path", None)
    if meta_path is None or Path(meta_path).parent.parent.name != "staging":
        return False
    base = Path(meta_path).parents[2]
    file_id = str(getattr(item, "file_id", "") or "")
    return (
        file_freshness.is_recovered(base, file_id)
        and file_freshness.verdict(base, file_id) == file_freshness.REJECT_UNVERIFIED
    )


class ArchiveStore:
    """v1/v2 원문 MD 파일을 논리 채널 단위로 합쳐 제공한다.

    파싱 결과는 **파일 mtime·크기 기준으로 캐시**한다. 한 질문을 처리하는 동안
    `visible_docs()` 가 여러 번 불리고(검색 → 0건이면 제목 목록), 매번 전 파일을 다시
    읽으면 문서 수에 비례해 느려진다. 수집기는 append 만 하므로 mtime 이 바뀌면
    그 파일만 다시 읽으면 된다.

    캐시는 워크스페이스 봇들이 공유하는 인스턴스에 얹히므로 락으로 감싼다.
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        # 원문 MD 파싱 결과. **개수가 아니라 바이트**로 묶인다(`RawCache`).
        self._cache = RawCache()
        # 첨부 정본도 같은 방식으로 캐시한다. 2026-11-02 OOM 전까지 여기만
        # 빠져 있어서, 한 질문이 첨부 전체를 수십 번 다시 읽고 다시 줄 객체로
        # 만들었다(`attachment_reader.DocCache` 머리말).
        from . import attachment_reader

        self._attachments = attachment_reader.DocCache()
        # 첨부 경로 목록(디렉터리 시각으로 확인)과 「색인에 있다」 확인 결과(B-111 P0-7).
        # 둘 다 권한 판정이 아니다 — 범위는 매 요청의 `visible_channel_docs` 로 정한다.
        from .attachment_inventory import AttachmentInventory

        self._inventory = AttachmentInventory(self.root)
        self._indexed_lock = threading.Lock()
        self._indexed_seen: dict[str, float] = {}

    def cache_stats(self) -> dict[str, int]:
        """감사 기록용 누적 계수. 파일 경로·질문·본문은 포함하지 않는다."""
        raw = self._cache.stats
        attachments = self._attachments.stats
        return {
            "raw_lookups": raw.lookups,
            "raw_hits": raw.hits,
            "raw_misses": raw.misses,
            "raw_invalidations": raw.invalidations,
            "raw_evictions": raw.evictions,
            "raw_bypasses": raw.bypasses,
            "attachment_lookups": attachments.lookups,
            "attachment_hits": attachments.hits,
            "attachment_misses": attachments.misses,
            "attachment_invalidations": attachments.invalidations,
            "attachment_evictions": attachments.evictions,
            "attachment_bypasses": attachments.bypasses,
        }

    def _files(self, *, dm_scope: str = "") -> list[Path]:
        """원문 파일 목록. **DM 은 기본으로 빼고 센다.**

        `dm_scope` 는 셋 중 하나다.

        | 값 | 읽는 DM |
        |---|---|
        | `""` (기본) | 없음 |
        | 사용자 ID | **그 사람 것만** |
        | `"*"` | 전부 (색인 재빌드 전용) |

        남의 DM 을 「읽고 나서 거르는」 구조를 만들지 않는다. 거르는 코드가 한 번
        어긋나면 그건 오류가 아니라 **개인 기록 노출**로 나타나고, 실제로 그렇게
        샜다 — `_merge()` 가 `dm_user` 를 떨어뜨려 통합조회 권한에 열렸다
        (2026-09-18 구현 중 발견). 그래서 애초에 파일을 열지 않는다.

        채널을 훑는 기존 소비자(콘솔 목록·채널 헬스·조직 매핑·요약 검토)는 기본값
        덕분에 한 줄도 고치지 않아도 개인 기록을 보지 않는다(설계 dm-workspace.md §3).
        """
        v2 = self.root / "workspaces"
        legacy = self.root / "channels"
        # v2를 먼저 읽어 v1과 같은 라인이 있으면 새 경로를 출처로 남긴다.
        files = sorted(v2.glob("*/channels/*/raw/*.md")) if v2.is_dir() else []
        # Archiver shadow v3 is opt-in; the live v2 layout remains readable.
        files.extend(sorted(self.root.glob("*/*__*/archive/raw/*.md")))
        # 구조 1 — 채널당 파일 하나(`channels/<slug>__<id>.md`). 아직 수집이 쓰지
        # 않는 모양이라 운영 아카이브에는 하나도 없다. 그런데 읽는 쪽이 이걸 모르면
        # 구조 1 로 만든 아카이브가 **오류 없이 통째로 안 보인다** — 파일은 있고
        # 검색만 비어서, 실측이 「구조 1 이 빠르다」 로 나온다(아무것도 안 읽으니까).
        # 구조를 고르기 전에 두 배치를 같은 눈으로 읽을 수 있어야 한다.
        if v2.is_dir():
            files.extend(sorted(v2.glob("*/channels/*.md")))
        if dm_scope:
            from .writer import _slugify

            who = "*" if dm_scope == "*" else _slugify(dm_scope)
            if v2.is_dir():
                files.extend(sorted(v2.glob(f"*/dm/{who}/raw/*.md")))
            # Archiver 개인별 경로(B-68, `shadow_paths.dm_archive_dir`).
            # **`dm_scope` 안에서만 읽는다.** 위의 채널 글롭은
            # `<ws>/<id>__<이름>/archive/...` 라 이 경로를 잡지 못한다 — 개인 기록이
            # 채널 목록에 섞이지 않는 것이 필터가 아니라 경로의 성질이어야 한다.
            files.extend(sorted(self.root.glob(f"*/dm/{who}/archive/raw/*.md")))
        if legacy.is_dir():
            legacy_files = sorted(legacy.glob("*/*.md"))
            files.extend(legacy_files)
            # 수집은 v2 로만 쓴다(`writer.py`). v1 은 전환 전 원문이 남아 있는 동안만
            # 읽는다. 이 글롭을 떼는 날 **파일은 그대로 있고 근거만 사라진다** —
            # 그 조용함을 막으려고, 아직 남아 있다는 사실을 기동 로그에 남긴다.
            if _legacy_changed(legacy, len(legacy_files)):
                logger.warning(
                    "v1 아카이브 %d개 파일이 아직 답변 근거로 쓰인다 (%s). "
                    "`scripts/diagnose_collection.py` 로 v2 이전 여부를 확인하라 — "
                    "이 경로를 떼기 전에 옮겨야 근거가 줄지 않는다.",
                    len(legacy_files), legacy,
                )
        return files

    def legacy_files(self) -> list[Path]:
        """운영 루트에 **아직 남아 있는 옛 구조** 파일.

        최종 운영 루트는 하나이고, 그 아래에는 Archiver 의 새 구조만 남는다. 옛
        자료는 루트 **밖**으로 백업한다 — 지우지 않는다.

        옮기기 전에 셀 수 있어야 한다. 「0 건」 을 확인하지 않고 옛 글롭을 떼면
        **파일은 그대로 있고 근거만 사라진다.** 반대로 안 떼면 옮긴 뒤에도 코드가
        두 구조를 읽는 것처럼 보인다.

        **원문만 세지 않는다.** 첨부 정본은 `attachment_reader.source_files()` 가
        따로 읽어 근거 문서로 붙인다(`source_docs()` 의 `channels + archive_docs`).
        raw 는 옮겼는데 첨부 정본이 남아 있으면, 0 을 보고 글롭을 뗀 뒤에도 그
        자료가 답변에 계속 나온다 — 또는 그 반대로 조용히 사라진다.

        DM 도 센다. **열지는 않는다** — 경로만 보면 되고, 여는 순간 사람이 특정되지
        않은 경로가 개인 기록을 읽은 셈이 된다.
        """
        v2 = self.root / "workspaces"
        legacy = self.root / "channels"
        found: list[Path] = []
        if v2.is_dir():
            found.extend(v2.glob("*/channels/*/raw/*.md"))
            found.extend(v2.glob("*/channels/*.md"))
            found.extend(v2.glob("*/dm/*/raw/*.md"))
            # 옛 첨부 정본. 새 구조는 채널 디렉터리 **안**(`<id>__<이름>/archive/
            # attachments/`)이라 이 글롭에 걸리지 않는다.
            found.extend(v2.glob("*/channels/*/attachments/*/*.md"))
        if legacy.is_dir():
            found.extend(legacy.glob("*/*.md"))
        return sorted(found)

    def source_files(self) -> list[Path]:
        """점검·마이그레이션용 실제 원문 파일 목록."""
        return self._files()

    def _load(self, path: Path) -> ArchiveDoc | str:
        """캐시된 파싱 결과. 형식 위반은 사유 문자열로 캐시한다(재파싱 낭비 방지)."""
        try:
            st = path.stat()
        except OSError as e:
            return f"{path}: 읽을 수 없다 ({e})"

        def build() -> ArchiveDoc | str:
            try:
                return load_doc(path)
            except SchemaError as e:
                return str(e)

        return self._cache.get(path, (st.st_mtime_ns, st.st_size), build)

    def docs(self, *, dm_scope: str = "") -> list[ArchiveDoc]:
        """일반 근거 문서. 내부에서 항상 ``revision_reader.apply`` 를 거친다."""
        return self._docs(dm_scope=dm_scope)

    def _docs(
        self,
        *,
        dm_scope: str = "",
        predicate=None,
        include_attachments: bool = True,
    ) -> list[ArchiveDoc]:
        loaded = self.source_docs(dm_scope=dm_scope)

        # 같은 이름의 문서에 **진짜 Slack ID** 가 있으면 그 ID 로 묶는다.
        # 마이그레이션 전후 원문이 답변에 두 벌로 들어가지 않게 하는 장치다.
        #
        # **만들어 낸 ID(`legacy-…`)를 신원으로 쓰지 않는다.** 그건 디렉터리 이름용
        # 자리표시자인데, 프론트매터에 실려 여기까지 오면 같은 채널이 둘로 갈린다.
        # 갈리면 출처가 두 줄 나오고, 더 나쁘게는 **권한 메타가 따로 계산된다** —
        # `visibility`·`acl`·`share_with` 를 그룹마다 정하므로 같은 채널이 한쪽으로는
        # 보이고 다른 쪽으로는 안 보일 수 있다(2026-09-07 실제 발생).
        #
        # **빈 표시명은 별칭이 되지 않는다**(B-61). `channel: #이름` 을 따옴표 없이
        # 적으면 프론트매터 파서가 `#` 를 주석으로 읽어 표시명이 빈 문자열이 된다.
        # 그 상태로 별칭을 만들면 표시명이 빈 문서 전부가 같은 키를 공유하고,
        # 진짜 ID 가 하나뿐일 때 **서로 관계없는 문서가 그 채널의 근거가 된다.**
        # 2026-09-17 QC 에서 다른 채널의 내용이 요약에 들어간 경로가 이것이다.
        real_id_sets: dict[tuple[str, str], set[str]] = {}
        for doc in loaded:
            if not doc.channel:
                continue
            if doc.channel_id and not is_synthetic_channel_id(doc.channel_id):
                real_id_sets.setdefault((doc.workspace, doc.channel), set()).add(doc.channel_id)
        # A display name is only a safe migration alias when it identifies exactly one
        # real Slack channel. Renamed channels can share a historical display name.
        real_ids = {
            key: next(iter(ids)) for key, ids in real_id_sets.items() if len(ids) == 1
        }
        grouped: dict[tuple[str, str], list[ArchiveDoc]] = {}
        for doc in loaded:
            own = doc.channel_id
            if own and is_synthetic_channel_id(own):
                own = None
            alias = real_ids.get((doc.workspace, doc.channel)) if doc.channel else None
            identity = own or alias or doc.channel_id or doc.channel
            if not identity:
                # 진짜 ID 도 표시명도 없다. **어느 채널에도 붙이지 않는다** —
                # 가까운 채널로 밀어 넣으면 그 채널 검토자가 본 적 없는 자료를
                # 승인하게 된다. 자기 파일 경로를 신원으로 삼아 혼자 남는다.
                identity = f"unidentified:{doc.path}"
                logger.warning(
                    "채널을 식별할 수 없는 원문 문서라 어느 채널에도 붙이지 않는다: %s",
                    doc.path,
                )
            grouped.setdefault((doc.workspace, identity), []).append(doc)
        merged = [self._merge(parts) for parts in grouped.values()]
        if predicate is not None:
            # 요청 경로에서는 ACL을 revision DB 조회보다 먼저 적용한다. 그렇지 않으면
            # 최종 답에는 안 들어가더라도 다른 워크스페이스 문서의 revision 상태를
            # 불필요하게 읽고 경고까지 남긴다.
            merged = [doc for doc in merged if predicate(doc)]
        # **수정·삭제된 줄은 여기서 빠진다.** 한 자리에서 거르는 이유는 직접
        # 조회와 색인 조회가 같은 결과를 내야 하기 때문이다 — 색인 경로도
        # `visible_docs` 가 준 문서에서 줄을 찾는다(`_scan`·`candidates`).
        #
        # 감사 조회는 `audit_docs()` 로 간다. 같은 함수에 플래그를 두면 호출부
        # 하나가 기본값을 잘못 줘서 지워진 문장이 답변에 나간다.
        channels = [revision_reader.apply(doc) for doc in merged]
        if not include_attachments:
            return channels
        # 첨부 정본은 **별도 문서**로 붙인다. 채널 문서에 합치면 사람 발언과
        # 문서 본문이 한 줄기가 되고, 문서의 8월 금액과 사람이 9월에 정정한
        # 금액이 같은 목록에 오른다(절대 원칙 7 이 막으려던 것).
        #
        # 중복 방지는 `channels` 를 넘겨 판정한다 — 분리 스위치가 꺼져 있는 동안
        # 같은 본문이 raw 에도 있기 때문이다.
        from . import attachment_reader

        attachments = attachment_reader.archive_docs(
            self.root, channels, cache=self._attachments
        )
        if predicate is not None:
            attachments = [doc for doc in attachments if predicate(doc)]
        return channels + attachments

    def audit_docs(self, *, dm_scope: str = "") -> list[ArchiveDoc]:
        """**전부** 돌려준다 — 과거 revision 포함. 감사 조회 전용.

        일반 답변 경로는 절대 이걸 부르지 않는다. 부르면 지워진 문장이 근거가
        되고, 그건 지운 사람의 뜻을 뒤집는 것이다.
        """
        loaded = self.source_docs(dm_scope=dm_scope)
        grouped: dict[tuple[str, str], list[ArchiveDoc]] = {}
        for doc in loaded:
            grouped.setdefault(
                (doc.workspace, doc.channel_id or doc.channel), []
            ).append(doc)
        from . import attachment_reader

        merged = [self._merge(parts) for parts in grouped.values()]
        # 감사에서는 **전부** 본다 — 과거 revision, 실패·부분 변환본까지.
        return merged + attachment_reader.audit_archive_docs(self.root)

    def source_docs(self, *, dm_scope: str = "") -> list[ArchiveDoc]:
        """실제 원문 파일별 문서. 콘솔 파일 목록과 점검에 사용한다.

        DM 은 기본으로 빠진다(`_files`). 켜는 곳은 답변 권한 필터와 색인뿐이다.
        """
        files = self._files(dm_scope=dm_scope)
        loaded: list[ArchiveDoc] = []
        for p in files:
            got = self._load(p)
            # 조용한 0건이 가장 위험 — 형식 위반은 건너뛰되 broken() 으로 감지 가능하게 남긴다.
            if isinstance(got, ArchiveDoc):
                loaded.append(got)
        # 없어진 파일의 자리를 돌려준다. 바이트 상한이 이미 무한 증가를 막지만,
        # 지운 원문이 살아 있는 원문의 자리를 차지하고 있을 이유는 없다.
        self._cache.prune(files)
        return loaded

    @staticmethod
    def _merge(parts: list[ArchiveDoc]) -> ArchiveDoc:
        """같은 채널의 일자 파일을 합친다. 권한 메타가 엇갈리면 막는 쪽으로 합친다."""
        newest = max(
            parts,
            key=lambda doc: (
                doc.last_ingested or "",
                max((line.ts for line in doc.raw_lines), default=""),
            ),
        )
        # ACL의 채널명은 이름 변경 전후 값이 함께 남을 수 있다. 같은 Slack 채널 ID로
        # 묶인 문서만 합치므로 현재 멤버십 이름과 겹치도록 합집합을 쓴다.
        acl: set[str] = set()
        share_with = set(parts[0].share_with)
        for doc in parts:
            acl.update(doc.acl)
        for doc in parts[1:]:
            share_with.intersection_update(doc.share_with)

        # **좌표가 있으면 좌표가 그 메시지의 신원이다.**
        #
        # 전에는 `(표시시각, 화자, 본문)` 으로만 합쳤다. 그러면 같은 분에 같은
        # 사람이 같은 말을 두 번 한 것이 한 줄로 보인다 — 「네」, 「확인했습니다」 는
        # 한 회의에서 몇 번이고 나온다. 사람이 두 번 말한 것이 한 번으로 보이고,
        # 그 차이는 파일을 직접 열기 전에는 안 드러난다(절대 원칙 1).
        lines: list[RawLine] = []
        seen: dict[tuple[str, str, str, str], int] = {}
        #: 좌표 없는 줄이 들어간 자리. 같은 말의 좌표 있는 줄이 나타나면 뺀다.
        uncoordinated_at: dict[tuple[str, str, str], int] = {}
        #: 그 말에 좌표 있는 줄이 하나라도 있었나.
        coordinated_plain: set[tuple[str, str, str]] = set()
        for doc in parts:
            for line in doc.raw_lines:
                plain = (line.ts, line.speaker, line.text)
                key = (*plain, line.message_ts)
                if key in seen:
                    # 같은 좌표의 재수집. 좌표가 없는 줄끼리도 여기서 걸린다 —
                    # 그때는 시각·화자·본문이 유일한 신원이기 때문이다.
                    continue
                seen[key] = len(lines)
                lines.append(line)
                if line.message_ts:
                    coordinated_plain.add(plain)
                else:
                    uncoordinated_at[plain] = len(lines) - 1

        # 좌표 없는 옛 줄과 좌표 있는 줄이 같은 말로 함께 있으면 **좌표 있는 쪽을
        # 남긴다.** 없는 쪽을 남기면 출처가 조용히 채널 링크로 내려앉는다.
        #
        # 빼는 것은 **좌표 없는 줄 하나**뿐이다. 그 줄을 근거로 좌표 있는 줄들을
        # 합치지 않는다 — 옛 줄 하나로는 서로 다른 두 메시지를 구분할 수 없고,
        # 합치면 사람이 한 말이 사라진다.
        dropped = {
            at for plain, at in uncoordinated_at.items() if plain in coordinated_plain
        }
        if dropped:
            lines = [line for at, line in enumerate(lines) if at not in dropped]
        lines.sort(key=lambda line: (line.ts, str(line.source_path), line.lineno))
        return ArchiveDoc(
            path=newest.path,
            workspace=newest.workspace,
            channel=newest.channel,
            visibility="public" if all(d.visibility == "public" for d in parts) else "private",
            acl=frozenset(acl),
            share_with=frozenset(share_with),
            last_ingested=max((d.last_ingested or "" for d in parts), default="") or None,
            # **진짜 Slack ID 를 앞세운다.** 첫 번째 값을 그냥 쓰면 파일 이름 순서에
            # 따라 `legacy-…` 가 대표 ID 가 되고, 그 값이 콘솔·색인·조직 매핑으로
            # 흘러가 같은 채널이 또 둘로 보인다.
            channel_id=next(
                (
                    d.channel_id
                    for d in parts
                    if d.channel_id and not is_synthetic_channel_id(d.channel_id)
                ),
                next((d.channel_id for d in parts if d.channel_id), None),
            ),
            schema_version=max(d.schema_version for d in parts),
            # **떨어뜨리면 개인 기록이 조직 자료가 된다.** 이 값이 없으면
            # `can_access` 의 DM 관문을 아예 지나가지 않고, 통합조회 권한에
            # 그대로 열린다(2026-09-18 실제로 그랬다).
            dm_user=next((d.dm_user for d in parts if d.dm_user), None),
            org_code=newest.org_code,
            org_kind=newest.org_kind,
            org_name=newest.org_name,
            raw_lines=lines,
        )

    def broken(self) -> list[tuple[Path, str]]:
        """형식 검사 실패 목록. 운영 알림용."""
        return [(p, got) for p in self._files() if isinstance(got := self._load(p), str)]

    def visible_docs(self, ctx: RequestContext) -> list[ArchiveDoc]:
        """3겹/권한: 답변 생성 **이전에** 검색 범위를 축소한다.

        보관·삭제된 채널의 원문도 여기서 뺀다(B-51). 없앤 채널의 이야기가 오늘
        답에 섞이면 사람은 출처를 눌러도 확인할 수 없다 — 「틀린 자료」 보다
        나쁘다. 원문은 그대로 두고 **근거로 쓰는 것만** 막는다.

        설정을 **문서마다 읽지 않는다.** 한 요청에서 값이 바뀌면 같은 답 안에서
        어떤 문서는 들어오고 어떤 문서는 빠진다.
        """
        return self._docs(
            dm_scope=str(getattr(ctx, "user_id", "") or ""),
            predicate=self._visible_predicate(ctx),
        )

    def visible_predicate(self, ctx: RequestContext):
        """The permission check shared by eager and candidate-only reads."""
        from ..channel_lifecycle import include_retired, keep

        allow_retired = include_retired()
        # 요청자가 특정되지 않으면 DM 은 아예 읽지 않는다. 특정돼도 **그 사람
        # 것만** 읽는다. 판정을 `can_access` 하나에만 기대지 않는다 — 개인 기록은
        # 막는 문이 둘이어야 하고, 하나는 파일을 열지 않는 문이어야 한다.
        def permitted(d: ArchiveDoc) -> bool:
            return keep(d, allow_retired=allow_retired) and can_access(
                ctx,
                visibility=d.visibility,
                acl=d.acl if d.acl else None,
                owner_workspace=d.workspace,
                share_with=d.share_with if d.share_with else None,
                channel_id=d.channel_id,
                channel=d.channel,
                dm_user=d.dm_user,
            )

        return permitted

    def _visible_predicate(self, ctx: RequestContext):
        """Compatibility wrapper; new candidate readers use the public API."""
        return self.visible_predicate(ctx)

    def visible_channel_docs(self, ctx: RequestContext) -> list[ArchiveDoc]:
        """Visible channel originals without materializing attachment bodies."""
        return self._docs(
            dm_scope=str(getattr(ctx, "user_id", "") or ""),
            predicate=self.visible_predicate(ctx),
            include_attachments=False,
        )

    def _visible_channel_docs(self, ctx: RequestContext) -> list[ArchiveDoc]:
        """Compatibility wrapper; new candidate readers use the public API."""
        return self.visible_channel_docs(ctx)

    def titles(self, ctx: RequestContext) -> list[str]:
        """검색 0건 폴백 — 권한 내 문서 제목 목록."""
        return [d.title for d in self.visible_docs(ctx)]

    def resolve_refs(self, refs, ctx: RequestContext) -> tuple[list[SearchHit], list[str]]:
        """이전 답변이 읽은 원문 좌표를 **지금 권한으로** 다시 연다.

        설계: `docs/design/thread-follow-up-evidence.md` §6.2

        후속 질문("방금 그 문서 다시 봐줘")이 이어 가는 것은 이전 답변 문장이
        아니라 그 답변이 읽은 줄이다. 그 줄을 지금 다시 읽어야 하는 이유는 둘이다.

        1. **권한은 그 사이에 바뀔 수 있다.** 지난주에 보였다는 사실은 지금도
           보여도 된다는 뜻이 아니다. 그래서 경로를 찾기 **전에** `visible_docs()`
           를 계산한다 — 순서가 반대면 권한 밖 문서의 존재 여부가 먼저 새어 나간다.
        2. **원문은 바뀔 수 있다.** 줄 번호만 믿으면 파일 앞쪽에 줄이 끼어든 순간
           엉뚱한 줄을 「그 문서의 그 줄」 로 답하게 된다. 지문이 맞아야 같은 줄이다.

        돌려주는 것은 `(hits, dropped_codes)`. 사유 코드는 업무 내용을 담지 않는
        고정 낱말이라 그대로 로그에 남길 수 있다.

        **복원에 실패했다고 채널 전체 검색으로 넓히지 않는다.** 호출자가 판단한다 —
        조용히 넓히면 사용자는 좁은 질문을 했는데 넓은 답을 받고, 그 사실을 알 수 없다.
        """
        from ..evidence_refs import ARCHIVE_LINE, VISION_PAGE, content_hash, safe_relative_path

        items = list(refs or ())
        if not items:
            return [], []
        # PDF 쪽 전사 좌표(B-80)는 아카이브 줄이 아니다. DB 투영·현재 정본·원본 해시를
        # 처음부터 다시 확인하는 쪽(`pdf_vision_guide.resolve_refs`)에 맡긴다.
        vision_items = [r for r in items if getattr(r, "kind", "") == VISION_PAGE]
        items = [r for r in items if getattr(r, "kind", "") != VISION_PAGE]

        # 1. 권한이 경로 조회보다 먼저다.
        #
        # 채널 범위도 여기서 함께 걸린다 — `can_access()` 의 0번 판정이 "채널에서
        # 온 질문이면 그 채널만" 이다. **여기에 같은 검사를 또 쓰지 않는다.** 판정이
        # 두 곳으로 갈리면 한쪽만 고쳐도 오류가 안 나고, 그게 원칙 3이 막으려는
        # 모양 그대로다. DM(`ctx.channel_id` 없음)은 그 판정을 건너뛰므로 사용자가
        # 볼 수 있는 여러 채널이 함께 살아난다 — 설계 §9 가 요구하는 동작이다.
        visible = self.visible_docs(ctx)

        by_path: dict[str, tuple[ArchiveDoc, list[RawLine]]] = {}
        for doc in visible:
            for line in doc.raw_lines:
                key = self._rel(line.source_path or doc.path)
                entry = by_path.get(key)
                if entry is None:
                    by_path[key] = (doc, [line])
                else:
                    entry[1].append(line)

        known: set[str] | None = None  # 권한 밖 문서까지 포함한 경로 집합(지연 계산)
        hits: list[SearchHit] = []
        dropped: list[str] = []
        moved = 0  # 줄 번호는 어긋났지만 지문으로 찾은 건수

        def drop(code: str) -> None:
            if code not in dropped:
                dropped.append(code)

        for ref in items:
            if getattr(ref, "kind", "") != ARCHIVE_LINE:
                # 실시간 메시지는 아카이브에 없다. 다시 가져오는 것은 Slack 을 아는
                # 계층의 몫이라, 여기서는 조용히 빼고 사유만 남긴다.
                drop("live_not_archived")
                continue
            if ctx.evidence_sources is not None:
                # VIPBot 같은 관리형 근거 범위는 후속 질문에서도 정확한 좌표를
                # 다시 확인한다. 첫 검색만 열고 EvidenceRef 복원에서 기존
                # readable_workspaces 규칙으로 되돌아가면 다른 워크스페이스의
                # 등록 채널을 다음 질문부터 잃는다. 반대로 이 검사가 없으면 같은
                # 워크스페이스의 미등록 채널 참조가 경로 대조까지 진행된다.
                if not ref.workspace or not ref.channel_id or (
                    ref.workspace, ref.channel_id
                ) not in ctx.evidence_sources:
                    drop("bot_source_scope")
                    continue
            elif ref.workspace and ref.workspace != ctx.workspace and not (
                ctx.is_root or ref.workspace in ctx.readable_workspaces
            ):
                drop("workspace_scope")
                continue
            # 경로는 감사 기록(JSONL)을 거쳐 돌아온 값이다. **파일에서 읽은 값을
            # 그대로 경로로 쓰는 것**이라, 여기서 검사하지 않으면 그 자리가 곧
            # 경로 탈출이다. `EvidenceRef.from_json()` 이 이미 보지만, 코드가
            # 직접 만든 참조도 같은 문을 지나게 한다.
            path = safe_relative_path(ref.document_path)
            if not path:
                drop("path_rejected")
                continue
            entry = by_path.get(path)
            if entry is None:
                if known is None:
                    known = {
                        self._rel(line.source_path or doc.path)
                        for doc in self.docs()
                        for line in doc.raw_lines
                    }
                # 문서가 사라진 것과 지금 권한으로 안 보이는 것은 사람이 할 일이
                # 다르다. 둘을 같은 코드로 적으면 권한 사고가 파일 정리처럼 보인다.
                drop("source_missing" if path not in known else "permission_changed")
                continue
            doc, lines = entry
            if ref.workspace and ref.workspace != doc.workspace:
                drop("workspace_coordinate")
                continue
            if ref.channel_id and (doc.channel_id or "") and ref.channel_id != doc.channel_id:
                drop("channel_scope")
                continue
            line = next(
                (
                    ln
                    for ln in lines
                    if ln.lineno == ref.line_no
                    and (
                        not ref.content_hash
                        or content_hash(ln.ts, ln.speaker, ln.text) == ref.content_hash
                    )
                ),
                None,
            )
            if line is None and ref.content_hash:
                # 줄이 밀렸을 수 있다. 같은 문서 안에서 지문으로 한 번만 더 찾는다.
                line = next(
                    (
                        ln
                        for ln in lines
                        if (not ref.source_ts or ln.ts == ref.source_ts)
                        and content_hash(ln.ts, ln.speaker, ln.text) == ref.content_hash
                    ),
                    None,
                )
                if line is not None:
                    moved += 1
            if line is None:
                drop("hash_mismatch")
                continue
            hits.append(SearchHit(doc=doc, line=line, score=1))

        if vision_items:
            from .. import pdf_vision_guide

            try:
                vision_hits, vision_dropped = pdf_vision_guide.resolve_refs(
                    self, ctx, vision_items
                )
            except Exception:
                logger.warning("PDF 전사 좌표 복원 실패", exc_info=True)
                vision_hits, vision_dropped = [], ["vision_db_unavailable"]
            hits.extend(vision_hits)
            for code in vision_dropped:
                drop(code)
            items = [*items, *vision_items]

        logger.info(
            "refs 복원 ws=%s ch=%s 요청=%d 복원=%d 줄밀림=%d 제외=%s",
            ctx.workspace,
            ctx.channel_id or "-",
            len(items),
            len(hits),
            moved,
            "|".join(dropped) or "-",
        )
        return hits, dropped

    def _rel(self, path: Path) -> str:
        from ..search_index import rel_path

        return rel_path(path, self.root)

    def search(
        self,
        query: str,
        ctx: RequestContext,
        *,
        limit: int = 20,
        channels: frozenset[str] | None = None,
        exhaustive: bool = False,
        per_document: int = 0,
        exhaustive_max_lines: int = 0,
    ) -> list[SearchHit]:
        """근거 줄 찾기. 채팅과 첨부를 lane 별로 찾은 뒤(`search_lanes`) **예전 순위로** 합친다.

        순위 규칙(점수 → 최근순, 문서당 상한)은 그대로다. 각 lane 이 `limit` 까지 자기 몫을
        먼저 줄 세우므로, 합친 결과의 상위 `limit` 은 예전 한 순위표의 상위 `limit` 과 같다.
        달라지는 것은 후보의 **폭**뿐이다 — 색인에서 빠진 첨부도 이제 후보가 된다(B-111).

        답변 엔진은 lane 을 따로 받아 질문 유형대로 다시 줄 세운다(`evidence_lanes.arrange`).
        """
        return self.search_lanes(
            query,
            ctx,
            limit=limit,
            channels=channels,
            exhaustive=exhaustive,
            per_document=per_document,
            exhaustive_max_lines=exhaustive_max_lines,
        ).merged()

    @_timed_search
    def search_lanes(
        self,
        query: str,
        ctx: RequestContext,
        *,
        limit: int = 20,
        channels: frozenset[str] | None = None,
        exhaustive: bool = False,
        per_document: int = 0,
        exhaustive_max_lines: int = 0,
    ) -> SearchLanes:
        """채팅 원문 lane 과 첨부 본문 lane 을 **따로** 찾고 따로 줄 세운다(B-111).

        한 순위표에 두면 같은 낱말을 많이 가진 채팅이 첨부 본문을 밀어낸다 — 보고서를 올리며
        「공정률 확인 부탁」 이라 쓴 채팅 수십 줄이, 「| 공정률 | 45% |」 한 줄만 맞는 표 행보다
        늘 앞선다. lane 마다 `limit` 까지 자기 몫을 줄 세우면 그 행이 후보에서 사라지지 않는다.

        `exhaustive=True` 면 색인 후보(최대 500줄)를 거치지 않고 **보이는 문서 전부**
        (채널 원문과 첨부 정본)의 모든 줄을 점수 매긴다. 근거 채널이 관리자가 고른 집합으로
        좁혀진 VIPBot 이 쓴다 — 후보 창에서 잘린 문서는 「근거 없음」 으로만 보인다.

        `per_document` 가 0 보다 크면 한 문서가 차지하는 줄 수를 그만큼으로 묶는다.
        한 문서가 상위 자리를 독차지하면, 같은 질문에 답이 될 다른 문서가 밀려난다.

        `exhaustive_max_lines` 가 0 보다 크면 **보이는 채널 원문 줄 수가 그 이하일 때만**
        전수 탐색으로 간다(B-93). 범위가 아카이브 전체인 질문(임원·전체 권한)을 매번 파이썬으로
        다 훑으면 수 초~수십 초가 걸리고 메모리가 터진 적이 있다(2026-11-02).

        **첨부 lane 은 채팅 후보가 있어도 색인 누락을 보완한다.** 예전에는 색인에 채팅 후보가
        하나라도 있으면 색인에 없는 첨부(재변환 직후·색인 지연)를 한 번도 보지 않았다. 지금은
        보이는 채널의 첨부 파일 중 색인에 한 줄도 없는 것을 파일에서 읽어 점수 매긴다.

        **권한은 여기서, 코드가 판정한다**(`visible_docs`). 색인에는 이미 통과한
        채널 목록만 넘긴다 — 판정을 SQL 로 옮기면 ACL 이 두 곳으로 갈라진다(원칙 3).
        색인 누락을 찾을 때도 보이는 채널의 첨부 경로만 DB 에 묻는다.

        **DB 를 못 읽는 것과 색인에 없는 것을 구별한다.** 섞으면 DB 장애가
        「자료를 찾지 못했습니다」 로 나가고, 그건 장애가 아니라 정상 답으로 보인다.
        """
        from .. import search_index

        lanes = SearchLanes(
            limit=limit,
            per_document=per_document,
            preferred_workspaces=ctx.preferred_workspaces,
        )
        tokens = search_index.tokens_of(query)
        if not tokens:
            return lanes

        docs = self._visible_channel_docs(ctx)
        if ctx.preferred_workspaces:
            docs.sort(key=lambda doc: doc.workspace not in ctx.preferred_workspaces)
        if channels is not None:
            # 전문 봇의 `where`는 검색 결과를 받은 뒤 자르는 조건이 아니다.
            # 먼저 권한을 적용한 문서에서 범위를 더 좁힌다. 반대로 이 인자로
            # visible_docs 밖 문서를 열 수는 없다.
            docs = [doc for doc in docs if doc.channel in channels]
        # 경로를 고르는 데 쓰든 안 쓰든 항상 센다 — 줄 수는 QA 기록에 남는다(B-93).
        # 줄 목록 길이만 더하므로 비용은 문서 수에 비례하는 정수 덧셈이다.
        visible_lines = sum(len(doc.raw_lines) for doc in docs)
        if not exhaustive and exhaustive_max_lines > 0:
            exhaustive = visible_lines <= exhaustive_max_lines
            logger.info(
                "검색 경로 %s visible_lines=%d max=%d",
                "전수" if exhaustive else "색인", visible_lines, exhaustive_max_lines,
            )
        if exhaustive:
            _note_search_path("exhaustive", visible_lines)
            return self._scan_lanes(lanes, query, tokens, docs, ctx, channels)
        found = search_index.candidates(query, sorted({d.channel for d in docs if d.channel}))
        if found is None:
            _note_search_path("scan_no_index", visible_lines)
            return self._scan_lanes(lanes, query, tokens, docs, ctx, channels)

        # --- 채팅 lane: 색인 후보 좌표 → 줄 ---------------------------------------
        chat_started = time.perf_counter_ns()
        # 색인이 넣은 것과 같은 실제 파일 좌표로 찾는다. 병합 문서의 `doc.path`는
        # 최신 일자 파일 하나뿐이지만 line_no는 일자 파일마다 다시 시작한다.
        #
        # **후보로 나온 좌표만 담는다.** 예전에는 보이는 모든 줄을 담았는데, 그
        # 표는 쓰이는 줄이 최대 `CANDIDATE_LIMIT` 개인데도 아카이브 전체 크기로
        # 커졌고 검색마다 새로 만들어졌다(2026-11-02 OOM). 건수(`expected_counts`)는
        # 여전히 전부 세야 하지만, 그건 파일당 정수 하나다.
        wanted = {(cand.doc_path, cand.line_no) for cand in found}
        rels = _RelPaths(self.root)
        indexed_lines: dict[tuple[str, int], tuple[ArchiveDoc, RawLine]] = {}
        expected_counts: dict[str, int] = {}
        for doc in docs:
            for line in doc.raw_lines:
                path = rels.of(line.source_path or doc.path)
                expected_counts[path] = expected_counts.get(path, 0) + 1
                key = (path, line.lineno)
                if key in wanted:
                    indexed_lines[key] = (doc, line)
        chat_hits: list[SearchHit] = []
        for cand in found:
            entry = indexed_lines.get((cand.doc_path, cand.line_no))
            # 색인에 있으나 지금 권한으로는 안 보이는 문서 — 조용히 건너뛴다.
            # 색인이 낡아 문서가 사라진 경우도 같은 자리로 떨어진다.
            if entry is None:
                continue
            doc, line = entry
            score = search_index.score_line(tokens, query, line.speaker, line.text)
            if score:
                chat_hits.append(SearchHit(doc=doc, line=line, score=score))
        lanes.stats["chatMs"] = (time.perf_counter_ns() - chat_started) // 1_000_000

        # --- 첨부 lane: 색인 후보 + 첨부 전용 후보 + 색인 누락 파일 ----------------
        attachment_started = time.perf_counter_ns()
        attachment_hits = self._indexed_attachment_hits(
            lanes, query, tokens, docs, ctx, channels, found
        )
        lanes.stats["attachmentMs"] = (time.perf_counter_ns() - attachment_started) // 1_000_000

        if not chat_hits and not attachment_hits:
            # 색인이 아직 안 돌았을 수 있다. 0건으로 답하기 전에 파일을 한 번 본다 —
            # 「색인 없음」이 「자료 없음」으로 보이는 것이 이 기능의 가장 나쁜 실패다.
            _note_search_path("scan_index_empty", visible_lines)
            return self._scan_lanes(lanes, query, tokens, docs, ctx, channels)
        _note_search_path("index", visible_lines)

        # 색인에 **일부** 결과가 있으면 예전에는 여기서 끝났다. 그래서 방금 들어온
        # 줄(예: 재변환한 첨부)이 조용히 검색에서 빠졌다 — 오류도 0건도 아니라
        # 「예전 것만 나오는」 답이 된다(설계 §2.2·§7.2).
        #
        # 낡은 문서만 파일에서 보완한다. 전체 아카이브를 매번 훑지 않는다.
        chat_hits += self._stale_hits(query, tokens, docs, expected_counts)
        lanes.set_chat(chat_hits)
        lanes.set_attachments(attachment_hits)
        return lanes

    @staticmethod
    def _attachment_scopes(channel_docs) -> set[tuple[str, str]]:
        return {
            (str(doc.workspace or ""), str(doc.channel_id or ""))
            for doc in channel_docs
            if doc.channel_id
        }

    def _indexed_counts(self, paths: list[str]) -> dict[str, int] | None:
        """`search_index.indexed_counts` 앞의 짧은 기억 — **색인에 있다** 는 답만 기억한다.

        첨부 정본은 revision 마다 새 파일이라, 한 번 색인된 경로가 다시 0줄이 되는 일은 재색인
        사고뿐이다. 그래서 양수만 `INDEXED_SEEN_TTL_S` 동안 기억하고, 0줄·처음 보는 경로는 매번
        DB 에 묻는다 — 색인 누락 첨부는 이 기억 때문에 놓치지 않는다. DB 를 못 보면 `None`.
        """
        from .. import search_index

        now = time.monotonic()
        with self._indexed_lock:
            known = {p for p in paths if self._indexed_seen.get(p, 0.0) > now}
        ask = [p for p in paths if p not in known]
        counts = search_index.indexed_counts(ask) if ask else {}
        if counts is None:
            return None
        expiry = now + INDEXED_SEEN_TTL_S
        with self._indexed_lock:
            if len(self._indexed_seen) > INDEXED_SEEN_MAX:
                self._indexed_seen = {k: v for k, v in self._indexed_seen.items() if v > now}
            for path, count in counts.items():
                if count:
                    self._indexed_seen[path] = expiry
        out = dict(counts)
        out.update({p: 1 for p in known})
        return out

    def _attachment_inventory(self, channel_docs):
        """보이는 채널의 첨부 파일 가족 → revision 파일, 그리고 상대 경로 → 가족 열쇠.

        보이는 범위의 컨테이너 디렉터리만 연다(`AttachmentInventory`). 예전처럼 아카이브 전체를
        열거하고 파일마다 `resolve()` 로 채널을 가리지 않는다.
        """
        families = self._inventory.families(self._attachment_scopes(channel_docs))
        rel_to_family = {rel: key for key, files in families.items() for _path, rel in files}
        return families, rel_to_family

    def _attachment_index_missing(self, channel_docs, inventory=None) -> set[str] | None:
        """보이는 채널의 첨부 파일 중 **색인에 한 줄도 없는** 상대 경로. DB 를 못 보면 `None`.

        파일을 열지 않고 디렉터리 목록으로만 채널을 가린다. 권한 밖 채널의 경로는 DB 에도
        묻지 않는다.
        """
        _families, rel_to_family = inventory or self._attachment_inventory(channel_docs)
        paths = sorted(rel_to_family)
        if not paths:
            return set()
        counts = self._indexed_counts(paths)
        if counts is None:
            return None
        return {path for path in paths if not counts.get(path, 0)}

    def _indexed_attachment_hits(
        self, lanes, query, tokens, channel_docs, ctx, channels, found
    ) -> list[SearchHit]:
        """색인 경로의 첨부 lane. 후보 좌표가 가리킨 첨부와 색인에서 빠진 첨부를 읽는다.

        세 곳에서 경로를 모은다.

        1. 공용 후보 창(`candidates`)에 든 첨부 줄
        2. 첨부 전용 후보(`attachment_candidates`) — 채팅이 500줄 창을 채워도 첨부 몫이 있다
        3. 보이는 채널의 첨부 중 색인에 한 줄도 없는 파일(색인 누락)

        읽은 문서는 줄 전부를 같은 점수 함수로 매긴다(`_scan`). 후보 좌표의 줄만 보면, 같은
        문서의 다른 일치 줄이 창 밖이었다는 이유로 빠진다. 최신 판·삭제·실패 판 거르기는
        `attachment_reader.iter_evidence` 한 곳이 한다 — 옛 판 경로를 넘겨도 되살아나지 않는다.

        읽을 파일은 **보이는 범위의 경로 목록**(`_attachment_inventory`)에서만 고른다. DB 후보가
        범위 밖 경로를 가리켜도 열지 않고, 고른 가족의 revision 파일은 전부 넘겨 최신 판을 고른다.
        """
        from .. import search_index
        from . import attachment_reader

        paths = {cand.doc_path for cand in found if "attachments" in Path(cand.doc_path).parts}
        channel_names = sorted({d.channel for d in channel_docs if d.channel})
        dedicated = search_index.attachment_candidates(query, channel_names)
        if dedicated:
            paths.update(cand.doc_path for cand in dedicated)
        inventory = self._attachment_inventory(channel_docs)
        families, rel_to_family = inventory
        lanes.stats["attachmentInventoryFiles"] = len(rel_to_family)
        missing = self._attachment_index_missing(channel_docs, inventory)
        if missing is None:
            lanes.stats["attachmentIndexUnknown"] = 1
        else:
            lanes.stats["attachmentIndexMissing"] = len(missing)
            paths.update(missing)
        if missing is None and not paths:
            # 색인 누락을 확인할 수 없고 첨부 후보도 없다. 첨부 lane 이 비었다고 단정하지 않고
            # 첨부만 파일에서 훑는다 — 채팅 후보가 있다는 이유로 건너뛰지 않는다(B-111).
            return self._scan_attachments(lanes, query, tokens, channel_docs, ctx, channels)
        wanted = {rel_to_family[p] for p in paths if p in rel_to_family}
        if not wanted:
            return []
        files = [Path(path) for key in sorted(wanted) for path, _rel in families[key]]
        rejected: Counter = Counter()
        permitted = self._visible_predicate(ctx)
        keep = max(lanes.limit, 1) * SCAN_KEEP_FACTOR
        hits: list[SearchHit] = []
        rels = _RelPaths(self.root)
        for doc in attachment_reader.iter_archive_docs(
            self.root, channel_docs, cache=self._attachments, rejected=rejected, files=files
        ):
            rel = rels.of(doc.path)
            # 후보·색인 누락이 가리킨 **그 파일**이 최신 판일 때만 읽는다(옛 `paths` 계약과 같다).
            if rel not in paths:
                continue
            if not permitted(doc) or (channels is not None and doc.channel not in channels):
                continue
            lanes.stats["attachmentDocsRead"] = lanes.stats.get("attachmentDocsRead", 0) + 1
            if missing and rel in missing:
                lanes.stats["attachmentFallbackScanned"] = (
                    lanes.stats.get("attachmentFallbackScanned", 0) + 1
                )
            hits.extend(self._scan(query, tokens, [doc], keep))
        lanes.note_rejected(rejected)
        return hits

    def _scan_attachments(
        self, lanes, query, tokens, channel_docs, ctx, channels
    ) -> list[SearchHit]:
        """보이는 첨부를 한 파일 가족씩 훑는다(색인 없음·전수·색인 누락 확인 불가)."""
        from . import attachment_reader

        started = time.perf_counter_ns()
        keep = max(lanes.limit, 1) * SCAN_KEEP_FACTOR
        per_document = lanes.per_document
        permitted = self._visible_predicate(ctx)
        rejected: Counter = Counter()
        hits: list[SearchHit] = []
        scanned = 0
        for doc in attachment_reader.iter_archive_docs(
            self.root, channel_docs, cache=self._attachments, rejected=rejected
        ):
            if not permitted(doc) or (channels is not None and doc.channel not in channels):
                continue
            scanned += 1
            hits.extend(self._scan(query, tokens, [doc], keep))
            if len(hits) >= keep * 2:
                # 중간 정리도 문서당 상한을 지킨다. 점수만으로 자르면 한 문서의 줄이
                # 창을 다 채워, 마지막 정렬 전에 다른 문서가 먼저 사라진다.
                hits = self._rank(
                    hits,
                    keep,
                    preferred_workspaces=ctx.preferred_workspaces,
                    per_document=per_document * SCAN_KEEP_FACTOR if per_document else 0,
                )
        lanes.stats["attachmentFallbackScanned"] = (
            lanes.stats.get("attachmentFallbackScanned", 0) + scanned
        )
        lanes.stats["attachmentMs"] = lanes.stats.get("attachmentMs", 0) + (
            (time.perf_counter_ns() - started) // 1_000_000
        )
        lanes.note_rejected(rejected)
        return hits

    def _scan_lanes(self, lanes, query, tokens, channel_docs, ctx, channels) -> SearchLanes:
        """색인을 못 쓸 때(없음·전수·색인 0건) 두 lane 을 파일에서 찾는다.

        채팅과 첨부를 **따로** 줄 세운다. 예전에는 한 목록에 쌓으며 중간 정리를 했는데,
        그때 같은 낱말을 많이 가진 채팅이 첨부 줄을 중간 정리에서 먼저 지웠다.
        """
        started = time.perf_counter_ns()
        keep = max(lanes.limit, 1) * SCAN_KEEP_FACTOR
        chat = self._scan(
            query,
            tokens,
            channel_docs,
            keep,
            preferred_workspaces=ctx.preferred_workspaces,
        )
        lanes.stats["chatMs"] = (time.perf_counter_ns() - started) // 1_000_000
        attachments = self._scan_attachments(lanes, query, tokens, channel_docs, ctx, channels)
        lanes.set_chat(chat)
        lanes.set_attachments(attachments)
        return lanes

    def named_attachment_hits(
        self,
        names,
        query: str,
        ctx: RequestContext,
        *,
        per_document: int = 8,
        opening_lines: int = 6,
        include_opening: bool = False,
        digest_opening_lines: int = NAMED_DIGEST_OPENING_LINES,
        targets: frozenset | None = None,
    ) -> NamedAttachments:
        """질문이 이름으로 지목한 첨부의 본문(B-111). **보이는 첨부만** 연다.

        파일 이름은 검색 낱말이 아니다. 「가상협약서.hwp 의 분담 비율」 에서 파일명을
        검색어로만 쓰면 그 이름이 적힌 업로드 안내 채팅이 본문보다 높은 점수를 받는다.
        그래서 이름으로 문서를 먼저 고르고, 그 문서 안에서 나머지 낱말로 줄을 고른다.
        낱말이 한 줄도 안 맞으면 문서 첫머리(제목·개요)를 연다 — 사람은 그 파일을 보라고 했다.

        최신 판·삭제·실패 판 거르기는 `attachment_reader.iter_evidence` 한 곳이 한다.
        본문을 못 쓴 지목 파일은 `unresolved` 에 이유와 함께 남는다(보이는 채널 것만).

        「보고서.hwp」 처럼 HWP/HWPX 이름이면, 승인된 rhwp 앱이 올린 `보고서.pdf` 정본과의
        관계가 **확정된 경우에만** 그 PDF 를 고른다(`archive.rhwp_link`). 근거·출처는 PDF 다.

        `targets` 를 주면 이름이 아니라 **정체성**(workspace, channel_id, file_id)으로 고른
        문서만 연다(B-113 단서 지목). 같은 이름의 다른 채널·다른 파일은 열리지 않는다.

        `include_opening` 은 내용 정리·요약 요청이다(운영 사례 B) — 일치 줄과 함께 문서 첫머리
        `digest_opening_lines` 줄을 연다. 업무보고 본문 줄은 대개 질문 낱말을 하나도 갖지 않아,
        일치 줄만 열면 제목 한두 줄만 모델에 간다.
        """
        from .. import search_index
        from ..evidence_lanes import (
            RHWP_SOURCE_SUFFIXES,
            UNRESOLVED_LABELS,
            alias_matches,
            name_matches,
            unresolved_named_codes,
        )
        from . import attachment_reader

        wanted = [str(n) for n in names or () if str(n or "").strip()]
        out = NamedAttachments()
        if not wanted:
            return out
        channel_docs = self._visible_channel_docs(ctx)
        permitted = self._visible_predicate(ctx)
        tokens = search_index.tokens_of(query)
        scopes = {
            (str(doc.workspace or ""), str(doc.channel_id or ""))
            for doc in channel_docs
            if doc.channel_id
        }
        removed = attachment_reader._removed_messages(channel_docs)
        staged = None
        aliases: dict[tuple[str, str, str], str] = {}
        if any(
            Path(re.sub(r"\s+", "", n).lower()).suffix in RHWP_SOURCE_SUFFIXES for n in wanted
        ):
            staged, aliases = _rhwp_aliases(self.root, scopes, removed)
        for doc in attachment_reader.iter_archive_docs(
            self.root, channel_docs, cache=self._attachments
        ):
            if not permitted(doc) or not doc.raw_lines:
                continue
            title = doc.raw_lines[0].speaker
            if targets is not None:
                identity = (
                    str(doc.workspace or ""), str(doc.channel_id or ""), Path(doc.path).parent.name
                )
                if identity not in targets:
                    continue
                matched = [n for n in wanted if n == title] or [title]
            else:
                matched = [n for n in wanted if name_matches(n, title)]
            source = aliases.get(
                (str(doc.workspace or ""), str(doc.channel_id or ""), Path(doc.path).parent.name),
                "",
            )
            aliased = [
                n for n in wanted if n not in matched and alias_matches(n, title, source)
            ]
            if aliased:
                out.rhwp_alias_docs += 1
            matched += aliased
            if not matched:
                continue
            out.docs_read += 1
            for name in matched:
                if name not in out.found:
                    out.found.append(name)
            scored = [
                (search_index.score_line(tokens, query, "", line.text), line)
                for line in doc.raw_lines
            ]
            picked = sorted(
                ((s, ln) for s, ln in scored if s), key=lambda item: (-item[0], item[1].lineno)
            )[:per_document]
            if include_opening:
                have = {ln.lineno for _s, ln in picked}
                picked += [
                    (1, ln) for ln in doc.raw_lines[:digest_opening_lines] if ln.lineno not in have
                ]
            if not picked:
                picked = [(1, ln) for ln in doc.raw_lines[:opening_lines]]
            out.hits.extend(SearchHit(doc=doc, line=ln, score=s) for s, ln in picked)
        codes = unresolved_named_codes(
            self.root, wanted, out.found, scopes, removed=removed, staged=staged
        )
        out.unresolved = [(name, UNRESOLVED_LABELS[code]) for name, code in codes]
        out.unresolved_codes = [code for _, code in codes]
        return out

    def attachment_files(self, ctx: RequestContext, *, opening_lines: int = 12) -> list:
        """요청자가 **지금 볼 수 있는** 첨부 파일 목록(최신 판·삭제·실패 판 거른 뒤, B-113).

        `file_cues.match` 가 파일 이름 단서로 지목·되물음 후보를 고르는 입력이다. 권한 판정은
        여기서 `named_attachment_hits` 와 같은 규칙(`_visible_channel_docs` → `iter_archive_docs`
        → `_visible_predicate`)으로 한다 — 권한 밖 파일은 이름도 돌려주지 않는다(원칙 3).
        본문은 기준월 확인용 첫머리 `opening_lines` 줄만 싣는다.
        """
        from ..file_cues import FileCandidate, uploaded_day
        from . import attachment_reader

        channel_docs = self._visible_channel_docs(ctx)
        permitted = self._visible_predicate(ctx)
        out = []
        for doc in attachment_reader.iter_archive_docs(
            self.root, channel_docs, cache=self._attachments
        ):
            if not permitted(doc) or not doc.raw_lines:
                continue
            first = doc.raw_lines[0]
            out.append(
                FileCandidate(
                    name=str(first.speaker or ""),
                    channel=str(doc.channel or ""),
                    workspace=str(doc.workspace or ""),
                    channel_id=str(doc.channel_id or ""),
                    file_id=Path(doc.path).parent.name,
                    uploaded=uploaded_day(str(first.message_ts or "")),
                    opening=tuple(ln.text or "" for ln in doc.raw_lines[:opening_lines]),
                )
            )
        return out

    def unready_files(self, ctx: RequestContext):
        """보이는 채널에 **올라왔지만 아직 근거가 아닌** 첨부(변환 대기·실패·rhwp 대기, B-113).

        `(후보, 사유 계산 함수)` 를 돌려준다. 후보는 staging 기록에서 고르고(권한은 보이는 채널
        `(workspace, channel_id)` 로만), 붙은 메시지가 지워진 것은 뺀다. 사유는 기존 미확인 사유
        규칙(`evidence_lanes.unresolved_named_codes`, rhwp 위임 포함)으로 계산한다 — 「자료 없음」
        으로 말하지 않게 하는 표시용이며, 본문을 근거로 열지 않는다.
        """
        from .. import attachment_review
        from ..evidence_lanes import UNRESOLVED_LABELS, unresolved_named_codes
        from ..file_cues import FileCandidate, uploaded_day
        from . import attachment_reader, rhwp_link

        channel_docs = self._visible_channel_docs(ctx)
        scopes = self._attachment_scopes(channel_docs)
        removed = attachment_reader._removed_messages(channel_docs)
        # staging 을 못 읽으면 **예외가 그대로 올라간다** — 호출부가 「자료 없음」 이 아니라
        # 「상태 확인 불가」 로 말한다(B-113 3-3).
        staged = attachment_review.scan(self.root)
        channels = {
            (str(d.workspace or ""), str(d.channel_id or "")): str(d.channel or "")
            for d in channel_docs
        }
        visible = [
            item for item in rhwp_link.visible(staged, scopes)
            if not rhwp_link.is_removed(item, removed)
        ]
        items = [
            item for item in visible
            if str(getattr(item, "conversion_state", "") or "") != "succeeded"
        ]
        # 파일 탭 복구본인데 최신성 확인이 오래된 것(B-113). 근거에서는 빠졌으니 「자료 없음」 이
        # 아니라 「확인 안 됨」 으로 보인다. 삭제·공유 철회(`gone`)는 이름도 다시 꺼내지 않는다.
        stale = [
            item for item in visible
            if str(getattr(item, "conversion_state", "") or "") == "succeeded"
            and _recovered_unverified(item)
        ]
        stale_names = {str(item.name or "") for item in stale}
        items.extend(stale)
        candidates = [
            FileCandidate(
                name=str(item.name or ""),
                channel=channels.get((item.workspace, item.channel_id), ""),
                workspace=str(item.workspace or ""),
                channel_id=str(item.channel_id or ""),
                file_id=str(item.file_id or ""),
                uploaded=uploaded_day(str(item.message_ts or "")),
            )
            for item in items
        ]

        def reasons(names) -> list[tuple[str, str]]:
            names = list(names)
            out = [(name, FRESHNESS_UNVERIFIED_LABEL) for name in names if name in stale_names]
            codes = unresolved_named_codes(
                self.root, [n for n in names if n not in stale_names], [], scopes,
                removed=removed, staged=staged,
            )
            return out + [(name, UNRESOLVED_LABELS[code]) for name, code in codes]

        def status(selected) -> list[tuple[FileCandidate, str, str]]:
            """지목한 후보마다 `(후보, 고정 코드, 사람 낱말)` — **정체성**으로 고른 staging 항목의
            상태다(이름으로 다시 찾지 않는다). 부분 변환은 읽은·못 읽은 쪽을 함께 밝힌다."""
            from ..evidence_lanes import EXCLUDED_FRESHNESS, _effective_code

            by_key = {
                (str(i.workspace or ""), str(i.channel_id or ""), str(i.file_id or "")): i
                for i in items
            }
            relations = rhwp_link.resolve(visible, removed=removed)
            out = []
            for cand in selected or ():
                item = by_key.get(cand.key)
                if item is None:
                    continue
                if item in stale:
                    out.append((cand, EXCLUDED_FRESHNESS, FRESHNESS_UNVERIFIED_LABEL))
                    continue
                code = _effective_code(item, relations)
                label = UNRESOLVED_LABELS[code]
                note = str(getattr(item, "coverage_note", "") or "")
                if code == "partial" and note:
                    label = f"{label} — {note}"
                out.append((cand, code, label))
            return out

        reasons.status = status  # type: ignore[attr-defined]
        return candidates, reasons

    def partial_attachment_hits(
        self, ctx: RequestContext, keys, query: str, *, per_document: int = 8,
        opening_lines: int = 6, include_opening: bool = False,
    ) -> list[SearchHit]:
        """지목한 **부분 변환본**의 읽힌 줄(B-113 3-3). 못 읽은 쪽은 호출부가 `미확인 항목` 으로 밝힌다.

        요청자의 현재 권한(`_visible_predicate`)·최신 판·삭제·복구본 최신성을 그대로 지난다
        (`attachment_reader.iter_partial`). 고르는 줄은 이름 지목(`named_attachment_hits`)과 같다.
        """
        from .. import search_index
        from . import attachment_reader

        channel_docs = self._visible_channel_docs(ctx)
        permitted = self._visible_predicate(ctx)
        tokens = search_index.tokens_of(query)
        out: list[SearchHit] = []
        for doc in attachment_reader.iter_partial(
            self.root, channel_docs, keys, cache=self._attachments
        ):
            archive = attachment_reader.as_archive_doc(doc, self.root)
            if not permitted(archive) or not archive.raw_lines:
                continue
            scored = [
                (search_index.score_line(tokens, query, "", line.text), line)
                for line in archive.raw_lines
            ]
            picked = sorted(
                ((s, ln) for s, ln in scored if s), key=lambda item: (-item[0], item[1].lineno)
            )[:per_document]
            have = {ln.lineno for _s, ln in picked}
            if include_opening or not picked:
                picked += [
                    (1, ln) for ln in archive.raw_lines[:opening_lines] if ln.lineno not in have
                ]
            out.extend(SearchHit(doc=archive, line=ln, score=s) for s, ln in picked)
        return out

    def _stale_hits(self, query, tokens, docs, expected_counts) -> list[SearchHit]:
        """색인이 뒤처진 문서만 파일에서 찾아 보탠다.

        색인 경로와 **같은 점수 함수**를 쓴다(`_scan`). 다른 점수를 쓰면 같은 질문에
        어느 경로로 갔느냐에 따라 순서가 달라진다.
        """
        from .. import search_index

        counts = search_index.indexed_counts(list(expected_counts))
        if counts is None:
            # DB 를 못 봤다. 이미 색인 결과를 받은 뒤이므로 여기서 전체 스캔으로
            # 되돌아가지 않는다 — 두 번 부담을 지우는 대신 있는 것으로 답한다.
            return []
        stale_paths = {
            path
            for path, expected in expected_counts.items()
            # 적어도 같은 것이 아니라 **정확히 같아야** 최신이다. revision reader
            # 이전의 숨김 행이 남으면 DB 쪽 수가 더 많아지는 경우도 있다.
            if counts.get(path, 0) != expected
        }
        rels = _RelPaths(self.root)
        stale = [
            doc
            for doc in docs
            if any(
                rels.of(line.source_path or doc.path) in stale_paths
                for line in doc.raw_lines
            )
        ]
        if not stale:
            return []
        logger.info("색인이 뒤처진 문서 %d개를 파일에서 보완한다", len(stale))
        # 상한은 호출부의 `_rank` 가 다시 적용한다. 여기서 자르면 관련도 높은 줄이
        # 파일 순서 때문에 잘린다.
        return self._scan(query, tokens, stale, len(stale) * 20)

    def _scan(
        self,
        query: str,
        tokens: list[str],
        docs: list[ArchiveDoc],
        limit: int,
        *,
        preferred_workspaces: frozenset[str] = frozenset(),
    ) -> list[SearchHit]:
        """파일 스캔 폴백. 색인 경로와 **같은 점수 함수**를 쓴다.

        **중간 결과를 쌓아 두지 않는다.** 예전에는 맞은 줄 전부를 `SearchHit` 으로
        만들어 리스트에 담고 마지막에 잘랐다. 흔한 낱말 하나면 아카이브의 거의
        모든 줄이 맞으므로, 30 줄을 돌려주려고 수십만 개를 만들었다 — 합성 86MB
        아카이브에서 한 번에 121MB 였다(2026-11-02 OOM).

        대신 `_rank` 로 **중간에 추려 낸다.** 자르는 함수가 최종 순서를 정하는
        함수와 같으므로, 여기서 빠진 줄은 어차피 마지막에도 못 남는다. 순서를
        바꾸지 않고 메모리만 묶는 유일한 방법이다 — 점수나 파일 순서로 대충
        자르면 같은 점수 줄 중 **어느 것이 근거가 되는지**가 조용히 달라진다.
        """
        from .. import search_index
        from ..content_retrieval import scored_lines
        from .attachment_reader import is_attachment_doc

        keep = max(limit, 1) * SCAN_KEEP_FACTOR
        hits: list[SearchHit] = []
        for doc in docs:
            contextual = is_attachment_doc(doc)
            rows = scored_lines(doc, query, tokens) if contextual else (
                (line, 0) for line in doc.raw_lines
            )
            for line, content_score in rows:
                score = max(content_score, search_index.score_line(
                    tokens, query, line.speaker, line.text
                ))
                if not score:
                    continue
                hits.append(SearchHit(doc=doc, line=line, score=score))
                if len(hits) >= keep * 2:
                    hits = self._rank(
                        hits,
                        keep,
                        preferred_workspaces=preferred_workspaces,
                    )
        return self._rank(
            hits, limit, preferred_workspaces=preferred_workspaces
        )

    @staticmethod
    def _rank(
        hits: list[SearchHit],
        limit: int,
        *,
        preferred_workspaces: frozenset[str] = frozenset(),
        per_document: int = 0,
    ) -> list[SearchHit]:
        """선호 workspace → 점수 → **최근순** → 경로.

        `per_document` 가 있으면 순서를 지킨 채 문서마다 그 수까지 먼저 고르고, 남는
        자리는 나머지 줄로 채운다. 근거 수는 줄지 않고 문서 폭만 넓어진다.

        선호 workspace가 없으면 기존 점수 순서와 완전히 같다. 선호는 권한을
        넓히지 않으며 호출자가 이미 허용한 문서 사이의 순서만 바꾼다.

        같은 점수면 오래된 줄이 먼저 올라와, 바뀐 숫자를 묻는 질문에 옛 값이 근거로
        붙었다. 시각 표기가 없는 줄은 뒤로 보낸다(판정할 수 없는 것을 앞세우지 않는다).
        """
        # 같은 줄이 두 번 들어올 수 있다 — 색인 결과와 낡은 문서 파일 스캔이
        # 겹칠 때다. 그대로 두면 같은 사실이 두 번 인용되고, 근거 줄 수도 부풀려진다.
        #
        # 키는 **줄이 실제로 있는 파일**이어야 한다. `doc.path` 를 쓰면 안 된다 —
        # `_merge()` 가 일자 파일을 합치면서 모든 줄에 같은 `path`(가장 최근 파일)를
        # 달아 주는데, `lineno` 는 파일마다 1부터 다시 세므로 **다른 날의 다른 줄이
        # 같은 키가 된다.** 그러면 둘 중 하나가 검색 결과에서 조용히 빠진다.
        # 실측(PF 자료 43채널 2061줄): 2061줄 중 **1750줄**이 다른 줄과 키가 겹쳤다.
        # 오류도 0건도 아니고 「그 말은 없었다」 로만 보이는 종류의 실패다.
        unique: dict[tuple, SearchHit] = {}
        for hit in hits:
            key = (str(hit.line.source_path or hit.doc.path), hit.line.lineno)
            kept = unique.get(key)
            if kept is None or hit.score > kept.score:
                unique[key] = hit
        hits = list(unique.values())

        # 파이썬 정렬은 안정적이라, **덜 중요한 것부터 차례로** 정렬하면 된다.
        # 문자열을 음수화할 수 없으니 이 방식이 보수(complement) 트릭보다 읽기 쉽다.
        hits.sort(key=lambda h: (h.doc.path.name, h.line.lineno))
        hits.sort(key=lambda h: h.line.ts or "", reverse=True)   # 최근순
        hits.sort(key=lambda h: -h.score)
        if preferred_workspaces:
            # Preference never grants access: ``hits`` already came from
            # ``visible_docs(ctx)``. Stable sorting only moves an explicitly
            # named workspace ahead of the other registered source channels.
            hits.sort(key=lambda h: h.doc.workspace not in preferred_workspaces)
        if per_document > 0 and len(hits) > limit:
            # 순서를 지킨 채 문서마다 `per_document` 줄까지 먼저 고르고, 남은 자리를
            # 나머지로 채운다. 줄 수는 그대로이고 **문서 폭만** 넓어진다.
            counts: dict[str, int] = {}
            first: list[SearchHit] = []
            rest: list[SearchHit] = []
            for hit in hits:
                key = str(hit.doc.path)
                if counts.get(key, 0) < per_document:
                    counts[key] = counts.get(key, 0) + 1
                    first.append(hit)
                else:
                    rest.append(hit)
            hits = (first + rest)[:limit]
            return hits
        return hits[:limit]
