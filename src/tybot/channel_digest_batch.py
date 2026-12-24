"""채널×일 다이제스트 배치 — 대상·분량 계산·실행 (B-93 2단계 §7-3).

설계: `docs/design/channel-day-digest.md` §4.

LLM 비용이 드는 일이라 **먼저 센다**(CLAUDE.md 운영 원칙). `plan()` 은 아무것도 쓰지
않고 「몇 채널·며칠·몇 번 호출·대략 몇 토큰」 을 돌려준다. `run()` 은 그 계획을 상한
(`max_calls`) 안에서만 실행한다.

DB 는 **전용 로그인 계정**(`tybot_digest_runtime`, `tybot_digest` 그룹 멤버)으로만 붙는다.
Master(`DATABASE_URL`)로 내려가지 않는다 — Master 는 다이제스트를 읽기만 하고, 쓰는
쪽이 섞이면 누가 무엇을 썼는지가 흐려진다.
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from . import channel_digest, channel_digest_build, digest_jobs

RUNTIME_ROLE = "tybot_digest_runtime"
DSN_FILE_ENV = "TYBOT_DIGEST_DATABASE_URL_FILE"
DEFAULT_DSN_FILE = Path("/etc/tybot/tybot-digest-database-url")

#: 다이제스트 모델. 색인 문장이라 저가 모델로 충분하다(판단·답변이 아니다).
DIGEST_MODEL = "claude-haiku-4-5"
DAILY_LIMIT_ENV = "TYBOT_DIGEST_DAILY_LIMIT_USD"
DEFAULT_DAILY_LIMIT_USD = 5.0
#: 매일 밤 다시 보는 최근 일 수. 그 안에서도 지문이 같은 날은 건너뛴다.
NIGHTLY_DAYS = 3
#: 매일 밤 범위 앞쪽에서 **현재 digest 가 아예 없는 날**을 다시 보는 일 수(2026-12-23).
#: 거절된 날은 행이 없어 범위 안에서는 다음 밤에 다시 잡히지만, 범위를 벗어나면 소급 큐에
#: 넣기 전까지 영영 빠진다. 범위 뒤에 붙여(최신부터) 예산·호출 상한 안에서만 부른다.
RETRY_DAYS = 7
#: 실행 하나가 남기는 거절 세부(진단용) 상한. 본문·숫자 값은 없다.
REJECT_DETAILS_MAX = 500
#: 한 번 실행에서 부를 수 있는 LLM 호출 상한(기본).
DEFAULT_MAX_CALLS = 200
#: 토큰 추정: 한국어 원문 글자 → 입력 토큰 대략 배수. 미리보기용이고 청구 기준이 아니다.
CHARS_PER_TOKEN = 1.5


class DigestDsnError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def resolve_dsn() -> str:
    """전용 DSN. 파일 권한(0600)·URI 형식·접속 계정을 확인한다. Master 로 내려가지 않는다."""
    from .console.vision_dsn import VisionDsnError, _dsn_login, _read_file

    explicit = os.getenv(DSN_FILE_ENV, "").strip()
    path = Path(explicit) if explicit else DEFAULT_DSN_FILE
    try:
        url = _read_file(path, explicit=True)
    except VisionDsnError as exc:
        raise DigestDsnError(exc.code.replace("vision_", "digest_")) from None
    scheme, user = _dsn_login(url)
    if scheme not in {"postgresql", "postgres"}:
        raise DigestDsnError("digest_database_not_uri")
    if user != RUNTIME_ROLE:
        raise DigestDsnError("digest_database_wrong_role")
    if url == os.getenv("DATABASE_URL", "").strip():
        raise DigestDsnError("digest_database_is_master")
    return url


#: 대상 범위 — 수집 중(active)인 전 채널(B-107). 봇 이름 자리에 이 값을 주면 쓴다.
ACTIVE_SCOPE = "active"


def active_channels(connection) -> list[tuple[str, str]]:
    """수집 중(`archive_channel_mode.mode='active'`)인 전 채널. `(workspace, channel_id)`.

    사람 승인을 없애고 digest 를 근거로 쓰는 대신(B-107), 대상은 봇 근거 채널이 아니라
    아카이브가 실제로 쌓이는 채널 전부다. DM 은 이 표에 없다 — 본인 DM 에서만 근거다.
    """
    with connection.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT workspace, channel_id FROM archive_channel_mode
               WHERE mode = 'active' ORDER BY workspace, channel_id"""
        )
        rows = cur.fetchall()
    return [
        (r["workspace"], r["channel_id"]) if isinstance(r, dict) else (r[0], r[1]) for r in rows
    ]


def source_channels(connection, bot: str = ACTIVE_SCOPE) -> list[tuple[str, str]]:
    """대상 채널. `active` 면 수집 중인 전 채널, 아니면 그 봇의 근거 채널(제거되지 않은 것)."""
    if bot == ACTIVE_SCOPE:
        return active_channels(connection)
    with connection.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT workspace, channel_id FROM bot_source_channel
               WHERE bot = %s AND removed_at IS NULL ORDER BY workspace, channel_id""",
            (bot,),
        )
        rows = cur.fetchall()
    return [
        (r["workspace"], r["channel_id"]) if isinstance(r, dict) else (r[0], r[1]) for r in rows
    ]


def nightly_window(today: date) -> tuple[date, date]:
    """매일 밤 범위: 최근 `NIGHTLY_DAYS` 일(오늘 제외 — 아직 끝나지 않은 날)."""
    return today - timedelta(days=NIGHTLY_DAYS), today - timedelta(days=1)


def retry_since(today: date) -> date:
    """매일 밤 「digest 가 없는 날」 을 다시 보는 시작일(`RETRY_DAYS` 일 전)."""
    return today - timedelta(days=RETRY_DAYS)


@dataclass
class Plan:
    channels: int = 0
    days_seen: int = 0
    unchanged: int = 0
    todo: list = field(default_factory=list)  # list[DayInput]
    input_chars: int = 0
    #: 만들 날 중 첨부가 있는 날·그 첨부 본문 글자(2026-12-17). 첨부 규칙 판이 바뀌면 이 날들만
    #: 다시 만든다 — 비용 변화를 미리 보이려고 센다.
    attachment_days: int = 0
    attachment_chars: int = 0
    #: 범위 앞쪽에서 다시 잡은 「현재 digest 가 없는 날」 수(`RETRY_DAYS`). `todo` 에 들어 있다.
    retry_days: int = 0

    @property
    def est_attachment_tokens(self) -> int:
        return int(self.attachment_chars / CHARS_PER_TOKEN)

    @property
    def calls(self) -> int:
        return len(self.todo)

    @property
    def est_input_tokens(self) -> int:
        return int(self.input_chars / CHARS_PER_TOKEN)

    def to_json(self) -> dict:
        return {
            "channels": self.channels,
            "days_seen": self.days_seen,
            "unchanged": self.unchanged,
            "calls": self.calls,
            "est_input_tokens": self.est_input_tokens,
            "attachment_days": self.attachment_days,
            "est_attachment_tokens": self.est_attachment_tokens,
            "retry_days": self.retry_days,
        }


def plan(
    connection,
    root: Path | str,
    channels,
    *,
    since: date,
    until: date,
    model: str = DIGEST_MODEL,
    retry_since: date | None = None,
    priority=None,
) -> Plan:
    """무엇을 만들지 센다. **쓰지 않는다.** 지문이 현재 판과 같은 날은 건너뛴다.

    `retry_since` 를 주면 `[retry_since, since)` 에서 **현재 digest 가 아예 없는 날**(거절됐거나
    아직 못 만든 날)을 범위 뒤에, 최신부터 붙인다. 옛 판이라도 현재 행이 있는 날은 잡지 않는다 —
    그건 원문이 바뀐 날이고 소급(콘솔)의 몫이다.

    `priority`(채널 `(workspace, channel_id)` 집합)를 주면 그 채널의 날을 앞에 세운다 — 범위 안
    날도, 재시도 날도 각각 안에서(2026-12-24 — VIP 근거 채널이 호출 상한·예산에 밀려 경영진 보고가
    「내용 없음」 이 되지 않게). 무엇을 만드는지는 같고 순서만 바뀐다.
    """
    out = Plan()
    retry: list = []
    for workspace, channel_id in channels:
        out.channels += 1
        current = channel_digest_build.current_revisions(connection, workspace, channel_id)
        for day in channel_digest.collect_channel_days(root, workspace, channel_id):
            if day.empty:
                continue
            if retry_since is not None and retry_since <= day.day < since:
                if day.day not in current:
                    retry.append(day)
                continue
            if not (since <= day.day <= until):
                continue
            out.days_seen += 1
            if current.get(day.day) == channel_digest.revision(day, model=model):
                out.unchanged += 1
                continue
            _add(out, day)
    first = frozenset(priority or ())

    def behind(d) -> bool:
        return bool(first) and (d.workspace, d.channel_id) not in first

    # 안정 정렬 — 같은 쪽 안 순서(채널·날짜)는 그대로다. `priority` 가 없으면 순서가 바뀌지 않는다.
    out.todo.sort(key=behind)
    for day in sorted(retry, key=lambda d: (behind(d), -d.day.toordinal())):
        out.retry_days += 1
        _add(out, day)
    return out


def _add(out: Plan, day) -> None:
    out.todo.append(day)
    out.input_chars += len(channel_digest.render_input(day).text)
    if channel_digest.has_attachments(day):
        out.attachment_days += 1
        out.attachment_chars += sum(len(text) for _name, text in day.attachments)


@dataclass
class RunStats:
    made: int = 0
    unchanged: int = 0
    rejected: Counter = field(default_factory=Counter)
    #: 섹션 항목을 버린 사유(B-107). 그날 digest 는 남고 항목만 빠졌다.
    dropped_items: Counter = field(default_factory=Counter)
    skipped_over_cap: int = 0
    #: 예산 풀 상한에 닿아 다음 회차로 넘긴 수(B-107). 실패가 아니다.
    deferred_budget: int = 0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    #: 그중 주간 digest 수(B-107). `made` 에도 들어 있다.
    weeks_made: int = 0
    #: 소급으로 원문을 확인한 날이 속한 (채널 → 주 월요일). 주간 소급 대상이다(B-107).
    #: 실행 안에서만 쓰고 원장에 싣지 않는다.
    backfill_weeks: dict = field(default_factory=dict)
    #: 거절 세부(2026-12-23 진단). (ws, 채널 ID, 날짜, 코드, detail) — 본문·숫자 값 없음.
    #: 실행 안에서만 쓰고 원장에 싣지 않는다(`--explain-rejects`·요약 한 줄).
    reject_details: list = field(default_factory=list)

    def reject(self, code: str, day, detail: dict | None = None) -> None:
        self.rejected[code] += 1
        if len(self.reject_details) < REJECT_DETAILS_MAX:
            self.reject_details.append(
                {
                    "workspace": day.workspace,
                    "channel_id": day.channel_id,
                    "day": day.day.isoformat(),
                    "code": code,
                    **(detail or {}),
                }
            )

    @property
    def calls(self) -> int:
        """모델을 부른 수(만듦 + 거절). 거절률의 분모."""
        return self.made + sum(self.rejected.values())

    @property
    def reject_rate(self) -> float | None:
        return round(sum(self.rejected.values()) / self.calls, 4) if self.calls else None

    def reject_summary(self) -> dict:
        """거절을 (코드, 위치, 숫자 모양)으로 센다. 로그 한 줄용 — 값·본문 없음."""
        out: Counter = Counter()
        for d in self.reject_details:
            key = d["code"]
            if d.get("where"):
                key += f":{d['where']}"
            if d.get("stop_reason"):
                key += f":stop={d['stop_reason']}"
            out[key] += 1
            for shape in d.get("numbers", ()):
                out[f"{d['code']}:num={shape}"] += 1
        return dict(out.most_common(20))

    def to_json(self) -> dict:
        return {
            "made": self.made,
            "weeks_made": self.weeks_made,
            "unchanged": self.unchanged,
            "rejected": dict(self.rejected),
            "dropped_items": dict(self.dropped_items),
            "skipped_over_cap": self.skipped_over_cap,
            "deferred_budget": self.deferred_budget,
            "cost_usd": round(self.cost_usd, 4),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }


def _make_one(connection, day, router, *, model: str, stats: RunStats, budget) -> str:
    """하루 하나를 만든다. 결과 상태를 돌려준다: done · rejected · deferred_budget."""
    if budget is not None:
        estimate = digest_jobs.estimate_call_usd(
            model,
            len(channel_digest.render_input(day).text),
            output_tokens=channel_digest_build.MAX_OUTPUT_TOKENS,
        )
        if not budget.allows(estimate):
            stats.deferred_budget += 1
            return "deferred_budget"
    outcome = channel_digest_build.generate(day, router, model=model)
    stats.cost_usd += outcome.cost_usd
    stats.input_tokens += outcome.input_tokens
    stats.output_tokens += outcome.output_tokens
    if budget is not None and (outcome.cost_usd or outcome.input_tokens):
        budget.spend(day.workspace, outcome.cost_usd)
    if outcome.draft is None:
        stats.reject(outcome.code or "unknown", day, outcome.detail)
        if budget is not None:
            connection.commit()  # 거절돼도 비용은 들었다 — 예산 원장은 남긴다
        return "rejected"
    for code in outcome.draft.dropped_items:
        stats.dropped_items[code] += 1
    channel_digest_build.save(connection, day, outcome, model=model)
    connection.commit()
    stats.made += 1
    return "done"


def run(
    connection,
    the_plan: Plan,
    router,
    *,
    model: str = DIGEST_MODEL,
    max_calls: int = DEFAULT_MAX_CALLS,
    budget=None,
) -> RunStats:
    """계획을 상한 안에서 실행한다. 날마다 커밋한다 — 중간에 멈춰도 만든 것은 남는다.

    `budget`(`digest_jobs.Budget`)이 있으면 호출 전에 풀 상한을 본다. 닿으면 거기서 멈추고
    남은 날은 `deferred_budget` 으로 센다 — 상한 바로 밑에서 하나씩 넘기며 계속 부르지 않는다.
    """
    stats = RunStats(unchanged=the_plan.unchanged)
    for index, day in enumerate(the_plan.todo):
        if index >= max_calls:
            stats.skipped_over_cap = len(the_plan.todo) - index
            break
        state = _make_one(connection, day, router, model=model, stats=stats, budget=budget)
        if state == "deferred_budget":
            stats.deferred_budget += len(the_plan.todo) - index - 1
            break
    return stats


def run_backfill(
    connection,
    root,
    router,
    *,
    run_id: int,
    model: str = DIGEST_MODEL,
    max_calls: int = DEFAULT_MAX_CALLS,
    budget=None,
    stats: RunStats | None = None,
    allowed: set[tuple[str, str]] | None = None,
) -> RunStats:
    """소급 큐를 최신 날짜부터 처리한다(B-107).

    - 원문이 없는 날은 `empty`, 지문이 현재 판과 같으면 `unchanged` — 둘 다 호출 0회
    - 대상 범위(`allowed`) 밖으로 바뀐 채널(수집 중지 등)은 `cancelled`
    - 상한(`max_calls`·예산)에 닿으면 멈춘다. 예산이면 그 작업은 `deferred_budget` 으로 남아
      다음 회차에 다시 잡힌다
    """
    stats = stats or RunStats()
    calls = 0
    jobs = digest_jobs.pending_jobs(connection, limit=max(max_calls * 4, 50))
    days_cache: dict[tuple[str, str], dict] = {}
    current_cache: dict[tuple[str, str], dict] = {}
    for job in jobs:
        key = (job["workspace"], job["channel_id"])
        if allowed is not None and key not in allowed:
            digest_jobs.mark_job(connection, job["id"], state="cancelled", run_id=run_id,
                                 error_code="out_of_scope")
            connection.commit()
            continue
        if key not in days_cache:
            days_cache[key] = {
                d.day: d for d in channel_digest.collect_channel_days(root, *key)
            }
            current_cache[key] = channel_digest_build.current_revisions(connection, *key)
        day = days_cache[key].get(job["day"])
        if day is None or day.empty:
            digest_jobs.mark_job(connection, job["id"], state="empty", run_id=run_id)
            connection.commit()
            continue
        if current_cache[key].get(day.day) == channel_digest.revision(day, model=model):
            stats.unchanged += 1
            digest_jobs.mark_job(connection, job["id"], state="unchanged", run_id=run_id)
            connection.commit()
            # 일일은 이미 현재여도 그 주의 주간은 없을 수 있다(주간 도입 전 소급분).
            _note_week(stats, key, day.day)
            continue
        if calls >= max_calls:
            stats.skipped_over_cap += 1
            continue
        calls += 1
        state = _make_one(connection, day, router, model=model, stats=stats, budget=budget)
        digest_jobs.mark_job(connection, job["id"], state=state, run_id=run_id)
        connection.commit()
        if state == "deferred_budget":
            break
        _note_week(stats, key, day.day)
    return stats


def _note_week(stats: RunStats, key: tuple[str, str], day) -> None:
    """소급한 날의 주를 기록한다. 주간 소급은 이 (채널, 주)만 — 전 채널×전 주로 넓히지 않는다."""
    from .channel_week_digest import week_start

    stats.backfill_weeks.setdefault(key, set()).add(week_start(day))


def build_router(*, cost_state_path: str):
    from .gateway.router import Router

    raw = os.getenv(DAILY_LIMIT_ENV, "").strip()
    try:
        limit = float(raw) if raw else DEFAULT_DAILY_LIMIT_USD
    except ValueError:
        limit = DEFAULT_DAILY_LIMIT_USD
    return Router.from_default_registry(
        default_model=DIGEST_MODEL,
        daily_limit_usd=limit,
        cost_state_path=cost_state_path,
        fallback_models=(),
    )


def today_kst() -> date:
    return datetime.now(channel_digest.KST).date()


__all__ = [
    "ACTIVE_SCOPE",
    "DEFAULT_MAX_CALLS",
    "DIGEST_MODEL",
    "NIGHTLY_DAYS",
    "RETRY_DAYS",
    "RUNTIME_ROLE",
    "DigestDsnError",
    "Plan",
    "RunStats",
    "active_channels",
    "build_router",
    "nightly_window",
    "plan",
    "resolve_dsn",
    "retry_since",
    "run",
    "run_backfill",
    "source_channels",
    "today_kst",
]
