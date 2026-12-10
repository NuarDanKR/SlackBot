"""대화형 모델 지출을 예산 원장(`model_budget_ledger`)에 적는다(B-107 F · 예산 풀 `interactive`).

배치(digest)는 자기 실행 안에서 `digest_jobs.Budget` 으로 원장에 적는다. 대화형 질문은
그 길이 없어서 콘솔 예산 화면의 `interactive` 풀이 늘 0 이었다 — 쓴 돈이 화면에 없으면
상한을 정할 근거도 없다.

## 어떻게 적나

봇 라우터의 `CostGuard.record()` 가 호출마다 이 기록기를 부른다(`on_record` 훅). 그래서
분해기·답변·전문 봇 호출이 **빠짐없이** 들어온다. 배치 라우터에는 훅을 걸지 않는다 —
걸면 배치 지출이 두 풀에 두 번 잡힌다.

- **답변 경로에서 DB 를 열지 않는다.** 호출마다 메모리에 모으고, 백그라운드 스레드가
  `FLUSH_SECONDS` 마다 (날짜, 워크스페이스)별로 한 번씩 upsert 한다
- 원장 쓰기 실패는 답변을 막지 않는다. 모은 값은 다음 회차에 다시 시도하고, 쌓인 칸이
  `MAX_PENDING_KEYS` 를 넘으면 오래된 것부터 버리고 로그를 남긴다(메모리를 지키는 쪽)
- 날짜는 KST. 원장의 다른 풀과 같은 기준이다
- 이 원장은 **기록**이다. 대화형 상한은 여전히 `CostGuard` 가 건다
"""

from __future__ import annotations

import atexit
import logging
import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger("tybot.budget_ledger")

KST = timezone(timedelta(hours=9))
POOL_INTERACTIVE = "interactive"
FLUSH_SECONDS = 30.0
MAX_PENDING_KEYS = 2_000


def _today() -> date:
    return datetime.now(KST).date()


class SpendRecorder:
    """`(workspace, usd)` 를 받아 모았다가 원장에 적는다. 스레드 안전."""

    def __init__(
        self,
        connect: Callable,
        *,
        pool: str = POOL_INTERACTIVE,
        today: Callable[[], date] = _today,
    ) -> None:
        self._connect = connect
        self._pool = pool
        self._today = today
        self._lock = threading.Lock()
        # (day, workspace) -> [calls, usd]
        self._pending: dict[tuple[date, str], list] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __call__(self, workspace: str, usd: float) -> None:
        cost = float(usd or 0.0)
        if cost < 0:
            return
        key = (self._today(), str(workspace or "").strip().lower() or "-")
        with self._lock:
            slot = self._pending.setdefault(key, [0, 0.0])
            slot[0] += 1
            slot[1] += cost
            if len(self._pending) > MAX_PENDING_KEYS:
                oldest = min(self._pending)
                dropped = self._pending.pop(oldest)
                logger.warning(
                    "예산 원장 대기분이 넘쳐 가장 오래된 칸을 버림 day=%s ws=%s calls=%d",
                    oldest[0],
                    oldest[1],
                    dropped[0],
                )

    def flush(self) -> int:
        """모은 것을 적는다. 적은 칸 수. 실패한 칸은 돌려 놓는다."""
        with self._lock:
            batch, self._pending = self._pending, {}
        if not batch:
            return 0
        from .digest_jobs import record_spend

        # 적힌 칸만 지운다. 연결이 autocommit 이라 칸마다 바로 확정되므로, 도중에 끊겨도
        # 이미 적힌 칸을 돌려 놓으면 다음 회차에 두 번 더해진다.
        done: set[tuple[date, str]] = set()
        try:
            with self._connect() as conn:
                if conn is not None:
                    for (day, workspace), (calls, usd) in sorted(batch.items()):
                        try:
                            record_spend(
                                conn,
                                day=day,
                                pool=self._pool,
                                workspace=workspace,
                                cost_usd=usd,
                                calls=calls,
                            )
                        except Exception:  # noqa: BLE001 - 한 칸 실패가 나머지를 막지 않는다
                            continue
                        done.add((day, workspace))
        except Exception:
            logger.warning("예산 원장 쓰기 실패 — 다음 회차에 다시 시도", exc_info=True)
        written = len(done)
        failed = {k: v for k, v in batch.items() if k not in done}
        if failed:
            with self._lock:
                for key, (calls, usd) in failed.items():
                    slot = self._pending.setdefault(key, [0, 0.0])
                    slot[0] += calls
                    slot[1] += usd
        return written

    def start(self, interval: float = FLUSH_SECONDS) -> SpendRecorder:
        """백그라운드로 주기 기록을 시작한다. 프로세스가 끝날 때 한 번 더 적는다."""
        if self._thread is not None:
            return self

        def loop() -> None:
            while not self._stop.wait(interval):
                self.flush()

        self._thread = threading.Thread(target=loop, name="budget-ledger", daemon=True)
        self._thread.start()
        atexit.register(self.close)
        return self

    def close(self) -> None:
        self._stop.set()
        self.flush()


__all__ = ["FLUSH_SECONDS", "POOL_INTERACTIVE", "SpendRecorder"]
