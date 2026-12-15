#!/usr/bin/env python3
"""첨부 변환 재처리 큐를 비운다 (B-45 §5).

    python scripts/drain_conversion_queue.py            # 판정만(무엇을 할지 보여준다)
    python scripts/drain_conversion_queue.py --apply    # 실제로 다시 변환한다
    python scripts/drain_conversion_queue.py --status   # 큐·회로 상태만

## 무엇을 하나

1. **임대가 끝난 작업을 회수한다.** 잡고 있던 프로세스가 죽으면 그 작업은
   아무도 손대지 않은 채 남는다 — 큐의 가장 흔한 고장이다. 재시작 뒤 첫 할 일이
   이것이라, `--status` 로도 먼저 돈다.
2. 실행할 작업을 잡는다(`claim`). 같은 행을 두 프로세스가 집지 않는다.
3. 좌표로 staging 메타데이터를 열어 **그 파일 하나만** 다시 변환한다.
4. 기존 첨부 표시가 있는 원문에 변환본을 멱등하게 추가하고 반영을 확인한다.
5. 해당 원문 문서를 검색 색인에 넣은 뒤에만 작업을 닫는다.

## 하지 않는 것

- **원본을 지우지 않는다.** 재변환이 실패해도 다음 사람이 볼 것이 남아야 한다.
- **이전 유효 산출물을 미리 지우지 않는다.** 새 결과가 검증을 통과한 뒤에만
  바꾼다. 먼저 지우면 실패했을 때 있던 것까지 사라진다.
- **아카이브의 기존 원문 줄을 고치지 않는다.** 재변환 결과는 기존 첨부 표시와
  같은 시각·화자로 새 줄만 덧붙이며 `writer.ingest`의 중복 방지를 거친다.
- `pii_refused` 는 건드리지 않는다. 정책 제외를 기술 실패처럼 자동 해제하지 않는다.
- **옛 배치(`<root>/workspaces/...`)에 쓰지 않는다**(B-99). 원문 줄과 첨부 정본은
  채널별 디렉터리(`<root>/<ws>/<채널ID>__<이름>/archive`)에만 쓴다. 그 자리를
  찾지 못하면 쓰지 않고 `channel_archive_unresolved` 로 닫는다.

종료 코드: `0` 정상 · `1` 처리 중 실패한 작업 있음 · `2` 입력·환경 오류 ·
`3` 변환 정책이 DB 정본에서 확인되지 않아 `--nightly --apply` 를 거절함(B-89 후속)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import socket
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from tybot import conversion_queue as queue
from tybot.archive.convert import converter_name, converter_version
from tybot.envfile import load_env_file

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INPUT = 2
EXIT_POLICY = 3

#: 채널별 아카이브를 찾지 못해 원문·정본을 쓰지 않았다(B-99). 되풀이해도 같은
#: 결과다 — 채널 디렉터리는 사람이 확인해야 생긴다. 고친 뒤 재처리는 명시 요청으로.
CHANNEL_ARCHIVE_UNRESOLVED = "channel_archive_unresolved"
#: HWP/HWPX 는 수집·변환 대상이 아니다(오너 결정 2026-12-14, B-113). 큐에 옛 행이 남아 있어도
#: 변환하지 않고, staging 메타데이터를 고치지 않고, **실패로 세지 않는다**.
HWP_NOT_COLLECTED = "hwp_not_collected"


def _excluded(item) -> bool:
    """수집 제외 형식(HWP/HWPX)인가 — 형식 또는 확장자."""
    from tybot.archive.files import collection_excluded

    return collection_excluded(getattr(item, "filetype", ""), getattr(item, "name", ""))


def owner_name() -> str:
    """누가 잡았는지. 회수할 때 누구 것이었는지 알아야 원인을 되짚는다."""
    return f"{socket.gethostname()}:{os.getpid()}"


def staging_meta(archive_dir: str, job: queue.Job) -> pathlib.Path:
    """작업 좌표 → metadata 경로. **큐에서 온 값을 경로로 쓰기 전에 검사한다.**

    큐는 DB 다. DB 에서 읽은 값을 그대로 경로에 붙이면 그 자리가 곧 경로 탈출이다.

    B-99 2단계(D7)부터 배치는 **항상 채널별**(`<ws>/<cid>__<name>/staging`)이다.
    `ARCHIVER_SHADOW_LAYOUT` 은 더 읽지 않는다. 채널 디렉터리가 없거나 좌표가
    어긋나면 `ValueError` 로 거부한다 — 호출자가 `staging_path_invalid` 로 남긴다.
    """
    from tybot.archive.files import _safe_component
    from tybot.archive.shadow_paths import existing_channel_root

    return (
        existing_channel_root(archive_dir, job.workspace, job.channel_id)
        / "staging" / _safe_component(job.file_id) / "metadata.json"
    )


def reconvert(meta_path: pathlib.Path, *, expected_sha256: str = "") -> tuple[bool, str, bool]:
    """파일 하나를 다시 변환한다. `(성공, 오류코드, 재시도가능)`.

    산출물은 **검증을 통과한 뒤에** 바꾼다. 먼저 지우면 실패했을 때 있던 것까지
    사라지고, 그건 재처리가 자료를 늘리는 게 아니라 줄이는 일이 된다.
    """
    from tybot.archive.convert import ConvertError, convert_with_coverage
    from tybot.archive.external_convert import failure_detail, failure_details
    from tybot.archive.writer import screen

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, "metadata_unreadable", False

    from tybot.archive.files import collection_excluded

    if collection_excluded(str(meta.get("filetype") or ""), str(meta.get("name") or "")):
        # 기존 HWP 메타데이터·정본은 건드리지 않는다(삭제·덮어쓰기 금지). 근거는 rhwp PDF 다.
        return False, HWP_NOT_COLLECTED, False

    if str(meta.get("status") or "") == "pii_refused":
        # 정책 제외는 기술 실패가 아니다. 자동으로 풀지 않는다.
        return False, "pii_refused", False

    raw_path = meta.get("object_path")
    if not raw_path or not pathlib.Path(raw_path).is_file():
        _write_failure_meta(meta_path, meta, "original_missing", retryable=False)
        return False, "original_missing", False

    coverage = None
    try:
        raw = pathlib.Path(raw_path).read_bytes()
        if expected_sha256 and hashlib.sha256(raw).hexdigest() != expected_sha256:
            _write_failure_meta(meta_path, meta, "original_changed", retryable=False)
            return False, "original_changed", False
        body, coverage = convert_with_coverage(str(meta.get("filetype") or ""), raw)
    except (ConvertError, OSError) as exc:
        code, retryable = failure_details(exc)
        _write_failure_meta(
            meta_path, meta, code, retryable=retryable, detail=failure_detail(exc)
        )
        return False, code, retryable

    text = "\n".join(body)
    refused = next((reason for line in text.splitlines() if (reason := screen(line))), None)
    if refused:
        _write_meta(meta_path, meta, status="pii_refused", code="pii_refused", body=None)
        return False, "pii_refused", False
    if not text.strip():
        _write_failure_meta(meta_path, meta, "empty_output", retryable=False)
        return False, "empty_output", False

    _write_meta(meta_path, meta, status="converted", code="", body=body,
                coverage=coverage)
    return True, "", False


def _write_failure_meta(
    meta_path: pathlib.Path, meta: dict, code: str, *, retryable: bool, detail: str = ""
) -> None:
    """현재 실패 상태만 기록한다. 원본과 이전 유효 미리보기는 건드리지 않는다.

    `error_detail` 은 세부 원인 고정 코드(`external_convert.DETAIL_CODES`)다. 큐 코드
    (`error_code`)는 재시도 정책의 열쇠라 바꾸지 않는다.
    """
    meta.update({
        "status": "download_or_extract_failed",
        "conversion_state": "failed",
        "error_code": code,
        "error_detail": detail or None,
        "retryable": retryable,
        "reprocessed_at": datetime.now(UTC).isoformat(timespec="seconds"),
    })
    tmp = meta_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(meta_path)


def _write_meta(meta_path: pathlib.Path, meta: dict, *, status: str, code: str, body,
                coverage=None) -> None:
    """메타데이터와 미리보기를 **원자적으로** 바꾼다."""
    from tybot.archive.convert import PARTIAL, conversion_stamp

    converted_state = "succeeded"
    if coverage is not None and coverage.state == PARTIAL:
        # 다 읽지 못했다. **성공으로 닫으면 그 답에 우리 출처가 붙는다.**
        converted_state = "partial"
    meta.update(coverage.to_json() if coverage is not None else {})
    # 재변환도 **최초 수집과 같은 함수**로 변환기 신원을 적는다. 여기를 빼면
    # 정본 revision 이 옛 신원으로 계산돼, 더 나은 변환기의 결과가 같은 경로에
    # 겹친다 — writer 가 거절하거나(지금) 덮어쓴다(전에). 둘 다 사람이 모른다.
    meta.update(conversion_stamp(
        str(meta.get("filetype") or ""), coverage,
        produced=body is not None and status != "pii_refused",
    ))
    meta.update({
        "status": status,
        "conversion_state": "blocked" if status == "pii_refused" else
                            converted_state if body is not None else "failed",
        "error_code": code,
        "retryable": False,
        "error": None if body is not None else meta.get("error"),
        "extracted": body is not None,
        "reprocessed_at": datetime.now(UTC).isoformat(timespec="seconds"),
    })
    tmp = meta_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(meta_path)

    preview = meta_path.parent / "extracted.md"
    if body is None:
        return
    tmp_preview = preview.with_suffix(".tmp")
    tmp_preview.write_text(
        "<!-- 로컬 재변환본. 아카이브 기록 시 PII 검사 적용 -->\n"
        f"# {meta.get('name') or ''}\n\n" + "\n".join(body).rstrip() + "\n",
        encoding="utf-8",
    )
    tmp_preview.replace(preview)


def channel_archive_for(archive_dir: str, job: queue.Job) -> pathlib.Path | None:
    """이 작업의 채널별 아카이브(`<root>/<ws>/<채널ID>__<이름>/archive`). 없으면 `None`.

    **옛 배치로 물러서지 않는다**(B-99). 2026-11-20 장애 — 재처리가 원문 한 줄을
    `<root>/workspaces/<ws>/...` 에 덧붙였고, 그 디렉터리가 생기자 Archiver 가
    옛 배치가 남았다고 보고 기동을 거부했다. 그래서 경로는 여기서 **직접** 정한다.
    writer 의 가드에 기대지 않는다 — 가드가 빠지거나 바뀌어도 이 잡은 옛 자리에
    쓰지 않아야 한다.

    이미 있는 채널 디렉터리만 쓴다. 이름을 지어 새로 만들면 채널 ID 하나에
    디렉터리가 둘 생기고, 그때부터 `channel_root` 가 그 채널을 거부한다.
    """
    from tybot.archive.shadow_paths import (
        ShadowPathError,
        existing_channel_root,
        refuse_symlinked_chain,
    )

    root = pathlib.Path(archive_dir)
    try:
        archive = existing_channel_root(root, job.workspace, job.channel_id) / "archive"
        refuse_symlinked_chain(root, archive)
    except (ShadowPathError, ValueError, OSError):
        return None
    if not archive.is_dir() or not archive.resolve().is_relative_to(root.resolve()):
        return None
    return archive


def publish_reconversion(
    archive_dir: str,
    meta_path: pathlib.Path,
    job: queue.Job,
) -> tuple[bool, str, bool]:
    """검증된 재변환본을 기존 원문에 추가하고 검색 색인까지 확인한다.

    변환 미리보기만 생긴 상태는 답변 가능한 상태가 아니다. 원래 첨부 표시의
    시각·화자를 찾아 같은 채널 원문에 추가하며, 좌표가 모호하면 추측하지 않는다.
    """
    from tybot import search_index
    from tybot.archive import attachment_writer, writer
    from tybot.archive.attachment_doc import CONVERTED
    from tybot.archive.store import ArchiveStore
    from tybot.attachment_trace import confirm_archived, line_hash

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        preview = (meta_path.parent / "extracted.md").read_text(encoding="utf-8")
    except (OSError, json.JSONDecodeError):
        return False, "converted_output_unreadable", False

    name = str(meta.get("name") or "").strip()
    if not name:
        return False, "attachment_name_missing", False
    body = preview.splitlines()
    if body and body[0].startswith("<!--"):
        body.pop(0)
    while body and not body[0].strip():
        body.pop(0)
    if body and body[0].startswith("# "):
        body.pop(0)
    rows = [line.strip() for line in body if line.strip()]
    if not rows:
        return False, "empty_output", False

    # 쓸 자리부터 정한다. 못 정하면 아무것도 쓰지 않는다 — 원문 줄도, 정본도.
    channel_archive = channel_archive_for(archive_dir, job)
    if channel_archive is None:
        # 좌표만 남긴다. 파일 이름·본문은 로그에 싣지 않는다.
        print(
            f"채널별 아카이브를 찾지 못해 쓰지 않습니다: job={job.id} "
            f"ws={job.workspace} ch={job.channel_id} file={job.file_id}",
            file=sys.stderr,
        )
        return False, CHANNEL_ARCHIVE_UNRESOLVED, False

    store = ArchiveStore(pathlib.Path(archive_dir))
    expected_ts = ""
    raw_origin = str(meta.get("origin_message_ts") or "")
    if raw_origin:
        try:
            expected_ts = datetime.fromtimestamp(float(raw_origin), tz=UTC).astimezone(
                writer.KST
            ).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OSError):
            return False, "origin_timestamp_invalid", False

    candidates = []
    for doc in store.source_docs():
        if doc.workspace != job.workspace or (doc.channel_id or "") != job.channel_id:
            continue
        for line in doc.raw_lines:
            if (
                name not in (line.text or "")
                or not (line.text or "").startswith("[첨부:")
                or (line.text or "").startswith("[첨부:재변환]")
            ):
                continue
            if expected_ts and line.ts != expected_ts:
                continue
            candidates.append((doc, line))
    coordinates = {
        (str(doc.path), line.ts, line.speaker, doc.channel)
        for doc, line in candidates
    }
    if not coordinates:
        return False, "archive_origin_missing", False
    if len(coordinates) != 1:
        return False, "archive_origin_ambiguous", False
    doc, source = candidates[0]

    staged = SimpleNamespace(
        file_id=job.file_id,
        line_hashes=[],
        metadata_path=meta_path,
    )
    canonical = attachment_writer.write_docs(
        archive_dir,
        [staged],
        workspace=job.workspace,
        channel_id=job.channel_id,
        channel=doc.channel,
        visibility=doc.visibility,
        acl=doc.acl,
        channel_archive=channel_archive,
    )
    current = next((item for item in canonical if item.file_id == job.file_id), None)
    if current is None:
        return False, "attachment_canonical_write_failed", True
    if current.conversion_state != CONVERTED or not current.text.strip():
        # Keep a partial revision for audit, but never close it as searchable.
        return False, "partial_conversion", False

    separated = (
        bool(meta["separate_attachments"])
        if "separate_attachments" in meta
        else attachment_writer.separate_attachments()
    )
    if separated:
        # The original raw reference already exists. A retry must not put the
        # extracted body back into raw after attachment separation.
        staged.line_hashes = [line_hash(source.text)]
        states = confirm_archived(
            ArchiveStore(pathlib.Path(archive_dir)),
            [staged],
            workspace=job.workspace,
            channel_id=job.channel_id,
        )
        if states.get(job.file_id) != "archived":
            return False, "archive_write_unconfirmed", True
        try:
            from tybot.archive.attachment_doc import _safe

            refreshed = ArchiveStore(pathlib.Path(archive_dir))
            canonical_path = (
                channel_archive / "attachments" / _safe(current.file_id)
                / f"{_safe(current.revision)}.md"
            ).resolve()
            docs = [
                item
                for item in refreshed.docs()
                if item.path.resolve() == canonical_path
            ]
            if not docs:
                return False, "archive_document_missing", True
            search_index.reindex(docs, refreshed.root)
        except search_index.IndexError_:
            _update_publish_meta(
                meta_path, index_state="failed", index_error_code="index_failed"
            )
            return False, "index_failed", True
        _update_publish_meta(
            meta_path,
            index_state="succeeded",
            index_error_code=None,
            indexed_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        _reconcile_ingest_ack(pathlib.Path(archive_dir), job, raw_origin)
        return True, "", False

    when = datetime.strptime(source.ts, "%Y-%m-%d %H:%M").replace(tzinfo=writer.KST)
    filetype = str(meta.get("filetype") or pathlib.Path(name).suffix.lstrip(".")).lower()
    size = max(1, int(meta.get("declared_size") or 0) // 1024)
    texts = [f"[첨부:재변환] {name} ({filetype or '?'}, {size}KB)"]
    texts.extend(f"[첨부추출:{name}] {row}" for row in rows)
    messages = [
        writer.IncomingMessage(ts=when, speaker=source.speaker, text=text)
        for text in texts
    ]
    result = writer.ingest(
        archive_dir,
        workspace=job.workspace,
        channel=doc.channel,
        channel_id=job.channel_id,
        messages=messages,
        channel_directory=channel_archive,
    )
    if result.refused:
        return False, "pii_refused", False

    staged = SimpleNamespace(
        file_id=job.file_id,
        line_hashes=[line_hash(text) for text in texts],
        metadata_path=meta_path,
    )
    states = confirm_archived(
        ArchiveStore(pathlib.Path(archive_dir)),
        [staged],
        workspace=job.workspace,
        channel_id=job.channel_id,
    )
    if states.get(job.file_id) != "archived":
        return False, "archive_write_unconfirmed", True

    try:
        refreshed = ArchiveStore(pathlib.Path(archive_dir))
        changed_paths = {doc.path.resolve()}
        changed_paths.update(pathlib.Path(path).resolve() for path in result.paths)
        docs = [doc for doc in refreshed.docs() if doc.path.resolve() in changed_paths]
        if not docs:
            return False, "archive_document_missing", True
        search_index.reindex(docs, refreshed.root)
    except search_index.IndexError_:
        _update_publish_meta(meta_path, index_state="failed", index_error_code="index_failed")
        return False, "index_failed", True
    _update_publish_meta(
        meta_path,
        index_state="succeeded",
        index_error_code=None,
        indexed_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    return True, "", False


def _update_publish_meta(meta_path: pathlib.Path, **fields) -> None:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.update(fields)
    tmp = meta_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(meta_path)


def _reconcile_ingest_ack(
    archive_root: pathlib.Path,
    job: queue.Job,
    message_ts: str,
) -> None:
    """변환이 끝난 메시지의 수집 ACK 를 다시 센다.

    판정은 `ack_reconcile` 이 한다. 여기서 규칙을 다시 쓰지 않는다 — 전에는
    여기서 세었고, 그 셈은 **정본 개수만** 봤다. 그래서 변환에 실패한 정본과
    미지원 정본이 「준비됨」 으로 세어졌고, 사유는 늘 `attachment-not-searchable`
    하나였다.

    루트도 여기서 고르지 않는다. 이 잡은 자기가 돌린 아카이브만 알고, 그
    아카이브가 그 행의 목적지라는 보장이 없다 — 그림자 행을 운영 루트에서 찾으면
    정본을 못 찾고, 못 찾은 것이 「아직」 으로 읽힌다.
    """
    if not message_ts:
        return

    from tybot.archive import ack_reconcile

    roots = ack_reconcile.roots_from_env()
    # 이 실행이 가리킨 아카이브가 어느 쪽인지 **확인**한다. 모르면 다시 세지
    # 않는다 — `--archive` 로 임의 경로를 받을 수 있기 때문이다.
    label = ack_reconcile.label_for(roots, archive_root)
    if not label:
        print(f"아카이브 루트를 알 수 없어 ACK 를 다시 세지 않습니다: {archive_root}",
              file=sys.stderr)
        return
    try:
        ack_reconcile.refresh_one(
            job.workspace, job.channel_id, message_ts,
            roots={label: archive_root}, apply=True,
        )
    except Exception as exc:  # noqa: BLE001 - 사본 때문에 진실을 버리지 않는다
        # ACK 갱신 실패가 변환 결과를 되돌리지 않는다. 원문·정본이 진실이고
        # ACK 는 그 사본이다.
        print(f"ACK 재계산 실패 ws={job.workspace} ts={message_ts}: {exc}",
              file=sys.stderr)


def backfill(archive_dir: str, *, apply: bool) -> int:
    """이미 쌓여 있는 실패 첨부를 큐에 올린다.

    **이것이 없으면 이번 작업이 아무것도 고치지 못한다.** `enqueue` 는 앞으로
    들어올 실패에만 걸리므로, 이미 staging 에 있는 실패는 큐에 없다 — 큐는 비어
    있고 타이머는 도는데 재처리되는 것이 하나도 없는 상태가 된다.

    **`force` 로 올린다.** 그때의 자동 판정은 그때의 변환기를 기준으로 한 것이고,
    변환기를 고친 뒤에는 결과가 달라질 수 있다. 다만 `pii_refused` 는 올리지
    않는다 — 정책 제외는 변환기와 무관하다.

    기본은 판정만. `--apply` 가 있어야 실제로 넣는다.
    """
    from tybot.attachment_review import PII_REFUSED, scan

    items = [
        item for item in scan(archive_dir)
        if (item.conversion_failed or item.status == PII_REFUSED)
    ]
    policy_excluded = [item for item in items if item.status == PII_REFUSED]
    technical = [item for item in items if item.status != PII_REFUSED]
    unknown_channel = [
        item for item in technical if not item.channel_id or item.channel_id == "unknown"
    ]
    located = [item for item in technical if item not in unknown_channel]
    original_missing = [
        item for item in located
        if item.object_path is None or not item.object_path.is_file()
    ]
    candidates = [item for item in located if item not in original_missing]

    print(
        f"실패 첨부 {len(items)}건 · 큐 대상 {len(candidates)}건 · "
        f"정책 제외 {len(policy_excluded)}건 · 원본 없음 {len(original_missing)}건 · "
        f"채널 미확인 {len(unknown_channel)}건"
    )
    if not candidates:
        return EXIT_OK
    if not apply:
        for item in candidates[:20]:
            print(f"  {item.workspace}/{item.channel_id}/{item.file_id} "
                  f"{item.name} ({item.error_code or item.status})")
        if len(candidates) > 20:
            print(f"  … 외 {len(candidates) - 20}건")
        print("\n실제로 넣으려면 `--apply` 를 붙이세요.")
        return EXIT_OK

    added = 0
    for item in candidates:
        digest = item.sha256 or ""
        if not digest:
            # 위에서 존재를 확인했지만 검사와 읽기 사이에 파일이 사라질 수 있다.
            try:
                digest = hashlib.sha256(item.object_path.read_bytes()).hexdigest()
            except OSError:
                print(
                    f"  건너뜀(원본 소실): {item.workspace}/{item.channel_id}/{item.file_id}"
                )
                continue
        try:
            job_id = queue.enqueue(
                workspace=item.workspace,
                channel_id=item.channel_id,
                file_id=item.file_id,
                original_sha256=digest,
                error_code=item.error_code or "reprocess_requested",
                retryable=True,
                force=True,
            )
        except queue.QueueUnavailable as exc:
            print(f"큐를 쓸 수 없습니다: {exc}", file=sys.stderr)
            return EXIT_INPUT
        if job_id:
            added += 1
    print(
        f"큐에 올린 작업 {added}건. 재처리는 `drain_conversion_queue.py --apply`를 "
        "별도로 실행하거나 타이머를 기다리세요."
    )
    return EXIT_OK


def nightly_backfill(archive_dir: str, *, apply: bool, report=None) -> int:
    """재시도 가능한 실패만 야간 큐에 다시 올린다.

    사람의 ``--backfill`` 은 변환기를 고친 뒤 과거 판정을 다시 시험하는 강제
    작업이다. 야간 배치는 무인 작업이므로 범위가 더 좁다. 수집 당시 변환기가
    ``retryable=true`` 로 남겼고 현재 오류 코드 정책도 허용하는 파일만 다룬다.
    """
    from tybot.attachment_review import scan

    failed = [
        item
        for item in _active_layout_items(scan(archive_dir), archive_dir)
        if item.conversion_failed and not _excluded(item)
    ]
    retryable = [
        item for item in failed
        if queue.is_retryable(item.error_code, item.retryable)
    ]
    excluded = [item for item in failed if item not in retryable]
    unknown_channel = [
        item for item in retryable
        if not item.channel_id or item.channel_id == "unknown"
    ]
    located = [item for item in retryable if item not in unknown_channel]
    original_missing = [
        item for item in located
        if item.object_path is None or not item.object_path.is_file()
    ]
    candidates = [item for item in located if item not in original_missing]
    if report is not None:
        report.retry_candidates = len(candidates)
        report.original_missing += len(original_missing)

    print(
        f"야간 실패 첨부 {len(failed)}건 · 재시도 대상 {len(candidates)}건 · "
        f"영구 제외 {len(excluded)}건 · 원본 없음 {len(original_missing)}건 · "
        f"채널 미확인 {len(unknown_channel)}건"
    )
    if not candidates:
        return EXIT_OK
    if not apply:
        for item in candidates[:20]:
            print(
                f"  {item.workspace}/{item.channel_id}/{item.file_id} "
                f"{item.name} ({item.error_code or item.status})"
            )
        if len(candidates) > 20:
            print(f"  … 외 {len(candidates) - 20}건")
        print("\n실제로 재시도하려면 `--nightly --apply` 를 사용하세요.")
        return EXIT_OK

    added = 0
    for item in candidates:
        digest = item.sha256 or ""
        if not digest:
            try:
                digest = hashlib.sha256(item.object_path.read_bytes()).hexdigest()
            except OSError:
                print(
                    f"  건너뜀(원본 소실): "
                    f"{item.workspace}/{item.channel_id}/{item.file_id}"
                )
                continue
        try:
            job_id = queue.enqueue(
                workspace=item.workspace,
                channel_id=item.channel_id,
                file_id=item.file_id,
                original_sha256=digest,
                error_code=item.error_code or "reprocess_requested",
                retryable=True,
                force=False,
            )
        except queue.QueueUnavailable as exc:
            print(f"큐를 쓸 수 없습니다: {exc}", file=sys.stderr)
            return EXIT_INPUT
        if job_id:
            added += 1
    if report is not None:
        report.retry_enqueued = added
    print(f"야간 재시도 큐 등록 {added}건. 이어서 즉시 변환합니다.")
    return EXIT_OK


def outdated_backfill(
    archive_dir: str, *, apply: bool, limit: int | None = None, report=None,
) -> int:
    """현재 변환기보다 오래된 성공 첨부를 새 revision 으로 다시 읽는다.

    기존 정본이나 Slack raw 를 덮지 않는다. 큐 pipeline 판이 키에 들어가므로
    과거 성공 작업과 별개 행으로 처리되고, publish 단계가 새 정본을 나란히 쓴다.
    """
    from tybot.attachment_review import APPROVED, CONVERTED, scan

    scanned = _active_layout_items(scan(archive_dir), archive_dir)
    # File-only recovery owns its generation pointer; do not enqueue its initial
    # metadata into the legacy message ACK/publication pipeline.
    file_only = [item for item in scanned if (
        item.meta_path.parent.parent.name == "staging"
        and (item.meta_path.parent.parent.parent / "file-inventory"
             / f"{item.file_id}.json").exists()
    )]
    file_only_paths = {item.meta_path for item in file_only}
    converted = [
        item for item in scanned
        if item.status in {APPROVED, CONVERTED}
        and item.conversion_state in {"succeeded", "partial"}
        and item.meta_path not in file_only_paths
        # 정책 이전에 직접 변환된 HWP 성공본도 다시 변환하지 않는다(B-113). 다시 돌리면 변환
        # 입구가 거절하고, 그 실패가 옛 HWP 메타데이터를 덮어쓰며 밤마다 실패로 세졌다.
        and not _excluded(item)
    ]
    candidates = []
    original_missing = []
    for item in converted:
        try:
            meta = json.loads(item.meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(meta.get("converter_version") or "") == converter_version(item.filetype):
            continue
        if item.object_path is None or not item.object_path.is_file():
            original_missing.append(item)
            continue
        candidates.append(item)

    if report is not None:
        report.outdated_candidates = len(candidates)
        report.original_missing += len(original_missing)
    deferred = 0
    if limit is not None and len(candidates) > limit:
        # 소급은 비용이 든다. 넘친 것은 다음 회차로 — 큐 키에 변환기 판이 들어가
        # 이미 끝낸 것을 다시 하지 않는다.
        deferred = len(candidates) - limit
        candidates = candidates[:limit]
        if report is not None:
            report.deferred_to_next_night += deferred
    print(
        f"구버전 성공 첨부 {len(candidates) + deferred}건 · "
        f"원본 없음 {len(original_missing)}건 · "
        f"현재판 {len(converted) - len(candidates) - len(original_missing)}건"
    )
    if file_only:
        print(f"파일 기반 복구 별도 처리 {len(file_only)}건 — recover_archiver_files.py --reconvert")
    if not candidates:
        return EXIT_OK
    if not apply:
        for item in candidates[:20]:
            print(f"  {item.workspace}/{item.channel_id}/{item.file_id} {item.name}")
        if len(candidates) > 20:
            print(f"  … 외 {len(candidates) - 20}건")
        print("\n실제로 새 revision 을 만들려면 `--outdated --apply` 를 사용하세요.")
        return EXIT_OK

    added = 0
    for item in candidates:
        digest = item.sha256
        if not digest:
            try:
                digest = hashlib.sha256(item.object_path.read_bytes()).hexdigest()
            except OSError:
                print(
                    f"  건너뜀(원본 소실): "
                    f"{item.workspace}/{item.channel_id}/{item.file_id}"
                )
                continue
        try:
            job_id = queue.enqueue(
                workspace=item.workspace,
                channel_id=item.channel_id,
                file_id=item.file_id,
                original_sha256=digest,
                error_code="converter_outdated",
                retryable=True,
                converter=converter_name(item.filetype),
                converter_version=converter_version(item.filetype),
                # Converter version is not part of conversion_job's unique key.
                # Use a distinct target pipeline so an older succeeded job cannot hide it.
                pipeline_version=(f"{queue.PIPELINE_VERSION}:"
                                  f"{converter_name(item.filetype)}:{converter_version(item.filetype)}"),
                force=True,
            )
        except queue.QueueUnavailable as exc:
            print(f"큐를 쓸 수 없습니다: {exc}", file=sys.stderr)
            return EXIT_INPUT
        if job_id:
            added += 1
    if report is not None:
        report.outdated_enqueued = added
    print(
        f"새 변환판 큐 등록 {added}건. `drain_conversion_queue.py --apply`를 "
        "실행하거나 변환 타이머를 기다리세요."
    )
    return EXIT_OK


def _target_pipeline(filetype: str) -> str:
    """변환기 판이 들어간 큐 키. 옛 판으로 실패·성공한 행이 새 시도를 가리지 않게 한다."""
    return f"{queue.PIPELINE_VERSION}:{converter_name(filetype)}:{converter_version(filetype)}"


def _active_layout_items(items, archive_dir: str):
    """Choose one metadata row per Slack file from the active archive layout.

    During the layout migration the same file can exist under both legacy
    ``staging/workspaces`` and per-channel staging. Counting both burns the
    nightly budget twice and can enqueue a digest from a layout that the worker
    will not open. 워커는 항상 채널별 배치를 연다(B-99 2단계 D7) — 채널별
    사본을 고르고, 옛 배치 사본만 있는 설치에는 결정적인 대체로 남긴다.
    """
    legacy_root = pathlib.Path(archive_dir).parent / "staging" / "workspaces"
    selected = {}
    for item in items:
        key = (item.workspace, item.channel_id, item.file_id)
        preferred = not item.meta_path.is_relative_to(legacy_root)
        current = selected.get(key)
        if current is None or preferred:
            selected[key] = item
    return list(selected.values())


def changed_backfill(
    archive_dir: str,
    *,
    apply: bool,
    limit: int | None = None,
    report=None,
) -> int:
    """영구 판정(미지원·암호·손상·빈 출력) 중 **변환기가 바뀐 것만** 다시 연다 (B-89).

    `nightly_backfill` 은 일시 실패만 연다. 여기는 그때 「되풀이해도 같다」 고 본
    판정을 다룬다 — 그 판단의 근거는 그때의 변환기였다. 변환기가 같으면 결과도
    같으므로 열지 않는다(`conversion_recheck.verdict_changed`).

    `force` 를 쓰지 않는다. 사유 코드(`converter_changed`)가 재시도 가능 코드이고,
    큐 키에 지금 변환기 판이 들어가 **같은 판으로는 상한(4회)까지만** 돈다.
    """
    from tybot.archive.convert import can_convert
    from tybot.attachment_review import scan
    from tybot.conversion_recheck import CHANGED_CODE, verdict_changed

    scanned = _active_layout_items(scan(archive_dir), archive_dir)
    policy_excluded = 0
    candidates = []
    original_missing = []
    for item in scanned:
        if item.status == "pii_refused" or item.error_code == "pii_refused":
            policy_excluded += 1
            continue
        if not (item.conversion_failed or item.delegated):
            continue
        if _excluded(item):
            continue
        if not item.channel_id or item.channel_id == "unknown":
            continue
        try:
            meta = json.loads(item.meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not verdict_changed(
            status=item.status,
            error_code=item.error_code,
            recorded_version=str(meta.get("converter_version") or ""),
            current_version=converter_version(item.filetype),
            convertible_now=can_convert(item.filetype or ""),
        ):
            continue
        if item.object_path is None or not item.object_path.is_file():
            original_missing.append(item)
            continue
        candidates.append(item)

    total = len(candidates)
    deferred = 0
    if limit is not None and total > limit:
        deferred = total - limit
        candidates = candidates[:limit]
    if report is not None:
        report.changed_candidates = total
        report.excluded_policy = policy_excluded
        report.original_missing += len(original_missing)
        report.deferred_to_next_night += deferred

    print(
        f"판정 변경 대상 {total}건 · 이번 회차 {len(candidates)}건 · "
        f"다음 회차로 {deferred}건 · 정책 제외 {policy_excluded}건 · "
        f"원본 없음 {len(original_missing)}건"
    )
    if not candidates:
        return EXIT_OK
    if not apply:
        for item in candidates[:20]:
            print(
                f"  {item.workspace}/{item.channel_id}/{item.file_id} "
                f"{item.name} ({item.error_code or item.status})"
            )
        if len(candidates) > 20:
            print(f"  … 외 {len(candidates) - 20}건")
        print("\n실제로 재시도하려면 `--nightly --apply` 를 사용하세요.")
        return EXIT_OK

    added = 0
    for item in candidates:
        digest = item.sha256 or ""
        if not digest:
            try:
                digest = hashlib.sha256(item.object_path.read_bytes()).hexdigest()
            except OSError:
                print(f"  건너뜀(원본 소실): {item.workspace}/{item.channel_id}/{item.file_id}")
                continue
        try:
            job_id = queue.enqueue(
                workspace=item.workspace,
                channel_id=item.channel_id,
                file_id=item.file_id,
                original_sha256=digest,
                error_code=CHANGED_CODE,
                retryable=True,
                converter=converter_name(item.filetype),
                converter_version=converter_version(item.filetype),
                pipeline_version=_target_pipeline(item.filetype),
                force=False,
            )
        except queue.QueueUnavailable as exc:
            print(f"큐를 쓸 수 없습니다: {exc}", file=sys.stderr)
            return EXIT_INPUT
        if job_id:
            added += 1
    if report is not None:
        report.changed_enqueued = added
    print(f"판정 변경 큐 등록 {added}건.")
    return EXIT_OK


def delegation_check(archive_dir: str, *, policy, report=None, now=None) -> int:
    """rhwp 에 넘겼는데 PDF 가 안 들어온 HWP 를 센다. **변환하지 않는다.**

    위임 중에 TYBot 이 직접 변환하면 같은 문서가 두 벌의 근거가 된다. 할 수 있는
    일은 사람에게 알리는 것이다 — 앱이 채널에 없거나 실패했으면 사람이 고친다.
    좌표만 적는다(파일 이름은 적지 않는다).
    """
    from tybot.attachment_review import scan
    from tybot.conversion_recheck import pending_delegations, rhwp_grace

    scanned = _active_layout_items(scan(archive_dir), archive_dir)
    delegated = [item for item in scanned if item.delegated]
    if policy.delegation == "unknown":
        # 모르는 위임 상태로 「PDF 미확인」 을 세면, 위임이 실제로 꺼져 있을 때 고칠
        # 것이 없는 경고가 쌓인다. 세지 않고 모른다고 적는다.
        print(f"rhwp 위임 상태 모름({policy.reason}) · 위임 기록 {len(delegated)}건 집계 보류")
        if report is not None:
            report.rhwp_delegated = len(delegated)
        return EXIT_OK
    if policy.delegation == "off":
        # 위임이 꺼졌으면 남은 위임 원본은 `changed_backfill` 이 직접 변환으로 연다.
        print(f"rhwp 위임 꺼짐 · 위임 기록 {len(delegated)}건은 판정 변경으로 처리")
        if report is not None:
            report.rhwp_delegated = len(delegated)
        return EXIT_OK
    pending = pending_delegations(
        scanned,
        now=now or datetime.now(UTC),
        grace=rhwp_grace(policy),
    )
    if report is not None:
        report.rhwp_delegated = len(delegated)
        report.rhwp_pending = len(pending)
        report.rhwp_pending_files = [
            {"workspace": p.workspace, "channel_id": p.channel_id, "file_id": p.file_id}
            for p in pending[:50]
        ]
    print(f"rhwp 위임 {len(delegated)}건 · PDF 미확인 {len(pending)}건")
    for p in pending[:20]:
        print(f"  PDF 미확인: {p.workspace}/{p.channel_id}/{p.file_id}")
    return EXIT_OK


def run_nightly(archive: str, *, apply: bool, limit: int) -> int:
    """야간 재점검 한 회차 (B-89). 큐에 올린 뒤 같은 실행에서 바로 변환한다.

    순서가 뜻이 있다 — 일시 실패가 먼저다. 사람이 기다리는 것은 대개 방금 실패한
    파일이고, 소급(판정 변경·구버전)은 상한 안에서 남는 몫을 쓴다.
    """
    from tybot import conversion_policy
    from tybot.conversion_recheck import NightlyReport, recheck_limit, write_report

    # 이 회차의 정책을 **새로** 읽는다. 캐시된 판정으로 소급하지 않는다.
    conversion_policy.clear_cache()
    policy = conversion_policy.current()
    report = NightlyReport(
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
        recheck_limit=recheck_limit(policy),
        policy=policy.to_json(),
    )
    _print_policy(policy)
    if apply and not policy.nightly_apply_allowed:
        # 소급은 비용이 드는 쓰기다. 상한·위임 여부의 출처가 DB 정본이 아니면 돌지
        # 않는다 — 옛 설정으로 돌면 누가 정한 값인지 아무도 답할 수 없다.
        report.blocked_reason = f"policy_{policy.state}" + (
            f":{policy.reason}" if policy.reason else ""
        )
        report.exit_code = EXIT_POLICY
        report.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
        print(
            "변환 정책이 DB 정본에서 확인되지 않아 야간 apply 를 거절합니다 "
            f"(state={policy.state}, reason={policy.reason or '-'}). "
            "콘솔 > 환경변수 설정 > 변환 정책에서 값을 저장한 뒤 다시 실행하세요.",
            file=sys.stderr,
        )
        try:
            write_report(archive, report)
        except OSError as exc:
            print(f"야간 지표를 쓰지 못했습니다: {exc}", file=sys.stderr)
        print("convert_nightly_metrics " + json.dumps(report.to_json(), ensure_ascii=False))
        return report.exit_code
    budget = report.recheck_limit
    report.excluded_hwp = excluded_hwp_count(archive)
    steps = (
        lambda: nightly_backfill(archive, apply=apply, report=report),
        lambda: changed_backfill(archive, apply=apply, limit=budget, report=report),
        lambda: outdated_backfill(
            archive,
            apply=apply,
            limit=max(0, budget - report.changed_enqueued)
            if apply
            else max(0, budget - min(budget, report.changed_candidates)),
            report=report,
        ),
        lambda: delegation_check(archive, policy=policy, report=report),
        lambda: vision_handoff(archive, apply=apply, report=report),
    )
    for step in steps:
        result = step()
        if result != EXIT_OK:
            report.exit_code = result
            break
    if apply and report.exit_code == EXIT_OK:
        report.exit_code = drain(archive, limit=limit, report=report)
    report.finished_at = datetime.now(UTC).isoformat(timespec="seconds")
    if apply:
        # 지표는 실제로 돈 회차만 남긴다. 판정만 본 실행이 「마지막 실행」 을 덮으면
        # 콘솔이 어젯밤 결과 대신 사람이 방금 본 미리보기를 보여 준다.
        try:
            write_report(archive, report)
        except OSError as exc:
            print(f"야간 지표를 쓰지 못했습니다: {exc}", file=sys.stderr)
    print("convert_nightly_metrics " + json.dumps(report.to_json(), ensure_ascii=False))
    return report.exit_code


def excluded_hwp_count(archive_dir: str) -> int:
    """수집 제외(HWP/HWPX) staging 기록 수 — 소급·재시도 어디에도 들어가지 않는다."""
    from tybot.attachment_review import scan

    return sum(1 for item in _active_layout_items(scan(archive_dir), archive_dir) if _excluded(item))


def vision_handoff(archive_dir: str, *, apply: bool, report=None) -> int:
    """부분 변환·실패 PDF 의 미확인 쪽을 B-80 Vision 소급 계획으로 남긴다. **보내지 않는다.**

    비용이 드는 전송은 이 서비스가 하지 않는다 — B-80 소급(`vision_pdf_backfill.py`)이 정책 표
    (`archiver_vision_policy`)·요금표·예산·실행자·사유를 확인한 뒤에만 한다. 여기 남긴 좌표는
    `vision_pdf_backfill.py --from-nightly` 가 읽는다(기본 dry-run).
    """
    from tybot.conversion_recheck import (
        VISION_PLAN_FAILED,
        plan_vision_handoff,
        write_vision_handoff,
    )

    try:
        stats, coords = plan_vision_handoff(archive_dir)
    except Exception as exc:  # noqa: BLE001 - 계획 실패가 야간 변환을 막지 않는다
        print(f"Vision 소급 계획을 만들지 못했습니다({type(exc).__name__})", file=sys.stderr)
        if report is not None:
            report.vision_handoff = {"state": VISION_PLAN_FAILED}
        return EXIT_OK
    if report is not None:
        report.vision_handoff = stats
    print(
        f"Vision 소급 계획(보내지 않음): 문서 {stats['eligible_documents']}건 · "
        f"쪽 {stats['eligible_pages']}쪽 · 제외 사유 {stats['by_code']}"
    )
    if apply:
        try:
            write_vision_handoff(
                archive_dir, coords, at=datetime.now(UTC).isoformat(timespec="seconds")
            )
        except OSError as exc:
            print(f"Vision 소급 계획을 쓰지 못했습니다: {exc}", file=sys.stderr)
    return EXIT_OK


def _print_policy(policy) -> None:
    """정책 상태와 **출처**를 사람이 읽게 한 줄로. 시크릿은 없다."""
    sources = ", ".join(f"{key}={value}" for key, value in sorted(policy.sources.items()))
    limit = policy.recheck_limit if policy.known else "모름"
    grace = f"{policy.rhwp_grace_hours}시간" if policy.known else "모름"
    print(
        f"변환 정책: state={policy.state} reason={policy.reason or '-'} "
        f"rhwp위임={policy.delegation} revision={policy.revision or '-'} "
        f"소급상한={limit} rhwp대기={grace} · 출처 {sources}"
    )
    if not policy.nightly_apply_allowed:
        # DB 정본이 아니면 위임은 「켜짐(옛 설정)」 이거나 「모름」 이다. 둘 다 직접 변환은 없다.
        print("  ※ DB 정본이 아니므로 `--apply` 는 거절됩니다. HWP/HWPX 직접 변환도 멈춘 상태입니다.")


def show_status() -> int:
    reclaimed = queue.reclaim_expired()
    counts = queue.summary()
    print(f"임대 회수: {reclaimed}건")
    if not counts:
        print("큐가 비어 있습니다.")
        return EXIT_OK
    for state in queue.STATES:
        if counts.get(state):
            print(f"  {state}: {counts[state]}건")
    held = counts.get(queue.HELD, 0)
    if held:
        print(
            f"\n※ {held}건이 `held` 입니다 — **파일이 아니라 환경 문제**입니다. "
            "변환기 설치·권한을 확인한 뒤 풀어 주세요."
        )
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="실제로 다시 변환한다")
    ap.add_argument("--status", action="store_true", help="큐 상태만 보여준다")
    ap.add_argument("--backfill", action="store_true",
                    help="이미 쌓인 실패 첨부를 큐에 올린다(사람이 요청한 재처리)")
    ap.add_argument(
        "--nightly",
        action="store_true",
        help="야간 재점검: 일시 실패·판정 변경·구버전 성공을 큐에 올리고 즉시 처리한다",
    )
    ap.add_argument(
        "--outdated",
        action="store_true",
        help="현재 변환기보다 오래된 성공 첨부를 새 revision 으로 재변환한다",
    )
    ap.add_argument("--limit", type=int, default=20, help="한 번에 처리할 작업 수")
    ap.add_argument("--archive", default="")
    args = ap.parse_args(argv)

    # **설정 파일을 먼저 읽는다.** 다른 운영 스크립트와 같은 순서다
    # (`TYBOT_ENV_FILE` → `/etc/tybot/tybot.env` → 저장소 `.env`).
    #
    # 안 읽으면 손으로 돌릴 때 `DATABASE_URL 이 없습니다` 가 나온다. systemd 는
    # unit 에 경로를 박아 두니 거기서만 돌고, 사람이 같은 명령을 쳤을 때는
    # 실패한다 — **서비스는 되는데 사람은 안 되는** 가장 헷갈리는 모양이다.
    load_env_file()
    # 설정을 읽은 **뒤에** 기본값을 정한다. 먼저 정하면 `.env` 의 ARCHIVE_DIR 이
    # 무시되고 현재 디렉터리 밑을 본다.
    archive = args.archive or os.getenv("ARCHIVE_DIR", "./archive")

    selected = sum((args.backfill, args.nightly, args.outdated))
    if selected > 1:
        ap.error("--backfill, --nightly, --outdated 는 함께 사용할 수 없습니다")
    try:
        if args.status:
            return show_status()
        if args.backfill:
            return backfill(archive, apply=args.apply)
        if args.nightly:
            return run_nightly(archive, apply=args.apply, limit=args.limit)
        if args.outdated:
            return outdated_backfill(archive, apply=args.apply)
        if not args.apply:
            queue.reclaim_expired()
            counts = queue.summary()
            ready = counts.get(queue.QUEUED, 0)
            print(f"대기 중인 작업 {ready}건. 실제로 돌리려면 `--apply` 를 붙이세요.")
            return EXIT_OK
    except queue.QueueUnavailable as exc:
        print(f"큐를 쓸 수 없습니다: {exc}", file=sys.stderr)
        return EXIT_INPUT
    return drain(archive, limit=args.limit)


def drain(archive: str, *, limit: int, report=None) -> int:
    """큐에서 작업을 잡아 변환·원문 반영·색인까지 끝낸다."""
    try:
        queue.reclaim_expired()
        jobs = queue.claim(owner_name(), limit=limit)
    except queue.QueueUnavailable as exc:
        print(f"큐를 쓸 수 없습니다: {exc}", file=sys.stderr)
        return EXIT_INPUT

    if not jobs:
        print("처리할 작업이 없습니다.")
        return EXIT_OK

    failed = 0
    excluded = 0
    partial = 0
    by_code: dict[str, int] = {}
    by_detail: dict[str, int] = {}

    def _count_failure(code: str, meta_path=None) -> str:
        by_code[code] = by_code.get(code, 0) + 1
        detail = ""
        if meta_path is not None:
            try:
                detail = str(
                    json.loads(meta_path.read_text(encoding="utf-8")).get("error_detail") or ""
                )
            except (OSError, json.JSONDecodeError):
                detail = ""
        key = f"{code}:{detail or '-'}"
        by_detail[key] = by_detail.get(key, 0) + 1
        return detail or "-"

    for job in jobs:
        try:
            meta_path = staging_meta(archive, job)
        except ValueError:
            # A missing or ambiguous channel directory needs operator review.
            # Do not leave this job leased or stop unrelated queue work.
            queue.fail(job.id, error_code="staging_path_invalid", retryable=False)
            print(f"  건너뜀(채널 경로 확인 필요): {job.log_line()}")
            failed += 1
            _count_failure("staging_path_invalid")
            continue
        if not meta_path.is_file():
            # 좌표는 있는데 파일이 없다. **되풀이하지 않는다** — 같은 결과가 나온다.
            queue.fail(job.id, error_code="staging_missing", retryable=False)
            print(f"  건너뜀(메타데이터 없음): {job.log_line()}")
            failed += 1
            _count_failure("staging_missing")
            continue
        ok, code, retryable = reconvert(meta_path, expected_sha256=job.original_sha256)
        if ok:
            try:
                ok, code, retryable = publish_reconversion(archive, meta_path, job)
            except Exception as exc:  # noqa: BLE001 - 한 작업이 큐 전체를 멈추면 안 된다
                print(
                    f"  원문 반영 중 예외({type(exc).__name__}): {job.log_line()}",
                    file=sys.stderr,
                )
                ok, code, retryable = False, "publish_failed", True
            if ok:
                queue.succeed(job.id)
                print(f"  변환·원문 반영·색인 성공: {job.log_line()}")
                continue
        state = queue.fail(job.id, error_code=code, retryable=retryable)
        if code == HWP_NOT_COLLECTED:
            # 실패가 아니라 제외다. 메타데이터는 그대로 두고, 큐 행은 종료 코드로 닫힌다.
            excluded += 1
            print(f"  제외(HWP 수집 안 함) -> {state}: job={job.id} file={job.file_id}")
            continue
        if code == "partial_conversion":
            # 실패가 아니다. 읽은 쪽은 정본(partial)으로 남고 못 읽은 쪽은 Vision 소급 계획으로 간다.
            partial += 1
            print(f"  일부만 변환 -> Vision 소급 계획: job={job.id} file={job.file_id}")
            continue
        failed += 1
        detail = _count_failure(code, meta_path)
        print(
            f"  실패({code}/{detail}) -> {state}: job={job.id} ws={job.workspace} "
            f"ch={job.channel_id} file={job.file_id} attempt={job.attempt_count}"
        )

    if report is not None:
        report.processed = len(jobs)
        report.failed = failed
        report.excluded_jobs = excluded
        report.partial = partial
        report.succeeded = len(jobs) - failed - excluded - partial
        report.failed_by_code = dict(sorted(by_code.items()))
        report.failed_by_detail = dict(sorted(by_detail.items()))
    print(
        f"\n처리 {len(jobs)}건 · 실패 {failed}건 · HWP 제외 {excluded}건 · 일부만 변환 {partial}건"
    )
    if by_detail:
        print("실패 세부: " + json.dumps(dict(sorted(by_detail.items())), ensure_ascii=False))
    return EXIT_FAILED if failed else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
