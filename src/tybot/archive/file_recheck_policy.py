"""파일 탭 복구본 재확인 정책 — DB(`archiver_workspace_runtime`)가 정본이다(B-113).

| 열 | 기본 | 뜻 |
|---|---|---|
| `file_recheck_enabled` | 켬 | Archiver 가 매일 밤 파일 목록만 읽어 삭제·공유 철회를 반영한다 |
| `file_freshness_days` | 30 | 마지막 확인이 이보다 오래되면 QA 에 「미확인」 으로 남긴다 |

재확인은 파일 목록 조회뿐이다(내려받기·LLM 없음) — 비용이 없어 기본 켬이다. 행이 없거나
DB 를 못 읽으면 기본값이다. 「미확인」 은 **근거에서 빼는 사유가 아니다**(확인된 삭제·철회만
뺀다) — 그래서 DB 를 못 읽어도 근거가 줄지 않는다. 값은 짧게 기억한다(`CACHE_SECONDS`).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass

log = logging.getLogger("tybot.archive.file_recheck_policy")

DEFAULT_ENABLED = True
DEFAULT_FRESHNESS_DAYS = 30
FRESHNESS_RANGE = (1, 365)
CACHE_SECONDS = 300.0

_lock = threading.Lock()
_cache: dict[str, tuple[float, FileRecheckPolicy]] = {}
_override: dict[str, FileRecheckPolicy] | None = None


@dataclass(frozen=True)
class FileRecheckPolicy:
    enabled: bool = DEFAULT_ENABLED
    freshness_days: int = DEFAULT_FRESHNESS_DAYS
    #: `db`(행에서 읽음) · `default`(행 없음) · `unknown`(DB 못 읽음)
    source: str = "default"


def from_row(row: dict | None) -> FileRecheckPolicy:
    if not row:
        return FileRecheckPolicy()
    days = row.get("file_freshness_days")
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = DEFAULT_FRESHNESS_DAYS
    low, high = FRESHNESS_RANGE
    return FileRecheckPolicy(
        enabled=row.get("file_recheck_enabled") is not False,
        freshness_days=min(high, max(low, days)),
        source="db",
    )


def _fetch(workspace: str) -> FileRecheckPolicy:
    if not os.getenv("DATABASE_URL"):
        return FileRecheckPolicy()
    try:
        from ..console.supervisor_repo import default_repo

        row = default_repo().file_recheck_policy(workspace)
    except Exception:
        log.warning("[%s] file recheck policy unavailable", workspace, exc_info=True)
        return FileRecheckPolicy(source="unknown")
    return from_row(row)


def current(workspace: str, *, now: float | None = None) -> FileRecheckPolicy:
    """이 워크스페이스의 정책(짧게 기억한다)."""
    if _override is not None:
        return _override.get(workspace, FileRecheckPolicy())
    moment = time.monotonic() if now is None else now
    with _lock:
        hit = _cache.get(workspace)
        if hit and hit[0] > moment:
            return hit[1]
    policy = _fetch(workspace)
    with _lock:
        _cache[workspace] = (moment + CACHE_SECONDS, policy)
    return policy


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def set_override(policies: dict[str, FileRecheckPolicy] | None) -> None:
    """시험 전용."""
    global _override
    _override = policies
    clear_cache()


__all__ = [
    "DEFAULT_ENABLED",
    "DEFAULT_FRESHNESS_DAYS",
    "FRESHNESS_RANGE",
    "FileRecheckPolicy",
    "clear_cache",
    "current",
    "from_row",
    "set_override",
]
