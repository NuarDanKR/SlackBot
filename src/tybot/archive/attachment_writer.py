"""첨부 정본을 아카이브에 쓴다 — 본문을 raw 에서 떼어 낸다.

설계: `docs/design/archiving-bot-separation-2026-09-23.md` §3
회의(2026-09-23): 「Archiving Bot은 첨부파일을 별도로 저장하겠음」

## 왜 스위치를 두나
바꾸는 것은 **수집의 저장 모양**이다. 켜는 순간부터 새 첨부 본문이 raw 에 안 들어가고,
읽는 쪽이 준비되지 않았으면 그 본문은 **답변에서 사라진다.** 오류는 안 난다 —
「그 파일 내용이 검색에 안 잡힘」 으로만 보인다.

분리 결정 §6 이 그걸 중지조건으로 못박았다.

> 새 첨부 reader 가 없어 별도 본문이 답변에서 사라진다

그래서 기본은 **꺼짐**이다. 읽는 쪽이 붙고 실측으로 확인한 뒤 켠다. 스위치가 있는
것과 켜는 것은 다른 결정이고, 후자는 사람이 한다.

## 옛 것을 지우지 않는다
이미 raw 에 박힌 `[첨부추출:…]` 줄은 소급 삭제하지 않는다(§3). raw 는 편집 금지
대상이고, 지우면 그 줄을 가리키던 옛 출처가 끊긴다. 새 쓰기부터 달라질 뿐이다.

그래서 한동안 두 모양이 공존한다. 그 사이 같은 첨부를 두 번 세지 않는 일은
`attachment_doc.usable_evidence()` 가 맡는다.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .attachment_doc import FAILED, PENDING, USABLE, AttachmentDoc, _safe, from_staged, render

logger = logging.getLogger("tybot.archive.attachment_writer")


def separate_attachments() -> bool:
    """첨부 본문을 raw 에서 떼어 낼 것인가.

    **기본은 꺼짐.** 읽는 쪽이 붙기 전에 켜면 그 본문이 조용히 답변에서 빠진다.
    """
    return os.getenv("ARCHIVE_SEPARATE_ATTACHMENTS", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def raw_lines_for(result, *, separate: bool | None = None) -> list[str]:
    """이 첨부가 **원문에 남길** 줄.

    분리 전에는 참조 + 본문(지금까지 하던 대로), 분리 뒤에는 참조만.

    `StagedAttachmentResult` 를 그대로 받는 이유: 호출부가 `reference_lines` 와
    `lines` 중 무엇을 쓸지 매번 고르면 **한 군데가 빠진다.** 그 빠진 경로만 옛
    모양으로 쓰이고, 그건 「어떤 채널은 첨부가 두 번 잡힌다」 로 나타난다.
    """
    enabled = separate_attachments() if separate is None else separate
    if not enabled:
        return list(getattr(result, "lines", []) or [])
    reference = list(getattr(result, "reference_lines", []) or [])
    # 옛 결과 객체에는 `reference_lines` 가 없다. 그때 빈 목록을 주면 파일이
    # 있었다는 사실 자체가 사라지므로 첫 줄로 되돌아간다.
    if reference:
        return reference
    lines = list(getattr(result, "lines", []) or [])
    return lines[:1]


#: 같은 판인지 볼 때 **세지 않는 칸.** 시각은 변환 결과를 바꾸지 않는다.
#:
#: 같은 원본을 같은 변환기·같은 설정으로 다시 읽으면 본문은 같고 시각만 다르다.
#: 그걸 충돌로 보면 재변환 때마다 error 가 쌓이고, 진짜 충돌이 그 안에 묻힌다.
#: 반대로 본문이나 **권한·출처 칸**이 다르면 그건 다른 문서다 — 거기서 막는다.
VOLATILE_FIELDS = ("staged_at", "converted_at", "reprocessed_at")


def same_evidence(existing: str, incoming: str) -> bool:
    """두 정본이 **같은 근거**인가. 시각만 다른 것은 같은 근거다."""
    old_front, old_body = _comparable(existing)
    new_front, new_body = _comparable(incoming)
    if (old_front, old_body) == (new_front, new_body):
        return True
    if old_body != new_body:
        return False
    old_fields, new_fields = dict(old_front), dict(new_front)
    file_id = old_fields.get("file_id", "")
    if (
        not file_id
        or file_id != new_fields.get("file_id")
        or not old_fields.get("message_ts")
        or old_fields.get("message_ts") != new_fields.get("message_ts")
        or not _same_slack_file_link(
            old_fields.get("permalink", ""), new_fields.get("permalink", ""), file_id
        )
    ):
        return False
    old_fields.pop("permalink", None)
    new_fields.pop("permalink", None)
    return old_fields == new_fields


def _comparable(text: str) -> tuple:
    """시각을 뺀 프론트매터와 본문. 비교에만 쓴다."""
    from .store import parse_frontmatter

    front = {
        key: str(value)
        for key, value in (parse_frontmatter(text) or {}).items()
        if key not in VOLATILE_FIELDS
    }
    _, _, body = text.partition("\n---\n")
    return (tuple(sorted(front.items())), body.strip())


def _placeholder_upgrade(existing: str, incoming: str) -> bool:
    """Whether a failed attempt may become output at the same revision.

    A transient converter failure and its later success have the same source,
    converter, version and config, hence the same revision. The failed document
    carries no evidence body. Allow only that one-way state upgrade while keeping
    every provenance and ACL field identical.
    """
    from .store import parse_frontmatter

    old = parse_frontmatter(existing) or {}
    new = parse_frontmatter(incoming) or {}
    if (
        old.get("conversion_state") not in {FAILED, PENDING}
        or new.get("conversion_state") not in USABLE
    ):
        return False
    ignored = {
        *VOLATILE_FIELDS,
        "conversion_state",
        "error_code",
        "coverage_read",
        "coverage_total",
    }
    old_stable = {key: str(value) for key, value in old.items() if key not in ignored}
    new_stable = {key: str(value) for key, value in new.items() if key not in ignored}
    if old_stable.get("permalink") != new_stable.get("permalink"):
        file_id = old_stable.get("file_id", "")
        if file_id != new_stable.get("file_id", "") or not _same_slack_file_link(
            old_stable.get("permalink", ""),
            new_stable.get("permalink", ""),
            file_id,
        ):
            return False
        old_stable.pop("permalink", None)
        new_stable.pop("permalink", None)
    return old_stable == new_stable


def _same_slack_file_link(old: str, new: str, file_id: str) -> bool:
    """Return true only when both URLs identify the same Slack file."""

    if not file_id:
        return False

    def identifies(url: str) -> bool:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        return (
            parsed.scheme.lower() == "https"
            and (host == "slack.com" or host.endswith(".slack.com"))
            and "files" in parts
            and file_id in parts
        )

    return identifies(old) and identifies(new)


def _excluded_meta(metadata_path) -> bool:
    """staging metadata 가 수집하지 않는 형식(HWP/HWPX)인가. 못 읽으면 거짓(예전 경로 그대로)."""
    import json

    from .files import collection_excluded

    try:
        meta = json.loads(Path(metadata_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return collection_excluded(str(meta.get("filetype") or ""), str(meta.get("name") or ""))


def write_docs(
    archive_root: Path | str,
    results,
    *,
    workspace: str,
    channel_id: str,
    channel: str,
    visibility: str,
    acl: frozenset[str],
    channel_archive: Path | None = None,
) -> list[AttachmentDoc]:
    """staged 첨부들을 정본 문서로 쓴다. **쓴 것만 돌려준다.**

    하나가 실패해도 나머지를 쓴다 — 첨부 하나 때문에 그 메시지의 다른 첨부까지
    잃으면, 사람은 「일부만 들어왔다」 를 오류 없이 겪는다.

    수집을 막지 않는다. 정본을 못 써도 원본과 staging 은 이미 남아 있으므로
    나중에 다시 만들 수 있다. 반대로 수집이 멈추면 놓친 원본은 되돌릴 수 없다.
    """
    root = Path(archive_root)
    if channel_archive is None:
        # **옛 배치 기본 경로**(`workspaces/<ws>/channels/...`)다. 운영 루트에서는 쓰지 않는다
        # (B-99) — 원문 writer(`writer.ingest`)와 같은 규칙이다. 2026-11-25 Master 의 DM 첨부
        # 한 건이 이 경로로 `workspaces/tyit` 를 다시 만들었고, Archiver 재시작에서 tyit
        # 수집이 통째로 멈췄다. 오프라인 도구·시험이 별도 루트에 쓰는 것은 그대로 둔다.
        from .writer import LegacyLayoutRefused, legacy_layout_refusal

        code = legacy_layout_refusal(root, workspace)
        if code:
            raise LegacyLayoutRefused(
                f"{code}: refusing legacy workspaces/ attachment layout under the live"
                " archive root; pass channel_archive for the Archiver layout"
            )
    written: list[AttachmentDoc] = []
    for result in results:
        staged_meta = getattr(result, "metadata_path", None)
        if staged_meta is None:
            continue
        if getattr(result, "collection_excluded", False) or _excluded_meta(staged_meta):
            # HWP/HWPX 는 첨부 정본을 만들지 않는다(B-113). 옛 HWP staging 이 다시 지나가도
            # 같은 revision 경로를 다른 내용으로 쓰려다 충돌하지 않는다. 기존 정본은 그대로 둔다.
            continue
        doc = from_staged(
            Path(staged_meta).parent,
            workspace=workspace,
            channel_id=channel_id,
            channel=channel,
            visibility=visibility,
            acl=acl,
        )
        if doc is None:
            continue
        if channel_archive is not None:
            archive = Path(channel_archive).resolve()
            if not archive.is_relative_to(root.resolve()):
                raise ValueError("shadow attachment document escaped its root")
            path = archive / "attachments" / _safe(doc.file_id) / f"{_safe(doc.revision)}.md"
        else:
            path = root / doc.relative_path()
        body = render(doc)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # **같은 revision 경로를 다른 내용으로 덮지 않는다.**
            #
            # revision 은 원본·변환기·판·설정에서 결정적으로 나온다. 그러니 같은
            # 경로에 다른 내용이 나왔다면 그 넷 중 무언가가 revision 에 안 들어갔다는
            # 뜻이다 — 덮으면 그 변환본을 인용한 답변의 출처가 조용히 달라진다.
            #
            # 같은 내용이면 아무 일도 안 한다(멱등). 다르면 **쓰지 않고 알린다.**
            if path.exists():
                existing = path.read_text(encoding="utf-8")
                if same_evidence(existing, body):
                    written.append(doc)
                    continue
                if _placeholder_upgrade(existing, body):
                    tmp = path.with_suffix(".md.tmp")
                    tmp.write_text(body, encoding="utf-8")
                    tmp.replace(path)
                    written.append(doc)
                    continue
                logger.error(
                    "같은 revision 경로에 다른 내용이 나왔다 file=%s rev=%s — "
                    "덮지 않는다. 변환기 신원이 revision 에 빠졌을 수 있다",
                    doc.file_id, doc.revision,
                )
                continue
            # 원자적으로 바꾼다. 반쯤 쓰인 문서를 검색이 읽으면 프론트매터가
            # 잘려 스키마 오류가 되고, 그 채널 문서가 통째로 빠진다.
            tmp = path.with_suffix(".md.tmp")
            tmp.write_text(body, encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            logger.warning(
                "첨부 정본을 쓰지 못했다 file=%s: %s", doc.file_id, type(exc).__name__
            )
            continue
        written.append(doc)
    return written
