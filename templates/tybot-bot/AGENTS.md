# TYBot 서브봇 개발 규칙

이 저장소는 TYBot 프로젝트의 서브봇 템플릿입니다. Codex·Claude Code 등 AI 개발
에이전트는 작업 전에 이 파일과 `README.md`, `tybot-specialist.toml`을 먼저 읽습니다.

## 반드시 지킬 경계

1. 입력은 Master가 권한 확인을 끝낸 질문과 근거뿐입니다. Slack·사내 DB·중앙 아카이브를
   직접 조회하거나 쓰는 기능을 만들지 않습니다.
2. 근거에 없는 사내 사실을 만들지 않습니다. 근거가 부족하면 부족하다고 답합니다.
3. 출력은 답변 본문만 반환합니다. `출처:`·Slack 링크·파일 경로는 Master가 붙입니다.
4. 질문·근거·답변·사용자 정보를 파일, DB, 로그에 저장하지 않습니다. 봇 답변을 다음
   답변의 근거나 학습 데이터로 다시 사용하지 않습니다.
5. 토큰·API 키·운영 URL·`.env`·실제 업무 내용·개인정보를 저장소에 넣지 않습니다.
6. 금액·날짜·기관명·사람 이름은 근거 그대로 사용하고 추론·반올림하지 않습니다.
7. 인터넷 인바운드 포트, Dockerfile, 심볼릭 링크, 서브모듈을 추가하지 않습니다.

## 파일별 규칙

- `tybot-specialist.toml`: 서버가 읽는 필수 Manifest입니다. 필드를 추가·삭제하지 말고 값만
  수정합니다. `version`은 Git 태그와 같아야 합니다(`0.1.0` ↔ `v0.1.0`).
- `contract/prompts/system.md`: Master 종속 봇의 역할과 답변 제한을 작성합니다.
- `contract/tests/cases.json`: 가짜 시험 데이터만 사용합니다.
- `service/src/tybot_bot/answer.py`: 독립 실행 봇의 업무 로직입니다.
- `service/src/tybot_bot/wire.py`, `server.py`: TYBot 통신 규격이므로 요청 없이 수정하지 않습니다.

## AI 에이전트 작업 순서

1. 요청과 관련 파일을 읽고 변경 범위를 짧게 설명합니다.
2. 한 번에 한 기능만 작게 수정합니다.
3. 아래 검사를 실행하고 실패하면 원인을 고칩니다.
4. 변경 파일과 검사 결과를 사람에게 보여 줍니다.
5. 사람의 명시적 요청 없이 커밋·push·배포하지 않습니다. force push는 금지합니다.

```bash
python scripts/validate_contract.py
python -m unittest discover -s service/tests
```

독립 실행 봇은 두 검사를 모두 실행하고, Master 종속 봇도 계약 검사를 반드시 실행합니다.
