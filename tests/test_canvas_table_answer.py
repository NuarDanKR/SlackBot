"""「표로」 요청은 답변 생성 단계까지 닿고, Canvas 에는 실제 Markdown 표가 간다 (2026-12-15).

사례: 가정산 표 요약 요청에 Canvas 가 기투입·잔여·소계·원가율·손익을 글머리표로 나열했다.
자료는 합성이다. 모델은 가짜 provider, Slack 은 `canvases_create` 를 기록하는 가짜 client.

거는 것:
1. 표 요청(질문의 「표로」 또는 `artifact.layout=table`)이 답변 모델 입력에 표 지시로 들어간다
   — Canvas 지시와 함께 질문에서 「표로」 가 지워져도(`캔버스로 표로 정리해줘`)
2. 모델이 글머리표로 쓰면 형식만 한 번 다시 맡기고, 숫자가 바뀌면 받지 않고 밝힌다
3. `canvases_create` 의 `document_content.markdown` 은 항목=행, 지표=열인 표다.
   빈 칸·대시·괄호 부호를 보존하고, 긴 표는 300셀 단위로 헤더를 반복해 나눈다
4. TYBot·VIPBot 이 같은 경로다
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tybot import canvas_answer, master_planner
from tybot.access import RequestContext
from tybot.answer import AnswerEngine
from tybot.archive.store import ArchiveStore
from tybot.gateway.base import LLMResponse, ModelSpec, Sensitivity
from tybot.gateway.cost import CostGuard
from tybot.gateway.router import Router
from tybot.intent import Intent
from tybot.vip_profile import executive_prompts

CHANNEL = "#현장_김해외동(180182)_채팅방"
DOC = f"""---
workspace: pilot
channel: "{CHANNEL}"
channel_id: C-PILOT
visibility: private
acl: [{CHANNEL}]
doc_count: 1
last_ingested: 2026-12-10T17:00+09:00
---

## 요약 (사람이 관리, 봇은 수정 금지)
-

## 원문 (자동 취합, 편집 금지)
> [2026-12-10 09:15] 홍길동: 가정산 공사 기투입 1,250 잔여 430 소계 1,680 원가율 92.1% 손익 (145)
> [2026-12-10 09:16] 홍길동: 가정산 설계 기투입 80 잔여 - 소계 80 원가율 - 손익 12
"""
BULLETS = (
    "가정산 요약입니다.\n• 공사 기투입: 1,250 / 잔여: 430 / 소계: 1,680 / 원가율: 92.1% / "
    "손익: (145)\n• 설계 기투입: 80 / 잔여: - / 소계: 80 / 원가율: - / 손익: 12"
)
TABLE = (
    "가정산 요약입니다.\n\n"
    "| 항목 | 기투입 | 잔여 | 소계 | 원가율 | 손익 |\n"
    "| --- | --- | --- | --- | --- | --- |\n"
    "| 공사 | 1,250 | 430 | 1,680 | 92.1% | (145) |\n"
    "| 설계 | 80 | - | 80 | - | 12 |"
)
#: 표로는 바꿨지만 합계 행을 **계산해 넣은** 재작성 — 받지 않아야 한다.
TABLE_WITH_TOTAL = TABLE + "\n| 합계 | 1,330 | 430 | 1,760 | - | (133) |"


class Provider:
    name = "anthropic"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, spec, messages, *, max_tokens=1024, temperature=0.0):
        self.calls.append(list(messages))
        text = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return LLMResponse(text, spec.model, self.name, 100, 20, 0.001)


class Client:
    def __init__(self):
        self.created = []

    def canvases_create(self, **kw):
        self.created.append(kw)
        return {"canvas_id": "F0CANVAS01"}

    def files_info(self, file):
        return {"file": {"permalink": "https://example.invalid/canvas"}}


def _engine(tmp_path: Path, provider: Provider, *, vip: bool = False) -> AnswerEngine:
    path = tmp_path / "channels" / "pilot" / "가정산.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DOC, encoding="utf-8")
    router = Router(
        providers={"anthropic": provider},
        registry={
            "claude-sonnet-5": ModelSpec(
                "claude-sonnet-5", "anthropic", 3.0, 15.0, Sensitivity.CONFIDENTIAL
            )
        },
        cost_guard=CostGuard(10.0),
    )
    return AnswerEngine(
        ArchiveStore(tmp_path),
        router,
        allow_master_business_answers=True,
        **({"prompts": executive_prompts()} if vip else {}),
    )


def _ctx():
    return RequestContext(workspace="pilot", channels=frozenset({CHANNEL}))


def _task(raw: str, *, layout: str = "auto"):
    canvas, cleaned = canvas_answer.parse_request(raw)
    intent = Intent("search", question=cleaned, artifact_layout=layout)
    decision = master_planner.from_intents(
        [intent],
        text=cleaned,
        canvas_requested=canvas,
        table_requested=bool(canvas_answer.TABLE_REQUEST_RE.search(raw)),
    )
    return cleaned, intent, decision.tasks[0]


def _table(markdown: str) -> list[list[str]]:
    rows = [line for line in markdown.splitlines() if line.strip().startswith("|")]
    return [[cell.strip() for cell in row.strip().strip("|").split("|")] for row in rows]


def _canvas(reply: str, *, bot: str = "tybot") -> str:
    client = Client()
    canvas_answer.create(
        client, reply, title="가정산", bot_name=bot, question="가정산 표로 요약해줘"
    )
    return client.created[0]["document_content"]["markdown"]


# --- 1. 표 요청이 답변 모델에 닿는다 ---------------------------------------------


def test_a_canvas_order_that_swallows_the_table_word_still_sets_a_table_layout():
    cleaned, _, task = _task("가정산 캔버스로 표로 정리해줘")
    assert cleaned == "가정산"  # 「표로」 는 질문에서 사라진다(수정 전 표 요청이 여기서 끊겼다)
    assert task.artifact.layout == "table" and task.artifact.wants_canvas


def test_an_explicit_timeline_layout_is_not_overridden():
    _, _, task = _task("일정 표로 정리해줘", layout="timeline")
    assert task.artifact.layout == "timeline"


@pytest.mark.parametrize("vip", [False, True], ids=["tybot", "vipbot"])
def test_the_answer_prompt_carries_the_table_directive(tmp_path, vip):
    provider = Provider(TABLE)
    cleaned, intent, task = _task("가정산 캔버스로 표로 정리해줘")
    ans = _engine(tmp_path, provider, vip=vip).respond(cleaned, _ctx(), intent, task=task)

    user = provider.calls[0][-1].content
    assert canvas_answer.TABLE_DIRECTIVE in user
    assert "항목(현장·공종·대상 등)을 행으로" in user
    assert "합계·차이·비율을 **계산해 채우지 않는다.**" in user
    assert len(provider.calls) == 1  # 표로 답했으면 다시 부르지 않는다
    assert canvas_answer.has_markdown_table(ans.text)


def test_a_plain_question_gets_no_table_directive(tmp_path):
    provider = Provider("기성금 답")
    intent = Intent("search", question="가정산 기투입 얼마야")
    _engine(tmp_path, provider).respond("가정산 기투입 얼마야", _ctx(), intent)
    assert canvas_answer.TABLE_DIRECTIVE not in provider.calls[0][-1].content


# --- 2. 글머리표로 쓰면 형식만 한 번 --------------------------------------------


@pytest.mark.parametrize("vip", [False, True], ids=["tybot", "vipbot"])
def test_a_bullet_answer_is_reformatted_once_into_a_table(tmp_path, vip):
    provider = Provider(BULLETS, TABLE)
    cleaned, intent, task = _task("가정산 캔버스로 표로 정리해줘")
    ans = _engine(tmp_path, provider, vip=vip).respond(cleaned, _ctx(), intent, task=task)

    assert len(provider.calls) == 2
    reformat = provider.calls[1]
    assert reformat[0].content == canvas_answer.TABLE_REFORMAT_PROMPT
    assert "<원문>" not in reformat[1].content  # 근거 원문을 다시 보내지 않는다
    assert ans.format_retry_count == 1
    markdown = _canvas(ans.to_slack(preserve_markdown=True), bot="vipbot" if vip else "tybot")
    rows = _table(markdown)
    assert rows[0] == ["항목", "기투입", "잔여", "소계", "원가율", "손익"]
    assert rows[2] == ["공사", "1,250", "430", "1,680", "92.1%", "(145)"]
    assert rows[3] == ["설계", "80", "-", "80", "-", "12"]
    assert "합계" not in markdown


def test_a_reformat_that_adds_a_computed_total_is_refused_and_disclosed(tmp_path):
    provider = Provider(BULLETS, TABLE_WITH_TOTAL)
    cleaned, intent, task = _task("가정산 표로 요약해줘")
    ans = _engine(tmp_path, provider).respond(cleaned, _ctx(), intent, task=task)

    assert len(provider.calls) == 2
    assert "1,330" not in ans.text and "합계" not in ans.text
    assert canvas_answer.TABLE_NOT_MADE in ans.text
    assert "• 공사 기투입: 1,250" in ans.text  # 원래 답은 그대로


def test_the_bullet_canvas_of_the_old_path_is_what_failed():
    """수정 전 실패 증거 — 글머리표 답은 Canvas 에서도 글머리표다."""
    markdown = _canvas(BULLETS)
    assert _table(markdown) == []
    assert "- 공사 기투입: 1,250" in markdown


# --- 3. 긴 표는 헤더를 반복해 300셀 단위로 -------------------------------------


def test_a_long_table_is_split_with_the_header_repeated():
    header = (
        "| 항목 | 기투입 | 잔여 | 소계 | 원가율 | 손익 |\n| --- | --- | --- | --- | --- | --- |\n"
    )
    body = "\n".join(f"| 공종{i} | {i},000 | - | {i},000 | - | ({i}) |" for i in range(1, 81))
    markdown = _canvas(header + body)
    headers = [line for line in markdown.splitlines() if line.startswith("| 항목 |")]
    assert len(headers) == 2  # 81행×6열 = 486셀 → 두 표
    for block in markdown.split("| 항목 |")[1:]:
        rows = _table("| 항목 |" + block.split("\n\n")[0])
        cells = sum(len(r) for r in rows if set(r) != {"---"})  # 구분 행은 셀이 아니다
        assert cells <= canvas_answer.MAX_TABLE_CELLS
    assert "| 공종80 | 80,000 | - | 80,000 | - | (80) |" in markdown
