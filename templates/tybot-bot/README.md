# TYBot 서브봇 개발 템플릿

콘솔에서 내려받은 이 폴더를 Codex·Claude Code 같은 AI 개발 에이전트로 수정해 TYBot에
붙이는 템플릿입니다. 먼저 개인 [GitHub 계정](https://github.com/signup)을 만들고, 이 폴더를
자기 GitHub 저장소에 올립니다. 회사 공용 계정이나 회사 Git 조직 초대는 필요하지 않습니다.

AI 에이전트에게 첫 요청을 보낼 때는 이렇게 시작하세요.

```text
AGENTS.md와 README.md를 먼저 읽어 줘.
내가 만들 봇은 <업무 설명>이야. 규칙을 지키면서 필요한 파일만 수정하고,
검사와 테스트를 실행한 뒤 변경 내용을 보여 줘. 아직 커밋과 push는 하지 마.
```

`AGENTS.md`는 모든 AI 에이전트의 공통 규칙이고, `CLAUDE.md`는 Claude Code가 처음 읽는
안내입니다. 두 파일은 SlackBot 본 프로젝트의 원문·권한·시크릿 원칙을 이 템플릿에 맞게
옮긴 것이므로 삭제하지 않습니다.

## 먼저 — 봇 등록

개발자는 콘솔 **운영 > 봇 관리 > 봇 추가** 에서 자신이 개발할 봇을 직접 등록합니다.
담당자는 본인으로 고정되고, 본인에게 허용된 워크스페이스만 고를 수 있습니다. 관리자는
다른 개발자를 담당자로 지정할 수도 있습니다. 등록할 때 정하는 것:

| 항목 | 뜻 |
|---|---|
| 봇 키 | 영문 소문자·숫자·하이픈. `tybot-specialist.toml` 의 `key` 와 같아야 합니다 |
| 담당 개발자 | 여러분(콘솔 계정이 있어야 합니다) |
| 실행 형태 | 아래 둘 중 하나 |
| 저장소 주소 | 이 템플릿으로 만든 저장소의 `https://github.com/...` 주소 |
| 쓸 워크스페이스 | 이 봇이 쓰일 곳 |

## 실행 형태 두 가지

| | Master 종속 | 독립 실행 |
|---|---|---|
| 만드는 것 | `contract/` (프롬프트·규칙·시험 사례)만 | `contract/` + `service/` (Python 코드) |
| 실행 | Master 가 규칙을 불러 직접 답합니다 | 서버의 격리된 공간에서 따로 돕니다 |
| 언어 | 없음 | **Python 3.12** (표준 라이브러리 우선) |

어느 쪽이든 **절대 경계**는 같습니다.

- 입력은 Master 가 보낸 **질문과 권한 필터를 마친 근거**뿐입니다
- 출력은 **답변 문장뿐**입니다. `출처:`·Slack 링크·파일 경로를 넣지 않습니다(Master 가 붙임)
- 질문·근거·답변을 **저장하지 않습니다**
- 사내 DB·아카이브·Slack 을 **직접 부르지 않습니다**
- 토큰·API 키·운영 URL 을 저장소에 넣지 않습니다(서버가 파일로 넣어 줍니다)
- 근거가 없거나 실패하면 Master 가 대신 답합니다 — 억지로 답하지 마세요

## 구성

```
AGENTS.md                    Codex 등 AI 에이전트 공통 규칙
CLAUDE.md                    Claude Code 시작 규칙
tybot-specialist.toml        봇 정보(키·이름·분야·버전). 필드를 더하거나 빼지 않습니다
contract/prompts/system.md   봇의 역할과 제한
contract/tests/cases.json    계약 시험 사례(실제 업무 내용 넣지 않기)
scripts/validate_contract.py 계약 검사
service/                     (독립 실행만) Python 서비스
  src/tybot_bot/answer.py    ← 봇의 일은 여기에 씁니다
  src/tybot_bot/wire.py      Master 와의 규격. 고치지 마세요
  src/tybot_bot/server.py    Unix socket HTTP 서버. 고칠 일이 거의 없습니다
  src/tybot_bot/config.py    설정·비밀값(파일로 받음)
  tests/                     python -m unittest discover -s service/tests
```

## 개발 순서

1. AI 에이전트가 `AGENTS.md`·`CLAUDE.md`·이 README를 읽게 합니다
2. `tybot-specialist.toml` 의 `key`·`name`·`domain`·`version` 을 확인합니다. 콘솔에서
   「이 봇용 템플릿」을 받았다면 실행 형태까지 이미 맞춰져 있습니다
3. `contract/prompts/system.md` 에 역할과 제한을 씁니다
4. `contract/tests/cases.json` 에 시험 사례를 넣습니다 — **실제 업무 내용·개인정보는 넣지 않습니다**
5. 독립 실행 봇은 `service/src/tybot_bot/answer.py` 를 고칩니다
6. 검사:
   ```bash
   python scripts/validate_contract.py          # Master 종속(v1)·독립 실행(v2) 공통
   python -m unittest discover -s service/tests
   ```
   개발 PC 에서 직접 띄워 보려면(127.0.0.1 에만 열림):
   ```bash
   mkdir credentials && echo dev-only-secret > credentials/hmac
   CREDENTIALS_DIRECTORY=credentials TYBOT_BOT_DEV_PORT=8790 PYTHONPATH=service/src python -m tybot_bot.server
   ```
7. 커밋하고 **버전 태그**를 붙입니다(`v0.1.0` — `tybot-specialist.toml` 의 `version` 과 같게).
   태그는 한 번 붙이면 옮기지 않습니다. 고치려면 새 버전을 냅니다
8. 콘솔 **운영 > 봇 관리**(개발자에게는 「내 봇」)에서 봇을 골라 「버전 제출」 에 태그를 넣습니다
9. 서버 실행기가 1분 안에 저장소를 가져와 검사·빌드합니다. 「빌드 완료」 가 되면 **배포 요청**
10. 실행기가 시험 실행(상태 확인 `/v1/health`)을 합니다. 통과하면 **다른 관리자**가 승인하고,
   그때부터 서버에서 돕니다. 끄려면 「중지」

> Master 종속 봇은 8번에서 계약 검사까지 합니다(서버에서 따로 돌지 않습니다).
> 독립 실행 봇이 서버에서 돌더라도, **Master 가 사용자 질문을 이 봇에 보내는 연결은 아직
> 준비 중**입니다. 지금은 배포·실행·상태 확인까지입니다.

### 의존성이 필요하면 (독립 실행)

맨 위에 `requirements.txt` 를 두되 **모든 패키지를 버전·해시로 고정**합니다.
해시가 없거나 `>=` 처럼 열린 버전, `-r`·`--index-url`·Git·URL 참조는 서버가 거절합니다.

```bash
pip install pip-tools
pip-compile --generate-hashes -o requirements.txt requirements.in
```

서버는 wheel 만 설치합니다(설치 중 코드를 실행하는 sdist 는 받지 않습니다).
가능하면 표준 라이브러리만 쓰세요.

## 독립 실행 봇이 받는 것

서버가 정해 넣어 주므로 코드에 적지 않습니다.

| 이름 | 뜻 |
|---|---|
| `TYBOT_SOCKET` | Master 가 부르는 Unix socket 경로 |
| `TYBOT_HMAC_FILE` | Master 와 공유하는 서명 키 파일 |
| `TYBOT_BOT_VERSION` | 승인된 버전(서버가 빌드할 때 넣음) |

실행 명령은 `python -m tybot_bot.server` 로 **고정**입니다(매니페스트 `entrypoint` 도 이 값만
받습니다). 서버는 읽기 전용 컨테이너, 네트워크 차단(`network_profile = "none"`)이 기본입니다.

포트를 열지 않습니다. Dockerfile 을 넣지 않습니다 — 서버가 정해진 Python 이미지로 빌드합니다.
의존성이 꼭 필요하면 `service/requirements.txt` 에 **버전을 고정해** 적고 관리자와 먼저 상의하세요.

## 비공개 저장소

비공개로 만들어도 됩니다. 등록할 때 「비공개」 를 표시하면, 배포 단계에서 서버가 읽을 수
있도록 **읽기 전용 배포 키**를 따로 등록합니다. 개인 토큰을 저장소 주소에 붙이지 마세요.
