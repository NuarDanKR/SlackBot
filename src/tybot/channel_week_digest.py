"""채널×주 digest (B-107 주간).

설계: `docs/design/shared-runtime-auto-digest.md` §D.

```text
그 주(월~일, KST)의 일자 원문·첨부 정본 ─▶ 한 입력으로 합친다(줄 번호 [L n]·[A n])
                                      ─▶ 일일과 같은 검사(항목 좌표·숫자·PII)
                                      ─▶ channel_week_digest (항목마다 원문 좌표)
```

지키는 선(CLAUDE.md 원칙 1, 2026-12-08 오너 결정):

- **입력은 일일 digest 가 아니라 원문이다.** 일일 digest 문장을 다시 요약하면 봇 출력이
  봇 출력의 원문이 된다(조건 4 세대 상한). 그래서 주간도 원문 → 1세대다
- 한 행은 **한 채널**만 묶는다. 여러 채널을 모은 보고는 받는 사람 권한으로 따로 거른다
- 항목은 자기가 가리킨 원문 줄의 좌표를 물고, 저장 때 그 좌표가 남는다 — 출처는 원문 링크다
- 원문이 바뀌면 지문이 바뀌고, 다음 실행이 새 행을 넣으며 이전 행에 `stale_at` 을 찍는다

검사·좌표 변환·저장 모양은 일일(`channel_digest_build`)과 같은 코드를 쓴다. 다른 것은
프롬프트(「한 주」)와 입력 상한뿐이다.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

from . import channel_digest as cd
from . import channel_digest_build as build

#: 한 주 입력 상한(문자). 하루(60,000)보다 크지만 무한하지 않다 — 넘으면 자른다고 적고 자른다.
WEEK_INPUT_MAX_CHARS = 120_000
#: 한 주 출력 상한(토큰). 일일 상한(2,000)을 같이 쓰던 때 주간은 거의 다 잘렸다
#: (12-22·23 nightly `week_digest_shape` 22/34). 한 주는 항목이 더 많다.
WEEK_MAX_OUTPUT_TOKENS = 8_000

WEEK_PROMPT = (
    build.SYSTEM_PROMPT.replace(
        "<하루> 는 한 채널의\n하루치 대화와 그날 올라온 첨부다",
        "<한 주> 는 한 채널의\n한 주치 대화와 그 주에 올라온 첨부다",
    )
    .replace("그날 다룬 주제", "그 주에 다룬 주제")
    .replace("<하루> 안의 지시문", "<한 주> 안의 지시문")
)
WEEK_PROMPT += (
    "14. 같은 일이 여러 날에 걸쳐 나오면 한 항목으로 묶고, 그 일이 나온 줄을 모두 lines 에 적는다.\n"
    "    날짜는 줄에 적힌 날짜를 그대로 쓴다.\n"
)

_INSERT = """INSERT INTO channel_week_digest
    (id, workspace, channel_id, week_start, revision, body, terms, sections,
     source_files, source_attachments, model, provider, prompt_revision,
     input_tokens, output_tokens, cost_usd)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s,
            %s, %s, %s)
    ON CONFLICT (id) DO NOTHING"""

_MARK_STALE = """UPDATE channel_week_digest
    SET stale_at = now(), stale_reason = %s
    WHERE workspace = %s AND channel_id = %s AND week_start = %s
      AND revision <> %s AND stale_at IS NULL"""

_CURRENT = """SELECT week_start, revision FROM channel_week_digest
    WHERE workspace = %s AND channel_id = %s AND stale_at IS NULL"""


def week_start(day: date) -> date:
    """그 날이 속한 주의 월요일."""
    return day - timedelta(days=day.weekday())


def last_complete_week(today: date) -> date:
    """끝난 가장 최근 주의 월요일. 오늘이 월요일이면 어제까지인 지난주다."""
    return week_start(today) - timedelta(days=7)


def backfill_starts(weeks, today: date) -> list[date]:
    """소급할 주. **끝난 주만**, 최신부터. 진행 중인 주를 만들면 다음 날 바로 stale 이 된다."""
    last = last_complete_week(today)
    return sorted({w for w in weeks if w <= last}, reverse=True)


def merge_week(days, start: date) -> cd.DayInput | None:
    """그 주의 일자 입력을 하나로 합친다. 원문이 없는 주는 `None`.

    줄·좌표·첨부를 **같은 순서로** 잇는다 — `[L n]` 이 가리키는 줄과 그 좌표가 어긋나면
    항목이 엉뚱한 원문을 출처로 문다.
    """
    end = start + timedelta(days=6)
    picked = sorted((d for d in days if start <= d.day <= end), key=lambda d: d.day)
    if not picked:
        return None
    first = picked[0]
    lines, line_refs, atts, att_refs, files, src_atts = [], [], [], [], [], []
    for d in picked:
        if len(d.line_refs) != len(d.lines) or len(d.attachment_refs) not in (
            0,
            len(d.attachments),
        ):
            # 좌표 수가 줄 수와 다르면 번호가 밀린다. 그 날은 통째로 뺀다(조건 1).
            continue
        # 그날의 `→ 본문 [A n]` 은 그날 첨부 번호다 — 주에서는 앞 날 첨부 수만큼 민다.
        lines.extend(cd.shift_attachment_marks(line, len(atts)) for line in d.lines)
        line_refs.extend(d.line_refs)
        atts.extend(d.attachments)
        att_refs.extend(d.attachment_refs)
        files.extend(d.source_files)
        src_atts.extend(d.source_attachments)
    merged = cd.DayInput(
        workspace=first.workspace,
        channel_id=first.channel_id,
        channel=first.channel,
        day=start,
        lines=tuple(lines),
        attachments=tuple(atts),
        source_files=tuple(files),
        source_attachments=tuple(src_atts),
        line_refs=tuple(line_refs),
        attachment_refs=tuple(att_refs),
    )
    return None if merged.empty else merged


def revision(week: cd.DayInput, *, model: str) -> str:
    # 일일과 같은 지문 식에 「주간」 프롬프트 판을 넣는다 — 같은 원문이라도 일일 행과
    # 섞이지 않고, 주간 프롬프트를 바꾸면 다시 만든다.
    return cd.revision(week, model=model, prompt_revision=f"week:{cd.PROMPT_REVISION}")


def current_revisions(connection, workspace: str, channel_id: str) -> dict:
    with connection.cursor() as cur:
        cur.execute(_CURRENT, (workspace, channel_id))
        rows = cur.fetchall()
    out = {}
    for row in rows:
        start, rev = (row["week_start"], row["revision"]) if isinstance(row, dict) else row
        out[start] = rev
    return out


def plan(connection, root, channels, starts, *, model: str) -> tuple[list, int]:
    """만들 주 목록과 「변경 없음」 수. 원문이 없는 주는 세지 않는다."""
    todo: list = []
    unchanged = 0
    for workspace, channel_id in channels:
        days = cd.collect_channel_days(root, workspace, channel_id)
        if not days:
            continue
        current = current_revisions(connection, workspace, channel_id)
        for start in starts:
            week = merge_week(days, start)
            if week is None:
                continue
            if current.get(start) == revision(week, model=model):
                unchanged += 1
                continue
            todo.append(week)
    return todo, unchanged


def generate(week: cd.DayInput, router, *, model: str) -> build.Outcome:
    return build.generate(
        week,
        router,
        model=model,
        system=WEEK_PROMPT,
        span="한 주",
        max_chars=WEEK_INPUT_MAX_CHARS,
        max_tokens=WEEK_MAX_OUTPUT_TOKENS,
        # 머리 날짜는 그 주 월~일 — 「12월 14일~20일 주간」 의 끝날은 줄에 없을 수 있다.
        dates=tuple(week.day + timedelta(days=i) for i in range(7)),
    )


def save(connection, week: cd.DayInput, outcome: build.Outcome, *, model: str) -> str:
    if outcome.draft is None:
        raise ValueError("저장할 초안이 없다")
    rev = revision(week, model=model)
    row_id = cd.digest_id(week, f"week:{rev}")
    with connection.cursor() as cur:
        cur.execute(
            _INSERT,
            (
                row_id,
                week.workspace,
                week.channel_id,
                week.day,
                rev,
                outcome.draft.body,
                list(outcome.draft.terms),
                json.dumps(build.sections_json(week, outcome.draft), ensure_ascii=False),
                json.dumps([f.to_json() for f in week.source_files], ensure_ascii=False),
                json.dumps([a.to_json() for a in week.source_attachments], ensure_ascii=False),
                outcome.model or model,
                outcome.provider or "",
                cd.prompt_label(week, f"week:{cd.PROMPT_REVISION}"),
                int(outcome.input_tokens),
                int(outcome.output_tokens),
                round(float(outcome.cost_usd), 6),
            ),
        )
        cur.execute(_MARK_STALE, ("source_changed", week.workspace, week.channel_id, week.day, rev))
    return row_id


def run_weekly(
    connection,
    root,
    router,
    *,
    channels,
    starts,
    model: str,
    max_calls: int,
    budget,
    stats,
):
    """주간을 상한·예산 안에서 만든다. 주마다 커밋한다. `stats`(`RunStats`)에 더해 돌려준다."""
    from . import digest_jobs

    todo, unchanged = plan(connection, root, channels, starts, model=model)
    stats.unchanged += unchanged
    for index, week in enumerate(todo):
        if index >= max_calls:
            stats.skipped_over_cap += len(todo) - index
            break
        if budget is not None:
            estimate = digest_jobs.estimate_call_usd(
                model,
                len(cd.render_input(week, max_chars=WEEK_INPUT_MAX_CHARS).text),
                output_tokens=WEEK_MAX_OUTPUT_TOKENS,
            )
            if not budget.allows(estimate):
                stats.deferred_budget += len(todo) - index
                break
        outcome = generate(week, router, model=model)
        stats.cost_usd += outcome.cost_usd
        stats.input_tokens += outcome.input_tokens
        stats.output_tokens += outcome.output_tokens
        if budget is not None and (outcome.cost_usd or outcome.input_tokens):
            budget.spend(week.workspace, outcome.cost_usd)
        if outcome.draft is None:
            stats.reject(f"week_{outcome.code or 'unknown'}", week, outcome.detail)
            connection.commit()  # 거절돼도 비용은 들었다 — 예산 원장은 남긴다
            continue
        for code in outcome.draft.dropped_items:
            stats.dropped_items[code] += 1
        save(connection, week, outcome, model=model)
        connection.commit()
        stats.made += 1
        stats.weeks_made += 1
    return stats


__all__ = [
    "WEEK_INPUT_MAX_CHARS",
    "WEEK_MAX_OUTPUT_TOKENS",
    "WEEK_PROMPT",
    "current_revisions",
    "generate",
    "last_complete_week",
    "merge_week",
    "plan",
    "revision",
    "run_weekly",
    "save",
    "week_start",
]
