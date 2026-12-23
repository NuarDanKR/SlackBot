"""질의응답 파이프라인 — 환각방지 4겹을 코드로 강제한다.

순서(바꾸지 말 것): 권한 필터 → 원문 검색 → (0건이면 목록만, LLM 호출 안 함) → LLM → 출처 부착 → 로깅.

채널 문맥 계약(B-108 · 설계 shared-runtime-auto-digest.md §G·H) — 시험이 고정한다
(`tests/test_channel_context_contract.py`).

| 무엇 | 범위 | 값 |
|---|---|---|
| 검색 대상 | 요청자가 볼 수 있는 **아카이브 채널 이력 전체**(기간 제한 없음) | `ArchiveStore.search` |
| 아직 수집 안 된 대화 | 그 채널 **최근 메시지만** 읽는다(채널 질문일 때만, DM 은 안 읽음) | `LIVE_FETCH_LIMIT` = 50 |
| 모델에 넘기는 실시간 후보 | 관련도로 거른 일부만. 통째로 넣지 않는다 | 질문 `LIVE_CANDIDATES_MAX` = 8 · 요약 `LIVE_SUMMARY_MAX` = 30 |
| 봇 발언 | 싣지 않는다(원칙 1) | `specialist_tools.live_channel_messages` |
| 출처 | 실시간은 **Slack 메시지 링크**(`🔴실시간`) — 아카이브 문서로 붙이지 않는다(원칙 2) | `LiveHit.citation` |
| 수집 | 실시간으로 읽은 것을 아카이브에 **쓰지 않는다**(재수집 금지) | 이 모듈은 아카이브에 쓰지 않는다 |
| 애매한 지칭 | 「그거」「아까 그 파일」 이 풀리지 않으면 **추측하지 않고 되묻는다** | `reason="clarify"` |
| 채널 root 질문의 분해기 문맥 | 같은 채널 최근 24시간 QA(질문·결말·좌표, 봇 답변 문장 없음) + 같은 1회 조회의 사람 메시지 | `channel_context` (QA 20건 · 메시지 `LIVE_FETCH_LIMIT`) |
| 한 요청의 Slack 조회 | 분해기 문맥·근거 후보·요약이 **한 번 읽은 결과를 공유** | `AnswerEngine.read_live` |

실시간 조회마다 숫자만(본문 없이) QA 기록 `live_stats` 에 남긴다 — `live_stats()` 참고.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections import Counter
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import ClassVar

from . import clarify as _clarify
from . import (
    document_evidence,
    documents,
    evidence_lanes,
    file_cues,
    kst,
    ranked_summary,
    summary_budget,
    summary_guide,
)
from .access import RequestContext, can_access
from .archive.attachment_reader import is_attachment_doc
from .archive.store import (
    ArchiveStore,
    RawLine,
    SearchHit,
    note_search_path,
    note_summary_scan,
)
from .attachment_review import find_sendable, status_line
from .audit import CONFIRM_MARK as _AUDIT_CONFIRM_MARK
from .business_code import FAILED_NOTICE as BUSINESS_FAILED_NOTICE
from .channel_context import CHANNEL_LIVE_MESSAGES
from .channels import source_label
from .evidence_refs import MAX_REFS, live_ref, ref_from_hit, refs_from_hits
from .gateway.base import InputBudgetExceeded, Message, Sensitivity
from .gateway.cost import CostLimitExceeded
from .gateway.router import ModelNotAllowed, Router, UnknownModel
from .intent import (
    DEFAULT_DAYS,
    Intent,
    classify,
    parse_period,
    plan,
)
from .prior_answer import with_prior_answer

logger = logging.getLogger("tybot.answer")

SYSTEM_PROMPT = """그럴듯하게 지어내는 것은 모른다고 하는 것보다 나쁘다.

너는 태영건설 사내 아카이브 봇 'TYBot'이다. 아래 <원문> 블록에 실제로 적힌 내용만 근거로 답한다.
규칙:
1. <원문>에 없는 사실은 절대 추가하지 않는다. 일반 상식·추측·외부 지식 금지.
2. 금액·날짜·기관명·사람 이름은 원문 그대로 옮긴다. 반올림·환산·추론 금지.
3. 사람 발언과 문서 내용은 구분해서 쓴다. 숫자가 엇갈리면 두 시점을 함께 표기한다.
   누군가의 평가·의견·판단을 옮길 때는 발언자와 날짜를 함께 적고, 봇 자신의
   평가처럼 바꾸어 쓰지 않는다.
4. <원문>에 질문과 관련된 내용이 **일부라도** 있으면 확인한 내용부터 바로 답한다.
   첫 문장을 "근거를 찾지 못했습니다" 같은 포괄적인 문장으로 시작하지 않는다.
   질문과 표현이 달라도(재무목표↔경영목표·가이던스·KPI, 자금수지↔자금계획·시재)
   같은 내용이면 근거로 쓴다. 이때도 1·2번은 그대로다 — 원문에 없는 숫자를 채우지 않는다.
   질문에 요구가 둘 이상이면(예: "A를 알려줘. 또 B도 알려줘") 요구마다 별도 항목으로
   답한다. 둘째 요구를 생략하거나 첫 요구의 수치만 되풀이하지 않는다.
   원문에 없는 요구가 있고 **그것이 빠지면 답을 잘못 읽을 수 있을 때만** 맨 끝 한 줄에
   "미확인 항목: …" 으로 빠진 항목 이름만 적는다(예: "미확인 항목: 12월 부채비율").
   빠진 것이 사소하면 적지 않는다. 모든 답에 붙이는 면책 문구가 아니다.
   대상(현장·팀·문서)이나 기간이 애매해 고르는 쪽에 따라 답이 달라지면 추측해 고르지 않는다.
   확인한 범위로 답한 뒤 맨 끝 한 줄을 "확인 질문: …" 으로 묻는다
   (예: "확인 질문: 2025년과 2026년 중 어느 해 기준인가요?").
   **관련 내용이 하나도 없을 때만** "아카이브에서 근거를 찾지 못했습니다"라고 답한다.
   자료의 표현과 질문의 표현이 다르면 가장 가까운 자료 용어를 함께 확인한다. 특히
   "새로 개설되는 현장"은 공사 자료의 "착공예정 현장"을 뜻할 수 있으므로, 기간이
   명시되지 않았다면 확인된 착공예정의 기준 연도를 함께 적어 모호함을 감추지 않는다.
5. 답변은 한국어, 간결하게. 출처 줄은 시스템이 붙이므로 네가 쓰지 않는다.
6. 출력은 Slack 메시지다. `#` 제목과 `**굵게**`는 Slack에서 글자 그대로 보이니 쓰지 않는다.
   굵게는 별표 하나(*굵게*), 목록은 `• `, 구분선은 쓰지 않는다.
7. 누군가 봇에게 같은 것을 **물어본 기록**(질문 문장 자체)은 근거가 아니다. 답이 든 줄만 쓴다.
"""

SUMMARY_PROMPT = """그럴듯하게 지어내는 것은 모른다고 하는 것보다 나쁘다.

너는 태영건설 사내 아카이브 봇이다. 아래 <원문>은 여러 채널의 실제 대화 기록이다.
이걸로 진행 상황을 정리한다.
규칙:
1. <원문>에 없는 사실·추측·전망을 절대 추가하지 않는다. 진척률·완료 여부를 임의 판단하지 않는다.
2. 금액·날짜·기관명·사람 이름은 원문 그대로. 반올림·환산 금지.
3. 사용자가 요청한 형식으로 정리한다. 채널별 정리를 요청한 경우에만 채널별로 묶는다.
   평가·의견·판단은 발언자와 날짜를 생략하지 않는다.
4. 결정된 것 / 진행 중 / 미해결·대기 를 구분한다. 원문에서 판단이 안 되면 그 구분을 비운다.
5. 원문이 빈약하면 "이 기간 원문이 N줄뿐이라 정리가 제한적입니다"를 먼저 밝힌다.
6. 한국어, 간결. 출처 줄은 시스템이 붙이므로 쓰지 않는다.
7. 출력은 Slack 메시지다. `#` 제목·`**굵게**`·`---` 구분선은 Slack에서 글자 그대로 보이니 금지.
   채널 이름은 `*#채널명*`, 하위 항목은 `• `, 들여쓰기는 공백 2칸으로만 표현한다.
8. **주관적인 요청도 원문으로 답한다.** "중요한 내용", "핵심만" 같은 요청에
    "판단할 수 없다"고 답하지 않는다. 우선순위를 요청하면 원문에 나타난 금액·기한·
    미해결 위험·결정 필요 여부를 기준으로 정렬하고, 그 기준을 한 줄로 밝힌다.
    요청한 개수까지 확인된 사안을 제시한다. 근거가 부족하면 확인된 개수만 제시한다.
9. 정리를 거부하는 것은 **원문이 이 기간에 하나도 없을 때뿐**이다. 그때는 5번을 따른다.
10. 숫자·날짜는 **읽은 그대로**, 단위와 기준 시점을 함께 적는다.
11. 표에 소계와 합계가 함께 있으면 **합계(총계) 행의 값**을 쓴다. 소계를 쓸 때는
    `아파트 418세대 중` 처럼 무엇의 소계인지 밝힌다. 표를 통째로 옮겨 적지 않는다.
12. 사람이 한 말과 문서에 적힌 것을 구분해 쓴다. 숫자가 엇갈리면 **문서를 우선하되
    두 시점을 함께** 적는다.
13. 정례 자료(주간보고·일보 등)는 한 건에 한 줄, 대표 숫자 서너 개까지 적는다.
    인사·확인 응답(「네」「확인했습니다」)은 버린다. 스레드는 결론만 쓴다.
14. `⚠️ 스캔본 OCR` 표시가 붙은 문서의 조문·금액은 인용하지 않는다 — 어떤 문서가
    올라왔는지까지만 쓴다. 본문이 실리지 않은 첨부는 「내용은 첨부파일 안」 이라고 쓴다.
"""

ADVICE_PROMPT = """너는 태영건설 사내 Slack 아카이브 봇 'TYBot'이다.
지금은 **사실 조회가 아니라 업무 판단·권고** 요청을 받았다.

지켜야 할 경계:
1. **사내 사실**(금액·날짜·조직·인원·결정사항·현장 상태)은 <원문>에 적힌 것만 말한다.
   원문에 없으면 "아카이브에 근거가 없다"고 밝히고, 절대 추정치나 예시를 사실처럼 쓰지 않는다.
2. **일반 원칙·장단점·권고**는 네 지식으로 제시해도 된다. 단 그것이 일반적 판단임이 드러나게 쓴다.
3. <원문>에 관련 내용이 있으면 그것을 우선 근거로 삼고, 우리 상황에 맞춰 판단한다.
4. 사실과 판단을 섞어 쓰지 않는다. 무엇이 원문 근거이고 무엇이 일반 판단인지 구분된 문장으로.

형식(Slack mrkdwn — `#` 제목, `**굵게**`, `---` 금지. 굵게는 *별표 하나*):
• 결론 한 줄부터 시작한다.
• 선택지가 둘 이상이면 각각 장단점을 2~3개씩. 각 항목은 한 줄.
• 마지막에 *권고*: 어떤 조건이면 어느 쪽인지 명시한다.
• 판단의 전제나 확인이 필요한 사항이 있으면 한 줄로 덧붙인다.
한국어, 간결하게. 출처 줄은 시스템이 붙이므로 쓰지 않는다."""

INTERIM_ADVICE_PROMPT = """너는 TYBot 마스터다. 판단 전문 봇이 도입되기 전까지
사용자의 판단·조언 요청에 **임시 코멘트만** 작성한다.

규칙:
1. 사내 사실은 <원문>에 있는 것만 사용한다. 숫자·날짜·조직·현장 상태를 추측하지 않는다.
2. 원문 사실과 일반적인 판단을 분리한다. 일반 원칙은 반드시 판단 또는 제안으로 표현한다.
3. 사용자가 요청한 판단, 위험, 다음 확인사항에 직접 답한다.
4. 법률·세무·안전·외부 최신정보를 확정적으로 판단하지 않는다. 전문 검토 필요성을 밝힌다.
5. Hermes 답변을 다시 요약하지 않는다. 3~7개의 간결한 bullet로 코멘트만 쓴다.
6. Slack mrkdwn 형식으로 쓰고 출처 줄은 만들지 않는다.

출력은 코멘트 본문만 작성한다."""


@dataclass(frozen=True)
class AnswerPrompts:
    """Prompt bundle selected by the runtime, not by the requester."""

    answer: str = SYSTEM_PROMPT
    summary: str = SUMMARY_PROMPT
    advice: str = ADVICE_PROMPT
    interim_advice: str = INTERIM_ADVICE_PROMPT
    specialist: str | None = None


def _with_user_memory(prompt: str, ctx: RequestContext) -> str:
    memory = str(getattr(ctx, "user_memory_prompt", "") or "").strip()
    return f"{prompt}\n\n{memory}" if memory else prompt


#: 근거 폭 기본값(B-93, 모든 봇 공통). 엔진 기본값은 시험 호환을 위해 그대로 두고, 운영 봇을
#: 만드는 자리(`slack/pilot.py`·`vip_workspace.py`)가 이 값을 넘긴다.
BOT_MAX_HITS = 40
BOT_PER_DOCUMENT_HITS = 4
#: VIPBot 은 근거 채널이 관리자가 고른 집합이라 늘 전수로 보고, 종합 질문에 대비해 더 넓게 본다.
VIP_MAX_HITS = 60
VIP_PER_DOCUMENT_HITS = 4
#: 봇 등급별 모델(B-96, 2026-11-12 오너 결정). VIPBot 은 모든 단계가 TYBot 보다 한 단계 위다.
#: | 단계 | TYBot | VIPBot |  판단(분해·전문 봇 선택) Haiku → Sonnet,  Hermes 등 전문 봇 Sonnet → Opus.
#: 전문 봇 모델은 Hermes 서버 `allowed_models` 안에 있어야 한다(밖이면 400).
#: 요약 생성의 출력 상한. Opus·Sonnet 5.5 는 thinking 을 끌 수 없고 그 토큰도 `max_tokens` 에서
#: 빠진다 — 원문이 많은 요약에서 4096 은 생각에 다 쓰여 보이는 답이 1~2항목에서 잘렸다
#: (2026-12-15 VIPBot 「핵심 사안 10가지」). 비용은 실제로 생성한 토큰만 청구된다.
SUMMARY_OUTPUT_TOKENS = 16000
TYBOT_SPECIALIST_MODEL = "claude-sonnet-5-5"
VIP_PLANNER_MODEL = "claude-sonnet-5-5"
VIP_SPECIALIST_MODEL = "claude-opus-5-5"
#: TYBot 전수 탐색 문턱(보이는 채널 원문 줄 수). 넘으면 DB 색인을 쓴다.
EXHAUSTIVE_MAX_LINES_ENV = "TYBOT_EXHAUSTIVE_MAX_LINES"
DEFAULT_EXHAUSTIVE_MAX_LINES = 150_000


def exhaustive_max_lines(environ=None) -> int:
    """설정값. 틀린 값은 기본값, 0 은 「전수 탐색 끔」."""
    raw = (os.environ if environ is None else environ).get(EXHAUSTIVE_MAX_LINES_ENV, "")
    try:
        value = int(str(raw).strip())
    except ValueError:
        return DEFAULT_EXHAUSTIVE_MAX_LINES
    return max(0, value)


#: 검색어에서 뺄 **요청 표현**. 답의 모양을 말할 뿐 무엇을 찾는지는 말하지 않는다.
#: 남겨 두면 「정리」·「표」·「설명」 이 많이 든 문서가 근거 자리를 차지한다(2026-11-12
#: VIPBot 실측: 같은 질문이 새 ESG 문서에 밀려 재무목표 문서를 놓쳤다).
REQUEST_WORDS = frozenset(
    {
        "정리",
        "정리해",
        "정리해서",
        "정리해줘",
        "정리해주세요",
        "표",
        "표로",
        "표로서",
        "설명",
        "설명해",
        "설명해줘",
        "설명해주세요",
        "설명하라",
        "알려줘",
        "알려주세요",
        "말해줘",
        "보여줘",
        "찾아줘",
        "작성해",
        "작성해줘",
        "작성해주세요",
        "요약",
        "요약해",
        "요약해줘",
        "요약해주세요",
        "해주세요",
        "해줘",
        "주세요",
        "반드시",
        "가능한",
        "가능하면",
        "자세히",
        "간단히",
    }
)

#: 회사 이름은 거의 모든 문서에 있어 검색어로는 잡음이다(2026-11-12 실측: 「태영건설 근무규정」
#: 이 사업법인관리 첨부를 끌어왔다). 질문이 회사 이름뿐이면 그대로 쓴다.
COMPANY_WORDS = frozenset({"태영건설", "태영", "㈜태영건설", "(주)태영건설"})

_LATIN_JOSA = re.compile(r"^([a-z0-9][a-z0-9.\-]*)(?:을|를|은|는|이|가|의|에|로|으로|와|과|도|만)$")


def focus_query(question: str) -> str:
    """검색에 쓸 낱말만. 요청 표현을 빼고, `top5를` 같은 영문·숫자 뒤 조사를 뗀다.

    다 빼면 아무것도 안 남는 질문(「정리해줘」)은 원래 낱말을 그대로 쓴다 — 검색어가
    비면 「근거 없음」 이 된다.
    """
    from . import search_index

    tokens = search_index.tokens_of(question)
    kept = []
    for token in tokens:
        match = _LATIN_JOSA.match(token)
        word = match.group(1) if match else token
        if word not in REQUEST_WORDS and word not in COMPANY_WORDS:
            kept.append(word)
    return " ".join(dict.fromkeys(kept or tokens))


#: 질문 메아리 판정: 이 길이를 넘는 줄은 질문이 아니라 본문으로 본다.
_ECHO_MAX_CHARS = 200
#: 질문 낱말 중 이 비율 이상이 줄에 있으면 「같은 질문」 으로 본다.
_ECHO_COVERAGE = 0.8
#: 메아리를 거를 여유분. 같은 질문을 여러 번 한 DM 이면 메아리가 이만큼 섞인다.
_ECHO_SPARE = 20

#: 마지막 `_search()` 의 lane 별 후보(B-111, `ArchiveStore.SearchLanes`). 요청 흐름마다 따로다 —
#: 동시에 도는 질문끼리 섞이지 않게 ContextVar 로 둔다. lane 검색을 못 쓴 저장소면 `None`.
_LAST_LANES: ContextVar = ContextVar("tybot_last_search_lanes", default=None)
#: 마지막 `_collect_evidence` 의 파일 단서 판정(B-113, `file_cues.CueMatch`). 모호하면 답변
#: 경로가 고르지 않고 되묻는다. 요청 흐름마다 따로다.
_LAST_FILE_CUES: ContextVar = ContextVar("tybot_last_file_cues", default=None)

#: 파일 후보가 모호해 되물은 답의 `context_resolution`.
FILE_AMBIGUOUS_RESOLUTION = "file_ambiguous"


def _identity(doc) -> tuple[str, str, str]:
    """첨부 정본 문서의 정체성 — 워크스페이스·채널 ID·파일 ID(정본 경로의 파일 ID 폴더)."""
    return (str(doc.workspace or ""), str(doc.channel_id or ""), Path(doc.path).parent.name)


#: `lane_stats.fileTrace` 의 파일 ID 목록 상한(QA 기록 크기를 묶는다).
FILE_TRACE_MAX = 20


def _attachment_ids(hits) -> list[str]:
    """근거 줄의 첨부 파일 ID(정본 경로의 파일 ID 폴더), 처음 나온 순서."""
    out: list[str] = []
    for hit in hits or ():
        if evidence_lanes.hit_kind(hit) != "attachment":
            continue
        file_id = _identity(hit.doc)[2]
        if file_id and file_id not in out:
            out.append(file_id)
    return out[:FILE_TRACE_MAX]


def _file_trace(cue, hits, extra_excluded=None) -> dict:
    """후보·모델 입력·제외 사유를 B-113 파일 추적 계약으로 기록한다."""
    excluded = [*(getattr(cue, "excluded", None) or {}).items(), *(extra_excluded or {}).items()]
    model_input = _attachment_ids(hits)
    candidates = [*(getattr(cue, "considered", None) or ()), *model_input]
    candidates += [file_id for file_id, _code in excluded]
    return evidence_lanes.file_trace(
        candidates=candidates[: 3 * FILE_TRACE_MAX],
        inputs=model_input,
        excluded=excluded[:FILE_TRACE_MAX],
    )


def _stem_identities(names, hits):
    """이름 줄기로 지목한 파일의 정체성. 같은 이름이 둘 이상의 문서면 고르지 않고 되묻는다."""
    found: dict[tuple[str, str, str], file_cues.FileCandidate] = {}
    for hit in hits or ():
        name = evidence_lanes.file_name(hit)
        if name not in names or evidence_lanes.hit_kind(hit) != "attachment":
            continue
        key = _identity(hit.doc)
        found.setdefault(key, file_cues.FileCandidate(
            name=name, channel=str(hit.doc.channel or ""), workspace=key[0], channel_id=key[1],
            file_id=key[2], uploaded=file_cues.uploaded_day(str(hit.line.message_ts or "")),
        ))
    per_name: dict[str, int] = {}
    for cand in found.values():
        per_name[cand.name] = per_name.get(cand.name, 0) + 1
    if any(count > 1 for count in per_name.values()):
        ordered = sorted(found.values(), key=lambda c: c.uploaded, reverse=True)
        return file_cues.CueMatch(choices=tuple(ordered[: file_cues.MAX_AMBIGUOUS]))
    return file_cues.CueMatch(selected=tuple(found.values()))


def _unresolved_reasons(items) -> dict[str, int]:
    """지목했지만 못 쓴 파일의 이유를 **고정 코드**별 건수로(콘솔 `namedUnresolvedByReason`).

    표시 낱말(`evidence_lanes.UNRESOLVED_LABELS`)을 코드로 되돌린다. 모르는 낱말은 `other` —
    파일 이름·낱말 원문은 싣지 않는다. 새 이유는 그 표에 더하면 여기서도 코드가 된다.
    """
    codes = {label: code for code, label in evidence_lanes.UNRESOLVED_LABELS.items()}
    counts: Counter = Counter(codes.get(str(label), "other") for _name, label in items)
    return dict(sorted(counts.items()))


def _lane_stats(lanes, named, arranged: dict, *, started: int) -> dict:
    """QA 기록 `lane_stats` 한 건(B-111 F). **숫자와 고정 낱말뿐**이다 — 본문·파일명·질문 없음.

    저장소 단계(lane 별 후보·색인 누락 보완·거른 이유)와 합치기 단계(선택·구조 구간)를 한 줄로.
    """
    store_stats = dict(getattr(lanes, "stats", None) or {})
    rejected = dict(store_stats.pop("attachmentRejectedByReason", None) or {})
    for code, count in (arranged.get("attachmentRejectedByReason") or {}).items():
        rejected[code] = rejected.get(code, 0) + int(count)
    out = {
        "attachmentFallbackScanned": int(store_stats.get("attachmentFallbackScanned", 0)),
        "attachmentIndexMissing": int(store_stats.get("attachmentIndexMissing", 0)),
        "attachmentDocsRead": int(store_stats.get("attachmentDocsRead", 0)),
        "searchChatMs": int(store_stats.get("chatMs", 0)),
        "searchAttachmentMs": int(store_stats.get("attachmentMs", 0)),
        "attachmentIndexUnknown": int(store_stats.get("attachmentIndexUnknown", 0)),
        "attachmentInventoryFiles": int(store_stats.get("attachmentInventoryFiles", 0)),
        "namedDocsRead": int(getattr(named, "docs_read", 0) or 0),
        "namedUnresolved": len(getattr(named, "unresolved", ()) or ()),
        # 미확인 사유는 고정 코드만(B-111 2단계). 파일 이름·사람 낱말은 싣지 않는다.
        "namedUnresolvedByCode": dict(
            sorted(Counter(getattr(named, "unresolved_codes", ()) or ()).items())
        ),
        "namedRhwpAliasDocs": int(getattr(named, "rhwp_alias_docs", 0) or 0),
        "namedUnresolvedByReason": _unresolved_reasons(getattr(named, "unresolved", ()) or ()),
    }
    out.update(arranged)
    out["attachmentRejectedByReason"] = dict(sorted(rejected.items()))
    out["laneMs"] = (time.perf_counter_ns() - started) // 1_000_000
    return out


def is_question_echo(query: str, text: str) -> bool:
    """이 줄이 **누군가 봇에게 같은 것을 물어본 기록**인가 (2026-11-12 실측).

    DM·채널에 남은 사람의 이전 질문(「…재무목표 Top5를 정리해 표로 설명」)은 질문 낱말을
    전부 가지고 있어 점수가 가장 높다. 그 줄이 근거 자리를 차지하면 모델은 「원문에는 요청한
    기록만 있다」 며 근거 없음으로 닫는다.

    셋 다 맞을 때만 메아리다 — 짧고, 요청 표현(정리해·설명·알려주세요·?)이 있고, 질문
    낱말을 거의 다 가진 줄. 「2026년 재무목표 1 부채비율 200% 이하」 같은 본문은 남는다.
    """
    from . import search_index

    body = (text or "").strip()
    if not body or len(body) > _ECHO_MAX_CHARS:
        return False
    words = set()
    for token in search_index.tokens_of(body):
        match = _LATIN_JOSA.match(token)
        words.add(match.group(1) if match else token)
    if not (words & REQUEST_WORDS) and not body.endswith("?"):
        return False
    wanted = list(dict.fromkeys(search_index.tokens_of(focus_query(query))))
    if len(wanted) < 2:
        return False
    compact = body.lower().replace(" ", "")
    covered = sum(1 for word in wanted if word in compact)
    return covered / len(wanted) >= _ECHO_COVERAGE


#: 누군가를 불러 세운 줄의 첫머리 — Slack 멘션(`<@U…>`)이나 `@이름`.
_ADDRESSED_RE = re.compile(r"^\s*(?:<@[UWB][A-Z0-9]+(?:\|[^>]*)?>|@\S+)")
#: 요청·질문 어미. 이 낱말로 끝나거나 담긴 줄은 무엇을 해 달라는 말이지 사실의 진술이 아니다.
_REQUEST_RE = re.compile(
    r"해\s*줘|해\s*주세요|해\s*주십시오|알려|대답|답해|답변해|부탁|찾아|정리해|요약해|설명해|"
    r"보여\s*줘|뭐야|뭔가요|인가요|있나요|했나요|\?\s*$"
)


def is_request_record(text: str) -> bool:
    """이 줄이 **누군가(대개 봇)를 불러 무엇을 해 달라고 한 기록**인가(B-113).

    「@TYBot 안산장상 하도급 내역 알려줘」 는 사용자가 하도급 내역을 **물었다**는 기록이지
    하도급 내역이 아니다. 파일·수치 질문의 근거 자리에 이 줄이 서면 모델은 「사용자가 물은
    기록만 있다」 고 답하거나, 질문 문장을 사실처럼 옮긴다. 멘션으로 시작하고 요청·질문
    어미가 있을 때만 그렇게 본다 — 「@김부장 11월 공정률 43.2% 입니다」 같은 진술은 남는다.
    """
    body = str(text or "")
    if body.startswith(LIVE_MARK):
        body = body[len(LIVE_MARK):]
    got = _ADDRESSED_RE.match(body)
    if not got:
        return False
    return bool(_REQUEST_RE.search(body[got.end():].strip()))


def _response_cache_scope(
    ctx: RequestContext,
    hits,
    root: Path | str,
    *,
    namespace: str,
) -> str | None:
    """Bind one cached completion to current ACL and immutable evidence coordinates.

    Search and permission filtering happen before this function. If even one hit
    cannot be represented as a local archive coordinate, caching is disabled;
    live Slack evidence and question attachments must be reopened every time.
    """
    evidence = []
    base = Path(root)
    for hit in hits or ():
        ref = ref_from_hit(hit, base)
        # 실시간 대화(B-108)는 문서 경로가 없다 — `root / ""` 는 디렉터리라 stat 이 성공한다.
        if ref is None or getattr(hit, "is_live", False) or not ref.document_path:
            return None
        try:
            stat = (base / ref.document_path).stat()
        except OSError:
            return None
        evidence.append(
            {
                "ref": ref.to_json(),
                "mtime_ns": stat.st_mtime_ns,
                "size": stat.st_size,
            }
        )
    payload = {
        "v": 1,
        "namespace": namespace,
        "access": {
            "workspace": ctx.workspace,
            "channels": sorted(ctx.channels),
            "role": ctx.role,
            "readable_workspaces": sorted(ctx.readable_workspaces),
            "is_root": ctx.is_root,
            "channel_id": ctx.channel_id,
            "channel": ctx.channel,
            "user_id": ctx.user_id,
            "permission_unverified": ctx.permission_unverified,
            "evidence_sources": (
                sorted([list(item) for item in ctx.evidence_sources])
                if ctx.evidence_sources is not None
                else None
            ),
            "preferred_workspaces": sorted(ctx.preferred_workspaces),
            "user_memory_ids": list(ctx.user_memory_ids),
            "user_memory_prompt_sha256": hashlib.sha256(
                ctx.user_memory_prompt.encode("utf-8")
            ).hexdigest(),
        },
        "evidence": evidence,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


_SPECIALIST_NUMBER_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"|[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?:(?:퍼센트|백만원|천만원|억원|조원|만원|천원|원|년|월|일|건|명|개|회|차|배)(?![가-힣])|%)?"
)
_SPECIALIST_LIST_MARKER_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s*)?(?:[-*]\s*)?\d+[.)]\s+")
_SPECIALIST_SOURCE_MARKER_RE = re.compile(r"(?i)(?:출처|source)\s*:")


def _specialist_numeric_facts(text: str) -> Counter[str]:
    """Numeric facts whose spelling must survive executive rendering exactly."""
    without_list_markers = _SPECIALIST_LIST_MARKER_RE.sub("", str(text or ""))
    return Counter(
        re.sub(r"\s+", "", match.group(0))
        for match in _SPECIALIST_NUMBER_RE.finditer(without_list_markers)
    )


def _specialist_render_is_safe(original: str, rendered: str) -> bool:
    if _specialist_numeric_facts(original) != _specialist_numeric_facts(rendered):
        return False
    return _SPECIALIST_SOURCE_MARKER_RE.search(rendered) is None


def _specialist_safe_fallback(text: str) -> str:
    """Remove specialist-authored source claims; system citations remain separate."""
    lines = [
        line
        for line in str(text or "").splitlines()
        if _SPECIALIST_SOURCE_MARKER_RE.search(line) is None
    ]
    return "\n".join(lines).strip()


MODEL_FLAG_RE = re.compile(r"--model=([A-Za-z0-9._\-]+)")
# 아카이브 범위 자체를 묻는 표현. 분류기가 out_of_scope 로 잘못 보내도 여기서 되돌린다.
ARCHIVE_SCOPE_RE = re.compile(
    r"(워크스페이스|채널|아카이브|자료|문서|기록|대화|수집|공유|본부|팀|현장|프로젝트)"
)
TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def _workspace_labels() -> dict[str, str]:
    """Load configured workspace names without changing the access boundary."""
    import os

    from .workspaces import env_suffix

    labels: dict[str, str] = {}
    keys = [key.strip() for key in (os.getenv("WORKSPACES") or "").split(",") if key.strip()]
    for key in keys:
        labels[key] = (os.getenv(f"WORKSPACE_LABEL_{env_suffix(key)}") or key).strip()
    try:
        from .console.workspace_store import list_workspaces

        db_rows = list_workspaces()
        if db_rows:
            labels = {
                str(row["key"]): str(row.get("label") or row["key"])
                for row in db_rows
                if row.get("state") != "disabled"
            }
    except Exception:  # noqa: BLE001 - environment metadata remains the emergency fallback
        pass
    return labels


def _mentioned_workspaces(question: str, labels: Mapping[str, str] | None = None) -> frozenset[str]:
    """질문에 명시된 워크스페이스 키·표시 이름을 DB 메타데이터에서 찾는다."""
    found: set[str] = set()
    known = _workspace_labels() if labels is None else labels
    for key, label in known.items():
        if label and label in question:
            found.add(key)
            continue
        if re.search(rf"(?<![A-Za-z0-9-]){re.escape(key)}(?![A-Za-z0-9-])", question, re.I):
            found.add(key)
    return frozenset(found)


def _named_workspace_filter(
    question: str,
    ctx,
    labels: Mapping[str, str] | None = None,
) -> frozenset[str] | None:
    """DM에서 명시적인 워크스페이스 지정만 범위를 좁힌다. 조직명 언급만으로는 아니다.

    채널 질문의 범위는 **현재 워크스페이스·현재 채널로 고정**이고, 질문 본문이
    그것을 바꾸지 못한다. 이 필터를 채널에서도 걸었더니 이런 일이 났다
    (2026-10-16 tyit `C0BQYAC28F3`):

        「이번주 CEO 주관 **경영본부** 주간 회의 내용이 뭐야?」

    「경영본부」 가 `mgmt` 의 표시 이름이라 범위가 `{mgmt}` 로 좁혀졌고, 질문이
    올라온 **tyit 채널의 원문이 통째로 탈락해** `no_access` 로 끝났다. 그 채널에
    바로 그 회의 기록이 있었는데도.

    범위를 넓히는 것이 아니다 — 필터는 **빼기만** 하므로, 채널 질문에서는 빼야 할
    것이 이미 ACL 로 다 빠져 있고 남는 효과는 정답을 빼는 것뿐이다.

    현재 채널에 공유된 원문은 **다른 조직 이야기여도 근거로 쓴다.** 그 채널에
    올라왔다는 사실이 그 방 사람들이 그것을 함께 본다는 뜻이다.
    """
    # A managed evidence scope is already independent of the channel where the
    # user asked.  In that scope a configured workspace label is an explicit
    # selector by itself: answering a question that names one division with a
    # different division's evidence first is undesirable. It is a preference,
    # not an access filter, so summary must still receive every managed source.
    if getattr(ctx, "evidence_sources", None) is not None:
        return None
    if getattr(ctx, "in_channel", False):
        return None
    # An organization mentioned as the topic is not a workspace selector.
    found: set[str] = set()
    marker = r"(?:워크스페이스|workspace)"
    for key, label in _workspace_labels().items():
        for name in {key, label} - {""}:
            escaped = re.escape(name)
            named = rf"(?<!\w){escaped}\s*{marker}(?![A-Za-z0-9_])"
            assigned = rf"{marker}\s*[:=]\s*{escaped}(?!\w)"
            if re.search(rf"(?:{named}|{assigned})", question, re.I):
                found.add(key)
                break
    return frozenset(found) or None


def _prefer_managed_workspace_context(
    question: str,
    ctx: RequestContext,
    labels: Mapping[str, str] | None = None,
) -> RequestContext:
    """Prioritize an explicit workspace without reducing managed evidence.

    VIP evidence is a set of administrator-selected coordinates, independent
    of the Slack channel where the request arrived. A configured workspace
    name changes ordering only; every registered source remains eligible.
    """
    if ctx.evidence_sources is None:
        return ctx
    selected = _mentioned_workspaces(question, labels)
    if not selected:
        return ctx
    logger.info(
        "managed workspace preference selected=%s sources=%d",
        sorted(selected),
        len(ctx.evidence_sources),
    )
    return replace(
        ctx,
        preferred_workspaces=selected,
    )


def _filter_scoped_hits(hits, ctx: RequestContext) -> list[SearchHit]:
    """Recheck supplied hits and apply the managed workspace preference.

    Follow-up coordinates are opened before the engine interprets the new
    question. Access still comes only from ``evidence_sources``; a named
    workspace changes ordering and never expands or shrinks that set. The
    exact synthetic hit used for this question's attachment remains eligible.
    """
    rows = list(hits or ())
    if ctx.evidence_sources is None:
        return rows
    allowed = [
        hit
        for hit in rows
        if (
            hit.doc.channel_id is None
            and hit.doc.channel == "질문 첨부"
            and hit.doc.path.name == "__question_attachment__.txt"
        )
        or (
            can_access(
                ctx,
                visibility=hit.doc.visibility,
                acl=hit.doc.acl,
                owner_workspace=hit.doc.workspace,
                share_with=hit.doc.share_with,
                channel_id=hit.doc.channel_id,
                channel=hit.doc.channel,
                dm_user=hit.doc.dm_user,
            )
        )
    ]
    preferred = ctx.preferred_workspaces
    if preferred:
        allowed.sort(key=lambda hit: hit.doc.workspace not in preferred)
    return allowed


# --- 근거가 없을 때 무엇이라고 말하나 (2026-10-16) ---------------------------
#
# **세 가지를 한 문장으로 접지 않는다.** 사람이 할 일이 각각 다르다.
#
# | 상황 | 사람이 할 일 |
# |---|---|
# | 접근 가능 문서 0건 | 채널에 봇을 초대 |
# | 현재 채널에 아카이브된 원문 0건 | 수집 상태 확인 — **초대 문제가 아닐 수 있다** |
# | 문서는 있는데 걸린 줄 0건 | 낱말·기간을 바꿔 다시 묻기 |
# | 권한 범위 확인 실패 | 잠시 뒤 다시 묻기 (자료 문제가 아니다) |
#
# 전에는 넷이 전부 「열람 권한 범위에 아카이브된 문서가 없습니다. 채널에 봇을
# 초대(`/invite`)하고…」 로 나갔다. 이미 초대돼 있는 채널에서 그 문장을 받으면
# 사람은 무엇을 해야 할지 모르고, 수집 장애는 「자료가 없다」 로 덮인다.
CHANNEL_NO_EVIDENCE = "현재 채널에서 해당 근거를 찾지 못했습니다."
#: 답변 프롬프트 규칙 4 가 부분 근거 답변 끝에 붙이게 한 표시(B-108). 이 문구가 있으면
#: 「확인한 부분은 답했고 이 항목은 원문에서 확인되지 않았다」 는 뜻이다.
#:
#: **모든 부분 답변에 붙이는 면책 문구가 아니다**(2026-12-10 P1-3). 빠진 항목이 해석에
#: 중요할 때만, 맨 끝 한 줄에 **항목 이름만** 적는다. 전에는 「원문에서 확인되지 않음」 을
#: 늘 붙이게 해서, 거의 다 답한 답도 끝이 「확인되지 않음」 으로 읽혔다.
PARTIAL_MARK = "미확인 항목"
#: 옛 프롬프트(2026-12-10 이전)·전문 봇이 쓰는 같은 뜻의 표시. 기록 분류에만 쓴다.
LEGACY_PARTIAL_MARKS = ("원문에서 확인되지 않음",)


def with_unconfirmed(text: str, items) -> str:
    """답 맨 끝 한 줄 `미확인 항목: 파일(이유), …` 을 붙인다(B-111 E · B-108 한 줄 규칙).

    모델이 이미 `미확인 항목:` 줄을 썼으면 **그 줄에 이어 붙인다** — 두 줄이 되면 어느 것이
    끝인지 읽는 사람이 헷갈린다. 이유는 고정 낱말(`evidence_lanes.UNRESOLVED_LABELS`)이다.
    """
    entries = [f"{name}({reason})" for name, reason in items or () if name]
    if not entries:
        return text
    body = (text or "").rstrip()
    lines = body.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        stripped = lines[index].strip().strip("_*").strip()
        if stripped.startswith(f"{PARTIAL_MARK}:"):
            extra = [e for e in entries if e not in stripped]
            if extra:
                lines[index] = lines[index].rstrip() + ", " + ", ".join(extra)
            return "\n".join(lines)
    tail = f"{PARTIAL_MARK}: " + ", ".join(entries)
    return f"{body}\n\n{tail}" if body else tail


#: 대상·기간이 애매해 확인한 범위로 답하고 맨 끝 한 줄에 되묻는 표시(B-108 P1-3).
#: 이 줄이 있으면 사람의 다음 답은 같은 질문의 범위 보충이다(`awaiting_clarification`).
CONFIRM_MARK = _AUDIT_CONFIRM_MARK
#: 「근거를 하나도 못 찾았다」 는 포괄 문장. 프롬프트 규칙 4 는 관련 내용이 하나도 없을 때만
#: 쓰게 하지만, 모델·전문 봇이 부분 답변 **첫 줄**에 쓰는 일이 있어 코드가 한 번 더 본다.
BLANKET_NO_EVIDENCE_RE = re.compile(
    r"\A\s*(?:\*?\s*)?(?:(?:제공된\s*)?(?:아카이브|원문|자료)(?:에서|에는)?\s*)?"
    r"(?:해당\s*|관련\s*|질문에\s*대한\s*|직접적인\s*)?근거를\s*찾지\s*못했습니다[.!。]?\s*\*?"
)
#: 포괄 문장을 떼어 낸 뒤 이어지는 접속어. 「다만 11월 회의록에는…」 이 「11월 회의록에는…」 이 된다.
_LEAD_CONNECTOR_RE = re.compile(r"\A(?:다만|하지만|그러나|단)\s*,?\s*")
#: 포괄 문장 뒤에 이만큼은 남아야 「부분 답변」 으로 본다. 더 짧으면 그 문장이 답의 전부다.
_BLANKET_MIN_REST = 15


def _strip_blanket_lead(text: str) -> str:
    """부분 답변 **첫 줄**의 포괄 「근거를 찾지 못했습니다」 를 뗀다(B-108 P1-3).

    근거가 일부라도 있어 그것으로 답했는데 첫 문장이 「근거를 찾지 못했습니다」 면, 사람은
    첫 줄만 읽고 「봇이 모른다」 로 받는다. 뒤에 실린 확인한 내용이 묻힌다. 그 문장 **하나만**
    떼고 나머지는 그대로 둔다 — 문장이 답의 전부(관련 내용 0)이면 건드리지 않는다.
    """
    body = str(text or "")
    got = BLANKET_NO_EVIDENCE_RE.match(body)
    if not got:
        return body
    rest = body[got.end() :].lstrip()
    rest = _LEAD_CONNECTOR_RE.sub("", rest, count=1)
    if len(rest.strip()) < _BLANKET_MIN_REST:
        return body
    return rest


def _blanket_only(text: str) -> bool:
    """답이 포괄 「근거를 찾지 못했습니다」 뿐인가 — 근거 답변 모양이지만 실제로는 0건이다."""
    body = str(text or "")
    got = BLANKET_NO_EVIDENCE_RE.match(body)
    return bool(got) and len(body[got.end() :].strip()) < _BLANKET_MIN_REST


def clarification_text(text: str) -> str:
    """답에서 **되물음 줄만** 고른다. 없으면 빈 값 — 공통 판정 `clarify.clarification_line`."""
    return _clarify.clarification_line(text)


#: 감사 기록의 답변 결말(`QARecord.outcome`, B-108 P1-3). `reason` 은 그대로 두고 —
#: 출처·Canvas·피드백·쿼터가 `answered` 를 보고 움직인다 — 집계만 이 값으로 나눈다.
OUTCOME_ANSWERED = "answered"
OUTCOME_PARTIAL = "answered_partial"
OUTCOME_CLARIFY = "clarify"
OUTCOME_NO_HITS = "no_hits"
#: 근거를 못 찾은 `reason` 들. 결말은 모두 `no_hits` 로 접는다(자세한 사유는 `reason`).
NO_EVIDENCE_REASONS = frozenset(
    {"no_hits", "no_access", "channel_no_archive", "evidence_insufficient"}
)
#: 근거 0건 답변 끝에 붙는 범위 확인 질문(B-108). 사람이 이어서 대상·기간을 답하면
#: 다음 턴 분해기가 그 답을 **원래 질문의 범위 보충**으로 읽는다(`awaiting_clarification`).
SCOPE_ASK = _clarify.SCOPE_ASK
# 채널 질문은 **그 채널만** 찾는다(`can_access` 1번 — 채널 답변은 그 방 사람이 모두
# 본다). 범위를 넓히지 않고, 넓은 범위가 필요할 때 갈 곳만 알려 준다.
CHANNEL_SCOPE_HINT = (
    "다른 채널의 자료까지 찾으려면 봇에게 DM 으로 물어 보세요. "
    "DM 에서는 본인이 열람할 수 있는 채널 전체에서 찾습니다."
)
PERMISSION_UNVERIFIED = (
    "열람 권한 범위를 확인하지 못했습니다. 자료가 없다는 뜻이 아닙니다. 잠시 뒤 다시 물어봐 주세요."
)
NO_ACCESS_TEXT = (
    "열람 권한 범위에 아카이브된 문서가 없습니다. "
    "채널에 봇을 초대(`/invite`)하고 대화가 쌓이길 기다려 주세요."
)


def _euro(word: str) -> str:
    """받침에 맞는 조사(으로/로). 한 글자 차이지만 매 답변에 보이는 문구다."""
    ch = (word or "").strip()[-1:]
    if not ch or not ("가" <= ch <= "힣"):
        return "로"
    jong = (ord(ch) - 0xAC00) % 28
    # 받침이 없거나 ㄹ 이면 '로'.
    return "로" if jong in (0, 8) else "으로"


#: 후속 질문으로 읽혔지만 **이어 볼 근거가 처음부터 없었다**(앞 문답이 안내·거절·
#: 범위 상한 답이라 원문 좌표를 남기지 않았다). 「다시 열지 못했다」 와 다르다.
NO_PRIOR_EVIDENCE = "no_prior_evidence"
#: 「그거」「아까 그 파일」 이 무엇인지 풀 근거가 없으면 **추측하지 않고 되묻는다**
#: (B-108 P1-4, `reason="clarify"`). 사람이 이어서 답하면 분해기가 그 답을 이 질문의
#: 대상 보충으로 잇는다(`awaiting_clarification`).
NO_PRIOR_EVIDENCE_TEXT = (
    "이어서 볼 이전 답변의 근거가 없습니다 — 앞선 답변이 원문을 인용하지 않았습니다.\n"
    f"{CONFIRM_MARK} 어느 자료를 말씀하시는지 문서·채널·기간 중 하나를 알려 주시면 "
    "그것으로 찾겠습니다."
)


@dataclass
class Answer:
    text: str
    citations: list[str]
    model: str | None
    cost_usd: float
    hit_count: int
    # answered | advice | no_hits | no_access | channel_no_archive
    # | permission_unverified | smalltalk | out_of_scope | error
    reason: str
    # 사용자에게 보여줄 근거 요약용 검색어. 새로 저장하는 값이 아니라 이미 쓴 값이다.
    terms: list[str] = field(default_factory=list)
    # 근거에 언급됐지만 자동 변환하지 못한 첨부.
    withheld: list[str] = field(default_factory=list)
    # 첨부 본문을 쓰지 못한 **현재 이유**. staging 은 변환 완료인데 검색 근거에
    # 정본이 안 들어온 경우를 변환 실패라고 부르지 않기 위해 별도로 둔다.
    attachment_notes: list[str] = field(default_factory=list)
    # 변환은 됐는데 **일부만** 읽은 첨부. `이름 (확인 3/10쪽)` 모양이다.
    # 실패(`withheld`)와 다르다 — 이쪽은 답이 나가므로 범위를 밝히지 않으면
    # 사람이 전부 본 줄 안다.
    partial_attachments: list[str] = field(default_factory=list)
    # 어느 전문가가 문장을 만들었나. 비면 마스터다.
    #
    # **모델명으로는 구별할 수 없다.** 전문가에게 지정한 모델이 마스터 기본 모델과
    # 같으면 화면에 같은 이름이 뜨고, 그러면 「누가 답했나」 를 물어도 알 수 없다
    # (2026-09-07 실제로 그랬다). 값은 이미 가지고 있었고 표시만 안 했다.
    specialist: str = ""
    # --- 후속 질문이 이어 갈 것 (설계: thread-follow-up-evidence.md §5.3) -----
    #
    # **다음 질문은 이 좌표를 다시 열어 읽는다.** 답변 문장을 이어 가면 요약을
    # 근거로 요약하게 되고(원칙 1), 한 번 잘못 읽은 숫자가 대화 내내 사실로 굳는다.
    evidence_refs: list = field(default_factory=list)
    attachment_refs: list = field(default_factory=list)
    subject_terms: list[str] = field(default_factory=list)
    context_parent_ids: list[str] = field(default_factory=list)
    # 이 답의 **범위를 무엇으로 정했나**.
    #   none                 - 새 질문. 이번 검색으로 범위를 정했다
    #   transmitted_evidence - 모델에 실제 전달한 근거를 좌표로 남겼다
    #   prior_turn/topic/attachments - 이전 결과의 좌표를 다시 열어 좁혔다
    context_resolution: str = "none"
    # --- 추적 (설계: master-specialist-orchestration.md §7) -------------------
    #
    # **업무 답변의 최종 주체를 값으로 남긴다.** 예전에는 `specialist` 가 비어
    # 있으면 마스터가 답한 것이었는데, 그게 정상인지 고장인지 구별할 값이 없었다.
    # 지금은 업무 답변에서 비어 있다는 것 자체가 정책 위반이고, 왜 그랬는지는
    # `specialist_error_code` 와 `attempted_specialists` 가 말한다.
    #
    # 질문·근거 본문은 여기 넣지 않는다. 코드와 이름만이다.
    specialist_error_code: str = ""
    attempted_specialists: list[str] = field(default_factory=list)
    required_capability: str = ""
    format_retry_count: int = 0
    guardrail_result: str = ""
    # 판단 전문 봇 도입 전 마스터가 같은 원문 범위로 조언만 덧붙였는가.
    # 감사 기록의 최종 응답 주체를 `master-interim` 으로 남기는 표식이다.
    master_interim: bool = False
    # 코드가 센 **빠진 요구**(B-108 P1-3). 여러 하위질문 중 일부만 근거를 찾았을 때 그
    # 하위질문 문장이다. 비어 있으면 답변 문장의 표시(`PARTIAL_MARK`)만 본다.
    missing_items: list[str] = field(default_factory=list)
    # B-114 승인된 업무 코드 호출의 **메타데이터**(봇·판·결말·소요·크기). 결과 본문은 없다.
    business_call: dict = field(default_factory=dict)

    @property
    def doc_count(self) -> int:
        return len(dict.fromkeys(self.citations))

    @property
    def coverage(self) -> str:
        """근거가 질문을 얼마나 덮었나(B-108). `full` · `partial` · 근거 답변이 아니면 빈 값.

        `reason` 을 바꾸지 않는다 — `answered` 를 보고 출처·Canvas·피드백 버튼을 붙이는
        곳이 여럿이고, 부분 답변도 그 흐름은 같다. 기록·집계만 이 값으로 나눈다.

        `partial` 은 셋 중 하나다 — 빠진 항목 표시(`PARTIAL_MARK`, 옛 표시 포함), 확인한
        범위로 답하고 대상·기간을 되물음(`CONFIRM_MARK`), 코드가 센 빠진 하위질문.
        """
        if self.reason != "answered":
            return ""
        text = self.text or ""
        marks = (PARTIAL_MARK, *LEGACY_PARTIAL_MARKS)
        if self.missing_items or any(m in text for m in marks) or clarification_text(text):
            return "partial"
        return "full"

    @property
    def awaiting_clarification(self) -> bool:
        """사람에게 범위·대상을 되물었나(B-108). 다음 턴이 원래 질문을 잇는 표지다.

        값을 따로 두지 않는다 — `clarify` 결말이거나, 0건 답변에 `SCOPE_ASK` 가 붙었거나,
        부분 답변 끝에 `CONFIRM_MARK` 줄이 있으면 그것이 곧 되물음이다. 문구와 표지가
        갈릴 수 없게 문구에서 읽는다.
        """
        return self.reason == "clarify" or bool(clarification_text(self.text or ""))

    @property
    def outcome(self) -> str:
        """감사 기록의 결말(B-108 P1-3) — `answered` · `answered_partial` · `clarify` · `no_hits`.

        그 밖의 결말(오류·전문 봇 실패·권한 확인 실패·잡담…)은 `reason` 그대로다.
        근거 답변 모양인데 문장이 포괄 「근거를 찾지 못했습니다」 뿐이면 실제로는 0건이다.
        0건 답에 범위 되물음이 붙은 것은 `no_hits` 로 두고 `awaiting_clarification` 이 말한다.
        """
        if self.reason in ("answered", "advice"):
            if self.reason == "answered" and _blanket_only(self.text):
                return OUTCOME_NO_HITS
            return OUTCOME_PARTIAL if self.coverage == "partial" else OUTCOME_ANSWERED
        if self.reason == "clarify":
            return OUTCOME_CLARIFY
        if self.reason in NO_EVIDENCE_REASONS:
            return OUTCOME_NO_HITS
        return self.reason

    def evidence_note(self) -> str:
        """무엇으로 검색해 몇 건 중 몇 줄을 썼는지 한 줄.

        사내 피드백: "봇이 어떤 과정을 거쳐 이 답을 냈는지 알 수 없다." 값은 이미
        전부 가지고 있었고 **표시만 하지 않았다.** 이 줄이 "믿을 수 있나" 를
        "이 답이 맞나" 로 바꾼다 — 후자는 사람이 검증할 수 있는 질문이다.
        """
        if self.reason not in ("answered", "advice"):
            return ""
        bits: list[str] = []
        if self.terms:
            query = " ".join(self.terms)
            bits.append(f"「{query}」{_euro(query)} 검색")
        if self.doc_count:
            bits.append(f"문서 {self.doc_count}건")
        if self.hit_count:
            bits.append(f"원문 {self.hit_count}줄 사용")
        elif self.reason == "advice":
            # 근거가 0건인 판단은 그 사실이 가장 중요한 정보다.
            bits.append("아카이브 근거 없음")
        if self.model:
            bits.append(self.model)
        if self.specialist:
            bits.append(f"{self.specialist} 전문봇")
        if self.withheld:
            names = ", ".join(self.withheld[:3])
            more = f" 외 {len(self.withheld) - 3}건" if len(self.withheld) > 3 else ""
            # 구형 호출부가 `withheld` 만 넘기면 그 값은 확정된 변환 실패다. 새 판정은
            # `attachment_notes` 에 현재 상태를 함께 넣으므로, 그때는 실패로 뭉뚱그리지
            # 않는다.
            label = (
                "본문을 근거로 사용하지 못한 첨부"
                if self.attachment_notes
                else "자동 변환 실패로 내용을 읽지 못한 첨부"
            )
            bits.append(f"{label}: {names}{more}")
        if self.attachment_notes:
            shown = "; ".join(self.attachment_notes[:3])
            more = (
                f" 외 {len(self.attachment_notes) - 3}건" if len(self.attachment_notes) > 3 else ""
            )
            bits.append(f"첨부 확인: {shown}{more}")
        if self.partial_attachments:
            # **변환은 됐는데 다 읽지는 못한 첨부.** 실패와 다르다 — 본문이 있어서
            # 답이 나가고, 그 답에 우리 출처가 붙는다. 어디까지 읽었는지 안 밝히면
            # 사람은 전부 본 줄 안다.
            shown = ", ".join(self.partial_attachments[:3])
            more = (
                f" 외 {len(self.partial_attachments) - 3}건"
                if len(self.partial_attachments) > 3
                else ""
            )
            bits.append(f"일부만 읽은 첨부: {shown}{more}")
        return f"_근거: {' · '.join(bits)}_" if bits else ""

    def to_slack(self, *, preserve_markdown: bool = False) -> str:
        # Slack 에는 표 문법이 없다. 모델이 마크다운 표를 뱉으면 파이프가 그대로 보이고
        # 열이 어긋난다 - 프롬프트로 금지해도 새는 경우가 있어 여기서 다시 그린다.
        from .evidence_view import fix_markdown_tables
        from .sensitive_mask import mask_sensitive

        # **전달 직전 마지막 관문**(B-86).
        #
        # 수집 때 가렸어도 여기서 또 본다. 이유는 둘이다 —
        #
        # 1. 모델이 평문을 돌려줄 수 있다. 근거에 없던 번호를 지어내든, 마스킹
        #    이전에 쌓인 옛 원문을 읽었든, 그 문장이 그대로 Slack 으로 나간다
        # 2. 이 함수가 메시지·Canvas·QA 기록이 공유하는 **하나의 출구**다.
        #    여기서 막으면 세 곳이 같이 막히고, 한 곳만 고치는 날이 오지 않는다
        #
        # 출처 줄은 가리지 않는다. 채널 이름과 파일 좌표는 시스템이 만든 값이고,
        # 가리면 사람이 확인하러 갈 자리를 잃는다(원칙 2).
        body = mask_sensitive(self.text).text
        parts = [body if preserve_markdown else fix_markdown_tables(body)]
        # **근거 한 줄도 가린다.**
        #
        # 그 줄에는 검색어(`terms`)와 못 읽은 첨부의 **파일명**(`withheld`)이
        # 들어간다. 검색어는 질문에서 왔으므로 「홍길동 연락처 알려줘」 가
        # 그대로 실리고, 파일명은 `홍길동_주민등록증.pdf` 일 수 있다.
        #
        # 본문만 가리면 가린 답변 바로 아래 줄에 평문이 남는다.
        note = mask_sensitive(self.evidence_note()).text
        if note:
            parts.append(note)
        if self.citations:
            srcs = "\n".join(f"• {citation}" for citation in _display_citations(self.citations))
            parts.append(f"출처:\n{srcs}")
        return "\n\n".join(parts)


ARCHIVE_MD_CITATION_RE = re.compile(
    r"^(?P<channel>.*?),\s*📄[^,]+?\.md(?:\((?P<date>\d{4}-\d{2}-\d{2})\))?$"
)


def _display_citation(citation: str) -> str:
    """Slack에는 내부 아카이브 MD 파일명 대신 채널과 대화 날짜를 표시한다."""
    match = ARCHIVE_MD_CITATION_RE.match(citation.strip())
    if not match:
        return citation
    date = match.group("date")
    return f"{match.group('channel')} ({date})" if date else match.group("channel")


def _display_citations(citations: list[str]) -> list[str]:
    """Collapse repeated archive sources into one channel and date range.

    Slack has no native collapsible section.  Keep the minimum verifiable source
    summary in the message and leave line-level detail to ``근거 보기``.  Links
    and non-archive citations are never folded because each may open a different
    original.
    """
    channels: dict[str, set[str]] = {}
    other: list[str] = []
    for citation in dict.fromkeys(citations):
        match = ARCHIVE_MD_CITATION_RE.match(citation.strip())
        if not match:
            other.append(citation)
            continue
        channel = match.group("channel")
        dates = channels.setdefault(channel, set())
        if match.group("date"):
            dates.add(match.group("date"))

    compact: list[str] = []
    for channel, date_values in channels.items():
        dates = sorted(date_values)
        if not dates:
            compact.append(channel)
        elif len(dates) == 1:
            compact.append(f"{channel} ({dates[0]})")
        else:
            compact.append(f"{channel} ({dates[0]}~{dates[-1]})")
    return [*compact, *other]


def parse_model_flag(text: str) -> tuple[str | None, str]:
    """`--model=xxx 질문...` → (모델, 질문)."""
    m = MODEL_FLAG_RE.search(text)
    if not m:
        return None, text.strip()
    return m.group(1), (text[: m.start()] + text[m.end() :]).strip()


# 원문 줄에 남는 첨부 표시. Slack 원본 링크가 있으면 함께 보존한다.
# 2026-10 이후 줄은 끝에 정본 좌표 ` · id:F…` 가 붙는다(`archive/files.py` `describe`). 그 꼬리를
# 허용하지 않으면 새 줄이 전부 안 맞아 원본 링크가 사라진다(2026-12-23 사용자 보고).
ATTACHMENT_RE = re.compile(
    r"^\[첨부:[^\]]*\]\s*(?P<name>.+?)\s*\([^)]*\)"
    r"(?:\s*·\s*<(?P<url>[^>|]+)\|[^>]+>)?"
    r"(?:\s*·\s*id:[A-Za-z0-9._-]+)?\s*$"
)
EXTRACTED_ATTACHMENT_RE = re.compile(r"^\[첨부(?:본문|추출):(?P<name>[^\]]+)\]")


def _attachment_names(hits: list[SearchHit]) -> list[tuple[str, str, str]]:
    """검색에 걸린 줄에서 (워크스페이스, 채널ID, 파일명)을 뽑는다.

    답변 근거로 이미 고른 문서에서 자동 변환하지 못한 파일을 식별할 때 사용한다.
    """
    out: list[tuple[str, str, str]] = []
    for h in hits:
        m = ATTACHMENT_RE.match((h.line.text or "").strip())
        if not m:
            extracted = EXTRACTED_ATTACHMENT_RE.match((h.line.text or "").strip())
            if not extracted:
                continue
            name = extracted.group("name")
            m = next(
                (
                    marker
                    for line in h.doc.raw_lines
                    if (marker := ATTACHMENT_RE.match((line.text or "").strip()))
                    and marker.group("name") == name
                ),
                None,
            )
            if not m:
                continue
        channel_id = h.doc.channel_id or ""
        if not channel_id:
            continue
        key = (h.doc.workspace, channel_id, m.group("name"))
        if key not in out:
            out.append(key)
    return out


#: 첨부 정본 근거에서 출처로 링크를 다는 파일 수 상한.
ATTACHMENT_LINKS_MAX = 5


def _attachment_source_links(hits: list[SearchHit]) -> list[str]:
    """첨부를 근거로 쓴 답변에 그 **원본 파일**의 Slack 링크를 붙인다(`📎<링크|파일 이름>`).

    두 길이 있다.

    1. 첨부 정본(`attachments/…`) — 정본이 들고 있는 파일 permalink(없으면 메시지 링크).
       예전에는 이 길이 없어서 정본을 근거로 쓴 답의 출처가 `[조직]업무 (날짜)` 뿐이었고, 사람이
       파일을 열 수 없었다(2026-12-23 사용자 보고)
    2. 채널 원문의 `[첨부추출:…]`·`[첨부:…]` 줄 — 같은 문서의 목록 줄에 남은 원본 링크

    링크는 이미 권한으로 거른 근거(`hits`)에서만 만든다. HWP 는 링크하지 않는다(B-113).
    """
    from . import file_link
    from .archive.attachment_reader import is_attachment_doc

    links: list[str] = []

    def add(name: str, url: str) -> None:
        if file_link.best_link(name=name, filetype="", permalink=url, channel_id="", message_ts=""):
            citation = file_link.render(name, url)
            if citation and citation not in links:
                links.append(citation)

    files = 0
    for hit in hits:
        if is_attachment_doc(hit.doc):
            url = getattr(hit.doc, "file_link", "")
            # 근거는 관련도 순이다 — 앞 파일만(출처 줄이 링크로 덮이지 않게).
            if url and files < ATTACHMENT_LINKS_MAX:
                citation = file_link.render(getattr(hit.doc, "file_name", "") or "", url)
                if citation and citation not in links:
                    links.append(citation)
                    files += 1
            continue
        hit_text = (hit.line.text or "").strip()
        direct = ATTACHMENT_RE.match(hit_text)
        if direct and direct.group("url"):
            add(direct.group("name"), direct.group("url"))
            continue
        extracted = EXTRACTED_ATTACHMENT_RE.match(hit_text)
        if not extracted:
            continue
        name = extracted.group("name")
        for line in hit.doc.raw_lines:
            marker = ATTACHMENT_RE.match((line.text or "").strip())
            if marker and marker.group("name") == name and marker.group("url"):
                add(name, marker.group("url"))
                break
    return links


class _Outcome:
    """훅 결과를 한 모양으로 읽는다.

    새 훅(`specialist_router.serve`)은 `SpecialistOutcome` 을 준다. 옛 훅은 답
    하나 또는 `None` 을 준다. **`None` 은 「마스터가 답하라」 가 아니다** — 전문
    봇이 못 답한 것이고, 그러면 우리는 못 답한다고 말한다(설계 §5.2).
    """

    __slots__ = ("_attempted", "answer", "clarification", "coverage_note", "error_code", "status")

    def __init__(
        self, status, answer=None, error_code="", clarification="", attempted=(), coverage_note=""
    ):
        self.status = status
        self.answer = answer
        self.error_code = error_code
        self.clarification = clarification
        self.coverage_note = coverage_note
        self._attempted = tuple(attempted or ())

    @property
    def ok(self) -> bool:
        return self.status == "success" and self.answer is not None

    @property
    def attempted(self) -> list:
        return list(self._attempted)

    @classmethod
    def read(cls, value) -> _Outcome:
        if value is None:
            return cls("unavailable", error_code="specialist-no-answer")
        status = getattr(value, "status", None)
        if status is not None:
            return cls(
                str(status),
                getattr(value, "answer", None),
                str(getattr(value, "error_code", "") or ""),
                str(getattr(value, "clarification", "") or ""),
                tuple(getattr(value, "attempted", ()) or ()),
                str(getattr(value, "coverage_note", "") or ""),
            )
        # 옛 훅: 답 객체를 그대로 준다.
        if str(getattr(value, "text", "") or "").strip():
            return cls("success", value)
        return cls("unavailable", error_code="empty-output")


# 전문 봇이 못 답했을 때 **코드가** 내는 문구. 모델을 부르지 않는다.
#
# 예전에는 이 자리에서 마스터 LLM 이 같은 근거로 직접 답했다. 그래서 전문 봇이
# 꺼져 있어도, 시간이 초과돼도, 계약을 어겨도 사용자 눈에는 정상 답이 나갔고
# **아무도 고장을 몰랐다**(2026-09-13 검증). 답이 나가지 않는 편이 낫다 —
# 사람이 고칠 수 있는 상태가 되기 때문이다.
UNAVAILABLE_HEAD = "요청한 문서 답변을 생성할 수 없습니다."


def unavailable_text(outcome, *, stage: str = "전문 봇 호출") -> str:
    code = outcome.error_code or outcome.status or "unknown"
    return (
        f"{UNAVAILABLE_HEAD}\n"
        f"처리 단계: {stage}\n"
        f"사유 코드: {code}\n"
        "원문과 첨부는 변경되지 않았습니다."
    )


def _specialist_documents_ok(special, ctx, store) -> bool:
    """전문가가 근거로 든 문서가 **지금 이 요청자에게 보이는 것**인가.

    설계 §12. 도구를 쓰는 전문가는 마스터가 고른 것과 다른 문서를 열 수 있고, 그
    자체는 정상이다 — 도구가 우리 `RequestContext` 를 통과하기 때문이다. 그래도
    돌아온 목록을 한 번 더 대조하는 이유는, **그 통과를 우리가 확인할 수 있는
    유일한 지점**이 여기이기 때문이다. 어느 날 도구가 바뀌어 권한을 건너뛰면
    오류는 나지 않고, 보이면 안 되는 내용에 우리 출처가 붙어 나간다.

    하나라도 어긋나면 계약 위반으로 보고 마스터로 폴백한다. 일부만 빼면 답은
    남고 근거만 빠져서, 답변과 출처가 어긋난 채로 나간다.
    """
    docs = list(getattr(special, "documents", ()) or ())
    if not docs:
        return True
    try:
        allowed = {(d.workspace, str(d.path)) for d in store.visible_docs(ctx)}
    except Exception as exc:  # noqa: BLE001 - 검사 실패는 통과가 아니라 폴백이다
        logger.warning("전문가 출처 대조 실패: %s", exc)
        return False
    for doc in docs:
        if (getattr(doc, "workspace", ""), str(getattr(doc, "path", ""))) not in allowed:
            logger.error(
                "전문가 계약 위반 — 권한 밖 출처 specialist=%s ws=%s user=%s",
                getattr(special, "specialist", "?"),
                ctx.workspace,
                ctx.role,
            )
            return False
    return True


def _specialist_citations(special, hits: list[SearchHit], ctx) -> list[str]:
    """전문가 답에 붙일 출처.

    **전문가가 직접 읽었으면 그것으로 만든다.** 도구를 쓰는 전문가는 마스터가
    고른 것과 다른 문서를 열 수 있는데, 그때 마스터 검색 결과로 출처를 붙이면
    답과 출처가 어긋난다 — 사람이 확인하러 갔다가 그 내용을 못 찾고, 그 순간
    출처는 신뢰를 만드는 것이 아니라 깎는다.

    실시간으로 읽은 대화는 **Slack 링크**로 붙는다(2026-09-11 원칙 개정).
    아카이브 문서로 붙이면 그 문서에는 아직 없는 내용이다.
    """
    documents = getattr(special, "documents", ()) or ()
    text = str(getattr(special, "text", "") or "")
    if documents:
        out = []
        for doc in documents[:5]:
            tail = f" ({doc.workspace})" if doc.workspace != ctx.workspace else ""
            out.append(f"{source_label(doc.channel)}{tail}, 📄{doc.path.name}")
        # 마스터가 붙인 실시간 후보도 전문 봇에게 근거로 갔다. 답에 쓰였으면 링크를 단다.
        out += _live_citations(hits, ctx, text)
    else:
        out = _hit_citations(hits, ctx, text)
    for link in (getattr(special, "live_links", ()) or ())[:LIVE_CITATIONS_MAX]:
        cited = f"🔴실시간 <{link}|Slack 원문>"
        if cited not in out:
            out.append(cited)
    return out


#: 답 하나에 붙이는 실시간 대화 출처 상한(전문 봇 도구 `live_links` 와 같은 값).
LIVE_CITATIONS_MAX = 3
#: 아카이브 근거 출처 상한(이전부터 `hits[:5]`).
ARCHIVE_CITATIONS_MAX = 5


def _live_citations(hits, ctx, answer_text: str) -> list[str]:
    """실시간 후보 중 **답에 실제로 쓰인 것**의 Slack 링크(B-108 P1-4).

    전에는 근거 출처를 `hits[:5]` 로 붙였다. 실시간 후보는 아카이브 근거 **뒤에** 붙으므로
    아카이브 근거가 5줄이면 모델에는 갔는데 출처에서는 빠졌다 — 실시간 대화로 답하고
    출처는 아카이브 문서만 달린 답이 된다(원칙 2 위반). 지금은 따로 센다.

    「쓰였나」 는 답 문장과 낱말이 겹치는가로 본다(숫자·이름은 원문 그대로 옮겨지므로
    겹친다). 겹치는 것이 없으면 그 후보는 답에 쓰이지 않은 것이고 출처를 달지 않는다.
    """
    from . import search_index

    live = [h for h in hits or () if getattr(h, "is_live", False)]
    if not live:
        return []
    tokens = search_index.tokens_of(answer_text or "")
    if not tokens:
        return []
    scored = []
    for order, hit in enumerate(live):
        score = search_index.score_line(tokens, "", "", hit.line.text.replace(LIVE_MARK, ""))
        if score > 0:
            scored.append((score, order, hit))
    picked = sorted(scored, key=lambda item: (-item[0], -item[1]))[:LIVE_CITATIONS_MAX]
    out: list[str] = []
    for _score, _order, hit in sorted(picked, key=lambda item: item[1]):
        cited = hit.citation(with_workspace=hit.doc.workspace != ctx.workspace)
        if cited not in out:
            out.append(cited)
    return out


def _hit_citations(hits, ctx, answer_text: str) -> list[str]:
    """아카이브 근거 출처(앞 5줄) + 답에 쓰인 실시간 대화의 Slack 링크."""
    archive = [h for h in hits or () if not getattr(h, "is_live", False)]
    out = [
        h.citation(with_workspace=h.doc.workspace != ctx.workspace)
        for h in archive[:ARCHIVE_CITATIONS_MAX]
    ]
    return out + _live_citations(hits, ctx, answer_text)


def live_used(citations) -> int:
    """답에 출처로 붙은 실시간 대화 수 — QA 기록 `live_used`(B-108 P1-4)."""
    return len({c for c in citations or () if str(c).startswith("🔴실시간")})


def _specialist_evidence_refs(special, hits: list[SearchHit], root) -> list:
    """전문 봇이 실제로 본 좌표와 seed 좌표를 한 목록으로 만든다.

    도구형 전문가는 마스터의 최초 검색 밖에서 문서를 열 수 있다. 출처는 그
    문서로 바꾸면서 `근거 보기`만 최초 검색 좌표를 저장하면 서로 다른 자료를
    가리킨다. 실제 도구 결과를 먼저 두고, seed는 뒤에서 보완한다.
    """
    touched = list(getattr(special, "evidence_hits", ()) or ())
    refs = refs_from_hits([*touched, *(hits or ())], root, limit=MAX_REFS)
    for workspace, channel_id, message_ts in getattr(special, "live_messages", ()) or ():
        ref = live_ref(workspace, channel_id, message_ts)
        if ref is not None and ref not in refs:
            refs.append(ref)
        if len(refs) >= MAX_REFS:
            break
    return refs


def _extracted_names(hits: list[SearchHit]) -> set[str]:
    """근거 문서에 **변환본이 들어간** 첨부 이름.

    변환본이 아카이브에 있으면 그 텍스트를 근거로 사용한다. 원본 바이트는 변환
    성공 여부와 관계없이 답변 모델에 보내지 않는다.
    """
    out: set[str] = set()
    for hit in hits:
        for line in hit.doc.raw_lines:
            got = EXTRACTED_ATTACHMENT_RE.match((line.text or "").strip())
            if got:
                out.add(got.group("name"))
    return out


def _partial_attachments(root: Path, hits: list[SearchHit]) -> list[str]:
    """근거에 쓰인 첨부 중 **일부만 읽은 것**. `이름 (확인 3/10쪽)`.

    `_withheld_attachments()` 는 아예 못 읽은 것이고 이쪽은 읽긴 읽은 것이다.
    둘을 같은 줄로 묶으면 「읽었는데 모자란 것」 이 「못 읽은 것」 으로 보이고,
    사용자가 할 일이 달라진다 — 하나는 원본을 열어 보는 것이고 하나는 재변환이다.
    """
    names = _attachment_names(hits)
    if not names:
        return []
    from . import attachment_review

    try:
        staged = attachment_review.scan(root)
    except Exception as exc:  # noqa: BLE001 - 표시 한 줄이 답변을 막지 않는다
        logger.warning("첨부 범위를 읽지 못했습니다: %s", exc)
        return []
    by_key = {(a.workspace, a.channel_id, a.name): a for a in staged}
    out: list[str] = []
    for workspace, channel_id, name in names:
        item = by_key.get((workspace, channel_id, name))
        if item is None or item.conversion_state != "partial":
            continue
        note = item.coverage_note
        label = f"{name} ({note})" if note else name
        if label not in out:
            out.append(label)
    return out


def _unverified_recoveries(hits) -> list[str]:
    """입력에 든 파일 탭 복구본 중 공유 상태 확인이 없거나 오래된 것(QA 「주의」, B-113).

    근거에서 빼지 않는다 — 빼는 것은 확인된 삭제·철회뿐이다(`file_freshness.gate`).
    """
    from .archive import file_freshness

    out: list[str] = []
    seen: set[str] = set()
    for hit in hits or ():
        file_id = _attachment_file_id(hit)
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        try:
            if file_freshness.status(hit.doc) == file_freshness.REJECT_UNVERIFIED:
                out.append(file_id)
        except Exception:
            logger.debug("복구본 최신성 확인 실패 file=%s", file_id, exc_info=True)
    return out


def _attachment_file_id(hit) -> str:
    """근거 줄이 첨부 정본(`…/attachments/<F>/…`)의 것이면 그 file ID, 아니면 빈 값."""
    parts = (hit.line.source_path or hit.doc.path).parts
    if "attachments" in parts:
        index = parts.index("attachments")
        if index + 1 < len(parts):
            return parts[index + 1]
    return ""


def _selected_attachment_ids(hits: list[SearchHit]) -> set[str]:
    """이번 모델 입력에 실제로 들어간 첨부 정본의 file ID."""
    out: set[str] = set()
    for hit in hits:
        parts = (hit.line.source_path or hit.doc.path).parts
        try:
            index = parts.index("attachments")
        except ValueError:
            continue
        if index + 1 < len(parts):
            out.add(parts[index + 1])
    return out


def _withheld_attachments(root: Path, hits: list[SearchHit]) -> tuple[list[str], list[str]]:
    """근거에 언급됐지만 본문을 쓰지 못한 첨부와 **현재 이유**.

    원본은 외부 LLM에 보내지 않는다. 자동 변환이 실패한 사실과 파일명을 알려
    사용자가 Slack 원본 또는 콘솔 진단에서 확인할 수 있게 한다.

    staging 의 변환 완료와 답변 근거 반영은 다른 단계다. 완료된 staging 만 보고
    "읽었다"고 해도 안 되고, 근거에 본문이 없다는 이유로 "변환 실패"라고 해도
    안 된다. 후자는 운영에서 실제로 변환된 PDF를 실패로 안내했다.
    """
    extracted = _extracted_names(hits)
    selected_ids = _selected_attachment_ids(hits)
    names = _attachment_names(hits)
    if not names:
        return [], []
    from . import attachment_review

    try:
        staged = attachment_review.scan(root)
    except Exception as exc:  # noqa: BLE001 - 안내 실패가 답변을 막지 않는다
        logger.warning("첨부 현재 상태 조회 실패: %s", exc)
        staged = []

    withheld: list[str] = []
    notes: list[str] = []
    for workspace, channel_id, name in names:
        if name in extracted:
            continue
        matches = [
            item
            for item in staged
            if (item.workspace, item.channel_id, item.name) == (workspace, channel_id, name)
        ]
        if len(matches) == 1 and matches[0].file_id in selected_ids:
            # 별도 정본 문서의 본문이 이번 근거에 실제로 들어갔다.
            continue
        if name not in withheld:
            withheld.append(name)
        if len(matches) != 1:
            note = f"{name} — 현재 처리 상태를 정확히 확인하지 못함"
        else:
            item = matches[0]
            if item.conversion_state == attachment_review.PARTIAL:
                # 범위(쪽/시트)는 `_partial_attachments` 가 더 정확하게 표시한다.
                continue
            if item.extracted or item.conversion_state == "succeeded":
                note = (
                    f"{name} — 변환은 완료됐지만 이번 검색 근거에 본문이 포함되지 않음"
                    "(검색 반영 확인 필요)"
                )
            else:
                note = f"{name} — {attachment_review.status_label(item)}"
        if note not in notes:
            notes.append(note)
    return withheld, notes


def _attachment_note_block(notes: list[str]) -> str:
    """모델도 변환 실패와 검색 반영 누락을 구분하도록 주는 비본문 상태."""
    if not notes:
        return ""
    lines = "\n".join(f"- {note}" for note in notes)
    return (
        "<첨부확인상태>\n"
        f"{lines}\n"
        "이 상태는 파일 본문이 아니며, 제공되지 않은 숫자를 추측하지 마세요.\n"
        "</첨부확인상태>"
    )


def _visual_originals(root: Path, hits: list[SearchHit]) -> documents.Attached:
    """권한 필터와 OCR·PII 검사를 통과한 검색 결과의 이미지 원본만 고른다."""
    items = []
    for workspace, channel_id, name in _attachment_names(hits):
        suffix = Path(name).suffix.lstrip(".").lower()
        if suffix not in documents.IMAGE_TYPES:
            continue
        text_extracted = any(
            hit.doc.workspace == workspace
            and hit.doc.channel_id == channel_id
            and any(
                (match := EXTRACTED_ATTACHMENT_RE.match((line.text or "").strip()))
                and match.group("name") == name
                for line in hit.doc.raw_lines
            )
            for hit in hits
        )
        item = find_sendable(
            root,
            workspace=workspace,
            channel_id=channel_id,
            name=name,
            text_extracted=text_extracted,
        )
        if item is not None:
            items.append(item)
    return documents.collect(items)


def _guardrail_result(root: Path, hits: list[SearchHit]) -> str:
    """선택 근거에 연결된 첨부의 가장 강한 PII 판정 결과.

    QA에는 상태 코드만 남긴다. 구형 첨부처럼 판정 metadata가 없거나 파일을
    정확히 하나로 잇지 못하면 빈 값으로 두어, 모르는 상태를 ``passed``로
    만들지 않는다.
    """
    names = set(_attachment_names(hits))
    if not names:
        return ""
    from . import attachment_review

    try:
        staged = attachment_review.scan(root)
    except Exception as exc:  # noqa: BLE001 - 추적 실패가 답변을 막으면 안 된다
        logger.warning("첨부 가드레일 결과 조회 실패: %s", exc)
        return ""
    rank = {"passed": 1, "passed_with_notice": 2, "blocked": 3}
    states: list[str] = []
    for coordinates in names:
        matches = [
            item for item in staged if (item.workspace, item.channel_id, item.name) == coordinates
        ]
        # 같은 이름으로 여러 파일이 올라온 경우 어느 판정이 이번 근거 것인지
        # 알 수 없다. 가장 강한 값을 임의 선택하지 않고 unknown(빈 값)으로 둔다.
        if len(matches) == 1 and matches[0].screen_result in rank:
            states.append(matches[0].screen_result)
    return max(states, key=rank.get) if states else ""


def _attachment_refs(root: Path, hits: list[SearchHit]):
    """근거 줄에 보이는 첨부를 **staging 메타데이터의 file_id** 로 잇는다.

    설계 §6.1. 이름을 참조값으로 쓰지 않는 이유는 하나다 — 같은 이름의 파일이
    여러 개 올라오는 것은 드문 일이 아니고, 그때 후속 질문은 다른 파일의 상태를
    그 파일의 상태로 답한다. 틀렸다는 신호가 어디에도 안 난다.

    그래서 **정확히 하나로 좁혀지는 것만** 참조로 남긴다.
    """
    from .evidence_refs import AttachmentRef

    names = _attachment_names(hits)
    if not names:
        return []
    from . import attachment_review

    try:
        staged = attachment_review.scan(root)
    except Exception as exc:  # noqa: BLE001 - 참조 하나 때문에 답변을 막지 않는다
        logger.warning("첨부 메타데이터 조회 실패: %s", exc)
        return []
    out = []
    for workspace, channel_id, name in names:
        matches = [
            a
            for a in staged
            if a.workspace == workspace and a.channel_id == channel_id and a.name == name
        ]
        if len(matches) != 1:
            continue
        ref = AttachmentRef(workspace=workspace, channel_id=channel_id, file_id=matches[0].file_id)
        if ref not in out:
            out.append(ref)
    return out


# 후속 질문의 좌표를 **권한 때문에** 못 연 경우의 사유 코드
# (`ArchiveStore.resolve_refs`). 이때는 넓히지 않는다 — 넓혀도 같은 권한으로
# 찾으므로 결과가 같고, 「다시 찾아봤다」 는 말만 늘어 사람이 권한 문제를
# 검색 문제로 읽는다. 주제가 안 맞아 못 찾은 것과는 사람이 할 일이 다르다.
PERMISSION_MISS_CODES = frozenset(
    {
        "permission_changed",
        "channel_scope",
        "workspace_scope",
        "path_rejected",
    }
)

MISSING_ATTACHMENT_STATUS = "관련 파일의 현재 변환 상태를 확인하지 못했습니다."


def _attachment_status_block(attachments, *, asked: bool = False) -> str:
    """관련 첨부의 **현재** 상태. 아카이브 문장이 아니라 메타데이터가 기준이다.

    설계 §11. 과거 대화에 「처리실패」라고 적혀 있어도 지금 변환됐으면 변환된
    것이다 — 옛 문장을 사실 근거로 쓰면 이미 고친 것을 계속 고장으로 답한다.

    묻지 않았으면 빈 문자열이다. 물었는데 알 수 없으면 **그 사실을 말한다** —
    아무 말도 안 하면 사용자는 문제가 없다고 읽는다.
    """
    items = list(attachments or ())
    # **묻지 않았으면 붙이지 않는다.** 예전에는 첨부가 있기만 하면 블록을 돌려줘서,
    # 요약·검색 답변 끝에 파일 변환 상태가 따라 붙었다. 근거가 0건인 순간에는 그
    # 블록이 답을 통째로 대체했다(2026-09-22 운영). 문서가 말하던 계약을 코드가
    # 지키지 않고 있었다.
    #
    # 근거로 쓴 첨부의 변환 상태는 이 블록이 아니라 `evidence_note()` 의
    # `withheld`·`partial_attachments` 가 알린다 — 그쪽은 답과 함께 나간다.
    if not asked:
        return ""
    if not items:
        return MISSING_ATTACHMENT_STATUS
    lines = [f"• {status_line(a)}" for a in items[:10]]
    if len(items) > 10:
        lines.append(f"… 외 {len(items) - 10}건")
    return "*관련 파일 상태*\n" + "\n".join(lines)


#: 채널 질문에서 근거 후보로 더하는 실시간 대화 상한과, 그 후보를 고르려고 읽는 최근 메시지 수.
#: 계약값이다(모듈 docstring 「채널 문맥 계약」) — 바꾸면 시험과 설계 문서를 같이 고친다.
LIVE_CANDIDATES_MAX = 8
#: 값은 채널 문맥과 한곳(`channel_context.CHANNEL_LIVE_MESSAGES`)에서 관리한다 — 채널 root 질문의
#: 분해기 문맥과 근거 후보가 **같은 수로 한 번** 읽어야 한 요청 안에서 Slack 을 두 번 부르지 않는다.
LIVE_FETCH_LIMIT = CHANNEL_LIVE_MESSAGES
LIVE_MARK = "[실시간]"

# --- 실시간 조회 숫자 (B-108 P1-4: QA 기록 `live_stats`) ------------------------------
#
# 실시간 조회가 비용·지연을 얼마나 더하고 실제로 답에 쓰이는지 숫자로 보려는 자리다.
# **본문은 하나도 남기지 않는다.** 조회 한 번마다 한 묶음(질문 1회·요약 1회가 보통이다):
#   mode         question | summary
#   read         읽은 사람 발언 수(봇 발언 제외 후, `LIVE_FETCH_LIMIT` 이하)
#   eligible     아직 아카이브에 없고 다시 열 좌표가 있는 것(재수집·좌표 없는 것 제외)
#   candidates   관련도·기간으로 걸러 모델에 넘긴 수(질문 8·요약 30 이하)
#   chars        넘긴 후보 줄의 글자 수(근거 블록 모양 그대로)
#   est_tokens   그 글자 수로 어림한 입력 토큰(`LIVE_CHARS_PER_TOKEN`, 추정치)
#   ms           조회와 거르기에 걸린 시간
# 답에 실제로 쓰였는지는 답이 끝난 뒤 출처로 센다(`live_used`).
# 메모장은 ContextVar 다 — 봇은 질문을 동시에 처리하므로 전역 계수기는 섞인다.
# `begin_live_trail()` 을 부르지 않은 호출(콘솔·배치·시험)은 아무것도 모으지 않는다.
LIVE_STAT_KEYS = ("read", "eligible", "candidates", "chars", "est_tokens", "ms")
#: 한국어 사내 문장 기준 어림값(토큰 1개 ≈ 1.5자). 비용 추세를 보는 용도라 정밀하지 않다.
LIVE_CHARS_PER_TOKEN = 1.5
_LIVE_TRAIL_MAX = 8
_live_trail: ContextVar[list[dict] | None] = ContextVar("tybot_live_trail", default=None)


# 한 요청 안에서 읽은 실시간 결과(운영 사례 A). 채널 root 질문은 분해기 문맥으로 한 번,
# 하위질문마다 근거 후보로 또, 요약이면 또 읽었다 — 같은 채널·같은 수라 결과도 같다.
# 같은 수명(`begin_live_trail`)의 메모장에 두고 공유한다. 열지 않은 호출(콘솔·배치·시험)은
# 기억하지 않는다. 키에 요청자와 근거 범위를 넣는다 — 권한이 다른 결과를 돌려쓰지 않는다.
_live_memo: ContextVar[dict | None] = ContextVar("tybot_live_memo", default=None)


def begin_live_trail() -> None:
    """지금 실행 중인 질문의 실시간 조회 메모장을 새로 연다(이전 값은 버린다)."""
    _live_trail.set([])
    _live_memo.set({})


def end_live_memo() -> None:
    """요청이 끝나면 실시간 결과 메모를 닫는다. 같은 작업 줄의 다음 일이 옛 결과를 보지 않게."""
    _live_memo.set(None)


def _live_memo_key(reader, ctx, limit: int) -> tuple:
    # 조회기 객체 자체를 키에 넣는다(메모가 강한 참조를 쥐므로 id 재사용이 없다) — 다른 봇·
    # 다른 엔진의 조회 결과를 돌려쓰지 않는다.
    sources = getattr(ctx, "evidence_sources", None)
    return (
        reader,
        str(getattr(ctx, "workspace", "") or ""),
        str(getattr(ctx, "channel_id", "") or ""),
        str(getattr(ctx, "channel", "") or ""),
        str(getattr(ctx, "user_id", "") or ""),
        None if sources is None else tuple(sorted(sources)),
        int(limit),
    )


def live_stats() -> list[dict]:
    """이 질문의 실시간 조회 숫자(`mode` + `LIVE_STAT_KEYS`). 메모장이 없으면 빈 목록."""
    return [dict(item) for item in (_live_trail.get() or [])]


def _note_live(mode: str, *, read: int, eligible: int, hits, started: float) -> None:
    trail = _live_trail.get()
    if trail is None or len(trail) >= _LIVE_TRAIL_MAX:
        return
    chars = sum(len(line) + 1 for line in _evidence_block(list(hits)).splitlines()) if hits else 0
    trail.append(
        {
            "mode": mode,
            "read": max(0, int(read)),
            "eligible": max(0, int(eligible)),
            "candidates": len(hits or ()),
            "chars": chars,
            "est_tokens": round(chars / LIVE_CHARS_PER_TOKEN),
            "ms": max(0, round((time.perf_counter() - started) * 1000)),
        }
    )


def _live_pool(doc, messages) -> list[dict]:
    """다시 쓸 수 있는 실시간 메시지 — 봇 발언·이미 아카이브된 것·좌표 없는 것을 뺀다."""
    if doc is None:
        return []
    archived = {ln.message_ts for ln in getattr(doc, "raw_lines", ()) if ln.message_ts}
    return [
        m
        for m in messages or ()
        if str(m.get("message_ts") or "")
        and str(m.get("message_ts") or "") not in archived
        and not m.get("is_bot")
    ]


@dataclass(frozen=True)
class LiveHit(SearchHit):
    """아직 아카이브에 없는 채널 대화 한 건(B-108). 근거 후보로만 쓴다.

    - 출처는 **Slack 메시지 링크**다. 아카이브 문서로 붙이면 그 문서에 없는 내용이 된다(원칙 2)
    - 좌표는 메시지 좌표(`live_ref`)다. 다음 요청은 현재 권한으로 다시 가져온다
    - 아카이브에 쓰지 않는다. 수집은 마스터(수집기) 몫이다
    """

    permalink: str = ""
    is_live: ClassVar[bool] = True

    def citation(self, *, with_workspace: bool = False) -> str:
        tail = f" ({self.doc.workspace})" if with_workspace else ""
        if self.permalink:
            return f"🔴실시간 <{self.permalink}|Slack 원문>{tail}"
        return f"🔴실시간 {source_label(self.doc.channel)}{tail}"


def _live_candidates(doc, messages, query: str, *, limit: int = LIVE_CANDIDATES_MAX) -> list:
    """질문 낱말이 걸린 실시간 대화만 근거 후보로. **프롬프트에 통째로 넣지 않는다.**

    - 이미 아카이브에 들어간 메시지(같은 `message_ts`)는 뺀다 — 같은 말이 두 번 근거가 된다
    - 메시지 좌표가 없는 것(Canvas 등)은 뺀다. 다시 열 수 없는 근거는 남기지 않는다
    - 본문은 아카이브와 같은 마스커를 거친다. 실시간 대화는 수집 단계의 마스킹을 안 거쳤다
    - 최신부터 `limit` 건
    """
    from . import search_index
    from .sensitive_mask import mask_sensitive

    tokens = search_index.tokens_of(query or "")
    if doc is None or not tokens:
        return []
    out: list[LiveHit] = []
    for message in reversed(_live_pool(doc, messages)):
        ts = str(message.get("message_ts") or "")
        speaker = str(message.get("speaker") or "?")
        text = str(message.get("text") or "")
        if not search_index.score_line(tokens, "", speaker, text):
            continue
        line = RawLine(
            ts=str(message.get("ts") or ""),
            speaker=speaker,
            text=f"{LIVE_MARK} {mask_sensitive(text).text}",
            lineno=0,
            source_path=None,
            message_ts=ts,
        )
        out.append(
            LiveHit(doc=doc, line=line, score=0, permalink=str(message.get("permalink") or ""))
        )
        if len(out) >= limit:
            break
    out.reverse()  # 읽는 순서는 시간 순
    return out


#: 「요약해줘」 에 더하는 실시간 대화 상한. 근거 묶음을 실시간이 다 먹지 않게 작게 둔다.
LIVE_SUMMARY_MAX = 30


def _live_period_hits(doc, messages, *, cutoff: str, terms, limit: int = LIVE_SUMMARY_MAX) -> list:
    """기간 요약에 더할 실시간 대화(B-108). `_live_candidates` 와 같은 거름망, 고르는 기준만 다르다.

    질문 낱말이 아니라 **기간**(`cutoff` 이후)과 주제어(`terms`, 있으면)로 고른다 — 「이번 주
    요약해줘」 에는 걸릴 낱말이 없다. 아카이브에 이미 있는 메시지·봇 발언·좌표 없는 것은 뺀다.
    """
    from . import search_index
    from .sensitive_mask import mask_sensitive

    if doc is None:
        return []
    tokens = search_index.tokens_of(" ".join(terms or []))
    out: list[LiveHit] = []
    for message in reversed(_live_pool(doc, messages)):
        ts = str(message.get("message_ts") or "")
        stamp = str(message.get("ts") or "")
        if cutoff and not (TS_RE.match(stamp) and stamp[:10] >= cutoff):
            continue
        speaker = str(message.get("speaker") or "?")
        text = str(message.get("text") or "")
        if tokens and not search_index.score_line(tokens, "", speaker, text):
            continue
        line = RawLine(
            ts=stamp,
            speaker=speaker,
            text=f"{LIVE_MARK} {mask_sensitive(text).text}",
            lineno=0,
            source_path=None,
            message_ts=ts,
        )
        out.append(
            LiveHit(doc=doc, line=line, score=0, permalink=str(message.get("permalink") or ""))
        )
        if len(out) >= limit:
            break
    out.reverse()
    return out


def _with_table_directive(prompt: str, question: str, task) -> str:
    from .canvas_answer import with_table_directive

    return with_table_directive(prompt, question, task)


def _evidence_block(hits: list[SearchHit]) -> str:
    return "\n".join(
        f"[{h.line.ts}] ({h.doc.channel}) {h.line.speaker}: {h.line.text}" for h in hits
    )


def _match_terms(lines, terms: list[str] | None):
    """주제어가 걸린 줄만. 걸린 게 없으면 **빈 목록**을 돌려준다.

    빈 목록을 원래 목록으로 되돌리면 "미수금 관련만" 이라는 한정이 조용히
    사라지고, 사용자는 다른 주제 문서를 자기 질문의 답으로 받는다(설계 §10).
    """
    if not terms:
        return list(lines)
    from . import search_index

    tokens = search_index.tokens_of(" ".join(terms))
    if not tokens:
        return list(lines)
    return [ln for ln in lines if search_index.score_line(tokens, "", ln.speaker, ln.text)]


def _block_title(block: str) -> str:
    """근거 블록의 제목. `### 이름 (채널 …)` 의 이름만 쓴다."""
    head = block.split("\n", 1)[0].lstrip("# ").strip()
    name, sep, _ = head.partition(" (채널 ")
    return name if sep else head


def _with_omitted(coverage: str, omitted: list[str]) -> str:
    """입력 한도로 못 보낸 문서를 범위에 더한다.

    **건수와 파일을 밝힌다.** 밝히지 않으면 일부만 본 종합이 완전한 것처럼 읽히고,
    사람은 없는 내용을 봇이 봤다고 믿는다(설계 §12).
    """
    if not omitted:
        return coverage
    names = ", ".join(omitted[:10])
    if len(omitted) > 10:
        names += f" 외 {len(omitted) - 10}건"
    line = f"- 분량 한도로 이번 답변에 넣지 못한 문서 {len(omitted)}건: {names}"
    if not coverage:
        return "*확인 범위*\n" + line
    return f"{coverage}\n{line}"


def _with_coverage(text: str, coverage: str) -> str:
    """답변 끝에 「확인 범위」 를 붙인다.

    일부 문서가 빠졌는데 그 사실이 안 보이면, 불완전한 종합이 완전한 것처럼 읽힌다
    (설계 §13). 모델이 이 줄을 쓰게 하지 않는다 — **건수는 코드가 센 사실**이고,
    모델에게 맡기면 근거 없이 바뀐다.
    """
    body = (text or "").strip()
    if not coverage:
        return body
    return f"{body}\n\n{coverage}" if body else coverage


#: 입력 한도 초과 때 근거를 줄여 다시 계획하는 횟수. 매번 입력이 절반 이하로 줄어든다.
SUMMARY_REPLANS_MAX = 2


def _input_too_large(model, hits: int, *, coverage: str = "") -> Answer:
    """입력 한도 초과의 사용자 답. provider 원문·요청 ID 없이 고정 코드만(`failures`)."""
    from .failures import INPUT_TOO_LARGE

    return Answer(_with_coverage(INPUT_TOO_LARGE, coverage), [], model, 0.0, hits, "error")


def _note_input_budget(*, resp=None, exc=None, replans: int = 0, fit=None) -> None:
    """공통 요약 호출의 입력 판정을 QA(`lane_stats[].inputBudget`)에 남긴다. 본문 없음."""
    if resp is not None:
        info = {
            "model": str(getattr(resp, "model", "") or ""),
            "inputTokens": int(getattr(resp, "input_estimate_tokens", 0) or 0),
            "inputLimit": int(getattr(resp, "input_limit_tokens", 0) or 0),
            "method": str(getattr(resp, "input_estimate_method", "") or ""),
            "replans": int(replans),
        }
    else:
        info = {
            "model": str(getattr(exc, "model", "") or ""),
            "inputTokens": int(getattr(exc, "input_tokens", 0) or 0),
            "inputLimit": int(getattr(exc, "limit", 0) or 0),
            "method": str(getattr(exc, "method", "") or ""),
            "replans": int(replans),
            "error": InputBudgetExceeded.code,
        }
    if fit is not None:
        info.update(fit.stats())
    evidence_lanes.annotate_last(evidence_lanes.PATH_SUMMARIZE, {"inputBudget": info})


def _blocks_from_hits(hits: list[SearchHit], ctx) -> tuple[list, list, list, int]:
    """복원된 근거 줄을 채널별 블록으로 묶는다.

    `summarize()` 의 기간 스캔과 **같은 모양**을 만든다. 모양이 다르면 후속 질문만
    다른 프롬프트를 받게 되고, 그 차이는 답변 품질 차이로 나타나면서 원인을
    찾기 어렵다.
    """
    grouped: dict[tuple[str, str, str], list[SearchHit]] = {}
    for hit in hits:
        source_key = str(hit.doc.path) if is_attachment_doc(hit.doc) else ""
        grouped.setdefault((hit.doc.workspace, hit.doc.channel, source_key), []).append(hit)
    blocks: list[str] = []
    citations: list[str] = []
    parts: list[tuple[str, list[str], list[SearchHit]]] = []
    total = 0
    for (workspace, channel, _source_key), group in grouped.items():
        group = sorted(group, key=lambda h: (h.line.ts or "", h.line.lineno))
        ws_tag = "" if workspace == ctx.workspace else f"[{workspace}] "
        # 출처에서는 **조직 이름이 앞자리**라, 워크스페이스는 뒤로 민다(원칙 4).
        ws_suffix = "" if workspace == ctx.workspace else f" ({workspace})"
        body = "\n".join(f"[{h.line.ts}] {h.line.speaker}: {h.line.text}" for h in group)
        block = f"### {ws_tag}채널 {channel}\n{body}"
        blocks.append(block)
        total += len(group)
        doc_citations: list[str] = []
        seen: set[tuple[str, str]] = set()
        for hit in group:
            if getattr(hit, "is_live", False):
                # 실시간 대화의 출처는 Slack 메시지 링크다(원칙 2). 아카이브 파일 이름으로
                # 붙이면 그 파일에 없는 내용이 된다.
                cited = hit.citation(with_workspace=workspace != ctx.workspace)
                if ("live", cited) not in seen:
                    seen.add(("live", cited))
                    doc_citations.append(cited)
                continue
            if getattr(hit, "revision_id", ""):
                # PDF 쪽 전사(B-80) — 출처는 원본 PDF 의 **그 쪽**이고 파생 표시가 붙는다.
                # 파일 단위로 묶으면 다른 쪽이 한 출처로 뭉개진다.
                cited = hit.citation(with_workspace=workspace != ctx.workspace)
                if ("vision", cited) not in seen:
                    seen.add(("vision", cited))
                    doc_citations.append(cited)
                continue
            source = hit.line.source_path or hit.doc.path
            date = (hit.line.ts or "").split()[0] if hit.line.ts else ""
            key = (str(source), date)
            if key in seen:
                continue
            seen.add(key)
            doc_citations.append(f"{source_label(channel)}{ws_suffix}, 📄{source.name}({date})")
        citations.extend(doc_citations)
        parts.append((block, doc_citations, group))
    return blocks, citations, parts, total


def _part_kind(hits) -> str:
    """요약 근거 블록 하나의 lane — 줄이 모두 첨부 본문이면 `attachment`, 아니면 `chat`."""
    rows = list(hits or ())
    if rows and all(evidence_lanes.hit_kind(h) == "attachment" for h in rows):
        return "attachment"
    return "chat"


def _note_summary_lanes(stats: dict, groups, *, omitted_kinds, ms: int) -> None:
    """기간 요약의 lane 숫자를 QA 기록에 남긴다(본문 없음). 모델에 간 블록의 줄만 센다."""
    sent = [h for group in groups for h in group]
    attachment = sum(1 for h in sent if evidence_lanes.hit_kind(h) == "attachment")
    out = dict(stats)
    out.update(
        {
            "attachmentSelected": attachment,
            "chatSelected": len(sent) - attachment,
            "inputAttachmentLines": attachment,
            "inputChatLines": len(sent) - attachment,
            "attachmentBlocksOmitted": sum(1 for k in omitted_kinds if k == "attachment"),
            "chatBlocksOmitted": sum(1 for k in omitted_kinds if k != "attachment"),
            "laneMs": int(ms),
        }
    )
    evidence_lanes.note_lanes(out)


def _question_retry_query(question: str, terms) -> str:
    """분류기 핵심어로 0건일 때 **질문 원문의 낱말**로 다시 찾을 검색어. 없으면 빈 문자열.

    핵심어는 분류기가 고른 몇 낱말이라 문서 표현과 어긋나면 그대로 0건이다
    (「미수금」 으로 뽑았는데 문서는 「미회수 금액」). 질문에는 사람이 실제로 쓴 낱말이
    더 있다. 요청 표현(「알려줘」)과 지칭어(「방금」)는 뺀다 — 넣으면 아무 줄이나 맞는다.

    핵심어에 이미 있던 낱말만 남으면 다시 찾을 이유가 없어 빈 문자열을 돌려준다.
    **동의어를 만들지 않는다** — 사람이 쓴 낱말만 쓴다(`intent.DOCUMENT_SYNONYMS` 주석).
    """
    from . import search_index
    from .intent import REFERENCE_STOPWORDS, STOPWORDS, TOKEN_RE

    words = [
        word
        for word in TOKEN_RE.findall(question or "")
        if word not in STOPWORDS and word not in REFERENCE_STOPWORDS
    ]
    tried = set(search_index.tokens_of(" ".join(terms or [])))
    fresh = set(search_index.tokens_of(" ".join(words))) - tried
    return " ".join(words) if fresh else ""


def expand_source_terms(query: str, *, question: str = "") -> str:
    """Add only reviewed, source-domain wording needed to find the same fact.

    Examples: "새로 개설" -> ``착공예정``, "못 받은 돈" -> ``미수금``.
    Keep the original wording and add bounded retrieval hints without changing
    the requested scope, factual values or the original user question.
    """
    from .content_retrieval import expand_query

    return expand_query(query, question=question)


class AnswerEngine:
    def __init__(
        self,
        store: ArchiveStore,
        router: Router,
        *,
        sensitivity: Sensitivity = Sensitivity.CONFIDENTIAL,
        max_hits: int = 20,
        max_lines_per_channel: int = 60,
        specialist=None,
        allow_master_business_answers=False,
        prompts: AnswerPrompts | None = None,
        max_output_tokens: int | None = None,
        workspace_labels: Mapping[str, str] | None = None,
        response_cache_namespace: str = "tybot",
        exhaustive_search: bool = False,
        per_document_hits: int = 0,
        exhaustive_max_lines: int = 0,
        focus_terms: bool = False,
        planner_model: str = "",
        summary_engine: str = "specialist",
        summary_model: str = "",
        live_reader=None,
        semantic_reader=None,
        digest_reader=None,
        business_code=None,
    ) -> None:
        self._store = store
        # 순위 요약(「top 10」)의 digest 항목 읽기 `(채널 쌍들, 시작일) -> [DigestItem] | None`.
        # 비우면 운영 DB(`ranked_summary.db_digest_items`) — DB 가 없으면 원문 보완만 한다.
        self._digest_reader = (
            digest_reader if digest_reader is not None else ranked_summary.db_digest_items
        )
        self._router = router
        if semantic_reader is None and isinstance(router, Router) and isinstance(store, ArchiveStore):
            from .semantic_retrieval import SemanticReader

            semantic_reader = SemanticReader(store, router)
        self._semantic_reader = semantic_reader
        # B-108 — `(ctx, limit) -> (채널 문서, 사람 발언 목록)`. 호출부가
        # `specialist_tools.live_channel_messages` 로 만든다(권한·봇 발언 제외는 거기서).
        self._live_reader = live_reader
        # 전문가 훅. `(question, ctx, evidence) -> SpecialistAnswer | None`.
        #
        # **엔진은 전문가를 모른다.** 라우팅·DB·계약은 호출부(`slack/pilot.py`)가
        # 넣어 준다. 그래야 엔진 테스트가 DB 없이 돌고, 전문가가 없는 설치에서도
        # 이 파일이 그대로 쓰인다.
        self._specialist = specialist
        # B-114 승인된 업무 코드 호출기 `(question, ctx) -> business_code.BusinessCall`.
        # 개발자 코드는 이 프로세스에서 돌지 않는다 — 호출기가 격리 컨테이너를 부른다.
        self._business_code = business_code
        self._prompts = prompts or AnswerPrompts()
        self._workspace_labels = dict(workspace_labels or {})
        self._response_cache_namespace = str(response_cache_namespace or "").strip()
        if isinstance(max_output_tokens, bool) or (
            max_output_tokens is not None and not isinstance(max_output_tokens, int)
        ):
            raise TypeError("max_output_tokens must be an integer")
        if max_output_tokens is not None and max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be positive")
        self._max_output_tokens = max_output_tokens
        self._master_answer_policy = allow_master_business_answers
        if specialist is None and allow_master_business_answers is True:
            # 비교 측정과 구형 단위 테스트에서만 명시적으로 여는 호환 경로다.
            logger.warning(
                "전문 봇 계층 없이 마스터 업무 답변을 명시적으로 허용했습니다. "
                "운영 서비스에서는 사용하면 안 됩니다."
            )
        self._sensitivity = sensitivity
        self._max_hits = max_hits
        self._max_lines_per_channel = max_lines_per_channel
        # 전수 탐색(색인 후보 창을 거치지 않고 보이는 문서 전부를 점수 매김)과 문서당
        # 근거 줄 상한. VIPBot 이 켠다 — 근거 채널이 관리자가 고른 집합이라 훑을 범위가
        # 정해져 있고, 「근거 없음」 이 가장 비싼 실패다.
        self._exhaustive_search = bool(exhaustive_search)
        self._per_document_hits = max(0, int(per_document_hits))
        # 0 이면 끔. 0 보다 크면 보이는 채널 줄 수가 그 이하일 때만 전수 탐색(B-93).
        self._exhaustive_max_lines = max(0, int(exhaustive_max_lines))
        # 요청 표현(정리해·표로·설명해주세요)을 검색어에서 뺀다. 전수 탐색을 켜면 함께 켠다.
        self._focus_terms = bool(focus_terms) or self._exhaustive_search
        # 판단(분해) 모델. 비우면 intent.CLASSIFIER_MODEL(B-96).
        self._planner_model = str(planner_model or "")
        # 요약을 누가 쓰나(B-106). `specialist` 는 전문 봇(Hermes) 경유 — 현행.
        # `internal` 은 이 엔진 한 경로다. Hermes 를 부르지 않고, 실패해도 다른 경로로
        # 넘어가지 않는다. 값은 봇 profile(`tybot.bot_profile`)이 정한다.
        if summary_engine not in ("specialist", "internal"):
            raise ValueError(f"unknown summary_engine: {summary_engine}")
        self._summary_engine = summary_engine
        # 내부 요약 모델. 비우면 라우터 기본 모델.
        self._summary_model = str(summary_model or "")

    def _output_limit(self, default: int) -> int:
        configured = self._max_output_tokens
        if configured is None:
            return default
        return configured

    def _render_specialist_answer(
        self,
        text: str,
        question: str,
        *,
        model: str | None,
        source_model: str | None,
        source_cost_usd: float,
        cache_scope: str | None = None,
        user_memory_prompt: str = "",
    ) -> tuple[str, str | None, float, bool]:
        """Apply an optional runtime presentation contract to specialist text.

        Citations and evidence coordinates never enter this function and are
        therefore retained by the caller. A rendering failure keeps the exact
        specialist response instead of dropping an otherwise grounded answer.
        """
        prompt = self._prompts.specialist
        original = str(text or "")
        if not prompt:
            return original, source_model, source_cost_usd, False
        if user_memory_prompt.strip():
            prompt = f"{prompt}\n\n{user_memory_prompt.strip()}"
        fallback = _specialist_safe_fallback(original)
        try:
            response = self._router.complete(
                [
                    Message("system", prompt),
                    Message(
                        "user",
                        "<question>\n"
                        f"{question}\n"
                        "</question>\n\n"
                        "<specialist_answer>\n"
                        f"{original}\n"
                        "</specialist_answer>",
                    ),
                ],
                model=model,
                sensitivity=self._sensitivity,
                max_tokens=self._output_limit(1800),
                cache_scope=cache_scope,
            )
        except Exception as exc:  # noqa: BLE001 - grounded original is the fallback
            logger.warning("specialist answer rendering failed: %s", type(exc).__name__)
            return fallback, source_model, source_cost_usd, False
        rendered = str(response.text or "").strip()
        if not rendered:
            logger.warning("specialist answer rendering returned empty text")
            return fallback, source_model, source_cost_usd, False
        if not _specialist_render_is_safe(original, rendered):
            logger.warning("specialist answer rendering changed protected facts")
            return fallback, source_model, source_cost_usd, False
        return (
            rendered,
            response.model,
            source_cost_usd + response.cost_usd,
            True,
        )

    def _master_answers_allowed(self, ctx: RequestContext) -> bool:
        policy = self._master_answer_policy
        if callable(policy):
            try:
                return bool(policy(ctx))
            except Exception as exc:  # noqa: BLE001 - rollout errors fail closed
                logger.warning("마스터 답변 rollout 판정 실패: %s", exc)
                return False
        return bool(policy)

    def _may_fall_back_to_master(self, ctx: RequestContext, outcome) -> bool:
        """Permit a grounded master answer only for non-operational outcomes."""
        if not self._master_answers_allowed(ctx):
            return False
        code = str(getattr(outcome, "error_code", "") or "")
        return code in {"evidence_insufficient", "no-specialist-registered"} or code.startswith(
            "no-specialist-for:"
        )

    @classmethod
    def from_env(cls, archive_dir: str | Path, **kw) -> AnswerEngine:
        import os

        from .config import cost_state_path
        from .gateway.budget import WorkspaceLimits

        router = Router.from_default_registry(
            daily_limit_usd=float(os.getenv("DAILY_COST_LIMIT_USD", "50")),
            default_model=os.getenv("DEFAULT_MODEL", "claude-sonnet-5"),
            cost_state_path=cost_state_path(),
            workspace_limits=WorkspaceLimits(),
        )
        return cls(ArchiveStore(archive_dir), router, **kw)

    def model_info(self) -> str:
        return self._router.default_model

    def spent_today(self) -> float:
        return self._router.spent_today

    def spent_today_for(self, workspace: str) -> float:
        return self._router.spent_today_for(workspace)

    def limit_for(self, workspace: str) -> float | None:
        return self._router.limit_for(workspace)

    def _document_set_blocks(self, visible_docs, ctx, *, cutoff: str, terms, wanted: list[str]):
        """문서 집합 요약의 근거 블록. 보고서마다 몫을 나눠 준다(설계 §11).

        채널당 최근 N줄과 다른 점은 하나다 — **자르는 단위가 문서**다. 첨부 하나가
        수백 줄이면 채널 예산을 통째로 먹어서 나머지 보고서가 통째로 밀려난다.

        후보는 **파일명**으로 고른다. 파일명에 `주간보고` 가 있고 본문에 그 문구가
        없는 보고서를 놓치지 않으려면 그래야 한다(§2.6). 다만 파일명은 후보 선정까지만
        쓴다 — 내용은 추출된 줄에서만 나온다.
        """
        pairs = []
        for doc in visible_docs:
            lines = [
                ln
                for ln in doc.raw_lines
                if TS_RE.match(ln.ts) and (not cutoff or ln.ts[:10] >= cutoff)
            ]
            if lines:
                pairs.append((doc, lines))

        documents = document_evidence.group_documents(pairs)
        # 이름이 맞는 첨부만 남긴다. 일반 대화는 이 질문의 후보가 아니다 —
        # 「주간 보고를 종합해줘」 에 잡담을 섞으면 문서 종합이 아니게 된다.
        matched = [d for d in documents if d.is_attachment and any(w in d.title for w in wanted)]
        if not matched:
            # 파일명으로 못 찾으면 본문에서 찾은 것으로 되돌아간다. 여기서 포기하면
            # 「파일명이 다른 보고서」 가 통째로 사라진다.
            matched = [d for d in documents if d.is_attachment]

        got = document_evidence.allocate(matched, list(terms or []))

        blocks: list[str] = []
        citations: list[str] = []
        parts: list[tuple[str, list[str], list[SearchHit]]] = []
        hits: list[SearchHit] = []
        total = 0
        by_key = {f"{d.workspace}/{d.channel}": d for d, _ in got.selected}
        del by_key  # 키는 문서별이라 채널 사전은 쓰지 않는다. 의도를 남겨 둔다.

        doc_by_key = {}
        for doc, lines in pairs:
            for item in document_evidence.group_documents([(doc, lines)]):
                doc_by_key[item.key] = doc

        for item, picked in got.selected:
            if not picked:
                continue
            source_doc = doc_by_key.get(item.key)
            ws_tag = "" if item.workspace == ctx.workspace else f"[{item.workspace}] "
            body = "\n".join(f"[{ln.ts}] {ln.speaker}: {ln.text}" for ln in picked)
            # 채널이 아니라 **문서**가 블록의 제목이다. 그래야 모델이 보고서별로
            # 읽고, 답변에서도 보고서를 구별해 쓴다.
            block = f"### {ws_tag}{item.title} (채널 {item.channel})\n{body}"
            blocks.append(block)
            total += len(picked)

            doc_citations: list[str] = []
            seen: set[tuple[str, str]] = set()
            for line in picked:
                source = line.source_path or (source_doc.path if source_doc else None)
                if source is None:
                    continue
                date = (line.ts or "").split()[0] if line.ts else ""
                key = (str(source), date)
                if key in seen:
                    continue
                seen.add(key)
                doc_citations.append(f"{ws_tag}{item.channel}, 📄{item.title}({date})")
                if source_doc is not None:
                    hits.append(SearchHit(doc=source_doc, line=line, score=1))
            citations.extend(doc_citations)
            parts.append((block, doc_citations, list(hits[-len(picked) :])))

        return blocks, citations, parts, hits, total, document_evidence.coverage_block(got)

    def _ask_specialist(self, task, question: str, ctx, evidence: str, *, visual=()):
        """전문 봇에게 한 번 맡긴다. 훅이 없으면 `None`.

        **훅이 있으면 반드시 결말이 나온다.** 성공이 아니면 실패지, 마스터가
        답할 신호가 아니다 — 그 구분이 없어서 모든 고장이 정상 답으로 보였다.
        """
        if self._specialist is None:
            return None
        try:
            target = task if task is not None else question
            if visual:
                raw = self._specialist(target, ctx, evidence, visual=tuple(visual))
            else:
                raw = self._specialist(target, ctx, evidence)
        except Exception as exc:  # noqa: BLE001 - 훅 장애도 결말이다
            logger.warning("전문 봇 훅 실패: %s", exc)
            return _Outcome("unavailable", error_code="hook-error")
        return _Outcome.read(raw)

    def read_live(self, ctx):
        """이 채널의 최근 사람 발언 `(채널 문서, 목록)`. 못 읽으면 `None`.

        **실시간 조회의 단일 입구다.** 근거 후보(`_with_live`)·요약(`_summary_live`)·채널 root
        질문의 분해기 문맥(`WorkspaceBot`)이 모두 여기를 지난다 — 권한·봇 발언 제외는
        `live_reader`(→ `specialist_tools.live_channel_messages`)가 하고, 한 요청 안에서는
        처음 읽은 결과(실패 포함)를 다시 쓴다. Slack 을 같은 요청에서 두 번 부르지 않는다.
        DM 질문·실시간이 꺼진 봇(`live_reader` 없음)은 읽지 않는다.
        """
        if self._live_reader is None or not getattr(ctx, "in_channel", False):
            return None
        memo = _live_memo.get()
        key = _live_memo_key(self._live_reader, ctx, LIVE_FETCH_LIMIT)
        if memo is not None and key in memo:
            return memo[key]
        try:
            got = self._live_reader(ctx, LIVE_FETCH_LIMIT)
            doc, messages = got
            result = (doc, list(messages or ()))
        except Exception:
            logger.warning(
                "실시간 조회 실패 ws=%s", getattr(ctx, "workspace", ""), exc_info=True
            )
            result = None
        if memo is not None:
            memo[key] = result
        return result

    def _with_live(self, query: str, hits: list, ctx, *, facts_only: bool = False) -> list:
        """채널 질문이면 아직 아카이브에 없는 그 채널 대화를 근거 후보로 더한다(B-108).

        아카이브 근거가 먼저고 실시간은 뒤에 붙는다. 실패하면 아카이브만으로 답한다 —
        실시간 조회 장애가 답변 장애가 되면 안 된다. DM 질문에는 붙이지 않는다(채널이 없다).
        """
        if self._live_reader is None or not getattr(ctx, "in_channel", False):
            return hits
        started = time.perf_counter()
        got = self.read_live(ctx)
        if got is None:
            return hits
        doc, messages = got
        live = _live_candidates(doc, messages, query)
        if facts_only:
            # 파일·수치 질문에서 질문·요청 기록(같은 질문의 메아리·봇을 부른 요청)은 사실이
            # 아니다 — 재검색 대상·문맥 복원용일 뿐 근거 자리에 세우지 않는다(B-113).
            live = [
                h for h in live
                if not is_request_record(h.line.text) and not is_question_echo(query, h.line.text)
            ]
        _note_live(
            "question",
            read=len(messages or ()),
            eligible=len(_live_pool(doc, messages)),
            hits=live,
            started=started,
        )
        if live:
            logger.info("실시간 후보 ws=%s ch=%s n=%d", ctx.workspace, ctx.channel_id, len(live))
        return [*hits, *live]

    def _summary_live(self, ctx, *, cutoff: str, terms, workspace_filter) -> list:
        """채널에서 「요약해줘」 면 아직 아카이브에 없는 그 채널 대화를 기간 안에서 더한다(B-108).

        `_with_live` 와 같은 관문(`live_reader` → `specialist_tools.live_channel_messages`)을
        지난다 — 요청자가 볼 수 없는 채널은 가져오지 않는다. 워크스페이스 필터가 이 채널을
        뺐으면 더하지 않는다. 실패해도 아카이브만으로 요약한다.
        """
        if self._live_reader is None or not getattr(ctx, "in_channel", False):
            return []
        if workspace_filter and ctx.workspace not in workspace_filter:
            return []
        started = time.perf_counter()
        got = self.read_live(ctx)
        if got is None:
            return []
        doc, messages = got
        live = _live_period_hits(doc, messages, cutoff=cutoff, terms=terms)
        _note_live(
            "summary",
            read=len(messages or ()),
            eligible=len(_live_pool(doc, messages)),
            hits=live,
            started=started,
        )
        if live:
            logger.info("요약 실시간 ws=%s ch=%s n=%d", ctx.workspace, ctx.channel_id, len(live))
        return live

    def _specialist_no_hits(self, outcome, q: str, ctx, *, terms=None, task=None) -> Answer:
        """마스터도 전문 봇도 근거를 못 찾았다.

        **「자료가 없다」 고 단정하지 않는다.** 검색 예산을 다 썼을 수도, 낱말이
        어긋났을 수도 있다. 어디까지 찾아봤는지 밝혀야 사람이 이어서 찾는다.
        """
        if outcome.status == "clarify":
            return self._unavailable(outcome, terms=terms, task=task)
        if outcome.status == "evidence_insufficient":
            return Answer(
                f"「{q}」에 답할 권한 범위의 근거를 확보하지 못했습니다. "
                "자료가 없다고 단정하지 않습니다.",
                [],
                None,
                0.0,
                0,
                "evidence_insufficient",
                terms=list(terms or []),
                specialist_error_code="evidence_insufficient",
                attempted_specialists=list(getattr(outcome, "attempted", ()) or ()),
                required_capability=str(getattr(task, "required_capability", "") or ""),
            )
        if outcome.error_code in ("search-budget-exhausted",):
            coverage_note = str(getattr(outcome, "coverage_note", "") or "")
            return Answer(
                f"「{q}」 를 찾다가 한 요청에서 확인할 수 있는 자료 범위 상한에 닿았습니다. "
                "비용이나 토큰이 부족한 것은 아니며, 자료가 없다는 뜻도 아닙니다. "
                "채널이나 기간을 좁혀 다시 물어보면 이어서 확인할 수 있습니다."
                + (f"\n{coverage_note}" if coverage_note else ""),
                [],
                None,
                0.0,
                0,
                "search_budget",
                terms=list(terms or []),
                specialist_error_code="search-budget-exhausted",
                attempted_specialists=list(getattr(outcome, "attempted", ()) or ()),
                required_capability=str(getattr(task, "required_capability", "") or ""),
            )
        if outcome.status in ("unavailable", "no_capability", "registry_error"):
            return self._unavailable(outcome, terms=terms, task=task)
        titles = self._store.titles(ctx)
        if not titles:
            return self._no_evidence(ctx, terms=terms, had_documents=False)
        if getattr(ctx, "in_channel", False):
            return self._no_evidence(ctx, terms=terms, had_documents=True)
        return Answer(
            f"「{q}」 에 해당하는 원문을 찾지 못했습니다. 검색과 문서 읽기를 모두 "
            f"거쳤고, 추측으로 답하지 않습니다.\n\n{SCOPE_ASK}",
            [],
            None,
            0.0,
            0,
            "no_hits",
            terms=list(terms or []),
        )

    def _unavailable(
        self, outcome, *, hits=0, terms=None, stage="전문 봇 호출", task=None
    ) -> Answer:
        """전문 봇이 못 답했다. **마스터가 대신 쓰지 않는다.**"""
        trace = {
            "specialist_error_code": outcome.error_code,
            "attempted_specialists": list(getattr(outcome, "attempted", ()) or ()),
            "required_capability": str(getattr(task, "required_capability", "") or ""),
        }
        if outcome.status == "clarify":
            return Answer(
                outcome.clarification
                or "어떤 자료를 기준으로 답해야 할지 확실하지 않습니다. 대상을 조금 더 알려주세요.",
                [],
                None,
                0.0,
                hits,
                "clarify",
                terms=list(terms or []),
                **trace,
            )
        if outcome.error_code == "search-budget-exhausted":
            coverage_note = str(getattr(outcome, "coverage_note", "") or "")
            return Answer(
                "한 요청에서 확인할 수 있는 자료 범위 상한에 닿아 답변 근거를 충분히 확인하지 못했습니다. "
                "비용이나 토큰이 부족한 것은 아니며, 자료가 없다는 뜻도 아닙니다. "
                "채널이나 기간을 좁혀 다시 물어보면 이어서 확인할 수 있습니다."
                + (f"\n{coverage_note}" if coverage_note else ""),
                [],
                None,
                0.0,
                hits,
                "search_budget",
                terms=list(terms or []),
                **trace,
            )
        logger.warning(
            "전문 봇 답변 불가 status=%s code=%s attempted=%s",
            outcome.status,
            outcome.error_code,
            trace["attempted_specialists"],
        )
        return Answer(
            unavailable_text(outcome, stage=stage),
            [],
            None,
            0.0,
            hits,
            "specialist_unavailable",
            terms=list(terms or []),
            **trace,
        )

    def _no_evidence(self, ctx, *, terms=None, had_documents: bool) -> Answer:
        """근거가 0건이다. **왜 0건인지를 구별해서** 말한다.

        `had_documents` 는 「이 범위에 읽을 문서가 있었나」 다. 문서가 있었는데
        걸린 줄이 없는 것(= 주제가 안 맞음)과 문서 자체가 없는 것(= 수집·권한)은
        사람이 할 일이 전혀 다른데, 전에는 둘 다 「봇을 초대하세요」 였다.

        채널 질문에서는 **「권한 부족」 이라고 말하지 않는다.** 이미 그 채널에서
        묻고 있고 ACL 은 그 채널을 열어 줬다 — 거기서 「초대하세요」 가 나가면
        사람은 이미 돼 있는 일을 하러 간다. 수집 장애도 그 문장에 덮인다.
        """
        in_channel = bool(getattr(ctx, "in_channel", False))
        terms = list(terms or [])
        if getattr(ctx, "permission_unverified", False):
            # 권한 조회가 실패해 범위를 모른다. **자료 문제로 말하지 않는다.**
            return Answer(
                PERMISSION_UNVERIFIED,
                [],
                None,
                0.0,
                0,
                "permission_unverified",
                terms=terms,
            )
        if not in_channel:
            if had_documents:
                return Answer(
                    "열람 권한 범위에서 해당 근거를 찾지 못했습니다. 추측으로 답하지 않습니다."
                    f"\n\n{SCOPE_ASK}",
                    [],
                    None,
                    0.0,
                    0,
                    "no_hits",
                    terms=terms,
                )
            return Answer(NO_ACCESS_TEXT, [], None, 0.0, 0, "no_access", terms=terms)
        if had_documents:
            return Answer(
                f"{CHANNEL_NO_EVIDENCE} 이 채널의 원문은 조회했고, 추측으로 답하지 않습니다."
                f"\n\n{SCOPE_ASK}\n{CHANNEL_SCOPE_HINT}",
                [],
                None,
                0.0,
                0,
                "no_hits",
                terms=terms,
            )
        return Answer(
            f"{CHANNEL_NO_EVIDENCE} 이 채널에는 아직 아카이브된 원문이 없습니다 — "
            "권한 문제가 아닐 수 있습니다. `수집상태` 로 수집 여부를 확인해 주세요.",
            [],
            None,
            0.0,
            0,
            "channel_no_archive",
            terms=terms,
        )

    def summarize(
        self,
        ctx: RequestContext,
        *,
        days: int = 7,
        model: str | None = None,
        workspace_filter: frozenset[str] | None = None,
        question: str | None = None,
        terms: list[str] | None = None,
        evidence_hits: list[SearchHit] | None = None,
        task=None,
        document_query: list[str] | None = None,
        all_time: bool = False,
        file_cue=None,
    ) -> Answer:
        """기간 요약 — 권한 내 전 채널의 최근 원문을 정리한다.

        `document_query` 가 있으면 **문서 집합 요약**이다. 채널당 최근 N줄이 아니라
        보고서마다 근거 몫을 나눠 준다(설계 §11) — 첨부 하나가 수백 줄이면 채널 예산을
        통째로 먹어서 「11건을 종합해줘」 가 「한 건의 꼬리」 가 되기 때문이다.

        `all_time` 이면 기간을 자르지 않는다. 「여태까지」 를 7일로 줄이면 파일이
        아카이브에 있어도 후보에 못 들어온다(§9).

        검색이 아니라 기간 스캔이므로, 근거는 여전히 원문 라인 그대로만 넣는다.

        `evidence_hits` 를 주면 **그 범위를 벗어나 새로 검색하지 않는다.** 후속
        질문("방금 그 내용 다시 요약해줘")의 유효 범위는 「현재 권한 ∩ 현재 채널 ∩
        이전 답변의 원문 참조 ∩ 현재 주제」 의 교집합이고, 여기서 기간 스캔으로
        되돌아가면 그 교집합이 조용히 사라진다(설계 §10).
        """
        blocks: list[str] = []
        specialist_parts: list[tuple[str, list[str], list[SearchHit]]] = []
        summary_hits: list[SearchHit] = []
        citations: list[str] = []
        total = 0
        scoped = evidence_hits is not None
        # **「읽을 수 있는 문서가 있었나」 는 따로 든다.** `visible_docs` 는 아래에서
        # 문서 집합 요약이 소비하면서 비워진다 — 그걸 그대로 세면 문서가 1건 있고
        # 후보가 0건인 경우가 「이 채널에 아카이브된 원문이 없다」 로 뒤집힌다.
        #
        # 워크스페이스 필터 **이전** 값이다. 필터는 질문을 좁히는 것이지 접근
        # 경계가 아니라서, 필터가 다 걷어낸 것을 「권한 범위에 문서가 없다」 로
        # 말하면 사람은 있지도 않은 권한 문제를 찾으러 간다.
        had_documents = False
        if scoped:
            # 다시 연 원문 좌표도 lane 규칙(질문 첨부 우선·Vision 이 로컬 OCR 을 대신)을 지난다.
            summary_hits = self._arrange_reopened(
                question or "",
                _filter_scoped_hits(evidence_hits, ctx),
                terms=terms,
                path=evidence_lanes.PATH_SUMMARIZE,
            )
            blocks, citations, specialist_parts, total = _blocks_from_hits(summary_hits, ctx)
            visible_docs = []
        else:
            accessible = self._store.visible_docs(ctx)
            if ctx.preferred_workspaces:
                accessible.sort(key=lambda doc: doc.workspace not in ctx.preferred_workspaces)
            had_documents = bool(accessible)
            visible_docs = [
                doc
                for doc in accessible
                if not workspace_filter or doc.workspace in workspace_filter
            ]
        # 「여태까지」 는 자르지 않는다. 사용자가 요청한 범위와 실제 조회 범위가
        # 다른데 답변은 「자료가 없다」 로 나가면, 그 차이가 어디에도 안 보인다.
        # 날짜 경계는 사용자 시간(KST)이다 — 서버가 UTC 여도 「오늘」 은 KST 00:00 부터(B-113).
        cutoff = "" if all_time else kst.period_cutoff(days)
        wanted_docs = [d for d in (document_query or []) if d]
        coverage = ""
        # 「최근 N일 핵심 사안 top 10」 — 원문을 통째로 싣지 않고 digest 로 채널별 후보를 고른 뒤
        # 원문으로 다시 확인해 쓴다(2026-12-17 VIPBot 입력 초과). 공통 요약 경로에서만 탄다.
        ranked = (
            None if (scoped or wanted_docs or all_time) else ranked_summary.parse(question or "")
        )
        if (
            ranked is not None
            and visible_docs
            and days <= ranked_summary.MAX_DAYS
            and (
                self._summary_engine == "internal"
                or (self._specialist is None and self._master_answers_allowed(ctx))
            )
        ):
            return self._ranked_summary(
                ctx, ranked, visible_docs, days=days, cutoff=cutoff, model=model,
                question=question or "", task=task,
            )
        if wanted_docs and not scoped:
            blocks, citations, specialist_parts, summary_hits, total, coverage = (
                self._document_set_blocks(
                    visible_docs, ctx, cutoff=cutoff, terms=terms, wanted=wanted_docs
                )
            )
            visible_docs = []

        # 기간 스캔이 도는 요약만 숫자를 남긴다(B-93). 문서 집합 요약·좁혀 묻는 후속 질문은
        # 이 루프를 타지 않아(`visible_docs` 가 비어 있다) 남기지 않는다.
        scan_started = time.perf_counter()
        # B-111: 기간 요약의 lane — 채널 대화는 최근 꼬리, 첨부 문서는 질문 낱말이 맞은 구조
        # 구간 또는 첫머리(`evidence_lanes.attachment_window`). 숫자는 `lane_stats` 로 간다.
        lane_plan = evidence_lanes.plan_for(question or "", terms)
        lane_query = focus_query(" ".join([str(question or ""), *[str(t) for t in terms or ()]]))
        lane_counts: Counter = Counter()
        semantic_stats = {}
        scan_visible = scan_window = scan_used = scan_channels = scan_capped = 0
        scanned = bool(visible_docs)
        # 질문 단서로 정해진 파일(B-113)은 기간·주제어로 자르지 않는다 — 「2026년 11월 기준」
        # 보고서의 줄 시각은 업로드(변환) 시각이라 기준월과 다르다. 이미 보이는 문서만 대상이다.
        pinned: frozenset = frozenset()
        if question and visible_docs and not wanted_docs:
            pinned = self._file_cues(question, ctx).keys
        for doc in visible_docs:
            scan_visible += len(doc.raw_lines)
            if (
                pinned
                and is_attachment_doc(doc)
                and doc.raw_lines
                and (str(doc.workspace or ""), str(doc.channel_id or ""), Path(doc.path).parent.name)
                in pinned
            ):
                recent = list(doc.raw_lines)
                lane_counts["cuePinnedDocs"] += 1
            else:
                recent = [
                    ln
                    for ln in doc.raw_lines
                    if TS_RE.match(ln.ts) and (not cutoff or ln.ts[:10] >= cutoff)
                ]
                recent = _match_terms(recent, terms)
            if not recent:
                continue
            scan_window += len(recent)
            scan_channels += 1
            if len(recent) > self._max_lines_per_channel:
                scan_capped += 1
            if is_attachment_doc(doc):
                lane_counts["attachmentCandidates"] += len(recent)
                recent, added, mode = evidence_lanes.attachment_window(
                    doc,
                    recent,
                    query=lane_query,
                    cap=self._max_lines_per_channel,
                    whole=lane_plan.whole,
                )
                lane_counts["tableExpandedLines"] += added
                lane_counts[f"attachmentWindow_{mode}"] += 1
            else:
                lane_counts["chatCandidates"] += len(recent)
                recent = recent[-self._max_lines_per_channel :]
            scan_used += len(recent)
            total += len(recent)
            recent_hits = [SearchHit(doc=doc, line=line, score=1) for line in recent]
            summary_hits.extend(recent_hits)
            body = "\n".join(f"[{ln.ts}] {ln.speaker}: {ln.text}" for ln in recent)
            # 다른 워크스페이스 자료임을 근거와 출처 양쪽에 밝힌다.
            ws_tag = "" if doc.workspace == ctx.workspace else f"[{doc.workspace}] "
            ws_suffix = "" if doc.workspace == ctx.workspace else f" ({doc.workspace})"
            block = f"### {ws_tag}채널 {doc.channel}\n{body}"
            blocks.append(block)

            doc_citations: list[str] = []
            seen_sources: set[tuple[str, str]] = set()
            for line in recent:
                source = line.source_path or doc.path
                date = line.ts.split()[0]
                source_key = (str(source), date)
                if source_key in seen_sources:
                    continue
                seen_sources.add(source_key)
                doc_citations.append(
                    f"{source_label(doc.channel)}{ws_suffix}, 📄{source.name}({date})"
                )
            citations.extend(doc_citations)
            specialist_parts.append((block, doc_citations, recent_hits))

        # lane 시간은 기간 스캔 시간과 같다(첨부 구간 고르기가 스캔 안에서 돈다). 시계를 따로
        # 읽지 않는다 — 스캔 ms 계약(`test_summary_stats`)이 시계 호출 두 번을 고정한다.
        lane_ms = 0
        if scanned:
            lane_ms = round((time.perf_counter() - scan_started) * 1000)
            note_summary_scan(
                visible_lines=scan_visible,
                window_lines=scan_window,
                used_lines=scan_used,
                channels=scan_channels,
                capped_channels=scan_capped,
                ms=lane_ms,
            )

        if not scoped:
            # PDF 쪽 전사(B-80)는 **명시적 문서 질의**일 때만 찾는다 — 주제어(`terms`)나
            # 문서 이름(`document_query`)이 있을 때. 기간 요약 전체에 전 쪽을 여는 길은
            # 두지 않는다. 찾는 폭은 `pdf_vision_guide.MAX_PAGES` 로 묶인다.
            latest_pdf_question = bool(re.search(r"가장\s*최근|최신", question or ""))
            vision_words = [*(terms or []), *wanted_docs]
            if not vision_words and latest_pdf_question and question:
                # 최신 자료를 묻는 구체적 질문이 문서 집합으로 분류되지 않아도
                # PDF 전사에는 질문 자체를 검색어로 준다. 일반 기간 요약은 제외한다.
                vision_words = [question]
            vision_hits = self._summary_vision_hits(
                vision_words,
                ctx,
                workspace_filter=workspace_filter,
                cutoff="" if latest_pdf_question else cutoff,
            )
            if vision_hits:
                v_blocks, v_citations, v_parts, v_total = _blocks_from_hits(vision_hits, ctx)
                blocks.extend(v_blocks)
                citations.extend(v_citations)
                specialist_parts.extend(v_parts)
                summary_hits.extend(vision_hits)
                total += v_total
            # A topical period summary may use semantic coordinates too. A plain
            # period scan, a scoped follow-up, and an explicit document set must
            # never grow a new search scope here.
            if terms and not wanted_docs:
                semantic_hits, semantic_stats = self._semantic_candidates(
                    question or " ".join(terms), ctx
                )
                seen = {evidence_lanes.hit_key(hit) for hit in summary_hits}
                semantic_hits = [
                    hit for hit in semantic_hits
                    if evidence_lanes.hit_key(hit) not in seen
                    and (not workspace_filter or hit.doc.workspace in workspace_filter)
                    and (not cutoff or (hit.line.ts or "")[:10] >= cutoff)
                ]
                semantic_hits = self._arrange_reopened(
                    question or "", semantic_hits, path=evidence_lanes.PATH_SUMMARIZE
                )
                s_blocks, s_citations, s_parts, s_total = _blocks_from_hits(semantic_hits, ctx)
                blocks.extend(s_blocks)
                citations.extend(s_citations)
                specialist_parts.extend(s_parts)
                summary_hits.extend(semantic_hits)
                total += s_total
            live_hits = self._summary_live(
                ctx, cutoff=cutoff, terms=terms, workspace_filter=workspace_filter
            )
            if live_hits:
                l_blocks, l_citations, l_parts, l_total = _blocks_from_hits(live_hits, ctx)
                l_blocks = [b.replace("\n", f" {LIVE_MARK}\n", 1) for b in l_blocks]
                l_parts = [(b, c, h) for b, (_, c, h) in zip(l_blocks, l_parts, strict=True)]
                # 지금 이 채널에서 오간 이야기라 앞에 둔다. 작게 묶여 있어(상한
                # `LIVE_SUMMARY_MAX`) 전문 봇 근거 한도를 혼자 먹지 않는다.
                blocks[:0] = l_blocks
                citations[:0] = l_citations
                specialist_parts[:0] = l_parts
                summary_hits.extend(live_hits)
                total += l_total

        if not blocks and scoped:
            # 좁혀 물었는데 근거가 안 남았다. **채널 목록으로 넓히지 않는다** —
            # 넓히면 사용자는 자기 질문의 답이 아닌 것을 답으로 받는다(설계 §13).
            return Answer(
                "이전 답변이 근거로 쓴 원문을 현재 권한으로 다시 확인하지 못했습니다. "
                "추측으로 답하지 않습니다.",
                [],
                None,
                0.0,
                0,
                "no_hits",
                context_resolution="scoped_empty",
                required_capability=str(getattr(task, "required_capability", "") or ""),
            )
        if not blocks:
            titles = [doc.channel for doc in visible_docs]
            if not titles or getattr(ctx, "in_channel", False):
                # **문서 후보 0건과 접근 가능 문서 0건을 가른다.** 채널 질문이면
                # 「초대하세요」 로 닫지 않는다 — 이미 그 채널에서 묻고 있다.
                return self._no_evidence(ctx, terms=terms, had_documents=had_documents)
            hint = ""
            if ctx.readable_workspaces:
                names = ", ".join(sorted(ctx.readable_workspaces))
                hint = (
                    f"\n\n참고: 다른 워크스페이스({names}) 자료는 상위(root) 워크스페이스로서 "
                    "전량 조회됩니다."
                    if ctx.is_root
                    else f"\n\n참고: 다른 워크스페이스({names}) 자료는 그쪽에서 "
                    "`share_with` 로 넘긴 문서만 조회됩니다."
                )
            return Answer(
                f"최근 {days}일 원문이 없습니다. 아카이브된 문서: " + ", ".join(titles[:20]) + hint,
                [],
                None,
                0.0,
                0,
                "no_hits",
            )

        # lane 순서: 파일·표·보고서 질문이면 첨부 블록이 먼저다. 그 밖에는 예전 순서(채널 대화 →
        # 첨부)를 지킨다. 블록 안의 줄은 바꾸지 않는다.
        part_kinds = [_part_kind(hits) for _block, _cites, hits in specialist_parts]
        if lane_plan.priority == evidence_lanes.PRIORITY_ATTACHMENT and len(blocks) == len(
            specialist_parts
        ):
            order = sorted(range(len(blocks)), key=lambda i: part_kinds[i] != "attachment")
            blocks = [blocks[i] for i in order]
            specialist_parts = [specialist_parts[i] for i in order]
            part_kinds = [part_kinds[i] for i in order]
        lane_stats = {
            **semantic_stats,
            "path": evidence_lanes.PATH_SUMMARIZE,
            "reopen": int(scoped),
            "priority": lane_plan.priority,
            "attachmentCandidates": int(lane_counts["attachmentCandidates"]),
            "chatCandidates": int(lane_counts["chatCandidates"]),
            "tableExpandedLines": int(lane_counts["tableExpandedLines"]),
            "attachmentWindowMatch": int(lane_counts["attachmentWindow_match"]),
            "attachmentWindowHead": int(lane_counts["attachmentWindow_head"]),
            "cuePinnedDocs": int(lane_counts["cuePinnedDocs"]),
            "attachmentBlocks": part_kinds.count("attachment"),
            "chatBlocks": part_kinds.count("chat"),
        }
        if file_cue is not None:
            lane_stats[evidence_lanes.FILE_TRACE] = evidence_lanes.file_trace(
                file_cue.considered,
                (file_id for hit in summary_hits if (file_id := _attachment_file_id(hit))),
                file_cue.excluded.items(),
                _unverified_recoveries(summary_hits),
            )

        # 원본 바이트는 외부 LLM에 보내지 않는다. 수집 단계에서 자동 변환하고 PII
        # 검사를 통과한 텍스트만 근거가 된다.
        withheld, attachment_notes = _withheld_attachments(self._store.root, summary_hits)
        citations.extend(_attachment_source_links(summary_hits))

        # **요약도 전문가에게 먼저 묻는다.** Hermes 의 본업이 회의록·업무 진행 요약인데
        # 이 경로에만 훅이 없어서, 등록해도 전문가가 요약 질문을 받지 못했다
        # (2026-09-07 실제 발생). 근거는 아래 blocks 뿐이고 출처는 우리가 붙인다.
        if self._specialist is not None and self._summary_engine == "specialist":
            from .specialist_adapters import MAX_EVIDENCE_CHARS

            selected_blocks: list[str] = []
            selected_citations: list[str] = []
            selected_hits: list[SearchHit] = []
            selected_lines = 0
            used_chars = 0
            # 한도를 넘어 못 보낸 것을 **센다.** 조용히 끊으면 일부만 본 종합이
            # 전부를 본 종합처럼 나간다(설계 §12).
            #
            # 고르는 규칙은 lane 별 몫이다(`evidence_lanes.budget_blocks`, B-111) — 예전에는 채널
            # 대화 블록이 앞에 있어 한도에 닿으면 첨부 블록이 늘 먼저 빠졌다.
            picked, dropped_parts = evidence_lanes.budget_blocks(
                specialist_parts,
                part_kinds,
                budget=MAX_EVIDENCE_CHARS,
                priority=lane_plan.priority,
            )
            omitted: list[str] = [_block_title(specialist_parts[i][0]) for i in dropped_parts]
            for index in picked:
                block, block_citations, block_hits = specialist_parts[index]
                selected_blocks.append(block)
                selected_citations.extend(block_citations)
                selected_hits.extend(block_hits)
                selected_lines += len(block_hits)
                used_chars += (2 if used_chars else 0) + len(block)
            selected_citations.extend(_attachment_source_links(selected_hits))
            _note_summary_lanes(
                lane_stats,
                [specialist_parts[i][2] for i in picked],
                omitted_kinds=[part_kinds[i] for i in dropped_parts],
                ms=lane_ms,
            )
            specialist_coverage = _with_omitted(coverage, omitted)

            # The adapter's final size guard must not silently cut a channel in half.
            # A tools specialist can retrieve further evidence within its budget.
            specialist_evidence = "\n\n".join(selected_blocks)
            note_block = _attachment_note_block(attachment_notes)
            if note_block:
                specialist_evidence = f"{specialist_evidence}\n\n{note_block}"
            outcome = self._ask_specialist(
                task,
                question or f"최근 {days}일 진행 상황을 정리해 주세요.",
                ctx,
                specialist_evidence,
            )
            special = outcome.answer if outcome is not None and outcome.ok else None
            if special is not None and not _specialist_documents_ok(special, ctx, self._store):
                # 계약 위반이다. **마스터가 대신 쓰지 않는다** — 답은 남고 근거만
                # 빠지면 답변과 출처가 어긋난 채로 나간다(설계 §12).
                outcome = _Outcome("unavailable", error_code="acl-source-violation")
                special = None
            if special is not None:
                rendered, rendered_model, rendered_cost, _ = self._render_specialist_answer(
                    special.text,
                    question or f"최근 {days}일 진행 상황을 정리해 주세요.",
                    model=model,
                    source_model=special.model,
                    source_cost_usd=special.cost_usd,
                    cache_scope=_response_cache_scope(
                        ctx,
                        selected_hits,
                        self._store.root,
                        namespace=self._response_cache_namespace,
                    ),
                    user_memory_prompt=ctx.user_memory_prompt,
                )
                logger.info(
                    "summary ok(전문가) ws=%s specialist=%s model=%s docs=%d",
                    ctx.workspace,
                    special.specialist,
                    special.model,
                    len(blocks),
                )
                return Answer(
                    _with_coverage(rendered, specialist_coverage),
                    selected_citations,
                    rendered_model,
                    rendered_cost,
                    selected_lines,
                    "answered",
                    withheld=withheld,
                    attachment_notes=attachment_notes,
                    specialist=special.specialist,
                    format_retry_count=int(getattr(special, "format_retry_count", 0) or 0),
                    guardrail_result=_guardrail_result(self._store.root, selected_hits),
                    required_capability=str(getattr(task, "required_capability", "") or ""),
                    attempted_specialists=list(outcome.attempted),
                    evidence_refs=_specialist_evidence_refs(
                        special, selected_hits, self._store.root
                    ),
                    attachment_refs=_attachment_refs(self._store.root, selected_hits),
                    subject_terms=list(terms or []),
                    context_resolution="transmitted_evidence",
                )
            # 전문 봇 계층이 있는데 못 답했다. 여기서 끝난다.
            if not self._may_fall_back_to_master(ctx, outcome):
                return self._unavailable(outcome, hits=total, terms=terms, task=task)

        # `internal` 은 이 경로가 **정해진 길**이라 rollout 관문을 보지 않는다(B-106).
        if self._summary_engine != "internal" and not self._master_answers_allowed(ctx):
            return self._unavailable(
                _Outcome("unavailable", error_code="specialist-layer-missing"),
                hits=total,
                terms=terms,
                task=task,
            )

        # 공통 요약 경로. `summary_engine=internal`(B-106) 이면 운영 봇의 길이고,
        # 아니면 전문 봇 계층이 없는 설치(단위 테스트)나 rollout 관문을 연 경우다.
        # **근거 예산**(2026-12-17 입력 초과). 모델 입력 한도와 운영 상한 중 작은 쪽 안으로,
        # 채널마다 고르게 줄인다 — 앞에서부터 자르면 뒤쪽 채널이 통째로 빠진다.
        system_text = _with_user_memory(self._prompts.summary, ctx)
        question_text = question or f"최근 {days}일 진행 상황을 정리해 주세요."
        fit = summary_budget.fit_parts(
            specialist_parts,
            part_kinds,
            self._summary_evidence_budget(model, system_text, question_text),
        )
        _note_summary_lanes(
            {**lane_stats, **fit.stats()},
            [hits for _block, _cites, hits in fit.parts],
            omitted_kinds=[],
            ms=lane_ms,
        )
        replans = 0
        while True:
            source_parts = list(fit.parts)
            source_blocks = [
                block.replace("\n", f" [SOURCE_{i}]\n", 1)
                for i, (block, _, _) in enumerate(source_parts, 1)
            ]
            summary_prompt = (
                "<원문>\n"
                + "\n\n".join(source_blocks)
                + f"\n</원문>\n\n질문: {question_text}"
                + "\n\n답변에 실제로 사용한 원문 블록마다 해당 문장 끝에 "
                "[[SOURCE_번호]]를 붙이세요. 사용하지 않은 블록은 표시하지 마세요. "
                "번호는 위 원문에 있는 것만 사용하세요."
            )
            summary_prompt = _with_table_directive(summary_prompt, question or "", task)
            messages = [
                Message("system", system_text),
                Message("user", summary_prompt),
            ]
            try:
                resp = self._router.complete(
                    messages,
                    model=model or self._summary_model or None,
                    sensitivity=self._sensitivity,
                    max_tokens=max(self._output_limit(2048), SUMMARY_OUTPUT_TOKENS),
                    cache_scope=_response_cache_scope(
                        ctx,
                        summary_hits,
                        self._store.root,
                        namespace=self._response_cache_namespace,
                    ),
                )
                break
            except InputBudgetExceeded as exc:
                # 같은 입력을 다시 보내지 않는다 — 예산을 절반으로 줄여 다시 고른다.
                smaller = fit.used // 2
                if replans >= SUMMARY_REPLANS_MAX or smaller < summary_budget.MIN_PART_BYTES:
                    _note_input_budget(exc=exc, replans=replans)
                    return _input_too_large(model, total)
                replans += 1
                logger.warning(
                    "summary 입력 한도 초과 ws=%s tokens=%d limit=%d — 예산 %d→%d 로 재계획",
                    ctx.workspace, exc.input_tokens, exc.limit, fit.used, smaller,
                )
                fit = summary_budget.fit_parts(specialist_parts, part_kinds, smaller)
            except (UnknownModel, ModelNotAllowed) as e:
                return Answer(f"모델 선택 오류: {e}", [], model, 0.0, total, "error")
            except CostLimitExceeded as e:
                return Answer(
                    f"오늘 LLM 사용 한도에 도달했습니다. ({e})", [], model, 0.0, total, "error"
                )
        _note_input_budget(resp=resp, replans=replans, fit=fit)
        coverage = summary_budget.with_line(coverage, summary_budget.coverage_line(fit))

        generation_cost = resp.cost_usd
        retried_summary = False
        if not resp.text.strip():
            # Retry once with the same authorized sources and a shorter output
            # target.  This changes the cache key and can recover a response
            # whose first output budget was consumed before visible text.
            logger.warning(
                "summary empty output ws=%s model=%s stop=%s lines=%d; retrying once",
                ctx.workspace, resp.model, resp.stop_reason, total,
            )
            retry_messages = [
                messages[0],
                Message(
                    "user",
                    summary_prompt + "\n\n답변 본문을 간결하게 작성하세요. 요청한 항목을 "
                    "원문에서 확인된 범위만큼 제시하고, 출처에 없는 내용은 추가하지 마세요.",
                ),
            ]
            try:
                resp = self._router.complete(
                    retry_messages,
                    model=model or self._summary_model or None,
                    sensitivity=self._sensitivity,
                    max_tokens=max(self._output_limit(2048), SUMMARY_OUTPUT_TOKENS),
                    cache_scope=_response_cache_scope(
                        ctx, summary_hits, self._store.root,
                        namespace=self._response_cache_namespace,
                    ),
                )
                generation_cost += resp.cost_usd
                retried_summary = True
            except (UnknownModel, ModelNotAllowed, CostLimitExceeded, InputBudgetExceeded) as exc:
                logger.warning("summary empty-output retry failed: %s", type(exc).__name__)
                return Answer(
                    "요약 모델이 본문을 생성하지 못했습니다. 범위를 좁혀 다시 요청해 주세요.",
                    [], model, generation_cost, total, "error",
                )
        if resp.text.strip() and resp.stop_reason == "max_tokens" and not retried_summary:
            # A nonempty response can still end mid-sentence. Give the model one
            # chance to fit the requested items into the available output budget.
            try:
                shorter = self._router.complete(
                    [
                        messages[0],
                        Message(
                            "user",
                            summary_prompt + "\n\n직전 응답이 길이 한도로 잘렸습니다. "
                            "요청한 항목을 빠짐없이 담되 각 항목을 두 문장 이내로 줄이고 "
                            "마지막 문장까지 완결하세요. 사용한 원문 ID도 표시하세요.",
                        ),
                    ],
                    model=model or self._summary_model or None,
                    sensitivity=self._sensitivity,
                    max_tokens=max(self._output_limit(2048), SUMMARY_OUTPUT_TOKENS),
                    cache_scope=_response_cache_scope(
                        ctx, summary_hits, self._store.root,
                        namespace=self._response_cache_namespace,
                    ),
                )
                generation_cost += shorter.cost_usd
                if shorter.text.strip():
                    resp = shorter
            except (UnknownModel, ModelNotAllowed, CostLimitExceeded, InputBudgetExceeded) as exc:
                logger.warning("summary truncated-output retry failed: %s", type(exc).__name__)
        logger.info(
            "summary ws=%s engine=%s days=%d channels=%d lines=%d model=%s cost=$%.4f",
            ctx.workspace,
            self._summary_engine,
            days,
            len(blocks),
            total,
            resp.model,
            generation_cost,
        )
        if not resp.text.strip():
            # A model can return zero visible text after consuming its output
            # budget.  This is an unsuccessful answer: sending citations alone
            # creates an apparently valid but empty Canvas.
            logger.warning(
                "summary empty output ws=%s model=%s stop=%s lines=%d",
                ctx.workspace, resp.model, resp.stop_reason, total,
            )
            return Answer(
                "요약 모델이 본문을 생성하지 못했습니다. 원문은 읽었지만 답변을 완료하지 "
                "못했으므로, 범위를 좁혀 다시 요청해 주세요.",
                [], resp.model, generation_cost, total, "error",
            )
        marker = re.compile(r"\[\[SOURCE_(\d+)\]\]")
        used_indexes = {
            int(match.group(1)) - 1 for match in marker.finditer(resp.text)
            if 1 <= int(match.group(1)) <= len(source_parts)
        }
        if not used_indexes:
            logger.info("summary sources omitted ws=%s parts=%d", ctx.workspace, len(source_parts))
        used_citations = list(dict.fromkeys(
            citation for i in sorted(used_indexes) for citation in source_parts[i][1]
        ))
        used_hits = [hit for i in sorted(used_indexes) for hit in source_parts[i][2]]
        used_citations.extend(_attachment_source_links(used_hits))
        # The model may omit display citations. Keep authorized source coordinates
        # for follow-up search even then; they are not added to the visible list.
        context_hits = used_hits or summary_hits
        summary_text = marker.sub("", resp.text).strip()
        if resp.stop_reason == "max_tokens":
            summary_text += "\n\n답변 길이 한도로 일부 항목이 생략됐을 수 있습니다."
        return Answer(
            _with_coverage(summary_text, coverage),
            used_citations,
            resp.model,
            generation_cost,
            total,
            "answered",
            withheld=withheld,
            attachment_notes=attachment_notes,
            evidence_refs=refs_from_hits(context_hits, self._store.root),
            attachment_refs=_attachment_refs(self._store.root, context_hits),
            subject_terms=list(terms or []),
            context_resolution="transmitted_evidence",
        )

    def _summary_evidence_budget(self, model, system_text: str, question_text: str) -> int:
        """공통 요약 근거의 토큰 상한(UTF-8 바이트). 모델 허용 입력 − 프롬프트 몫, 운영 상한 안."""
        cap = summary_budget.evidence_cap()
        allowance = getattr(self._router, "input_allowance", None)
        if allowance is None:
            return cap
        try:
            allowed = allowance(
                model or self._summary_model or None,
                max_tokens=max(self._output_limit(2048), SUMMARY_OUTPUT_TOKENS),
                sensitivity=self._sensitivity,
            )
        except Exception:  # noqa: BLE001 - 모델 오류는 호출 자리에서 사용자 문구로 낸다
            return cap
        overhead = (
            len(system_text.encode("utf-8"))
            + len(question_text.encode("utf-8"))
            + summary_budget.PROMPT_SLACK_BYTES
        )
        return max(summary_budget.MIN_PART_BYTES, min(cap, int(allowed) - overhead))

    def _ranked_summary(
        self, ctx, ranked, visible_docs, *, days: int, cutoff: str, model, question: str, task
    ) -> Answer:
        """「top N」 순위 요약(`ranked_summary`). 출처는 원문 좌표, 범위는 코드가 센다."""
        outcome = ranked_summary.run(
            store=self._store,
            router=self._router,
            ctx=ctx,
            question=question,
            request=ranked,
            days=days,
            cutoff=cutoff,
            end=kst.today().isoformat(),
            visible_docs=visible_docs,
            system_prompt=_with_user_memory(self._prompts.summary, ctx),
            model=model or self._summary_model or None,
            sensitivity=self._sensitivity,
            max_tokens=max(self._output_limit(2048), SUMMARY_OUTPUT_TOKENS),
            digest_reader=self._digest_reader,
            table_directive=lambda text: _with_table_directive(text, question, task),
        )
        coverage = ranked_summary.coverage(outcome.stats)
        evidence_lanes.note_lanes(
            {
                "path": evidence_lanes.PATH_SUMMARIZE,
                "rankedSummary": outcome.stats.to_json(),
                "inputBudget": dict(outcome.input_estimate) or {"replans": outcome.stats.replans},
            }
        )
        logger.info(
            "ranked summary ws=%s top=%d channels=%d digest=%d raw=%d final=%d calls=%d error=%s",
            ctx.workspace, ranked.top_n, outcome.stats.channels_visible,
            outcome.stats.channels_digest, outcome.stats.channels_raw, outcome.stats.final,
            outcome.stats.llm_calls, outcome.error or "-",
        )
        if outcome.error == "input-too-large":
            return _input_too_large(outcome.model, 0, coverage=coverage)
        if outcome.error == "empty_output":
            return Answer(
                "요약 모델이 본문을 생성하지 못했습니다. 원문은 읽었지만 답변을 완료하지 "
                "못했으므로, 범위를 좁혀 다시 요청해 주세요.",
                [], outcome.model, outcome.cost, 0, "error",
            )
        if outcome.error or not outcome.text:
            return Answer(
                _with_coverage(
                    f"최근 {days}일 자료에서 현재 권한으로 원문을 다시 확인할 수 있는 핵심 사안 후보를"
                    " 찾지 못했습니다. 추측으로 답하지 않습니다.",
                    coverage,
                ),
                [],
                outcome.model,
                outcome.cost,
                0,
                "no_hits",
            )
        used_hits = [hit for cand in outcome.used for hit in cand.hits]
        context_hits = used_hits or [hit for cand in outcome.pool for hit in cand.hits]
        citations = list(dict.fromkeys(_blocks_from_hits(used_hits, ctx)[1])) if used_hits else []
        citations.extend(_attachment_source_links(used_hits))
        return Answer(
            _with_coverage(outcome.text, coverage),
            citations,
            outcome.model,
            outcome.cost,
            len(used_hits),
            "answered",
            evidence_refs=refs_from_hits(context_hits, self._store.root),
            attachment_refs=_attachment_refs(self._store.root, context_hits),
            context_resolution="transmitted_evidence",
            required_capability=str(getattr(task, "required_capability", "") or ""),
        )

    def advise(
        self,
        question: str,
        ctx: RequestContext,
        *,
        terms: list[str] | None = None,
        task=None,
        extra_hits=(),
    ) -> Answer:
        """판단·권고 요청 — 사내 사실은 원문만, 일반 판단은 LLM 지식 허용(라벨 부착).

        "출처 없으면 답하지 않는다"는 **사실 조회**의 규칙이다. 판단 요청에 그 규칙을 적용하면
        답을 못 하고, 반대로 라벨 없이 답하면 판단이 사내 사실로 오독된다. 그래서 둘을 분리한다.

        **판단도 업무 답변이다.** 예전에는 이 경로만 전문 봇을 아예 부르지 않고
        마스터가 처음부터 답했다(2026-09-13 검증). 사내 사실이 섞이는 답을
        마스터가 쓰면, 다른 경로에서 막아 둔 것이 여기로 전부 샌다.
        """
        model, q = parse_model_flag(question)
        # 판단의 **사내 사실** 근거도 답변과 같은 수집·정렬을 지난다(B-111). 예전에는 여기만
        # `store.search` 한 순위표였다 — 같은 낱말의 채팅이 근거 자리를 채우면 판단의 근거가 될
        # 첨부 표가 모델에 가지 않았고, 사진 전사·지목 파일·질문 첨부 우선도 없었다.
        if q:
            hits, named_unresolved = self._collect_evidence(
                q, ctx, terms=terms, seed=extra_hits, path=evidence_lanes.PATH_ADVISE
            )
            cue = _LAST_FILE_CUES.get()
            if cue is not None and cue.ambiguous:
                return self._file_choice_answer(cue, terms)
        else:
            hits, named_unresolved = self._with_seed(extra_hits, []), []

        if self._specialist is not None:
            outcome = self._ask_specialist(task, q, ctx, _evidence_block(hits))
            special = outcome.answer if outcome is not None and outcome.ok else None
            if special is not None and not _specialist_documents_ok(special, ctx, self._store):
                outcome = _Outcome("unavailable", error_code="acl-source-violation")
                special = None
            if special is not None:
                citations = _specialist_citations(special, hits, ctx)
                citations += _attachment_source_links(hits)
                text, model_name, cost_usd, specialist_rendered = self._render_specialist_answer(
                    special.text,
                    q,
                    model=model,
                    source_model=special.model,
                    source_cost_usd=special.cost_usd,
                    cache_scope=_response_cache_scope(
                        ctx,
                        hits,
                        self._store.root,
                        namespace=self._response_cache_namespace,
                    ),
                    user_memory_prompt=ctx.user_memory_prompt,
                )
                master_interim = False
                # Hermes는 사내 근거를 읽는 전문 봇이다. 별도 판단 전문 봇이
                # 등록되기 전까지만, 마스터가 **같은 권한 필터 원문**으로 조언을
                # 덧붙인다. 외부 사실이나 Hermes 답변을 근거로 삼지 않는다.
                if special.specialist == "hermes" and not specialist_rendered:
                    evidence = (
                        f"<원문>\n{_evidence_block(hits)}\n</원문>\n\n"
                        if hits
                        else "<원문>\n(관련 원문 없음)\n</원문>\n\n"
                    )
                    try:
                        comment = self._router.complete(
                            [
                                Message(
                                    "system",
                                    _with_user_memory(self._prompts.interim_advice, ctx),
                                ),
                                Message("user", with_prior_answer(f"{evidence}질문: {q}", task)),
                            ],
                            model=model,
                            sensitivity=self._sensitivity,
                            max_tokens=self._output_limit(1000),
                            cache_scope=_response_cache_scope(
                                ctx,
                                hits,
                                self._store.root,
                                namespace=self._response_cache_namespace,
                            ),
                        )
                    except Exception as exc:  # noqa: BLE001 - Hermes 요약은 보존한다
                        logger.warning("마스터 임시 판단 생성 실패: %s", exc)
                    else:
                        body = (comment.text or "").strip()
                        if body:
                            label = (
                                "아래 코멘트는 판단 전문봇 도입 전 TYBot 마스터가 "
                                "작성한 임시 판단입니다."
                            )
                            text = (
                                f"{special.text.rstrip()}\n\n"
                                f"*TYBot 임시 판단·조언*\n_{label}_\n\n{body}"
                            )
                            model_name = comment.model
                            cost_usd += comment.cost_usd
                            master_interim = True
                logger.info(
                    "advice ok(전문가%s) ws=%s specialist=%s hits=%d",
                    "+master-interim" if master_interim else "",
                    ctx.workspace,
                    special.specialist,
                    len(hits),
                )
                return Answer(
                    with_unconfirmed(text, named_unresolved),
                    citations,
                    model_name,
                    cost_usd,
                    len(hits),
                    "advice",
                    terms=list(terms or []),
                    specialist=special.specialist,
                    format_retry_count=int(getattr(special, "format_retry_count", 0) or 0),
                    guardrail_result=_guardrail_result(self._store.root, hits),
                    required_capability=str(getattr(task, "required_capability", "") or ""),
                    attempted_specialists=list(outcome.attempted),
                    evidence_refs=_specialist_evidence_refs(special, hits, self._store.root),
                    subject_terms=list(terms or []),
                    context_resolution="transmitted_evidence",
                    master_interim=master_interim,
                )
            if not self._may_fall_back_to_master(ctx, outcome):
                return self._unavailable(outcome, hits=len(hits), terms=terms, task=task)

        if not self._master_answers_allowed(ctx):
            return self._unavailable(
                _Outcome("unavailable", error_code="specialist-layer-missing"),
                hits=len(hits),
                terms=terms,
                task=task,
            )

        # 전문 봇 계층이 없는 설치의 길이다.
        evidence = (
            f"<원문>\n{_evidence_block(hits)}\n</원문>\n\n"
            if hits
            else "<원문>\n(관련 원문 없음)\n</원문>\n\n"
        )
        messages = [
            Message("system", _with_user_memory(self._prompts.advice, ctx)),
            Message("user", with_prior_answer(f"{evidence}질문: {q}", task)),
        ]
        try:
            resp = self._router.complete(
                messages,
                model=model,
                sensitivity=self._sensitivity,
                max_tokens=self._output_limit(1500),
                cache_scope=_response_cache_scope(
                    ctx,
                    hits,
                    self._store.root,
                    namespace=self._response_cache_namespace,
                ),
            )
        except (UnknownModel, ModelNotAllowed) as e:
            return Answer(f"모델 선택 오류: {e}", [], model, 0.0, len(hits), "error")
        except CostLimitExceeded as e:
            return Answer(f"오늘 LLM 사용 한도에 도달했습니다. ({e})", [], model, 0.0, 0, "error")

        # 라벨은 코드가 붙인다 — LLM 이 빼먹을 수 있는 것을 원칙에 맡기지 않는다.
        if hits:
            head = (
                f"💬 판단 요청으로 답합니다. 아카이브 원문 {len(hits)}건을 근거로 참고했습니다.\n\n"
            )
            citations = [
                h.citation(with_workspace=h.doc.workspace != ctx.workspace) for h in hits[:5]
            ]
            citations += _attachment_source_links(hits)
        else:
            head = "💬 판단 요청으로 답합니다. *아카이브에 관련 원문이 없어 일반적인 판단입니다* — 사내 사실 확인이 필요하면 원문을 따로 확인하세요.\n\n"
            citations = []

        logger.info(
            "advice ws=%s hits=%d model=%s cost=$%.4f q=%r",
            ctx.workspace,
            len(hits),
            resp.model,
            resp.cost_usd,
            q,
        )
        return Answer(
            with_unconfirmed(head + resp.text.strip(), named_unresolved),
            citations,
            resp.model,
            resp.cost_usd,
            len(hits),
            "advice",
            terms=list(terms or []),
        )

    def classify(self, question: str) -> Intent:
        """의도 분류(LLM, 실패 시 규칙). 라우팅만 하고 답은 만들지 않는다."""
        _, q = parse_model_flag(question)
        return classify(q, self._router)

    def plan(
        self,
        question: str,
        *,
        conversation_context: str = "",
        thread_has_refs: bool = False,
        specialists=None,
        allow_rule_fallback: bool = True,
    ) -> list[Intent]:
        """복합 질문을 하위질문 목록으로 분해한다(1차 LLM, 실패 시 규칙).

        라벨 하나만 돌려주던 `classify` 를 대체한다 - 사람은 한 번에 여러 가지를 묻고,
        예전 구조에서는 그중 하나만 처리 경로에 도달했다.
        """
        _, q = parse_model_flag(question)
        return plan(
            q,
            self._router,
            conversation_context=conversation_context,
            thread_has_refs=thread_has_refs,
            specialists=specialists,
            allow_rule_fallback=allow_rule_fallback,
            planner_model=self._planner_model,
        )

    @property
    def router(self):
        """문장 생성(compose)용. 답변 엔진 밖에서도 같은 비용 상한을 쓰게 한다."""
        return self._router

    def respond(
        self,
        question: str,
        ctx: RequestContext,
        intent: Intent | None = None,
        *,
        followup=None,
        task=None,
        seed_hits=(),
    ) -> Answer:
        """아카이브로 답할 수 있는 의도를 처리한다. 표를 요청받았으면 표인지 확인한다.

        TYBot·VIPBot·전문 봇 경로가 모두 여기를 지난다 — 표 확인을 한 곳에 둔다.

        승인된 업무 코드가 있는 봇(B-114)은 먼저 그 코드를 부른다. `ok` 면 그 결과로 답하고,
        `not_applicable`·실패면 평소 경로로 답한다(실패는 답에 밝힌다).
        """
        call = self._call_business_code(question, ctx)
        if call is not None and call.status == "ok":
            return self._ensure_table(self._business_answer(question, ctx, call, task), question, task)
        ans = self._respond(
            question, ctx, intent, followup=followup, task=task, seed_hits=seed_hits
        )
        if call is not None:
            ans = replace(
                ans,
                business_call=call.audit(),
                text=f"{ans.text}\n\n{BUSINESS_FAILED_NOTICE}" if call.failed else ans.text,
            )
        return self._ensure_table(ans, question, task)

    def _call_business_code(self, question: str, ctx: RequestContext):
        if self._business_code is None:
            return None
        _model, q = parse_model_flag(question)
        if not q:
            return None
        try:
            return self._business_code(q, ctx)
        except Exception as exc:  # noqa: BLE001 - 업무 코드 장애가 답변을 막지 않는다
            logger.warning("업무 코드 호출기 오류 err=%s", type(exc).__name__)
            return None

    def _business_answer(self, question: str, ctx: RequestContext, call, task) -> Answer:
        """승인된 업무 코드 결과로 답한다. 모델 호출은 공통 gateway(같은 비용 장부)다.

        결과는 아카이브에 쓰지 않고 근거 좌표(`evidence_refs`)도 만들지 않는다 — 후속 질문이
        이 답을 원문처럼 다시 읽지 않는다. 응답 캐시도 쓰지 않는다(사번·시점마다 다르다).
        """
        from .business_code import RESULT_RULES

        model, q = parse_model_flag(question)
        prompt = with_prior_answer(f"{call.evidence_block()}\n\n질문: {q}", task)
        prompt = _with_table_directive(prompt, q, task)
        messages = [
            Message("system", _with_user_memory(f"{self._prompts.answer}\n\n{RESULT_RULES}", ctx)),
            Message("user", prompt),
        ]
        audit = call.audit()
        try:
            resp = self._router.complete(
                messages,
                model=model,
                sensitivity=self._sensitivity,
                max_tokens=self._output_limit(1024),
            )
        except (UnknownModel, ModelNotAllowed) as e:
            return Answer(f"모델 선택 오류: {e}", [], model, 0.0, 0, "error", business_call=audit)
        except CostLimitExceeded as e:
            return Answer(
                f"오늘 LLM 사용 한도에 도달했습니다. ({e})", [], model, 0.0, 0, "error",
                business_call=audit,
            )
        logger.info(
            "answer ok(업무 코드) ws=%s code=%s model=%s cost=$%.4f",
            ctx.workspace, call.label, resp.model, resp.cost_usd,
        )
        return Answer(
            _strip_blanket_lead(resp.text.strip()),
            call.citations(),
            resp.model,
            resp.cost_usd,
            0,
            "answered",
            context_resolution="business_code",
            business_call=audit,
        )

    def _ensure_table(self, ans: Answer, question: str, task) -> Answer:
        """표를 요청받은 답이 Markdown 표가 아니면 **형식만** 한 번 다시 맡긴다.

        - 근거 원문은 다시 보내지 않는다. 입력은 이미 쓴 답(상한 3,000자 안팎)뿐이라
          추가 비용은 답변 1회의 일부다(근거 40줄을 다시 보내는 재질문보다 훨씬 작다)
        - 다시 쓴 글의 숫자·날짜 묶음이 원래 답과 **똑같을 때만** 받는다
          (`_specialist_render_is_safe`). 합계를 계산해 넣었거나 값이 바뀌면 버린다
        - 실패하면 원래 답을 그대로 두고 「표로 정리하지 못했다」 고 밝힌다
        """
        from .canvas_answer import (
            TABLE_NOT_MADE,
            TABLE_REFORMAT_PROMPT,
            has_markdown_table,
            table_requested,
        )

        if ans.reason != "answered" or not table_requested(question, task):
            return ans
        original = str(ans.text or "")
        if not original.strip() or has_markdown_table(original) or TABLE_NOT_MADE in original:
            # 이미 표이거나 이번 요청에서 한 번 판정했다(재귀 경로가 두 번 맡기지 않게).
            return ans
        retries = int(getattr(ans, "format_retry_count", 0) or 0) + 1
        try:
            resp = self._router.complete(
                [
                    Message("system", TABLE_REFORMAT_PROMPT),
                    Message(
                        "user",
                        f"<question>\n{question}\n</question>\n\n<answer>\n{original}\n</answer>",
                    ),
                ],
                model=ans.model or None,
                sensitivity=self._sensitivity,
                max_tokens=self._output_limit(1800),
            )
            rendered = str(resp.text or "").strip()
        except Exception as exc:  # noqa: BLE001 - 원래 답이 남는다
            logger.warning("표 형식 재작성 실패: %s", type(exc).__name__)
            resp, rendered = None, ""
        if (
            resp is not None
            and rendered
            and has_markdown_table(rendered)
            and _specialist_render_is_safe(original, rendered)
        ):
            logger.info("표 형식 재작성 1회 적용 cost=$%.4f", resp.cost_usd)
            return replace(
                ans,
                text=rendered,
                cost_usd=ans.cost_usd + resp.cost_usd,
                format_retry_count=retries,
            )
        extra = resp.cost_usd if resp is not None else 0.0
        logger.info("표 형식 재작성 거절(원래 답 유지)")
        return replace(
            ans,
            text=f"{original}\n\n{TABLE_NOT_MADE}",
            cost_usd=ans.cost_usd + extra,
            format_retry_count=retries,
        )

    def _respond(
        self,
        question: str,
        ctx: RequestContext,
        intent: Intent | None = None,
        *,
        followup=None,
        task=None,
        seed_hits=(),
    ) -> Answer:
        """아카이브로 답할 수 있는 의도를 처리한다.

        status/help 는 봇 런타임 정보라 Slack 계층이 처리한다 — 여기로 오면 안내만 한다.

        `followup` 은 같은 스레드의 이전 결과를 현재 권한으로 되살린 범위다
        (`thread_followup.ThreadFollowupResolver`). 주어지면 **그 범위를 벗어나지
        않는다** — 복원에 실패해도 채널 전체 검색으로 넓히지 않는다.
        """
        model, q = parse_model_flag(question)
        if not q:
            return Answer("질문 내용이 없습니다.", [], None, 0.0, 0, "error")
        ctx = _prefer_managed_workspace_context(q, ctx, self._workspace_labels or None)
        intent = intent or classify(q, self._router)

        # 사람이 **이번 질문에 붙여 올린 원문**(B-57). 「찾아야 하는 자료」가 아니라
        # 「이 질문의 입력」이라, 검색이 낱말을 못 맞혀도 빠지면 안 된다.
        seed = list(seed_hits or ())

        if followup is not None and getattr(followup, "applied", False):
            return self._respond_scoped(
                q, ctx, intent, followup, model=model, task=task, seed_hits=seed
            )

        if intent.kind == "summary":
            if seed:
                # "이 파일 요약해줘" — 기간 요약으로 넓히면 방금 올린 파일이
                # 채널 최근 줄에 묻힌다. 올린 것을 요약하라는 뜻으로 읽는다.
                return self.summarize(
                    ctx,
                    days=intent.days or DEFAULT_DAYS,
                    model=model,
                    question=q,
                    terms=list(intent.terms) if intent.document_query else None,
                    evidence_hits=seed,
                    task=task,
                )
            # 「○○ 현장 2026년 11월 기준 업무보고 정리해」 는 기간 요약이 아니라 **특정 파일**의
            # 내용 정리다(B-113). 기간 스캔은 업로드(변환) 시각으로 자르므로 기준월 보고서가
            # 최근 N일 밖에 올라왔으면 조용히 빠진다. 단서로 파일이 정해지면 답변 경로로
            # 그 파일 본문을 연다(업로드 날짜로 거르지 않는다). 모호하면 고르지 않고 되묻는다.
            cue = self._file_cues(q, ctx)
            if cue.ambiguous:
                return self._file_choice_answer(cue, intent.terms)
            if cue.selected:
                finder = getattr(self._store, "named_attachment_hits", None)
                if finder is not None:
                    try:
                        named = finder(
                            cue.names, q, ctx, targets=cue.keys,
                            per_document=80, include_opening=True,
                            digest_opening_lines=80,
                        )
                    except Exception:
                        logger.warning("지목 파일 요약 본문을 열지 못했습니다", exc_info=True)
                        named = None
                    if named is not None and named.hits:
                        logger.info(
                            "summary -> 지목 파일 내부 요약 ws=%s files=%d lines=%d",
                            ctx.workspace, len(cue.names), len(named.hits),
                        )
                        return self.summarize(
                            ctx, days=intent.days or DEFAULT_DAYS, model=model,
                            question=q, evidence_hits=named.hits, task=task,
                            file_cue=cue,
                        )
                return self.answer(
                    question, ctx, terms=intent.terms, task=task,
                    extra_hits=seed, lane_path=evidence_lanes.PATH_SUMMARIZE,
                )
            return self.summarize(
                ctx,
                days=intent.days or DEFAULT_DAYS,
                model=model,
                workspace_filter=_named_workspace_filter(q, ctx, self._workspace_labels or None),
                question=q,
                # 문서 종류가 있으면 문서 집합 요약이다 — 채널당 최근 줄이 아니라
                # 보고서마다 몫을 나눈다(설계 §11).
                document_query=list(intent.document_query),
                all_time=intent.wants_all_time,
                # 주제어는 **문서 집합일 때만** 넘긴다. 일반 기간 요약에서 `terms` 는
                # 하드 필터라, 「이번주 진행 상황」 같은 질문의 낱말로 거르면 원문이
                # 통째로 탈락해 `no_hits` 가 된다. 문서 집합에서는 거르는 게 아니라
                # 문서별로 **고르는** 데 쓰인다.
                terms=list(intent.terms) if intent.document_query else None,
                task=task,
            )
        if intent.kind == "advice":
            return self.advise(question, ctx, terms=intent.terms, task=task, extra_hits=seed)
        if intent.kind == "smalltalk":
            return Answer(
                "네, 대기 중입니다. 아카이브에 쌓인 원문으로 답할 수 있는 걸 물어보세요. "
                "`도움말` 로 사용법을 볼 수 있습니다.",
                [],
                None,
                0.0,
                0,
                "smalltalk",
            )
        if intent.kind == "out_of_scope":
            # 분류기가 "다른 워크스페이스 내용 알려줘" 같은 범위 질문을 외부 정보로 오인하는 일이
            # 있었다. 아카이브 관련 표현이 있으면 거절하지 않고 기간 요약으로 되돌린다.
            if ARCHIVE_SCOPE_RE.search(q):
                logger.info("out_of_scope 재분류 -> summary q=%r", q)
                return self.summarize(
                    ctx,
                    days=parse_period(q),
                    model=model,
                    workspace_filter=_named_workspace_filter(
                        q, ctx, self._workspace_labels or None
                    ),
                    question=q,
                    document_query=list(intent.document_query),
                    all_time=intent.wants_all_time,
                )
            # **거절하기 전에 한 번 찾아본다.** 분류기가 「우리 범위 밖」 이라고
            # 본 질문이 실제로는 채널에 쌓여 있는 일인 경우가 있다 — 사내 도구·
            # 계약·일정 이야기가 그렇다(2026-09-18 문제 패킷 QA 570e9393).
            # 알면서 거절하는 것이 모르고 못 찾는 것보다 나쁘다.
            #
            # 근거가 하나도 없으면 그때 거절한다. 일반 지식 질문은 여기서 0건이
            # 나오므로 결과가 달라지지 않는다.
            probe = self._store.search(
                " ".join(intent.terms) if intent.terms else q,
                ctx,
                limit=self._max_hits,
            )
            if probe:
                logger.info("out_of_scope 재분류 -> 근거 %d줄로 답한다 q=%r", len(probe), q)
                # 탐침 결과를 질문 첨부(`extra_hits`)로 넘기지 않는다 — 그러면 한 순위표의 채팅이
                # 「이번 질문 첨부」 자리(최우선)로 올라가 lane 정렬을 건너뛴다(B-111).
                return self.answer(question, ctx, terms=intent.terms, task=task, extra_hits=seed)
            return Answer(
                "사내 아카이브에 쌓인 원문만 근거로 답하는 봇입니다. "
                "일반 지식이나 외부 정보는 다루지 않습니다.",
                [],
                None,
                0.0,
                0,
                "out_of_scope",
            )
        if intent.kind in ("status", "help"):
            return Answer(
                "봇 상태·사용법은 `상태` / `도움말` 로 확인하세요.", [], None, 0.0, 0, intent.kind
            )
        return self.answer(question, ctx, terms=intent.terms, task=task, extra_hits=seed)

    def _respond_scoped(
        self,
        q: str,
        ctx: RequestContext,
        intent: Intent,
        followup,
        *,
        model: str | None = None,
        task=None,
        seed_hits=(),
    ) -> Answer:
        """후속 질문 — 되살린 좌표 안에서만 답한다(설계 §9·§10·§13).

        여기서 넓히면 사용자는 좁게 물었는데 넓은 답을 받고, **그 사실을 알 수
        없다.** 근거를 못 찾았으면 못 찾았다고 답하는 것이 맞다.
        """
        if followup.needs_clarification:
            listed = "\n".join(f"• {name}" for name in followup.choices)
            return Answer(
                "어느 파일을 말씀하시는지 확정하지 못했습니다. 아래 중에서 알려주세요."
                f"\n\n{listed}",
                [],
                None,
                0.0,
                0,
                "clarify",
                context_parent_ids=list(followup.parent_record_ids),
                context_resolution=followup.resolution,
            )

        refocused = self._refocus_followup(
            q, ctx, intent, followup, model=model, task=task, seed_hits=seed_hits
        )
        if refocused is not None:
            return refocused

        followup_hits = list(followup.evidence_hits or ())
        scoped_hits = _filter_scoped_hits(followup_hits, ctx)
        scope_rejected = len(scoped_hits) != len(followup_hits)
        hits = self._with_seed(seed_hits, scoped_hits)
        if intent.format_only:
            from dataclasses import replace

            if not followup.editing_text or task is None:
                return Answer(
                    "이전 답변과 원문 접근 권한을 모두 확인하지 못해 형식을 변경할 수 없습니다.",
                    [],
                    None,
                    0.0,
                    0,
                    "no_hits",
                )
            task = replace(task, editing_text=followup.editing_text)
        asked_status = bool(intent.include_attachment_status)
        status = _attachment_status_block(followup.attachments, asked=asked_status)

        if not hits:
            if followup.attachments and asked_status:
                # 원문은 못 살렸지만 파일 상태는 확인됐다. 물은 것의 절반은 답이다.
                ans = Answer(status, [], None, 0.0, 0, "answered")
            elif (
                (
                    widen_terms := [
                        t for t in (list(intent.terms) or list(followup.topic_terms)) if t
                    ]
                )
                and not scope_rejected
                and not (set(followup.dropped_codes) & PERMISSION_MISS_CODES)
            ):
                # **되돌아 나오는 문**(2026-09-18 문제 패킷 QA ec366cd4·43142c76).
                #
                # 좁히기는 "방금 그 문서 다시" 를 위한 장치였는데, 사람이 대화로
                # 방향을 다시 줄 때도("~쪽으로 넓혀서 찾아줘", "최신 것으로")
                # 같은 문이 닫혀 「이전 근거를 확인하지 못했습니다」 로 끝났다.
                # 요청의 정반대다.
                #
                # 자기 주제어를 들고 온 질문은 좁힐 대상이 아니라 **새 질문**이다.
                # 그래서 현재 권한으로 다시 찾는다. 다만 **넓혔다고 말한다** —
                # 조용히 넓히면 좁게 물은 사람이 그 사실을 알 수 없다(설계 §10).
                logger.info(
                    "followup 범위 복원 실패 -> 현재 권한으로 재검색 terms=%r dropped=%s",
                    widen_terms,
                    "|".join(followup.dropped_codes) or "-",
                )
                ans = self.answer(q, ctx, terms=widen_terms, task=task)
                ans.text = (
                    "직전 답변의 근거에서는 찾지 못해 **열람 권한 범위 전체에서 다시 찾았습니다.**"
                    f"\n\n{ans.text}"
                )
                ans.context_resolution = "widened_after_scope_miss"
                if status:
                    ans.text = f"{ans.text}\n\n{status}"
                ans.context_parent_ids = list(followup.parent_record_ids)
                logger.info(
                    "followup ws=%s ch=%s %s",
                    ctx.workspace,
                    ctx.channel_id or "-",
                    followup.log_line(),
                )
                return ans
            else:
                # 지칭만 있고 주제가 없는 질문("방금 그거 다시")은 넓힐 대상이
                # 없다. 넓히면 엉뚱한 답이 그 자리에 온다.
                #
                # 다만 **이어 볼 근거가 처음부터 없었으면** 그렇게 말한다(2026-12-10
                # 문제 패킷 f0704418·d6291720). 앞 답이 안내·거절이라 원문을 하나도
                # 인용하지 않았는데 「원문을 다시 확인하지 못했다」 고 하면, 사람은
                # 권한이 바뀌었거나 자료가 지워진 줄 안다. 둘 다 아니다.
                #
                # 그때는 「그거」 가 무엇인지 풀 근거가 없다 — 추측하지 않고 되묻는다
                # (B-108 P1-4, `clarify`). 사람의 다음 답은 이 질문의 대상 보충이다.
                no_prior = "no_prior_refs" in followup.dropped_codes
                text = (
                    NO_PRIOR_EVIDENCE_TEXT
                    if no_prior
                    else "이전 답변이 근거로 쓴 원문을 현재 권한으로 다시 확인하지 못했습니다. "
                    "추측으로 답하지 않습니다."
                )
                ans = Answer(
                    text + (f"\n\n{status}" if status else ""),
                    [],
                    None,
                    0.0,
                    0,
                    "clarify" if no_prior else "no_hits",
                )
        elif intent.kind == "summary":
            ans = self.summarize(
                ctx,
                days=intent.days or DEFAULT_DAYS,
                model=model,
                question=q,
                terms=list(followup.topic_terms),
                evidence_hits=hits,
                task=task,
            )
        else:
            # 직전 봇 답변을 **지칭 해석용**으로 함께 넘긴다(2026-11-20 오너 결정).
            # 「위 Top 10 중 …」 은 봇이 고른 목록을 가리킨다. 이 문장은 근거가 아니고,
            # 직전 답변의 원문 좌표를 지금 전부 다시 연 경우에만 온다(`editing_text`).
            if followup.editing_text and task is not None and hasattr(task, "prior_answer"):
                from dataclasses import replace

                task = replace(task, prior_answer=followup.editing_text)
            # **후속 질문도 범위에 갇히지 않는다**(2026-11-12 오너 결정, 설계 §10 폐기).
            # 이어 묻는 사람은 맥락과 다른 제3의 질문을 할 수 있다. 「연말 현금시재」 를
            # 「재무목표」 답의 40줄 안에서만 찾다가 근거 없음이 났다(이강석 14:17·14:19).
            # 자기 낱말을 가진 질문은 현재 권한으로 새로 찾고, 이전 근거를 함께 둔다.
            hits = self._widen_followup(q, ctx, intent, hits)
            ans = self.answer(q, ctx, terms=list(intent.terms), evidence_hits=hits, task=task)

        if status and hits:
            ans.text = f"{ans.text}\n\n{status}"
        ans.context_parent_ids = list(followup.parent_record_ids)
        # 이을 문답이 없었던 것은 「부모를 잃은 후속 질문」 이 아니다. 같은 값으로
        # 남기면 문제 패킷이 그것을 맥락 연결 고장(`context_lineage_missing`)으로 센다.
        ans.context_resolution = (
            NO_PRIOR_EVIDENCE
            if not hits and "no_prior_refs" in followup.dropped_codes
            else followup.resolution
        )
        if followup.topic_terms:
            ans.subject_terms = list(followup.topic_terms)
        if followup.attachments and not ans.attachment_refs:
            from .evidence_refs import AttachmentRef

            ans.attachment_refs = [
                AttachmentRef(workspace=a.workspace, channel_id=a.channel_id, file_id=a.file_id)
                for a in followup.attachments
            ]
        logger.info(
            "followup ws=%s ch=%s %s",
            ctx.workspace,
            ctx.channel_id or "-",
            followup.log_line(),
        )
        return ans

    def _refocus_followup(
        self, q: str, ctx, intent, followup, *, model=None, task=None, seed_hits=()
    ) -> Answer | None:
        """후속 질문이 **다른 문서**(문서 종류·기준월 변경)를 원하면 새로 찾는다(`followup_refocus`).

        B-108 「좁힌 후속은 넓히지 않는다」 는 같은 문서를 다시 보는 후속의 규칙이다. 「해당 현장의
        금년도 지난월 업무보고」 는 같은 대상의 다른 문서라, 이전 좌표 안에서 찾으면 「없다」 가
        정답처럼 보인다. 이전 질문은 대상 식별에만 쓰고, 검색은 현재 권한으로 처음부터 한다.
        형식 변경(「표로」)·되물음 대기는 여기 오지 않는다.
        """
        from dataclasses import replace as _replace

        from . import followup_refocus

        if intent.format_only or getattr(followup, "needs_clarification", False):
            return None
        decision = followup_refocus.decide(
            q,
            prior_questions=list(getattr(followup, "prior_questions", None) or ()),
            prior_hits=list(getattr(followup, "target_hits", None) or followup.evidence_hits or ()),
        )
        if decision is None:
            return None
        logger.info(
            "followup 다른 문서 -> 새 검색 ws=%s reason=%s target=%d period=%s",
            ctx.workspace,
            decision.reason,
            len(decision.target),
            "yes" if decision.period else "no",
        )
        fresh = _replace(
            intent,
            question=decision.question,
            terms=decision.terms,
            reference_mode="none",
            reference_turn=0,
            topic_terms=[],
            referenced_record_ids=[],
        )
        flag = f"@{model} " if model else ""
        ans = self.respond(f"{flag}{decision.question}", ctx, fresh, task=task, seed_hits=seed_hits)
        ans.text = f"{decision.lead()}\n\n{ans.text}"
        ans.context_parent_ids = list(followup.parent_record_ids)
        ans.context_resolution = followup_refocus.RESOLUTION
        return ans

    @staticmethod
    def _with_seed(seed, hits) -> list[SearchHit]:
        """이번 질문에 붙여 올린 원문을 근거 맨 앞에 둔다. 중복은 합친다."""
        rows = list(seed or ())
        if not rows:
            return list(hits)
        seen = {(str(h.doc.path), h.line.lineno) for h in rows}
        for hit in hits:
            key = (str(hit.doc.path), hit.line.lineno)
            if key not in seen:
                seen.add(key)
                rows.append(hit)
        return rows

    def _named_lane(self, plan, query: str, ctx, *, question: str = "", lanes=None, terms=None):
        """질문이 이름으로 지목한 파일의 본문(B-111). `(lane 판정, 지목 본문)`.

        확장자 없이 **이름 줄기**로 가리킨 파일(「안산장상 현장의 11월 업무보고」 → `안산장상.pdf`)도
        지목으로 본다(운영 사례 B) — 그 파일은 요청자의 현재 권한으로 이미 거른 첨부 lane
        후보(`lanes.attachments`)에서만 고른다(`evidence_lanes.implied_files`). 그러면 우선 lane 은
        첨부다. 정리·요약 요청이면 일치 줄과 함께 문서 첫머리를 연다. 저장소가 못 하면 빈 결과다.
        """
        from .archive.store import NamedAttachments

        finder = getattr(self._store, "named_attachment_hits", None)
        if finder is None:
            return plan, NamedAttachments()
        targets = None
        if not plan.named:
            # 질문·파일명에 공통인 단서(식별어·문서 종류·기준월)로 먼저 지목한다(B-113). 모호하면
            # 고르지 않는다. 본문은 지목한 **정체성**(workspace, channel_id, file_id)으로만 연다 —
            # 이름으로 다시 찾으면 같은 이름의 다른 채널·다른 파일이 함께 열린다.
            cue = self._file_cues(question, ctx)
            _LAST_FILE_CUES.set(cue)
            if cue.ambiguous:
                return plan, NamedAttachments()
            if cue.selected:
                implied, targets = cue.names, cue.keys
            else:
                # 단서가 모자라면 예전 규칙(이름 줄기 전체가 질문에 있음, 운영 사례 B).
                implied = evidence_lanes.implied_files(
                    question, getattr(lanes, "attachments", ()) or (), terms
                )
                if not implied:
                    return plan, NamedAttachments()
                stem = _stem_identities(implied, getattr(lanes, "attachments", ()) or ())
                if stem.ambiguous:
                    _LAST_FILE_CUES.set(stem)
                    return plan, NamedAttachments()
                targets = stem.keys or None
            plan = replace(
                plan,
                named=implied,
                implied=True,
                priority=evidence_lanes.PRIORITY_ATTACHMENT,
            )
        options = {"per_document": max(4, self._per_document_hits * 2)}
        if targets is not None:
            options["targets"] = targets
        if plan.digest:
            options["include_opening"] = True
        try:
            return plan, finder(plan.named, query, ctx, **options)
        except Exception:
            # 지목 파일을 못 열어도 일반 검색 근거로는 답한다.
            logger.warning("지목 파일 본문을 열지 못했습니다", exc_info=True)
            return plan, NamedAttachments()

    def _file_cues(self, question: str, ctx):
        """질문 단서로 볼 수 있는 첨부 중 하나를 지목하거나 모호함을 알린다(B-113).

        후보는 저장소가 요청자의 현재 권한·최신 판으로 고른 첨부(`attachment_files`)뿐이다.
        질문에 기간·문서 종류 단서가 없으면 목록을 읽지도 않는다. 실패는 지목 없음이다 —
        일반 검색으로는 그대로 답한다.
        """
        lister = getattr(self._store, "attachment_files", None)
        if lister is None or not file_cues.worth_trying(question):
            return file_cues.CueMatch()
        try:
            return file_cues.match(question, lister(ctx))
        except Exception:
            logger.warning("파일 단서 판정 실패 — 일반 검색으로 답합니다", exc_info=True)
            return file_cues.CueMatch()

    @staticmethod
    def _file_choice_answer(cue, terms=None) -> Answer:
        """질문에 맞는 파일이 여럿 — 고르지 않고 후보(이미 권한으로 거른 것)를 보여 되묻는다."""
        return Answer(
            file_cues.clarify_text(cue),
            [],
            None,
            0.0,
            0,
            "clarify",
            subject_terms=list(terms or []),
            context_resolution=FILE_AMBIGUOUS_RESOLUTION,
        )

    def _with_approved_guide(self, query: str, hits, ctx) -> list[SearchHit]:
        """승인 요약이 가리키는 원문 좌표를 **검색 후보에만** 더한다(B-56).

        사람이 쓰는 말과 문서에 적힌 말이 다르면 검색은 옆에 둔 문서를 못 찾는다.
        검토자가 승인한 요약은 그 둘을 이어 주는 유일한 사람 확인 자료다.

        그래도 **승인 문장 자체는 근거로 나가지 않는다.** 여기서 더해지는 것은 그
        문장이 가리킨 원문 줄이고, 그 줄은 요청자의 현재 권한으로 다시 연 것이다.
        검색 결과를 밀어내지 않도록 뒤에 붙인다 — 원문 검색이 먼저다.
        """
        try:
            extra = summary_guide.expand(self._store, ctx, query)
        except Exception:
            # 길잡이 실패가 답변을 막으면 안 된다. 없으면 예전과 같은 검색 결과다.
            logger.warning("승인 요약 길잡이를 쓰지 못했습니다", exc_info=True)
            return list(hits)
        if not extra:
            return list(hits)
        merged = list(hits)
        seen = {(str(h.doc.path), h.line.lineno) for h in merged}
        for hit in extra:
            key = (str(hit.doc.path), hit.line.lineno)
            if key in seen:
                continue
            seen.add(key)
            merged.append(hit)
        if len(merged) > len(hits):
            logger.info(
                "승인 요약 길잡이로 원문 %d줄을 더했다 ws=%s",
                len(merged) - len(hits),
                ctx.workspace,
            )
            # 품질 지표(F)가 「요약 길잡이가 근거를 보탰나」 를 센다.
            note_search_path("approved_guide")
        return merged[: self._max_hits + summary_guide.MAX_EXTRA_HITS]

    def _with_digest_guide(self, query: str, hits, ctx) -> list[SearchHit]:
        """채널×일 다이제스트가 가리킨 날의 **원문 줄**을 검색 후보 뒤에 더한다(B-93 2단계).

        질문 낱말과 문서 낱말이 다를 때(재무목표↔경영목표) 그날 원문을 찾게 한다. 다이제스트
        문장은 근거로 나가지 않는다 — 더해지는 것은 현재 권한으로 연 원문 줄이다.
        """
        from . import digest_guide

        try:
            extra = digest_guide.expand(self._store, ctx, query)
        except Exception:
            logger.warning("다이제스트 길잡이를 쓰지 못했습니다", exc_info=True)
            return list(hits)
        if not extra:
            return list(hits)
        merged = list(hits)
        seen = {(str(h.line.source_path or h.doc.path), h.line.lineno) for h in merged}
        for hit in extra:
            key = (str(hit.line.source_path or hit.doc.path), hit.line.lineno)
            if key not in seen:
                seen.add(key)
                merged.append(hit)
        if len(merged) > len(hits):
            logger.info(
                "다이제스트 길잡이로 원문 %d줄을 더했다 ws=%s",
                len(merged) - len(hits),
                ctx.workspace,
            )
            note_search_path("digest_guide")
        return merged[: len(hits) + digest_guide.MAX_EXTRA_HITS]

    def _store_lanes(self):
        """저장소의 lane 검색(`ArchiveStore.search_lanes`). 못 쓰면 `None`.

        `search` 를 바꿔 끼운 저장소(시험의 가짜·하위 클래스)는 그 함수를 그대로 존중한다 —
        lane 검색으로 우회하면 바꿔 끼운 동작이 조용히 사라진다.
        """
        store = self._store
        if not isinstance(store, ArchiveStore) or "search" in vars(store):
            return None
        if type(store).search is not ArchiveStore.search:
            return None
        return store.search_lanes

    def _search(self, query: str, ctx) -> list[SearchHit]:
        """엔진 설정(전수 탐색·문서당 상한)을 적용한 검색. 기본 설정이면 예전과 같다.

        결과는 예전과 같은 한 순위표다. lane 별 후보(B-111)는 `_LAST_LANES` 에 따로 남겨
        `answer()` 가 질문 유형대로 다시 줄 세운다.
        """
        _LAST_LANES.set(None)
        lanes_search = self._store_lanes()
        if (
            not self._exhaustive_search
            and not self._per_document_hits
            and not self._exhaustive_max_lines
        ):
            if lanes_search is None:
                return self._store.search(query, ctx, limit=self._max_hits)
            lanes = lanes_search(query, ctx, limit=self._max_hits)
            _LAST_LANES.set(lanes)
            return lanes.merged()
        # 질문 메아리(같은 것을 물어본 기록)를 빼고도 근거 수가 줄지 않게 넉넉히 받아 거른다.
        options = dict(
            limit=self._max_hits + _ECHO_SPARE,
            exhaustive=self._exhaustive_search,
            per_document=self._per_document_hits,
            exhaustive_max_lines=self._exhaustive_max_lines,
        )
        if lanes_search is None:
            hits = self._store.search(query, ctx, **options)
        else:
            lanes = lanes_search(query, ctx, **options)
            hits = lanes.merged()
            lanes.without(lambda hit: is_question_echo(query, hit.line.text))
            _LAST_LANES.set(lanes)
        kept = [hit for hit in hits if not is_question_echo(query, hit.line.text)]
        echoes = len(hits) - len(kept)
        hits = kept[: self._max_hits]
        logger.info(
            "answer 근거 폭 ws=%s hits=%d docs=%d echoes=%d q=%r",
            ctx.workspace,
            len(hits),
            len({str(h.doc.path) for h in hits}),
            echoes,
            query,
        )
        return hits

    def _widen_followup(self, question: str, ctx, intent, prior) -> list[SearchHit]:
        """후속 질문 근거 = 이전 근거 중 이번 낱말에 맞는 줄 → 새 검색 → 나머지 이전 근거.

        주제어가 없는 지칭(「방금 그거 표로」)은 이전 근거 그대로다 — 넓힐 낱말이 없다.
        새 검색은 **답변과 같은 공통 수집·정렬**(`_collect_evidence`, B-111)이라 현재 권한
        (`visible_docs`)만 보고, 첨부 lane·색인 누락 보완·구조 구간·Vision 우선이 그대로 적용된다.
        이전 답의 문장은 쓰지 않고 원문 줄만 더한다(원칙 1). 합친 줄의 lane 순서는 이어서
        `answer(evidence_hits=…)` 가 다시 세운다(`_arrange_reopened`).

        새 검색 줄(구조 구간 포함)은 자르지 않는다. 이전 근거 중 낱말이 안 맞는 줄만 남는 자리에
        들어간다 — 예전에는 합친 목록을 한 상한으로 잘라 새 첨부 표의 합계 행이 떨어졌다.
        """
        from . import search_index

        terms = [t for t in (intent.terms or ()) if t]
        if not terms:
            return list(prior)
        query = " ".join(terms)
        if self._focus_terms:
            query = focus_query(query)
        try:
            fresh, _unresolved = self._collect_evidence(
                question, ctx, terms=terms, path=evidence_lanes.PATH_FOLLOWUP
            )
        except Exception:
            logger.warning("후속 질문 재검색 실패 — 이전 근거로 답합니다", exc_info=True)
            return list(prior)
        tokens = search_index.tokens_of(query)

        def _matches(hit) -> bool:
            return bool(
                tokens and search_index.score_line(tokens, query, hit.line.speaker, hit.line.text)
            )

        def _key(hit):
            return evidence_lanes.hit_key(hit)

        matched = [h for h in prior if _matches(h)]
        rest = [h for h in prior if not _matches(h)]
        merged: list[SearchHit] = []
        seen: set = set()
        for hit in [*matched, *fresh]:
            key = _key(hit)
            if key not in seen:
                seen.add(key)
                merged.append(hit)
        room = max(0, max(self._max_hits, len(prior)) - len(merged))
        for hit in rest:
            if room <= 0:
                break
            key = _key(hit)
            if key not in seen:
                seen.add(key)
                merged.append(hit)
                room -= 1
        logger.info(
            "followup 재검색 ws=%s prior=%d fresh=%d merged=%d q=%r",
            ctx.workspace,
            len(prior),
            len(fresh),
            len(merged),
            query,
        )
        return merged

    def _with_image_guide(self, query: str, hits, ctx) -> list[SearchHit]:
        """AI 이미지 설명·OCR 전사로 사진 근거를 보강한다 (B-81 후속).

        설명은 검색 힌트로만 쓴다. 반면 마스킹·출력 가드를 통과한 AI 전사는 원본 이미지의
        해시를 다시 확인한 뒤 원본 첨부의 근거로 전달한다. 같은 첨부에 전사가 있으면 표의
        행·열 관계를 잃을 수 있는 로컬 OCR 줄은 제거한다. Vision 조회가 실패하면 기존 검색
        결과를 그대로 유지한다.
        """
        from . import image_guide

        try:
            extra = image_guide.expand(self._store, ctx, query)
        except Exception:
            logger.warning("사진 길잡이를 쓰지 못했습니다", exc_info=True)
            return list(hits)
        if not extra:
            return list(hits)
        # A transcript and a local OCR body describe the same immutable attachment.
        # Keep the former only: handing both to the model makes a broken table OCR
        # compete with the structurally faithful Vision transcript.
        transcript_paths = {
            str(hit.doc.path)
            for hit in extra
            if hit.line.text.startswith(image_guide.VISION_TRANSCRIPT_LABEL)
        }
        merged = [hit for hit in hits if str(hit.doc.path) not in transcript_paths]
        seen = {(str(h.doc.path), h.line.lineno) for h in merged}
        for hit in extra:
            key = (str(hit.doc.path), hit.line.lineno)
            if key not in seen:
                seen.add(key)
                merged.append(hit)
        return merged[: len(hits) + image_guide.MAX_EXTRA_HITS]

    def _with_pdf_vision_guide(self, query: str, hits, ctx) -> list[SearchHit]:
        """PDF 쪽 Vision 전사(`extracted`)를 근거 후보에 더한다 (B-80).

        로컬 추출·OCR 이 실패한 쪽의 유일한 본문이라 전사 문장 자체가 근거다. 줄마다
        `[AI 문서 전사·파생 · PDF N쪽]` 이 붙고 출처는 원본 PDF 의 그 쪽이다. 요청자의
        현재 권한·현재 정본 좌표·원본 해시를 직전에 다시 확인한다(`pdf_vision_guide`).
        DB 장애·검증 실패면 예전 검색 결과 그대로다.
        """
        from . import pdf_vision_guide

        try:
            extra = pdf_vision_guide.expand(self._store, ctx, query)
        except Exception:
            logger.warning("PDF 전사 길잡이를 쓰지 못했습니다", exc_info=True)
            return list(hits)
        if not extra:
            return list(hits)
        merged = list(hits)
        seen = {(str(h.doc.path), h.line.lineno) for h in merged}
        for hit in extra:
            key = (str(hit.doc.path), hit.line.lineno)
            if key not in seen:
                seen.add(key)
                merged.append(hit)
        return merged[: len(hits) + pdf_vision_guide.MAX_PAGES]

    def _summary_vision_hits(
        self, words, ctx, *, workspace_filter=None, cutoff: str = ""
    ) -> list[SearchHit]:
        """요약 경로의 PDF 쪽 전사 근거. 낱말이 없으면 찾지 않는다(전 쪽을 열지 않는다).

        워크스페이스 필터·기간은 다른 요약 근거와 같은 기준으로 자른다. 실패는 닫힌다.
        """
        from . import pdf_vision_guide

        query = " ".join(str(w) for w in words or () if str(w).strip())
        if not query:
            return []
        try:
            found = pdf_vision_guide.expand(self._store, ctx, query)
        except Exception:
            logger.warning("PDF 전사 길잡이를 쓰지 못했습니다(요약)", exc_info=True)
            return []
        return [
            hit
            for hit in found
            if (not workspace_filter or hit.doc.workspace in workspace_filter)
            and (not cutoff or (hit.line.ts or "")[:10] >= cutoff)
        ][: pdf_vision_guide.MAX_PAGES]

    def _semantic_candidates(self, question, ctx):
        reader = getattr(self, "_semantic_reader", None)
        if reader is None:
            return (), {}
        semantic = reader(question, ctx)
        hits = tuple(h for h in semantic.hits if not is_question_echo(question, h.line.text))
        stats = {} if semantic.state == "disabled" else {
            "semanticCandidates": semantic.candidates,
            "semanticReopened": len(hits),
            "semanticMs": semantic.elapsed_ms,
            "semanticState": semantic.state,
        }
        return hits, stats

    def _collect_evidence(
        self,
        q: str,
        ctx: RequestContext,
        *,
        terms=None,
        seed=(),
        path: str = evidence_lanes.PATH_ANSWER,
        live: bool = True,
    ) -> tuple[list[SearchHit], list[tuple[str, str]]]:
        """**모든 답변 경로의 공통 근거 수집·정렬**(B-111). `(근거 줄, 지목했지만 못 쓴 파일)`.

        답변·조언·후속 재검색이 같은 정책을 쓴다. 경로마다 정책을 복제하면 한쪽만 고쳐도 오류가
        안 나고, 그 경로만 「채팅이 첨부를 밀어낸」 예전 순위로 남는다(2026-12-11 조언 경로).

        1. lane 검색(`_search` → `ArchiveStore.search_lanes`) — 채팅·첨부를 따로, 색인 누락 보완
        2. 0건이면 질문 낱말로 **같은 권한 범위에서** 한 번 더
        3. 길잡이(승인 요약·다이제스트가 가리킨 원문 줄, 사진·PDF Vision 전사)
        4. 질문이 이름으로 지목한 파일(`_named_lane`)과 이번 질문 첨부(`seed`)
        5. 채널 질문이면 실시간 대화(`live`)
        6. `evidence_lanes.arrange` — 질문 첨부 → 지목 파일 → 우선 lane → 나머지 → 실시간

        후보는 모두 요청자의 현재 권한(`visible_docs`)으로 거른 것이다. 여기서 권한이 넓어지지
        않는다. 숫자는 `evidence_lanes.note_lanes` 로 QA 기록에 간다(본문 없음).
        """
        query = " ".join(terms) if terms else q
        query = expand_source_terms(query, question=q)
        if self._focus_terms:
            # 요청 표현(「정리해·표로·설명해주세요」)은 찾을 대상이 아니다.
            query = focus_query(query)
        lane_started = time.perf_counter_ns()
        _LAST_FILE_CUES.set(None)
        plan = evidence_lanes.plan_for(q, terms)
        hits = self._search(query, ctx)
        lanes = _LAST_LANES.get()
        if not hits and terms:
            # 분류기가 고른 핵심어가 문서 표현과 어긋나면 0건이 된다. 사람이 쓴
            # 질문에는 다른 낱말이 더 있다 — 「근거 없음」 으로 닫기 전에 그 낱말로
            # **같은 권한 범위에서** 한 번 더 찾는다. 범위는 넓히지 않는다.
            retry = expand_source_terms(_question_retry_query(q, terms), question=q)
            if retry:
                hits = self._search(retry, ctx)
                lanes = _LAST_LANES.get()
                logger.info(
                    "%s 핵심어 0건 -> 질문 낱말로 재검색 terms=%r hits=%d ws=%s",
                    path,
                    terms,
                    len(hits),
                    ctx.workspace,
                )
                if hits:
                    query = retry
        if plan.priority != evidence_lanes.PRIORITY_CHAT:
            # 파일·수치 질문의 채팅 lane 에서 질문·요청 기록을 뺀다(B-113). 사람 채팅은 근거일
            # 수 있지만 「무엇을 알려 달라」 는 문장은 그 무엇이 아니다. 대화를 묻는 질문
            # (「누가 요청했지」)은 우선 lane 이 채팅이라 이 거름을 타지 않는다.
            def _record(hit) -> bool:
                return evidence_lanes.hit_kind(hit) == "chat" and (
                    is_request_record(hit.line.text) or is_question_echo(query, hit.line.text)
                )

            hits = [h for h in hits if not _record(h)]
            if lanes is not None:
                lanes.without(_record)
        searched = len(hits)
        base_keys = {evidence_lanes.hit_key(h) for h in hits}
        hits = self._with_approved_guide(query, hits, ctx)
        hits = self._with_digest_guide(query, hits, ctx)
        # 요약 길잡이가 **다시 연 원문 줄**(digest lane). 길잡이 문장 자체는 근거가 아니다.
        digest_keys = frozenset(
            key for key in map(evidence_lanes.hit_key, hits) if key not in base_keys
        )
        hits = self._with_image_guide(query, hits, ctx)
        hits = self._with_pdf_vision_guide(query, hits, ctx)
        guide_extra = max(0, len(hits) - searched)
        semantic_hits, semantic_stats = self._semantic_candidates(q, ctx)
        plan, named = self._named_lane(plan, query, ctx, question=q, lanes=lanes, terms=terms)
        chosen = _LAST_FILE_CUES.get()
        # QA `fileTrace`(B-113 3-3) — 파일 ID 와 고정 코드뿐이다.
        trace_candidates: list[str] = [
            c.file_id for c in (*getattr(chosen, "selected", ()), *getattr(chosen, "choices", ()))
        ]
        trace_excluded: list[tuple[str, str]] = list(
            (getattr(chosen, "excluded", None) or {}).items()
        )
        if chosen is not None and chosen.selected:
            # 지목한 문서와 **이름만 같은** 다른 문서(다른 달·다른 채널)는 근거에서 뺀다. 모델은
            # 이름으로 둘을 구분할 수 없어 다른 문서의 숫자를 지목 문서의 것으로 읽는다.
            same_name = set(chosen.names)

            # 단서 판정이 **다른 기준월**이라 뺀 같은 대상의 보고서(「가장 최근」 의 옛 달, 질문과
            # 다른 달)도 뺀다. 사람은 어느 달의 문서인지 정했다 — 다른 달 숫자가 같은 자리에 오면
            # 모델이 그 숫자를 지목 문서의 것으로 읽는다.
            other_month = {
                file_id
                for file_id, code in (chosen.excluded or {}).items()
                if code
                in (
                    file_cues.EXCLUDE_NOT_LATEST,
                    file_cues.EXCLUDE_PERIOD_MISMATCH,
                    file_cues.EXCLUDE_OUTSIDE_RECENT,
                )
            }

            def _twin(hit) -> bool:
                if evidence_lanes.hit_kind(hit) != "attachment":
                    return False
                identity = _identity(hit.doc)
                if identity in chosen.keys:
                    return False
                return evidence_lanes.file_name(hit) in same_name or identity[2] in other_month

            trace_excluded += [
                (_attachment_file_id(h), evidence_lanes.EXCLUDED_SAME_NAME)
                for h in [*hits, *semantic_hits]
                if _twin(h) and _identity(h.doc)[2] not in other_month
            ]
            hits = [h for h in hits if not _twin(h)]
            semantic_hits = tuple(h for h in semantic_hits if not _twin(h))
            if lanes is not None:
                lanes.without(_twin)
        # 근거로 쓸 정본이 없는데 같은 단서의 파일이 **올라와 있기는** 하다(변환 대기·실패·rhwp
        # 대기·일부 변환). 「자료 없음」 이 아니라 그 파일과 상태를 밝힌다(B-113 · B-111 E). 일부만
        # 읽힌 파일은 읽힌 줄을 근거로 싣고 못 읽은 쪽을 밝힌다(3-3).
        unready_notes: list[tuple[str, str]] = []
        partial_hits: list[SearchHit] = []
        partial_coverage: dict = {}
        if chosen is not None and not chosen.selected and not chosen.ambiguous and not named.hits:
            unready_notes, partial_hits, unready_trace, partial_coverage = self._unready_status(
                q, ctx, query=query, digest=bool(plan.digest)
            )
            trace_candidates += [file_id for file_id, _code in unready_trace]
            trace_excluded += [
                (file_id, code) for file_id, code in unready_trace if code != "partial"
            ]
        # 방금 올린 첨부는 **검색 앞에** 둔다. 검색어가 파일 내용과 어긋나도
        # 빠지면 안 되는 근거다 — 사람은 그 파일을 보고 물었다(B-57 §4).
        # 검색을 끄지는 않는다. 「이 목록이 슬랙 어디 있나」 같은 질문은
        # 첨부만으로 답할 수 없다.
        hits = self._with_seed(seed, hits)
        if live:
            hits = self._with_live(
                query, hits, ctx, facts_only=plan.priority != evidence_lanes.PRIORITY_CHAT
            )
        partial_vision: list[SearchHit] = []
        if partial_hits:
            plan = replace(plan, priority=evidence_lanes.PRIORITY_ATTACHMENT)
            # 지목한 부분 변환 파일의 PDF Vision 전사 쪽(B-80)은 그 파일 본문과 같은 자리에 선다 —
            # 못 읽은 쪽의 유일한 본문이다.
            partial_ids = {file_id for file_id, _cov in partial_coverage.values()}
            partial_vision = [
                h for h in hits
                if int(getattr(h, "page_number", 0) or 0) > 0
                and str(getattr(h, "file_id", "") or "") in partial_ids
            ]
        # 근거 자리 수는 예전과 같다(검색 상한 + 길잡이가 더한 줄). 구조 구간은 그 위에 붙는다.
        arranged = evidence_lanes.arrange(
            q,
            hits,
            limit=max(1, self._max_hits) + guide_extra,
            plan=plan,
            seed=seed,
            lanes=lanes,
            named_hits=[*named.hits, *partial_hits, *partial_vision],
            semantic_hits=semantic_hits,
            digest_keys=digest_keys,
            per_document=self._per_document_hits,
            query=query,
            path=path,
        )
        cue = _LAST_FILE_CUES.get()
        cue_stats = dict(getattr(cue, "stats", None) or {})
        inputs = [f for f in map(_attachment_file_id, arranged.hits) if f]
        unverified = _unverified_recoveries(arranged.hits)
        trace_candidates += inputs
        # 기준월 표기가 파일명과 본문에서 다르면 답 끝 `미확인 항목:` 에 밝힌다(B-113).
        notes = list(getattr(cue, "notes", None) or ()) if cue is not None and cue.selected else []
        if cue is not None and cue.selected:
            # 권한 있는 최신 정본을 지목했는데 그 줄이 모델 입력에 하나도 없다 — 변환은 끝났지만
            # 검색·본문 열기에서 빠졌다. 「자료 없음」 이 아니라 그렇게 밝힌다(3-3).
            reached = {_identity(h.doc) for h in arranged.hits}
            for cand in cue.selected:
                if cand.key not in reached:
                    notes.append((cand.name, evidence_lanes.UNRESOLVED_LABELS["indexed_miss"]))
                    trace_excluded.append((cand.file_id, "indexed_miss"))
        notes += self._partial_notes(unready_notes, arranged.hits, partial_coverage)
        evidence_lanes.note_lanes(_lane_stats(
            lanes, named, {
                **arranged.stats, **semantic_stats, **cue_stats,
                evidence_lanes.FILE_TRACE: evidence_lanes.file_trace(
                    trace_candidates, inputs, trace_excluded, unverified
                ),
            }, started=lane_started
        ))
        return arranged.hits, [*named.unresolved, *notes]

    @staticmethod
    def _partial_notes(notes, hits, coverage) -> list[tuple[str, str]]:
        """부분 변환 표시에서 **이번 근거에 붙은** PDF Vision 전사 쪽을 미확인 목록에서 뺀다."""
        if not coverage:
            return list(notes)
        pages: dict[str, set[int]] = {}
        for hit in hits or ():
            page = int(getattr(hit, "page_number", 0) or 0)
            file_id = str(getattr(hit, "file_id", "") or "")
            if page > 0 and file_id:
                pages.setdefault(file_id, set()).add(page)
        out = []
        for name, label in notes:
            found = coverage.get(name)
            if found is not None and pages.get(found[0]):
                label = evidence_lanes.partial_label(found[1], pages[found[0]])
            out.append((name, label))
        return out

    def _unready_status(self, question: str, ctx, *, query: str = "", digest: bool = False):
        """질문 단서에 맞는, 아직 근거가 아닌 첨부와 그 상태(B-113 3-3).

        `(미확인 표시, 부분 변환본의 읽힌 줄, [(파일 ID, 고정 코드)])`. 후보는 요청자가 지금 볼 수
        있는 채널의 staging 기록뿐이다(`ArchiveStore.unready_files`). 상태를 읽지 못하면
        「자료 없음」 이 아니라 「상태 확인 불가」 다.
        """
        lister = getattr(self._store, "unready_files", None)
        if lister is None or not file_cues.worth_trying(question):
            return [], [], [], {}
        try:
            candidates, reasons = lister(ctx)
            found = file_cues.match(question, candidates)
            if not found.selected:
                return [], [], [], {}
            status = getattr(reasons, "status", None)
            if status is None:
                return list(reasons(found.names)), [], [], {}
            rows = status(found.selected)
        except Exception:
            logger.warning("미수집·변환 대기 파일 확인 실패", exc_info=True)
            label = evidence_lanes.UNRESOLVED_LABELS["status_unknown"]
            return [("질문에 맞는 첨부", label)], [], [], {}
        notes = [(cand.name, label) for cand, _code, label, _cov in rows]
        trace = [(cand.file_id, code) for cand, code, _label, _cov in rows]
        partial_keys = {cand.key for cand, code, _label, _cov in rows if code == "partial"}
        # 부분 변환 범위 — 근거를 고른 뒤 Vision 전사 쪽을 빼고 표시를 다시 쓴다(`_partial_notes`).
        coverage = {
            cand.name: (cand.file_id, cov) for cand, code, _label, cov in rows
            if code == "partial" and cov
        }
        partial_hits: list[SearchHit] = []
        opener = getattr(self._store, "partial_attachment_hits", None)
        if partial_keys and opener is not None:
            try:
                partial_hits = list(opener(
                    ctx, partial_keys, query or question,
                    per_document=max(4, self._per_document_hits * 2),
                    include_opening=digest,
                ))
            except Exception:
                logger.warning("부분 변환본을 열지 못했습니다", exc_info=True)
        return notes, partial_hits, trace, coverage

    def _unready_file_notes(self, question: str, ctx) -> list[tuple[str, str]]:
        """질문 단서에 맞는, 아직 근거가 아닌 첨부와 그 상태(변환 대기·실패·rhwp 대기)."""
        return self._unready_status(question, ctx)[0]

    def _arrange_reopened(
        self, q: str, hits, *, terms=None, path: str = evidence_lanes.PATH_SCOPED, limit: int = 0
    ) -> list[SearchHit]:
        """다시 연 원문 좌표(후속 질문·주어진 근거)를 lane 순서로 세운다(B-111).

        새로 찾거나 고르지 않는다 — 줄은 호출부가 현재 권한으로 이미 다시 연 것이다
        (`resolve_refs`·`_filter_scoped_hits`). 이전 답변 **문장**은 여기 오지 않는다(원칙 1).
        같은 이미지에 Vision 전사가 있으면 로컬 OCR 줄은 빠진다. `limit` 이 0 이면 다 남긴다.
        """
        rows = list(hits or ())
        if not rows:
            return rows
        started = time.perf_counter_ns()
        seed = [h for h in rows if evidence_lanes.is_question_attachment(h)]
        arranged = evidence_lanes.arrange(
            q,
            rows,
            limit=limit or len(rows),
            plan=evidence_lanes.plan_for(q, terms),
            seed=seed,
            reopen=True,
            path=path,
        )
        evidence_lanes.note_lanes(_lane_stats(
            None, None, {**arranged.stats, evidence_lanes.FILE_TRACE: _file_trace(None, arranged.hits)},
            started=started,
        ))
        return arranged.hits

    def answer(
        self,
        question: str,
        ctx: RequestContext,
        *,
        terms: list[str] | None = None,
        evidence_hits: list[SearchHit] | None = None,
        task=None,
        extra_hits=(),
        lane_path: str = "",
    ) -> Answer:
        """구체 사실 질문 — 원문 검색 후 그 라인만 근거로 답한다.

        terms 는 분류기가 뽑은 핵심어. 요청 표현("알려줘")이 검색을 오염시키는 걸 막는다.

        `evidence_hits` 를 주면 **새로 검색하지 않는다.** 후속 질문이 가리키는
        범위 밖으로 나가지 않기 위한 것이다(설계 §10). 그 줄도 lane 순서로 다시 세운다
        (`_arrange_reopened`, B-111).

        `lane_path` 는 관측용 경로 이름이다(`evidence_lanes.PATHS`). 비우면 새 검색은
        `answer`, 주어진 근거는 `scoped` 로 센다.
        """
        model, q = parse_model_flag(question)
        if not q:
            return Answer("질문 내용이 없습니다.", [], None, 0.0, 0, "error")

        ctx = _prefer_managed_workspace_context(q, ctx, self._workspace_labels or None)
        if not lane_path:
            lane_path = (
                evidence_lanes.PATH_SCOPED
                if evidence_hits is not None
                else evidence_lanes.PATH_ANSWER
            )
        scoped = evidence_hits is not None
        named_unresolved: list[tuple[str, str]] = []
        if scoped:
            # 다시 연 원문 좌표(후속 질문)도 같은 lane 순서로 세운다 — 새로 고르거나 넓히지 않는다.
            hits = self._arrange_reopened(
                q, _filter_scoped_hits(evidence_hits, ctx), terms=terms, path=lane_path
            )
        else:
            # 2겹: 색인이 아니라 원문 라인을 연다. 수집·정렬은 모든 답변 경로가 같은 함수다.
            hits, named_unresolved = self._collect_evidence(
                q, ctx, terms=terms, seed=extra_hits, path=lane_path
            )
            cue = _LAST_FILE_CUES.get()
            if cue is not None and cue.ambiguous:
                return self._file_choice_answer(cue, terms)

        if not hits and scoped:
            return Answer(
                "이전 답변이 근거로 쓴 원문을 현재 권한으로 다시 확인하지 못했습니다. "
                "추측으로 답하지 않습니다.",
                [],
                None,
                0.0,
                0,
                "no_hits",
                context_resolution="scoped_empty",
            )
        if not hits and self._specialist is not None:
            # **마스터 검색이 0건이어도 도구형 전문 봇은 스스로 찾을 수 있다.**
            #
            # 예전에는 여기서 곧바로 「찾지 못했습니다」 로 닫았다. 그래서 사람이
            # 쓴 말과 문서에 적힌 말이 다르기만 해도("미수금"↔"미회수") 읽을 수
            # 있는 문서를 옆에 두고 없다고 답했다. 검색 실패와 자료 부재를 같은
            # 것으로 취급한 셈이다(설계 §3-C).
            #
            # 근거는 **빈 채로** 넘긴다. 「검색 결과 없음」 같은 가짜 근거 한 줄을
            # 만들어 넣으면 근거 자리를 더 이상 믿을 수 없게 된다.
            outcome = self._ask_specialist(task, q, ctx, "")
            special = outcome.answer if outcome is not None and outcome.ok else None
            if special is not None and not _specialist_documents_ok(special, ctx, self._store):
                outcome = _Outcome("unavailable", error_code="acl-source-violation")
                special = None
            if special is not None:
                citations = _specialist_citations(special, [], ctx)
                rendered, rendered_model, rendered_cost, _ = self._render_specialist_answer(
                    special.text,
                    q,
                    model=model,
                    source_model=special.model,
                    source_cost_usd=special.cost_usd,
                    user_memory_prompt=ctx.user_memory_prompt,
                )
                logger.info(
                    "answer ok(전문가·빈 seed) ws=%s specialist=%s srcs=%d",
                    ctx.workspace,
                    special.specialist,
                    len(citations),
                )
                return Answer(
                    _strip_blanket_lead(rendered),
                    citations,
                    rendered_model,
                    rendered_cost,
                    0,
                    "answered",
                    specialist=special.specialist,
                    format_retry_count=int(getattr(special, "format_retry_count", 0) or 0),
                    subject_terms=list(terms or []),
                    context_resolution="specialist_search",
                    required_capability=str(getattr(task, "required_capability", "") or ""),
                    attempted_specialists=list(outcome.attempted),
                    evidence_refs=_specialist_evidence_refs(special, [], self._store.root),
                )
            # 전문 봇도 못 찾았다. **「찾지 못했다」 와 「없다」 를 구분해서** 남긴다.
            logger.info(
                "answer no_hits(전문가도 못 찾음) q=%r ws=%s code=%s",
                q,
                ctx.workspace,
                outcome.error_code if outcome else "-",
            )
            if (
                outcome is not None
                and outcome.status not in ("success",)
                and not self._may_fall_back_to_master(ctx, outcome)
            ):
                return self._specialist_no_hits(outcome, q, ctx, terms=terms, task=task)

        if not hits and named_unresolved:
            # 지목한 파일이 있는데 본문을 못 썼다. 「근거 없음」 이 아니라 **그 파일과 이유**다 —
            # 사람이 할 일(원본 확인·재변환·기다림)이 이유마다 다르다(B-111 E).
            return Answer(
                with_unconfirmed(
                    "지목한 파일의 본문을 이번 답변 근거로 쓰지 못해 추측으로 답하지 않습니다.",
                    named_unresolved,
                ),
                [],
                None,
                0.0,
                0,
                "no_hits",
            )
        if not hits:
            # 3겹: 근거가 없으면 **다른 질문에 답하지 않는다.** 예전엔 최근 원문 요약으로 폴백했는데,
            # 아카이브와 무관한 질문에도 그럴듯한 딴 얘기를 내놓아 더 나빴다.
            titles = self._store.titles(ctx)
            logger.info(
                "answer no_hits q=%r terms=%r ws=%s titles=%d", q, terms, ctx.workspace, len(titles)
            )
            if not titles or getattr(ctx, "in_channel", False):
                return self._no_evidence(ctx, terms=terms, had_documents=bool(titles))
            listed = "\n".join(f"• {t}" for t in titles[:20])
            more = f"\n… 외 {len(titles) - 20}건" if len(titles) > 20 else ""
            return Answer(
                f"「{q}」에 해당하는 원문을 아카이브에서 찾지 못했습니다. 추측으로 답하지 않습니다.\n\n"
                f"열람 가능한 문서:\n{listed}{more}\n\n"
                "• 최근 대화 정리가 필요하면 `요약` 또는 `이번주 진행상황`\n"
                "• 판단·권고가 필요하면 그대로 물어보세요 (예: 「어느 방향이 나을까?」)\n"
                "• 봇 연결·수집 상태는 `상태`\n\n" + SCOPE_ASK,
                [],
                None,
                0.0,
                0,
                "no_hits",
            )

        # 기본 근거는 변환된 텍스트다. 이미지 원본은 아래에서 같은 채널의 정확한 파일로
        # 식별되고 OCR·PII 검사를 통과한 경우에만 시각 입력으로 추가한다.
        withheld, attachment_notes = _withheld_attachments(self._store.root, hits)
        partial = _partial_attachments(self._store.root, hits)
        visual = _visual_originals(self._store.root, hits)
        prompt = with_prior_answer(f"<원문>\n{_evidence_block(hits)}\n</원문>\n\n질문: {q}", task)
        # 「표로」·`artifact.layout=table` 은 답변 모델에도 닿아야 한다. Canvas 선택만 바꾸면
        # 모델은 Slack 목록 규칙대로 글머리표를 쓰고 Canvas 는 그것을 옮길 뿐이다.
        prompt = _with_table_directive(prompt, q, task)
        note_block = _attachment_note_block(attachment_notes)
        if note_block:
            prompt = f"{prompt}\n\n{note_block}"
        specialist_evidence = _evidence_block(hits)
        if note_block:
            specialist_evidence = f"{specialist_evidence}\n\n{note_block}"
        # 전문가에게 먼저 묻는다. **근거는 이미 권한을 통과한 것뿐**이고(위 검색이
        # `visible_docs` 로 걸렀다), 출처는 아래에서 우리가 붙인다 — 전문가는
        # 문장만 돌려준다(원칙 2·3).
        #
        # 전문가가 없거나 못 답하면 `None` 이고, 그때 마스터가 그대로 답한다.
        if self._specialist is not None:
            # **시각 근거가 있어도 전문 봇이 답한다.** 예전에는 `not visual.any`
            # 일 때만 불렀다 — 이미지 원본이 하나라도 선택되면 마스터 LLM 이
            # 이미지를 직접 읽고 답했고, 이미지 PDF 가 많은 업무에서는 그 길이
            # 「업무 답변은 전문 봇만」 규칙의 가장 큰 구멍이었다(설계 §6.5).
            outcome = self._ask_specialist(task, q, ctx, specialist_evidence, visual=visual.blocks)
            special = outcome.answer if outcome is not None and outcome.ok else None
            if special is not None and not _specialist_documents_ok(special, ctx, self._store):
                outcome = _Outcome("unavailable", error_code="acl-source-violation")
                special = None
            if special is not None:
                citations = _specialist_citations(special, hits, ctx)
                citations += _attachment_source_links(hits)
                rendered, rendered_model, rendered_cost, _ = self._render_specialist_answer(
                    special.text,
                    q,
                    model=model,
                    source_model=special.model,
                    source_cost_usd=special.cost_usd,
                    cache_scope=_response_cache_scope(
                        ctx,
                        hits,
                        self._store.root,
                        namespace=self._response_cache_namespace,
                    ),
                    user_memory_prompt=ctx.user_memory_prompt,
                )
                logger.info(
                    "answer ok(전문가) ws=%s specialist=%s model=%s hits=%d srcs=%s",
                    ctx.workspace,
                    special.specialist,
                    special.model,
                    len(hits),
                    citations,
                )
                return Answer(
                    with_unconfirmed(_strip_blanket_lead(rendered), named_unresolved),
                    citations,
                    rendered_model,
                    rendered_cost,
                    len(hits),
                    "answered",
                    specialist=special.specialist,
                    format_retry_count=int(getattr(special, "format_retry_count", 0) or 0),
                    guardrail_result=_guardrail_result(self._store.root, hits),
                    withheld=withheld,
                    attachment_notes=attachment_notes,
                    partial_attachments=partial,
                    required_capability=str(getattr(task, "required_capability", "") or ""),
                    attempted_specialists=list(outcome.attempted),
                    evidence_refs=_specialist_evidence_refs(special, hits, self._store.root),
                    attachment_refs=_attachment_refs(self._store.root, hits),
                    subject_terms=list(terms or []),
                    context_resolution="transmitted_evidence",
                )
            if not self._may_fall_back_to_master(ctx, outcome):
                return self._unavailable(outcome, hits=len(hits), terms=terms, task=task)

        if not self._master_answers_allowed(ctx):
            return self._unavailable(
                _Outcome("unavailable", error_code="specialist-layer-missing"),
                hits=len(hits),
                terms=terms,
                task=task,
            )

        # 전문 봇 계층이 없는 설치의 길이다(위 `summarize()` 와 같다).
        user_content: str | list[dict] = prompt
        if visual.any:
            user_content = [{"type": "text", "text": prompt}, *visual.blocks]
        messages = [
            Message("system", _with_user_memory(self._prompts.answer, ctx)),
            Message("user", user_content),
        ]
        try:
            resp = self._router.complete(
                messages,
                model=model,
                sensitivity=self._sensitivity,
                max_tokens=self._output_limit(1024),
                cache_scope=_response_cache_scope(
                    ctx,
                    hits,
                    self._store.root,
                    namespace=self._response_cache_namespace,
                ),
            )
        except (UnknownModel, ModelNotAllowed) as e:
            return Answer(f"모델 선택 오류: {e}", [], model, 0.0, len(hits), "error")
        except CostLimitExceeded as e:
            return Answer(
                f"오늘 LLM 사용 한도에 도달했습니다. ({e})", [], model, 0.0, len(hits), "error"
            )

        answer_text = with_unconfirmed(_strip_blanket_lead(resp.text.strip()), named_unresolved)
        citations = _hit_citations(hits, ctx, answer_text)
        citations += _attachment_source_links(hits)
        # 4겹: 질문·답변·근거를 전부 남긴다.
        logger.info(
            "answer ok ws=%s user=%s model=%s hits=%d cost=$%.4f q=%r srcs=%s",
            ctx.workspace,
            ctx.role,
            resp.model,
            len(hits),
            resp.cost_usd,
            q,
            citations,
        )
        # API 가 붙인 구조화된 인용(페이지 포함). 모델이 쓴 문장이 아니라서
        # 우리가 지어낸 출처가 아니라는 점이 중요하다.
        citations += documents.citation_lines(getattr(resp.raw, "content", None))
        evidence_refs = refs_from_hits(hits, self._store.root)
        return Answer(
            answer_text,
            citations,
            resp.model,
            resp.cost_usd,
            len(hits),
            "answered",
            terms=list(terms or []),
            withheld=withheld,
            attachment_notes=attachment_notes,
            partial_attachments=partial,
            evidence_refs=evidence_refs,
            attachment_refs=_attachment_refs(self._store.root, hits),
            subject_terms=list(terms or []),
            context_resolution="transmitted_evidence",
        )
