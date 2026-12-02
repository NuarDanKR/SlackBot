"""여기가 **봇이 하는 일**입니다. 이 파일을 고쳐 봇을 만드세요.

`answer()` 는 Master 가 보낸 질문과 근거를 받아 답변 문장과, 그 답이 기댄 근거
`id` 목록을 돌려줍니다.

## 규칙 (어기면 Master 가 답을 버립니다)

1. **받은 근거만 씁니다.** 근거에 없는 사실·숫자·날짜·사람 이름을 지어내지 않습니다.
   근거가 부족하면 부족하다고 답합니다.
2. **출처·링크를 붙이지 않습니다.** `출처:`, Slack 링크, 파일 경로는 Master 가 붙입니다.
3. **아무것도 저장하지 않습니다.** 질문·근거·답변을 파일이나 DB 에 남기지 않습니다.
4. **사내 DB·아카이브·Slack 을 직접 부르지 않습니다.** 필요한 자료는 Master 가 근거로 줍니다.

LLM 을 부르려면 `config.secret("provider")` 로 키를 읽으세요(키는 서버가 파일로 넣어
줍니다). 저장소에 키를 넣지 않습니다.
"""
from __future__ import annotations

from .wire import Evidence


def answer(question: str, evidence: tuple[Evidence, ...]) -> tuple[str, list[str]]:
    """예시: 첫 번째 근거를 그대로 요약 없이 돌려준다. **바꾸세요.**"""
    first = evidence[0]
    text = f"받은 근거에 따르면 다음과 같습니다. {first.text.strip()}"
    return text, [first.id]
