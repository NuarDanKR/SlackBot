"""출처의 첨부 표시를 **실제 원본 파일 링크**로 (2026-12-23 사용자 보고).

전에는 첨부를 근거로 문 항목에 `📎첨부 문서` 만 붙었다 — 아이콘뿐이라 사람이 확인하러 갈 수
없었다(원칙 2 「출처는 사람이 확인하러 갈 수 있어야 한다」 위반). 일반 답변에서도 첨부 정본을
근거로 쓰면 출처가 `[조직]업무 (날짜)` 로만 보여 파일을 열 길이 없었다.

링크는 **저장된 좌표로만** 만든다. 보내는 순간 Slack API 를 새로 부르지 않는다.

1. 정본 프론트매터의 `permalink` — 수집 때 Slack 이 준 **파일** 링크(rhwp 변환 PDF 는 PDF 자신의 링크)
2. 없으면 그 첨부가 붙었던 **메시지** 링크(`channel_id` + `message_ts`)
3. 둘 다 없으면 링크를 만들지 않는다 — 호출부는 옛 표시(`📎첨부 문서`)로 내려간다. 지어내지 않는다

HWP/HWPX 정본(B-113 이전 옛 판)은 링크하지 않는다 — 문서 본문은 rhwp PDF 가 정본이다.

링크가 권한을 주지는 않는다(파일은 Slack 이 막는다). 그래도 링크는 받는 사람 권한으로 이미 거른
블록·근거 안에서만 그린다 — 이 모듈은 거르기를 대신하지 않는다.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: Slack 이 준 링크만. 다른 호스트·공백·Slack 제어 문자가 든 값은 링크로 쓰지 않는다.
_SLACK_URL = re.compile(r"^https://(?:[A-Za-z0-9-]+\.)*slack\.com/[^\s<>|]+$")
_CHANNEL = re.compile(r"^[CDG][A-Z0-9]{2,40}$")
_TS = re.compile(r"^\d{6,12}\.\d{1,8}$")
#: 링크로 열지 않는 원본 형식(B-113 — HWP 는 rhwp PDF 가 정본).
_NO_LINK_TYPES = frozenset({"hwp", "hwpx"})
#: 링크 글자(파일 이름) 최대 길이.
NAME_MAX = 60
#: 첨부 표시 — 링크를 만들 수 없을 때.
PLAIN_MARK = "📎첨부 문서"


@dataclass(frozen=True)
class FileLink:
    #: 가린(mask) 파일 이름. escape 는 그릴 때 한다.
    name: str
    url: str

    def to_json(self) -> dict[str, str]:
        return {"name": self.name, "url": self.url}


def safe_url(url) -> str:
    text = str(url or "").strip()
    return text if _SLACK_URL.match(text) else ""


def message_link(channel_id, message_ts) -> str:
    """그 첨부가 붙었던 메시지. 좌표가 온전하지 않으면 빈 값."""
    channel, ts = str(channel_id or "").strip(), str(message_ts or "").strip()
    if not _CHANNEL.match(channel) or not _TS.match(ts):
        return ""
    return f"https://slack.com/archives/{channel}/p{ts.replace('.', '')}"


def _is_hwp(name: str, filetype: str) -> bool:
    if str(filetype or "").lower() in _NO_LINK_TYPES:
        return True
    return Path(str(name or "")).suffix.lower().lstrip(".") in _NO_LINK_TYPES


def best_link(*, name: str, filetype: str, permalink, channel_id, message_ts) -> str:
    """파일 링크 > 메시지 링크 > 없음. HWP 는 없음."""
    if _is_hwp(name, filetype):
        return ""
    return safe_url(permalink) or message_link(channel_id, message_ts)


def masked_name(name) -> str:
    """보관·표시할 이름. 파일명에도 PII 가 들어 있을 수 있다(`홍길동_주민등록증.pdf`)."""
    from .sensitive_mask import mask_sensitive

    text = " ".join(str(name or "").split())
    return mask_sensitive(text).text if text else ""


def link_text(name) -> str:
    """Slack 링크 글자. `&<>` 는 글자로, `|` 는 링크 구분자가 되지 않게 바꾼다."""
    text = masked_name(name) or "첨부 파일"
    if len(text) > NAME_MAX:
        text = text[: NAME_MAX - 1].rstrip() + "…"
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "¦")


def render(name, url) -> str:
    """`📎<링크|이름>`. 링크가 안전하지 않으면 빈 값 — 호출부가 옛 표시로 내려간다."""
    good = safe_url(url)
    if not good:
        return ""
    return f"📎<{good}|{link_text(name)}>"


def render_many(files, *, limit: int) -> list[str]:
    """여러 파일 표시(중복 제외). 넘치면 끝에 「외 N개 파일」."""
    out: list[str] = []
    for f in files or ():
        if not isinstance(f, dict):
            continue
        mark = render(f.get("name"), f.get("url"))
        if mark and mark not in out:
            out.append(mark)
    if len(out) > limit:
        return [*out[:limit], f"외 {len(out) - limit}개 파일"]
    return out


# ---------------------------------------------------------------------------
# 정본 좌표 → 링크
# ---------------------------------------------------------------------------


def _safe(value: str) -> str:
    from .archive.attachment_doc import _safe as safe_component

    return safe_component(value)


def _candidates(root: Path, workspace: str, channel_id: str, file_id: str) -> list[Path]:
    ws, ch, fid = _safe(workspace), _safe(channel_id), _safe(file_id)
    base = root / "workspaces" / ws / "channels"
    out: list[Path] = []
    if base.is_dir():
        out.extend(base.glob(f"{ch}/attachments/{fid}/*.md"))
        out.extend(base.glob(f"{ch}__*/attachments/{fid}/*.md"))
    out.extend(root.glob(f"{ws}/{ch}__*/archive/attachments/{fid}/*.md"))
    return sorted(set(out))


def lookup(root, workspace: str, channel_id: str, file_id: str) -> FileLink | None:
    """첨부 좌표 하나 → 현재 정본의 이름·링크. 정본이 없거나 좌표가 어긋나면 `None`."""
    from .archive import attachment_reader as reader

    if not root or not workspace or not channel_id or not file_id:
        return None
    try:
        base = Path(root)
    except TypeError:
        return None
    docs = []
    try:
        for path in _candidates(base, workspace, channel_id, file_id):
            doc = reader.load_checked(path, base)
            if doc is None:
                continue
            if (doc.workspace, doc.channel_id, doc.file_id) != (workspace, channel_id, file_id):
                continue  # 좌표가 다른 정본은 쓰지 않는다(막는 쪽)
            docs.append(doc)
    except OSError as exc:
        logger.warning("첨부 링크 좌표를 읽지 못했다: %s", type(exc).__name__)
        return None
    current = reader.current_by_file(docs)
    if not current:
        return None
    doc = current[0]
    url = best_link(
        name=doc.name,
        filetype=doc.filetype,
        permalink=doc.permalink,
        channel_id=doc.channel_id,
        message_ts=doc.message_ts,
    )
    if not url:
        return None
    return FileLink(masked_name(doc.name) or doc.file_id, url)


def links_for_refs(root, refs, *, workspace: str, channel_id: str, cache=None) -> list[dict]:
    """digest 항목의 첨부 좌표 → `[{"name", "url"}]`. **그 블록 채널의 좌표만** 본다.

    digest 는 한 채널만 묶는다(원칙 1 조건 4). 다른 채널 좌표가 섞여 있으면 그 채널 권한으로
    거른 적이 없으므로 링크를 만들지 않는다.
    """
    cache = {} if cache is None else cache
    out: list[dict] = []
    for ref in refs or ():
        if not isinstance(ref, dict) or ref.get("kind") != "attachment":
            continue
        key = (
            str(ref.get("workspace") or ""),
            str(ref.get("channel_id") or ""),
            str(ref.get("file_id") or ""),
        )
        if key[0] != workspace or key[1] != channel_id:
            continue
        if key not in cache:
            cache[key] = lookup(root, *key)
        link = cache[key]
        if link is not None and link.to_json() not in out:
            out.append(link.to_json())
    return out


__all__ = [
    "PLAIN_MARK",
    "FileLink",
    "best_link",
    "link_text",
    "links_for_refs",
    "lookup",
    "masked_name",
    "message_link",
    "render",
    "render_many",
    "safe_url",
]
