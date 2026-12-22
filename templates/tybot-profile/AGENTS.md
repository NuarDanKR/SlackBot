# TYBot 공유 런타임 봇 개발 규칙

작업 전에 README.md와 bot.toml을 읽습니다.

- SlackBot의 원문 보존·출처·현재 ACL·시크릿 보호 원칙을 따릅니다.
- 질문·답변·digest를 원문으로 재수집하지 않습니다. 후속 근거는 현재 ACL로 재개방한 EvidenceRef를 사용합니다.
- Slack 연결·ACL·검색·LLM 게이트웨이·비용·감사는 공유 WorkspaceBot이 담당합니다.
- 사내 사실은 제공된 원문으로만 답하고 숫자·날짜·고유명사를 추론하지 않습니다.
- 실제 대화·문서·사번·개인정보·토큰을 저장소와 시험 자료에 넣지 않습니다.
- 봇마다 별도 대화 런타임을 만들지 않습니다. 업무 도구 서버는 B-114 관리자 승인을 거칩니다.
- LLM이 필요한 도구는 관리자 승인 범위 안에서 공통 게이트웨이를 사용합니다.
- 쓰기 도구는 대상·내용·분량을 보여 주고 질문자의 확인 후 실행합니다.
- 업무 코드는 business/handler.py의 handle(request)에만 씁니다. docs/CONTRACT.md의 요청·결과 계약을 지킵니다.
- 업무 코드는 표준 라이브러리만 쓰고 네트워크·파일 쓰기·Slack·LLM 호출을 하지 않습니다.
- 사번·질문·결과를 로그·파일에 남기지 않습니다. 예외 메시지에 입력값을 넣지 않습니다.
- scripts/tybot_runner.py는 고치지 않습니다.
- 변경 후 python scripts/validate.py와 python -m unittest discover -s tests를 실행하고 사람이 변경을 검토합니다.
- 명시적 요청을 받은 뒤 커밋·push하며 force push는 금지합니다.
