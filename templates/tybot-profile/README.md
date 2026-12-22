# TYBot 업무 봇 개발

1. 개인 GitHub 계정을 만듭니다. https://github.com/signup
2. 이 폴더를 IDE에서 열고 AI 에이전트에게 AGENTS.md와 README.md를 읽게 합니다.
3. bot.toml의 key와 이름, 모델을 확인하고 prompts/answer.md에 업무 지침을 적습니다.
4. tests/cases.json에 가짜 질문과 기대 결과를 추가합니다.
5. python scripts/validate.py로 파일 형식을 검사합니다. 기대 답변의 정확성은 별도 검토합니다.
6. 개인 GitHub 저장소에 올리고 version과 같은 태그를 붙입니다. 0.1.0이면 v0.1.0입니다.
7. 콘솔 봇 관리에서 저장소를 연결하고 태그를 제출합니다.
8. 관리자가 프롬프트와 설정을 검토해 적용합니다. 봇 재시작 후 런타임 상태를 확인합니다.

AI 요청 예시

> AGENTS.md를 읽고 자재 일정 질의용 봇 지침과 가짜 시험 사례를 만들어 줘.
> 검사 결과와 변경 파일을 보여 줘.

bot.toml은 필수 Manifest입니다. Slack 앱 연결은 관리자가 콘솔에서 설정합니다.
사번은 승인된 도구 서버에 기본 전달됩니다. 도구 결과 본문 보존과 LLM 사용은 관리자 승인 대상입니다.
