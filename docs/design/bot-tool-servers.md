# 봇별 도구 서버 — 대화는 공통 런타임, 업무 도구는 승인된 도구 서버 (B-114)

_2026-12-22 · 상태: 오너 승인 설계, 구현 진행중_

> **오너 결정(2026-12-18).** B-105 의 「새 봇은 별도 프로세스를 갖지 않는다」를 다음으로 고친다.
>
> - **대화는 공통 런타임만.** Slack 연결·질문자 권한·대화용 LLM 호출·비용 한도·답변 기록·감사는
>   공통 `WorkspaceBot` 이 맡는다. 봇마다 Socket Mode·LLM gateway·archive writer 를 두지 않는다(B-105 그대로).
> - **업무 도구는 승인된 도구 서버로.** 봇마다 다른 계산·외부 시스템 조회·MCP·RPA 는
>   봇 개발자가 **별도 git 저장소**에서 만드는 도구 서버로 돌린다.
> - 도구 서버는 **봇이 도는 같은 서버**에서 돌린다. 사내 시스템(ERP 등)은 같은 망에 있다.
>
> 서브 봇 개발은 봇마다 따로 하고 별도 git 으로 관리한다. 개발 템플릿을 준다.

관련: [B-105 공유 런타임](shared-runtime-auto-digest.md) §A ·
[전문 봇 격리 실행](specialist-runtime-v2.md) · [v3 도구 계약](specialist-v3-tool-contract.md)

## 1. 왜 이렇게 나누나

서브 봇의 예: 법률 전문 봇(법률 MCP 조회), 자재 봇(자재 입찰 ERP 조회), RPA 성격 봇.
모두 **봇마다 다른 코드**가 필요하다. 그런데 B-104 의 독립 실행 봇은 봇마다 Slack 연결·LLM 호출·
비용·기록을 다시 만들었고, 그것이 B-105 에서 내린 이유다.

나누는 기준은 **무엇이 봇마다 다른가**다.

| | 봇마다 같다 → 공통 런타임 | 봇마다 다르다 → 봇 저장소 |
|---|---|---|
| 무엇 | Slack 수신·발신, 질문자 확인·ACL, 의도 판정, LLM 호출, 비용 한도, QA 기록, 근거 보기 | 프롬프트, 쓸 모델·도구 목록, 시험 질문, 업무 도구 코드 |
| 어디서 | `WorkspaceBot` 한 프로세스 | 선언(profile) + 도구 서버(격리 컨테이너) |
| 누가 고치나 | SlackBot 저장소 | 봇 개발자 |

**v3 와 방향이 반대다.** v3 는 전문 봇이 LLM 을 돌리며 *우리* 도구(검색)를 불렀다.
B-114 는 *우리* 런타임이 LLM 을 돌리며 *봇의* 도구를 부른다. LLM 루프·비용·기록이 한 곳에 남는다.

## 2. 신뢰 경계

도구 서버는 **남의 코드**다. 런타임 안에 들이지 않고 프로세스·사용자·네트워크로 떼어 놓는다.

도구 서버가 **갖지 않는 것**(계약 시험이 막는다):
- Slack 토큰, Socket Mode 연결 — `SocketModeHandler(` 허용 목록은 그대로다
- Anthropic 등 LLM 키, TYBot API 호출 권한
- `/etc/tybot`, archive, TYBot DB socket, Podman socket, 다른 봇의 secret
- 직접 Slack 에 쓰는 경로. 결과는 런타임에 돌려줄 뿐이고, 사람에게 보이는 것은 런타임이 쓴다

도구 서버가 **받는 것**:
- 그 도구 호출의 인자와 **서명된 호출 문맥**(§5)
- 관리자가 콘솔에서 넣은 **자기 secret 파일**(예: ERP 읽기 계정) — 읽기 전용 mount 하나
- 관리자가 승인한 **목적지로만** 나가는 네트워크(§4.3)
- LLM이 필요한 경우 승인된 도구에 한해 런타임이 공통 게이트웨이로 수행하는 모델 호출(§11)

도구 결과는 **신뢰하지 않는 데이터**로 다룬다. 크기 상한·스키마 검사 뒤 모델에 「도구 결과」로만
넣고, 결과 안의 지시문은 따르지 않는다(기존 근거 주입 방어와 같은 원칙).

## 3. 봇 저장소와 템플릿

옛 `templates/tybot-bot/` 에서 **`contract/` 를 살리고 `service/`(독립 실행 서버)를 뺀다.**
도구가 필요한 봇만 `tools/` 를 쓴다.

```
my-bot/
  bot.toml                 # 선언: key, 이름, 모델, 근거 정책, 쓸 도구, 프롬프트 파일
  prompts/answer.md        # 답변 지침 (검토된 태그에서만 들어온다 — §6)
  tests/cases.json         # 시험 질문과 기대(도구 호출 포함)
  tools/                   # 선택: MCP 도구 서버
    pyproject.toml | package.json
    src/...
    tool-manifest.toml     # 도구 목록·입출력 스키마·read/write·목적지·secret 이름
    tests/
  scripts/validate.py      # 로컬·CI 검사 (서버 검사와 같은 규칙)
  .github/workflows/check.yml
  AGENTS.md / CLAUDE.md    # 봇 개발 규칙(PII 금지, 쓰기 도구 규칙 등)
```

- `bot.toml` 은 `tybot-bot-profile/v1` 을 넓힌 것이다. 모르는 키는 거절한다(지금 validator 원칙).
- 도구 서버는 **MCP**(Streamable HTTP, Unix socket 위)로 말한다. 개발자는 공식 MCP SDK 를 쓴다.
  지원 언어는 빌더 허용 목록으로 시작한다: Python 3.12, Node 22.
- 템플릿은 콘솔 「봇 추가」에서 내려받는다(`/api/bot-template.zip` 재사용, 내용만 바꾼다).

## 4. 도구 서버

### 4.1 종류

| 종류 | 예 | 실행 | 등록 |
|---|---|---|---|
| hosted | 자재 ERP 조회, 계산, RPA | 이 서버의 격리 컨테이너 | 봇 저장소 태그 → 빌드 → 승인 |
| external | 외부 법률 MCP | 외부 | 관리자가 URL·인증 등록 |

external 도 **런타임이 MCP 클라이언트로** 직접 부른다. 지금 `specialist_mcp` 는 Anthropic MCP connector
(모델 회사 쪽에서 호출)를 쓰는데, 그러면 호출 기록·권한 검사가 우리 손을 떠나고 사내망 서버는 부를 수
없다. 두 종류를 같은 경로로 모은다. 외부로 나가는 질문 문장은 PII 표기와 함께 관리자가 승인한다.

### 4.2 실행 — 격리 실행기를 다시 쓴다

[specialist-runtime-v2](specialist-runtime-v2.md) 의 자산을 도구 서버로 옮긴다. 새로 짓지 않는다.

| 자산 | 도구 서버에서 |
|---|---|
| Podman 컨테이너, 이미지 digest 고정, 무시크릿 빌드 | 그대로 |
| 봇마다 다른 OS 사용자 | `toolsrv-<key>` |
| 고정 unit 템플릿(DB 값으로 unit 을 만들지 않음) | `tybot-toolserver@.service` 새로, 같은 규칙 |
| Unix socket 통신, 외부 포트 없음 | `/run/tybot-tools/<key>/mcp.sock` |
| 요청별 HMAC | 호출 문맥 서명(§5) |
| 헬스·자동 차단 | 그대로 |
| `tybot-bot-executor` reconcile | 도구 서버 대상으로 다시 켠다(B-114 번호로) |

자원 상한(기본): CPU 1, 메모리 512MB, 프로세스 128, 쓰기 가능 경로는 `/tmp` 만.

### 4.3 네트워크

기본은 `network_profile=none`. 사내 시스템을 불러야 하면 `tool-manifest.toml` 에 목적지
(호스트:포트)를 적고, **관리자가 콘솔에서 승인한 목적지만** 연다. 실행기가 그 사용자의
nftables 규칙으로 강제한다. 목적지를 바꾸는 태그는 다시 승인받는다.

## 5. 호출 흐름과 계약

```
질문 → 공통 런타임(질문자 확인·ACL) → 답변 모델(이 봇에 허용된 도구만 제시)
     → tool_use → 런타임이 검사(허용 도구? 질문자 허용? 예산?) → 도구 서버 호출
     → 결과 검사(크기·스키마) → 모델 → 답변 → QA 기록·근거 보기에 「도구 호출」 칸
```

- LLM 도구 루프는 `ToolSpecialist` 의 루프·`ToolBudget`·거절 문자열을 다시 쓴다.
- **호출 문맥**(도구 서버로 가는 헤더, HMAC 서명):
  `request_id`, `bot`, `workspace`, `channel`, `requester`(Slack ID + 사번),
  `deadline`, `idempotency_key`. 사번은 승인된 도구 서버의 호출 문맥에 기본으로 전달한다.
  도구 서버는 사번으로 **자기 시스템의 권한**을 적용한다
  (예: ERP 에서 그 사람이 볼 수 있는 현장만). 런타임은 profile 의 도구 ACL(어느 워크스페이스·채널·
  조직이 이 도구를 쓸 수 있나)을 먼저 본다. 둘 다 막는 쪽이 기본값이다. 사번이 확인되지 않으면
  사번 기반 권한이 필요한 호출은 거절한다. 사번은 모델 입력·답변·일반 로그에 넣지 않는다.
- 상한(기본, profile 에서 낮출 수만 있음): 호출 1건 10초(최대 60초), 답변 1건 도구 호출 8회,
  결과 64KB, 도구 서버별 동시 4건.
- 실패하면 **도구 없이 답하고** 「자재 현황 조회가 지금 안 돼서 빼고 답했습니다」처럼 밝힌다.
  도구 서버가 죽어도 그 봇의 다른 답변과 다른 봇은 그대로다.
- 기록: 도구 이름·민감값을 제거한 인자 요약·소요·결과 크기·성공 여부를 QA 기록과 콘솔
  「답변 기록」에 남긴다. 결과 본문은 기본적으로 저장하지 않는다. 보존이 필요한 도구만
  관리자 승인 후 마스킹한 본문을 최대 30일 보관한다. 마스킹이 불가능하면 보존하지 않는다.
  열람 권한을 확인하고 열람 기록을 남기며, 보존 기간이 지나면 본문을 삭제한다.

## 6. 프롬프트를 profile 에 넣는 조건 (B-105 개정)

지금 validator 는 프롬프트 문자열을 거절한다(콘솔에서 아무나 지시문을 바꾸지 못하게).
개정: **검토된 git 태그에서 온 프롬프트만** 받는다. profile 판에 `source = {repo, tag, commit, sha256}`
을 남기고, 콘솔에서 프롬프트를 직접 고치는 칸은 만들지 않는다(원문 편집 경로 금지와 같은 이유).

## 7. 쓰기 도구 (RPA)

`tool-manifest.toml` 에서 `mode = "write"` 인 도구는:
- 모델이 부른다고 바로 실행하지 않는다. 런타임이 질문자에게 **무엇을·어디에·얼마나**를 보여 주고
  Slack 버튼으로 확인받은 뒤 실행한다. 확인한 사람·시각·`idempotency_key` 를 감사에 남긴다.
- 오래 걸리는 작업은 접수 번호를 돌려주고, 끝나면 런타임이 그 스레드에 알린다.
- 4단계에서 연다. 그 전에는 validator 가 `write` 도구를 거절한다.

## 8. 개발자 흐름과 권한

1. 개발자(콘솔 개발자 계정)가 「봇 추가」 → 템플릿 내려받기 → 자기 git 저장소
2. 콘솔에서 저장소 연결(비공개면 읽기 전용 Deploy key — 기존 기능 재사용)
3. 태그 제출 → 서버가 가져와 검사(`bot.toml`·프롬프트·manifest) → 도구 이미지 빌드 → `cases.json` 시험 실행
4. 개발자가 「적용 요청」 → 웹콘솔에서 관리자 역할을 받은 별도 승인자가 프롬프트 차이·도구·목적지·secret 이름·사번 전달·LLM 사용·결과 보존 설정을 보고 승인
5. profile 판 적용 + 도구 서버 배포 → 재시작 뒤 「런타임」 칸에서 확인

| 할 일 | 개발자(자기 봇) | 관리자 |
|---|---|---|
| 봇 만들기·저장소 연결·태그 제출·시험 결과·자기 봇 로그 | O | O |
| 적용 요청 | O | O |
| 승인·적용·되돌리기, secret 입력, 목적지 승인, external MCP 등록 | X | O |

지금 `/api/bot-profiles` 쓰기는 전체 관리자 전용이다. 개발자에게는 **자기 봇의 초안·제출**만 연다.
승인 시 서버에서 웹콘솔 관리자 역할을 확인한다. 요청한 사람과 승인한 사람이 같으면
`check_separation`으로 거절한다. 관리자가 한 명이면 다른 사람이 제출한 요청을 승인할 수 있다.

## 9. 데이터 모델 (요지)

- `tool_server` — key, owner_bot, kind(hosted/external), image_digest | url, manifest(JSON), enabled, health
- `tool_server_destination` — key, host, port, approved_by, approved_at
- `tool_server_secret` — key, name, set_by, set_at (값은 파일로만, DB 에 두지 않는다)
- `tool_call_log` — request_id, bot, tool, 호출 주체의 내부 참조, ms, result_bytes, outcome
- `bot_profile` 판에 `tools`(허용 도구·ACL)와 `source`(repo/tag/commit) 칸
- 기존 `specialist_mcp` 는 external 로 옮기고 읽기 전용으로 남긴다

## 10. 단계

| 단계 | 내용 | 운영 영향 |
|---|---|---|
| 1 | 템플릿(contract 부분) · 태그 제출로 프롬프트·설정 적용 · 개발자 초안 권한 | 도구 없는 서브 봇을 개발자가 만든다 |
| 2 | 런타임 MCP 클라이언트 · external 읽기 도구 · profile `tools` · 도구 호출 기록 | 법률 MCP 같은 외부 도구 |
| 3 | hosted 읽기 도구 서버 · 격리 실행기 재가동 · 목적지 승인 · secret | 자재 조회 같은 사내 도구 |
| 4 | 쓰기 도구 확인 단계 · 비동기 작업 | RPA |

단계마다 계약 시험·전체 시험을 통과한 뒤 오너 확인을 받고 `master` 에 반영한다.

### 구현 진행 (2026-12-22)

운영 준비·첫 배포 인수 절차: [B-114 업무 코드 운영 준비](../deploy/b114-business-code.md).

**오너 범위 정리(2026-12-22).** RPA·법률 MCP·ERP는 개발자가 만들 수 있는 기능의 예시다.
개별 예시 연동은 이번 필수 구현 범위에서 제외한다. 성공 조건은 개발자가 템플릿을 내려받아
업무 코드를 개발하고, 콘솔에서 Git 저장소·태그를 제출하면 검역·관리자 승인·격리 배포를 거쳐
TYBot이 승인된 코드를 호출하고 결과를 답변에 사용하는 공통 경로다.
콘솔의 제출 방식은 저장소 연결과 태그 제출을 유지한다.
2026-12-22 후속 구현으로 공통 실행 계약·격리 빌드/배포·TYBot 호출 경로를 코드와 시험으로
연결했다(아래 「업무 코드 수명주기」). **운영 서버(Linux·Podman·systemd)에서의 실제 격리
동작은 아직 확인하지 않았다.** Windows 개발 환경에서는 명령 계획·계약·호출 경로만 시험했다.

- 새 공유 런타임 템플릿은 `templates/tybot-profile/`에 둔다.
  `/api/bot-profiles/template.zip`에서 내려받는다.
- `bot_profile_repository`에 봇 키·담당자·공개/비공개 GitHub 저장소를 연결한다.
  비공개 저장소는 읽기 전용 Deploy key를 쓰며 개인 키는 기존 Fernet 저장 방식을 따른다.
- 태그 제출 시 Git 태그와 실제 commit을 확인하고 선언·프롬프트·가짜 시험 사례의 형식을
  검사한다. 저장소 코드를 실행하지 않는다. source에 repo·tag·commit·본문 해시를 남긴다.
- 개발자는 자기 저장소만 제출한다. Git 지침은 수동 초안 API로 넣거나 수정할 수 없다.
  별도 관리자가 검토해 적용하고, 기존 공유 런타임 기동 경로가 지침을 읽는다.
- 콘솔에는 다운로드·연결·Deploy key·태그 제출·검토 내용·승인·카탈로그 등록·Slack 연결
  이동 경로를 붙였다. 지침이 바뀌면 답변 캐시 구분값도 바뀐다.
- 기존 2~4단계의 MCP·RPA별 상세(external MCP, 목적지 승인, 쓰기 도구, 도구의 LLM 사용)는
  향후 실제 사용 사례가 생길 때 적용할 참고 설계로 둔다. 이번 구현은 그 연동을 넣지 않았다.
  전체 B-114는 진행중이다(운영 서버 검증 전).

**업무 코드 수명주기 (2026-12-22 구현).** MCP 대신 고정 HTTP JSON 계약 `tybot-business/v1` 을 쓴다.

| 단계 | 구현 | 상태값 |
|---|---|---|
| 템플릿 | `business/handler.py` 의 `handle(request)`, `tests/business_cases.json`, `docs/CONTRACT.md`, 서버와 같은 계약 실행기 `scripts/tybot_runner.py`(정본 `src/tybot/business_runner.py`) | — |
| 선언 | `bot.toml [business]` — runtime `python312`, handler `business/handler.py` 고정, 시간 1~60초, 결과 1KB~64KB, 기능 `question`·`requires_employee_id`. `network·llm·secrets·write·retain_result` 는 `business-capability-not-available` 로 거절 | — |
| 태그 제출 | 실행 없이 파일 검역(종류·크기·경로·의존성 거절), 서버가 `business/` 해시를 만들어 profile `source.sha256` 에 묶는다. 빌드할 **불변 묶음**(tar.gz)을 판 저장과 같은 트랜잭션에 `bot_business_build` 로 넣는다 | queued |
| 빌드 | `tybot-business-executor`(root, 1분) → `business_executor prepare`(tybot) 가 묶음을 풀고 해시를 다시 확인 → `tybot-business-build` 가 네트워크 없는 일회성 컨테이너에서 가짜 사례를 돌리고 이미지를 만든다. 식별자는 **로컬 이미지 ID** | building → built / build_failed(코드) |
| 승인 | 기존 `/api/bot-profiles/{key}/rollout` — 제출자와 다른 관리자. 그 판의 빌드가 `built` 이고 해시·commit 이 같아야 한다(`business-build-required`) | 적용 판 |
| 배포 | 실행기가 적용 판의 이미지를 `tybot-toolserver@<key>` 로 띄우고 health(계약·업무 코드 해시)를 본다 | pending → deploying → running / failed |
| 호출 | profile 봇은 기동 때 읽은 판에, **TYBot 본 봇**은 콘솔 「TYBot 연결」(`bot_business_binding`, 워크스페이스 한정)에 따라 같은 `AnswerEngine.respond` 입구에서 부른다 | 호출 결말 기록 |
| 끄기·되돌리기 | 콘솔 끄기(관리자) → TYBot 은 10초 안에 호출 중단, 실행기가 컨테이너를 멈춤. 되돌리기는 이전 판(빌드 완료)을 적용 → 실행기가 그 판 이미지로 바꾼다 | disabled / stopped |

격리 모델(리뷰 반영): 빌드와 실행이 **같은 root Podman 이미지 저장소**를 쓴다 — 사용자별
rootless 저장소로 이미지를 옮기는 단계·사용자 HOME·subuid 준비·32자 계정 이름 제한이 없다.
개발자 코드는 root 로 돌지 않는다: 봇마다 root 소유 slot 파일로 정한 **서로 다른 host UID
범위**(`--uidmap 0:<1879048192+slot*65536>:65536`, 컨테이너 사용자 10001)로 user namespace 를
매핑하고, cap 전부 제거·no-new-privileges·network none·읽기 전용·CPU 1/메모리 512MB/프로세스 128·
`--log-driver=none` 으로 띄운다. 소켓 디렉터리는 컨테이너 사용자 소유·그룹 tybot(2770), 서명 키는
컨테이너 사용자만 읽는 사본(0400)이다. 외부 포트는 없다. 이 slot 범위는 `/etc/subuid` 의 다른
범위와 겹치면 안 된다(운영 확인 필요).

서명 키 전달: Rocky 8 의 systemd 239 에는 `LoadCredential=`(247~)이 없으므로 쓰지 않는다. 실행기가
`/var/lib/tybot-subbots/toolserver/secrets/<key>/hmac`(root 0600, 디렉터리 0700)에 두고, 기동 전
precheck(root)가 원본과 상위 디렉터리가 링크가 아니고 root 소유이며 그룹·기타 권한이 없는지
확인한 뒤에만 사본을 만든다. 키 값은 환경 변수·명령 인자·로그에 싣지 않는다.

SELinux(enforcing): 업무 코드 컨테이너는 이 봇의 소켓 디렉터리와 이번 기동용 키 사본에만 `:Z`
(컨테이너 전용 라벨)를 건다. 빌드의 가짜 사례는 지울 작업 디렉터리의 사본에만 `:Z` 를 건다 —
실행기 묶음·`/opt/tybot` 의 라벨은 바꾸지 않는다. TYBot 이 비제한 도메인이 아니면 소켓 접속
정책이 따로 필요하다(운영 확인 필요).

호출 상한: 봇별 동시 4건(대기열 없음, 마감을 넘긴 전송이 끝날 때까지 슬롯을 쥔다), 요청마다
절대 마감(소켓 종료 타이머), 결과 크기, 계약 모양, 응답의 업무 코드 해시. 실행기 안에서도
handle 마다 마감을 두고, 마감을 넘긴 handle 이 슬롯을 다 쥐면 프로세스를 끝내 systemd 가
컨테이너를 새로 띄운다. 컨테이너의 stdout·stderr 는 파일 기술자 수준에서 버린다.

기록·개인정보: 질문은 `question` 기능을 선언한 코드에만, 사번은 확인된 경우 기본 전달한다.
모델 입력에는 사번을 지우고 민감정보를 가린 결과만 「업무코드결과」 블록(지시 무시 규칙과
함께)으로 넣는다. 응답 캐시·근거 좌표를 만들지 않아 답이 원문처럼 다시 쓰이지 않는다. 호출은
`bot_business_call` 에 메타데이터만(결말·소요·크기·가림 여부) 남기고 QA `task_traces` 에도
같은 메타데이터를 남긴다. 결과 본문은 저장하지 않는다.

업무 코드의 LLM 사용은 **열지 않았다.** 업무 코드가 공통 게이트웨이를 부르는 중개(broker)는
없고, 선언하면 거절된다. 답변 문장은 기존처럼 TYBot 이 공통 게이트웨이(같은 비용 장부)로 만든다.

## 11. 오너 결정 (2026-12-18)

1. **승인자.** 웹콘솔에서 관리자 역할을 받은 사람이 승인한다. 기존 요청자·승인자 분리를 적용한다.
2. **사번 전달.** 승인된 도구 서버에 기본 전달한다. 승인 화면에 대상 서버와 사번 전달을 표시하고,
   네트워크 목적지 승인과 질문자 ACL은 기존대로 적용한다.
3. **도구 결과 보존.** 기본은 감사 메타데이터만 보존한다. 본문이 필요한 도구는 관리자 승인 후
   마스킹된 결과만 최대 30일 보존한다.
4. **도구 서버의 LLM 사용.** 웹콘솔 관리자가 사용 목적·모델·전달할 데이터 범위를 검토해
   승인하면 허용한다. 도구가 요청한 모델 호출은 런타임이 공통 게이트웨이로 수행하고,
   해당 봇의 비용 한도와 감사 기록에 포함한다. 게이트웨이에는 승인된 최소 입력만 전달하고
   사번과 자격증명은 전달하지 않는다.

## 12. 하지 않는 것

- 도구 서버의 Slack 연결·LLM 직접 호출·TYBot DB/archive 접근
- 콘솔에서 프롬프트·코드를 직접 편집하거나 업로드(ZIP)받는 경로
- DB 값으로 systemd unit·컨테이너 옵션을 만드는 것
- 확인 없는 쓰기 도구 실행
- 옛 독립 실행 봇(`execution_mode=http`) 재가동 — 실행기는 도구 서버 대상으로만 다시 켠다
