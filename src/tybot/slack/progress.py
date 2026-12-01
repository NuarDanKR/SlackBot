"""A request-owned progress message, replaced by its final response.

## 재시작에 끊긴 요청 (2026-12-01)

배포가 봇을 재시작하면 처리 중이던 요청은 사라지고 「시간이 더 걸릴 수 있습니다…
완료되면 이 메시지를 답변으로 갱신하겠습니다」 만 영원히 남았다. 사람은 30분을
기다리다 봇이 고장 났다고 읽는다.

그래서 진행 안내를 띄운 요청을 프로세스 안에 등록해 두고, 종료 신호를 받으면
:func:`interrupt_all` 이 그 안내를 「중단되었습니다. 다시 질문해 주세요」 로 바꾼다.
요청 자체를 이어받지는 않는다 — 다른 프로세스가 같은 질문을 다시 처리하면 답이
두 번 나가거나 비용이 두 번 든다. 사람이 다시 묻게 한다.
"""

from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)

INTERRUPTED_TEXT = "봇이 재시작되어 이 요청의 답변이 중단되었습니다. 같은 질문을 다시 보내 주세요."

_active: set[RequestProgress] = set()
_active_lock = threading.Lock()


class RequestProgress:
    def __init__(self, client, say, *, channel: str, root_ts: str, delay: float = 3):
        self.client = client
        self.say = say
        self.channel = channel
        self.root_ts = root_ts
        self.ts = ""
        self.done = False
        self.started = False
        self.lock = threading.Lock()
        self.timer = threading.Timer(delay, self.show)
        self.timer.daemon = True
        self.slow_timer = threading.Timer(30, self.show_slow)
        self.slow_timer.daemon = True

    def start(self):
        self.started = True
        with _active_lock:
            _active.add(self)
        self.timer.start()
        self.slow_timer.start()

    def _forget(self):
        with _active_lock:
            _active.discard(self)

    def show_slow(self):
        with self.lock:
            if self.done or not self.ts:
                return
            try:
                self.client.chat_update(
                    channel=self.channel,
                    ts=self.ts,
                    text=(
                        "여러 자료를 확인하고 있어 답변에 시간이 더 걸릴 수 있습니다. "
                        "완료되면 이 메시지를 답변으로 갱신하겠습니다."
                    ),
                )
            except Exception:  # noqa: BLE001 - progress is best effort
                log.warning("지연 안내 갱신 실패 ch=%s", self.channel)

    def show(self):
        # Serializing post and completion prevents a late orphan progress message.
        with self.lock:
            if self.done or self.ts:
                return
            try:
                response = self.say(
                    text="요청을 확인하고 있습니다. 자료 확인과 답변 작성에 시간이 걸리고 있습니다.",
                    thread_ts=self.root_ts,
                )
                self.ts = str(response.get("ts") or "")
            except Exception:  # noqa: BLE001 - progress failure must not block answers
                log.warning("진행 안내 게시 실패 ch=%s", self.channel)

    def send(self, **kwargs):
        self._forget()
        with self.lock:
            self.done = True
            self.timer.cancel()
            self.slow_timer.cancel()
            if self.ts:
                update = dict(kwargs)
                update.pop("thread_ts", None)
                update.setdefault("blocks", [])
                try:
                    return self.client.chat_update(channel=self.channel, ts=self.ts, **update)
                except Exception:  # noqa: BLE001 - final posting remains available
                    log.warning("진행 안내 갱신 실패 ch=%s", self.channel)
                    kwargs["thread_ts"] = self.root_ts
            return self.say(**kwargs)

    def close(self):
        self._forget()
        with self.lock:
            self.done = True
            self.timer.cancel()
            self.slow_timer.cancel()

    def interrupt(self, *, wait: float = 2.0) -> bool:
        """종료 직전. 아직 답이 안 나간 요청의 안내를 「중단」 으로 바꾼다.

        답을 보내는 중(잠금을 쥔 상태)이면 기다리지 않는다 — 그 답이 곧 나간다.
        안내가 아직 안 떴으면(3초 전) 같은 스레드에 새로 적는다. 사람에게는 아무 말
        없이 끝나는 것보다 낫다.
        """
        if not self.lock.acquire(timeout=wait):
            return False
        try:
            if self.done:
                return False
            self.done = True
            self.timer.cancel()
            self.slow_timer.cancel()
            try:
                if self.ts:
                    self.client.chat_update(
                        channel=self.channel, ts=self.ts, text=INTERRUPTED_TEXT, blocks=[]
                    )
                else:
                    self.say(text=INTERRUPTED_TEXT, thread_ts=self.root_ts)
            except Exception:  # noqa: BLE001 - shutdown must not hang on Slack
                log.warning("중단 안내 실패 ch=%s", self.channel)
                return False
            return True
        finally:
            self.lock.release()
            self._forget()


def interrupt_all(*, wait: float = 2.0) -> int:
    """진행 중인 모든 요청의 안내를 「중단」 으로 바꾼다. 바꾼 수를 돌려준다."""
    with _active_lock:
        pending = list(_active)
    count = 0
    for progress in pending:
        if progress.interrupt(wait=wait):
            count += 1
    return count


def active_count() -> int:
    with _active_lock:
        return len(_active)


__all__ = ["INTERRUPTED_TEXT", "RequestProgress", "active_count", "interrupt_all"]
