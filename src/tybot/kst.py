"""사용자 시간 = **KST(UTC+9)** — 「오늘·금일·어제」 같은 상대 날짜의 기준(B-113).

서버·컨테이너는 UTC 로 돈다. `date.today()` 나 `datetime.now()` 로 「오늘」 을 정하면
KST 00:00~09:00 사이에는 하루 전 날짜가 「오늘」 이 된다 — 사용자가 아침에 「금일 얘기한 것」
을 물으면 어제 문답을 고르거나 오늘 문답을 놓친다. 상대 날짜를 해석하는 자리는 모두 이
모듈로 KST 날짜 경계를 정한다. 원문 줄 시각(`writer.KST`)도 KST 다.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

#: 「오늘」 과 같은 뜻. 「금일」 은 업무 문서·보고 말투에서 흔하다.
TODAY_WORDS = ("오늘", "금일", "당일")
_TODAY_RE = re.compile("|".join(TODAY_WORDS))


def now(at: datetime | None = None) -> datetime:
    """지금(또는 `at`)을 KST 시각으로. 시간대 없는 값은 UTC 로 본다(서버 시계)."""
    moment = at or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(KST)


def today(at: datetime | None = None) -> date:
    """KST 오늘 날짜."""
    return now(at).date()


def mentions_today(text: str) -> bool:
    """질문이 「오늘·금일·당일」 을 말하나."""
    return bool(_TODAY_RE.search(str(text or "")))


def day_of(stamp) -> date | None:
    """기록 시각 → KST 날짜. ISO 문자열(시간대 없으면 KST — 원문·감사 기록 규칙) 또는 epoch."""
    if stamp is None or stamp == "":
        return None
    if isinstance(stamp, int | float):
        return datetime.fromtimestamp(float(stamp), tz=UTC).astimezone(KST).date()
    text = str(stamp).strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromtimestamp(float(text), tz=UTC).astimezone(KST).date()
        except (ValueError, OverflowError, OSError):
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=KST)
    return moment.astimezone(KST).date()


def period_cutoff(days: int, at: datetime | None = None) -> str:
    """기간 요약의 시작 날짜(KST, `YYYY-MM-DD`). 「오늘」(1일)은 KST 오늘 00:00 부터다."""
    span = max(0, int(days or 0))
    start = today(at) - timedelta(days=span if span > 1 else 0)
    return start.isoformat()


__all__ = ["KST", "TODAY_WORDS", "day_of", "mentions_today", "now", "period_cutoff", "today"]
