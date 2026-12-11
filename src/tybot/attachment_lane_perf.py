"""첨부 lane 검색 성능 측정(B-111 P0-7). 합성 아카이브로 「첨부 많은 범위」 의 비용을 잰다.

운영에서 질문마다 `ArchiveStore._attachment_index_missing()` 이 보이는 채널의 첨부 경로를
전부 열거하고 색인 줄 수를 물었다. 첨부가 수천 장인 범위에서 이 열거와, 그 뒤
`attachment_reader.iter_evidence` 의 경로 필터가 검색 시간의 대부분이었다.

여기서는 DB 없이 색인을 흉내 낸다 — 채팅 줄과 첨부 줄은 색인에 있고, 첨부 `missing` 장만
색인에서 빠졌다. 결과는 숫자뿐이다(ms·읽은 문서 수·색인 누락 수). 운영 아카이브를 읽지 않는다.
"""

from __future__ import annotations

import contextlib
import statistics
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

WORKSPACE = "perfws"


def _channel(i: int) -> tuple[str, str]:
    return f"#팀-가상{i:03d}_zzz{i:03d}-성능", f"C0PERF{i:04d}"


def build(
    root: Path,
    *,
    channels: int = 30,
    attachments_per_channel: int = 100,
    chat_per_channel: int = 20,
    rows: int = 12,
) -> None:
    """채널 `channels` 개 × 첨부 `attachments_per_channel` 장의 합성 아카이브를 쓴다."""
    from .archive import attachment_doc, writer

    base = datetime(2026, 11, 2, tzinfo=UTC)
    for c in range(channels):
        name, channel_id = _channel(c)
        messages = [
            writer.IncomingMessage(
                base + timedelta(minutes=i),
                f"담당자{i % 5}",
                f"가상현장{c:03d} 원가율 자료 확인 부탁 {i}",
                source_ts=f"1793{c:03d}000.{i:06d}",
            )
            for i in range(chat_per_channel)
        ]
        writer.ingest(
            root,
            workspace=WORKSPACE,
            channel=name,
            channel_id=channel_id,
            acl=[name],
            messages=messages,
        )
        for a in range(attachments_per_channel):
            body = [f"## 가상현장{c:03d} 보고 {a}", "| 항목 | 값 |", "|---|---|"]
            body += [f"| 항목{r:02d} | {r}.{a % 10}% |" for r in range(rows)]
            if a == 0:
                body.append(f"| 원가율 | 9{c % 10}.{a % 10}% |")
            doc = attachment_doc.AttachmentDoc(
                workspace=WORKSPACE,
                channel_id=channel_id,
                channel=name,
                file_id=f"F{c:04d}{a:05d}",
                name=f"가상보고{c:03d}_{a:04d}.xlsx",
                revision="r01",
                visibility="private",
                acl=frozenset({name}),
                text="\n".join(body),
                conversion_state=attachment_doc.CONVERTED,
                message_ts=f"1792{c:03d}000.{a:06d}",
                filetype="xlsx",
                sha256="e" * 64,
                staged_at="2026-11-01T00:00:00+00:00",
                converted_at="2026-11-01T00:10:00+00:00",
            )
            path = root / doc.relative_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(attachment_doc.render(doc), encoding="utf-8")


def context(channels: int):
    from .access import RequestContext

    return RequestContext(
        workspace=WORKSPACE, channels=frozenset(_channel(i)[0] for i in range(channels))
    )


@contextlib.contextmanager
def simulated_index(store, *, missing: set[str] = frozenset()) -> Iterator[dict]:
    """색인 흉내 — 채팅·첨부 줄이 모두 색인에 있고 `missing` 경로만 빠졌다.

    돌려주는 사전은 DB 호출 계수다(`indexed_counts` 호출·물은 경로 수).
    """
    from . import search_index
    from .archive import attachment_reader

    counts: dict[str, int] = {}
    rows: list[tuple[str, object, bool]] = []
    for doc in store.visible_channel_docs(_everyone()):
        for line in doc.raw_lines:
            path = search_index.rel_path(line.source_path or doc.path, store.root)
            counts[path] = counts.get(path, 0) + 1
            rows.append((path, line, False))
    for doc in attachment_reader.archive_docs(store.root, []):
        path = search_index.rel_path(doc.path, store.root)
        if path in missing:
            continue
        for line in doc.raw_lines:
            counts[path] = counts.get(path, 0) + 1
            rows.append((path, line, True))
    calls = {"indexed_counts": 0, "paths_asked": 0}

    memo: dict[tuple[str, bool], list] = {}

    def _candidates(query, _channels, *_a, attachments_only=False, **_k):
        # 가짜 DB 의 비용이 측정에 섞이지 않게 같은 질의는 한 번만 계산한다.
        key = (query, attachments_only)
        if key not in memo:
            memo[key] = _compute(query, attachments_only)
        return list(memo[key])

    def _compute(query, attachments_only):
        tokens = search_index.tokens_of(query)
        out = []
        for path, line, is_attachment in rows:
            if attachments_only and not is_attachment:
                continue
            if search_index.score_line(tokens, query, line.speaker, line.text):
                out.append(
                    search_index.Candidate(doc_path=path, line_no=line.lineno, spoken_at=line.ts)
                )
        return out[: search_index.CANDIDATE_LIMIT]

    def _indexed_counts(paths):
        calls["indexed_counts"] += 1
        calls["paths_asked"] += len(paths)
        return {p: counts[p] for p in paths if p in counts}

    saved = {
        name: getattr(search_index, name)
        for name in ("candidates", "indexed_counts", "attachment_candidates")
    }
    search_index.candidates = _candidates
    search_index.attachment_candidates = lambda q, ch, *a, **k: _candidates(
        q, ch, attachments_only=True
    )
    search_index.indexed_counts = _indexed_counts
    try:
        yield calls
    finally:
        for name, value in saved.items():
            setattr(search_index, name, value)


def _everyone():
    from .access import RequestContext

    return RequestContext(workspace=WORKSPACE, is_root=True)


def measure(
    root: Path,
    *,
    channels: int,
    query: str = "가상현장001 원가율",
    repeat: int = 5,
    missing: int = 1,
) -> dict:
    """같은 질문을 `repeat` 번 — 첫 회(차가운 캐시)와 나머지 중앙값을 나눠 돌려준다."""
    from .archive import attachment_reader
    from .archive.store import ArchiveStore

    store = ArchiveStore(root)
    files = attachment_reader.source_files(root)
    gone = {Path(p).relative_to(root).as_posix() for p in files[: max(0, missing)]}
    ctx = context(channels)
    runs: list[dict] = []
    with simulated_index(store, missing=gone) as calls:
        for _ in range(max(1, repeat)):
            before = dict(calls)
            started = time.perf_counter()
            lanes = store.search_lanes(query, ctx, limit=40)
            elapsed = (time.perf_counter() - started) * 1000
            runs.append(
                {
                    "ms": round(elapsed, 1),
                    "attachmentMs": int(lanes.stats.get("attachmentMs", 0)),
                    "chatMs": int(lanes.stats.get("chatMs", 0)),
                    "attachmentDocsRead": int(lanes.stats.get("attachmentDocsRead", 0)),
                    "attachmentFallbackScanned": int(
                        lanes.stats.get("attachmentFallbackScanned", 0)
                    ),
                    "attachmentIndexMissing": int(lanes.stats.get("attachmentIndexMissing", 0)),
                    "indexedCountsPaths": calls["paths_asked"] - before["paths_asked"],
                    "attachments": len(lanes.attachments),
                }
            )
    warm = runs[1:] or runs
    return {
        "files": len(files),
        "cold": runs[0],
        "warmMedianMs": round(statistics.median(r["ms"] for r in warm), 1),
        "warm": warm[-1],
    }
