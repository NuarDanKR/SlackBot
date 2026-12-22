# TYBot 업무 봇 개발

1. 개인 GitHub 계정을 만듭니다. https://github.com/signup
2. 이 폴더를 IDE에서 열고 AI 에이전트에게 AGENTS.md와 README.md를 읽게 합니다.
3. bot.toml의 key와 이름, 모델을 확인하고 prompts/answer.md에 업무 지침을 적습니다.
4. business/handler.py에 업무 코드를 씁니다. 계약은 docs/CONTRACT.md입니다.
   업무 코드가 필요 없으면 bot.toml의 [business] 절과 business/ 폴더를 지웁니다.
5. tests/cases.json에 답변 시험 사례를, tests/business_cases.json에 업무 코드 가짜 사례를 넣습니다.
6. python scripts/validate.py와 python -m unittest discover -s tests로 검사합니다.
7. 개인 GitHub 저장소에 올리고 version과 같은 태그를 붙입니다. 0.1.0이면 v0.1.0입니다.
8. 콘솔 봇 관리에서 저장소를 연결하고 태그를 제출합니다. 서버가 검역한 파일로 격리 빌드하고
   가짜 사례를 다시 돌립니다. 콘솔에서 빌드 상태를 확인합니다.
9. 빌드가 끝나면 다른 관리자가 지침·설정·업무 코드를 검토해 승인합니다. 승인된 판이 격리
   배포됩니다. 관리자가 콘솔 「TYBot 연결」에서 워크스페이스를 고르면 별도 Slack 앱 없이
   TYBot이 그 판의 업무 코드를 부릅니다. 자기 Slack 앱으로 쓰려면 봇 재시작 후 반영됩니다.

AI 요청 예시

> AGENTS.md를 읽고 자재 일정 질의용 봇 지침과 가짜 시험 사례를 만들어 줘.
> 검사 결과와 변경 파일을 보여 줘.

bot.toml은 필수 Manifest입니다. Slack 앱 연결(선택)과 TYBot 연결은 관리자가 콘솔에서 설정합니다.
scripts/tybot_runner.py는 서버가 내려주는 계약 코드입니다. 수정해도 서버는 자기 사본을 씁니다.
사번은 승인된 업무 코드에 기본 전달됩니다. 결과 본문 보존·네트워크·LLM 사용은 아직 열려 있지 않습니다.
