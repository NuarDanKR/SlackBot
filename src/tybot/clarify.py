"""되묻기(확인 질문)의 **공통 문구·판정** — 한 곳(B-108 · B-112 3단계 · B-113).

되묻는 자리는 여럿이다 — 근거 0건 뒤 범위 확인(`SCOPE_ASK`), 채널 문맥에서 다시 찾을
질문이 모호할 때(`channel_context.resolve_tasks`), 질문에 맞는 파일이 여럿일 때
(`file_cues`, B-113), 앞으로 B-112 3단계의 대상·기간 모호성. 자리마다 문구와 판정을
따로 두면 한쪽 표시가 바뀌었을 때 다음 턴의 「범위 보충」 판정(`awaiting_clarification`)이
조용히 어긋난다. 그래서

- 되물음 끝 줄의 표시는 `CONFIRM_MARK`(`audit.CONFIRM_MARK`) 하나
- 후보를 보여 주는 되물음은 `ask(lead, choices, question)` 하나
- 「이 답이 되물었나」 는 `clarification_line(text)` 하나 — `Answer.awaiting_clarification`·
  QA 기록·다음 턴 분해기 문맥이 모두 이 값을 본다

후보 목록에는 **요청자가 지금 볼 수 있는 것만** 넣는다 — 이 모듈은 권한을 판정하지 않으므로
호출부가 이미 거른 후보만 넘긴다(원칙 3). 봇 답변 문장은 후보가 되지 않는다(원칙 1).
"""

from __future__ import annotations

from .audit import CONFIRM_MARK

#: 근거 0건 답변 끝의 범위 확인(B-108). 이어진 짧은 답은 원래 질문의 범위 보충이다.
SCOPE_ASK = (
    "찾을 범위를 알려 주시면 그 범위로 다시 찾습니다 — 대상(현장·팀·문서 이름)이나 "
    "기간(예: 2026년 11월)을 이어서 답해 주세요."
)
#: 후보 목록 상한. 더 많으면 사람이 고르지 못한다 — 앞에서 자른다.
MAX_CHOICES = 5


def ask(lead: str, choices, question: str) -> str:
    """후보를 보여 주고 되묻는 답 한 벌. 끝 줄은 언제나 `확인 질문: …` 이다.

    `lead` 는 왜 되묻는지(임의로 고르지 않는다는 사실), `choices` 는 구분 가능한 후보
    (이미 권한으로 거른 것), `question` 은 사람이 답할 한 문장.
    """
    listed = [str(c).strip() for c in choices or () if str(c or "").strip()]
    listed = list(dict.fromkeys(listed))[:MAX_CHOICES]
    body = str(lead or "").strip()
    if listed:
        body = f"{body}\n\n" + "\n".join(f"• {c}" for c in listed)
    return f"{body}\n\n{CONFIRM_MARK} {str(question or '').strip()}"


def clarification_line(text: str) -> str:
    """답에서 **되물음 줄만** 고른다. 없으면 빈 값.

    부분 답변의 되물음은 답 맨 끝 한 줄이다. 답 전체를 다음 턴 문맥에 실으면 확인한 내용
    (봇 출력)이 지칭 해석 자리로 넘어가고, 정작 물음은 길이 제한에 잘린다.
    """
    for line in reversed(str(text or "").splitlines()):
        stripped = line.strip().strip("_*").strip()
        if stripped.startswith(CONFIRM_MARK):
            return stripped
        if SCOPE_ASK in stripped:
            return SCOPE_ASK
    return ""


__all__ = ["CONFIRM_MARK", "MAX_CHOICES", "SCOPE_ASK", "ask", "clarification_line"]
