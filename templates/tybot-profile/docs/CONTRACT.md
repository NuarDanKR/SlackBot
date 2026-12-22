# 업무 코드 계약 tybot-business/v1

TYBot 은 질문마다 승인된 판의 `business/handler.py` 에 있는 `handle(request)` 를 부릅니다.
코드는 서버의 격리 컨테이너(Python 3.12, 네트워크 없음, 읽기 전용 파일시스템, CPU 1·메모리 512MB)
안에서 돕니다. Slack·LLM·DB·아카이브에는 접근하지 못합니다. 결과는 TYBot 이 검사한 뒤 답변
모델에 「업무 코드 결과」로 넣습니다.

## 요청

```json
{"schema": "tybot-business-request/v1", "request_id": "임의 문자열", "bot": "example-bot",
 "version": "0.1.0", "question": "질문 원문(capabilities 에 question 이 있을 때만, 아니면 빈 값)",
 "context": {"workspace": "워크스페이스 키", "channel": "채널 ID 또는 빈 값",
             "requester": {"slack_user": "Slack 사용자 ID", "employee_id": "사번 또는 빈 값"}},
 "deadline_ms": 10000}
```

사번은 확인된 경우 기본으로 전달됩니다(오너 결정). 사번이 꼭 필요하면 `capabilities` 에
`requires_employee_id` 를 넣으세요. 사번이 확인되지 않은 질문은 코드를 부르지 않습니다.
사번·질문을 로그나 파일에 남기지 마세요.

## 결과

```json
{"status": "ok", "summary": "사람이 읽을 한두 줄", "data": {"total": 3600}, "error_code": ""}
```

- `status`: `ok`(답에 쓸 결과) · `not_applicable`(내 일이 아님 — TYBot 이 평소처럼 답함) · `error`
- `summary`: `ok` 이면 필수, 2000자 이하
- `data`: JSON 객체. 결과 전체 크기는 `max_result_bytes`(최대 65,536바이트) 이하
- `error_code`: 소문자·숫자·하이픈 40자 이하(선택)
- 예외를 던지면 `handler-exception` 으로 바뀌고 TYBot 은 결과 없이 답하며 그 사실을 밝힙니다
- 시간 상한(`timeout_seconds`, 1~60초)을 넘기면 결과를 버립니다

결과 본문은 기본으로 저장하지 않습니다. TYBot 은 소요 시간·크기·결말만 기록합니다.
결과에 들어간 개인정보 형식(전화번호·주민번호 등)은 모델에 넣기 전에 가려집니다.

## bot.toml `[business]`

| 키 | 값 |
|---|---|
| `runtime` | `python312` 만 |
| `handler` | `business/handler.py` 고정 |
| `timeout_seconds` | 1~60, 기본 10 |
| `max_result_bytes` | 1024~65536, 기본 16000 |
| `capabilities` | `question`, `requires_employee_id` |

`network`·`llm`·`secrets`·`write`·`retain_result` 는 아직 열지 않았습니다. 적으면 제출이 거절됩니다.
`business/` 에는 `.py .json .md .txt .csv` 파일만 두고, 외부 패키지(requirements.txt)는 아직 쓸 수 없습니다.

## 확인

```
python scripts/validate.py
python -m unittest discover -s tests
python scripts/tybot_runner.py --once < request.json
```

서버는 제출한 태그에서 검역한 파일 묶음을 그대로 빌드하고 `tests/business_cases.json` 을
네트워크 없는 컨테이너에서 다시 돌립니다. 실패하면 빌드 실패로 표시되고 승인할 수 없습니다.
관리자가 승인하면 배포되고, 콘솔에서 상태(빌드·승인·실행·health)를 볼 수 있습니다.
