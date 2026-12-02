# 봇 등록 — 다른 개발자가 만드는 서브봇을 콘솔에서 들인다

2026-12-02 오너 결정. 관련: B-38(저장소 분리·격리 런타임), B-53(전문 봇 레지스트리),
[`specialist-runtime-v2.md`](specialist-runtime-v2.md), [`bot-hierarchy.md`](bot-hierarchy.md)

## 왜

앞으로 서브봇은 TFT 밖의 개발자가 만든다. 지금은 새 봇을 `bot_catalog` 에 넣는 길이
SQL 재적용뿐이라, 봇 하나 늘리는 데 서버 작업자가 필요하다. 운영 기능은 콘솔에 둔다
(CLAUDE.md).

## 결정

| 항목 | 결정 |
|---|---|
| 누가 등록하나 | **개발자·관리자.** 개발자는 본인/허용 워크스페이스만, 관리자는 담당 개발자를 지정한다 |
| 실행 형태 | 등록 때 고른다: `master_dependent` / `independent` |
| 저장소 | github.com HTTPS. 공개·비공개 둘 다 받는다(비공개는 표시만, 읽기 열쇠는 빌드 단계) |
| 독립 봇 언어 | **Python 하나로 시작.** Node 는 기존 Hermes 용으로만 남긴다 |
| 시작 뼈대 | 콘솔의 개인화 ZIP(`templates/tybot-bot/` 정본)에서 받는다 |

### 실행 형태

| | Master 종속 | 독립 |
|---|---|---|
| 런타임 | 없음 — Master 가 계약(프롬프트·규칙)을 불러 쓴다 | 격리 컨테이너 |
| Slack | 직접 안 붙음 (`slack_connectable=false`) | 현재 직접 붙지 않음 — Master가 질문을 전달 |
| Master 내부 호출 | 대상 (`internally_invokable=true`) | 대상 아님 |
| 아카이브·DB | 접근 없음 — Master 가 권한 필터한 근거만 받는다 | **접근 없음.** 사내 자료가 필요하면 Master 에 묻는다 |

독립 봇도 Slack 에 직접 답하지 않고 Master가 권한 필터를 마친 질문·근거만 받는다.
그 경계를 열면 권한 판정이 봇마다 따로 생기고, 하나만 느슨해도 전체가 샌다.

## 등록은 기록이지 켜는 것이 아니다

`POST /api/bots` 는 `bot_catalog` + `bot_registration` 두 행만 넣는다. 다음은 **각자의
검사**를 따로 거친다.

- Slack 연결: 워크스페이스 연결 탭 → 토큰 저장 → `auth.test` 신원 검사 → `enabled`
- Master 호출: 배정(`specialist_workspace`) → 런타임 health → 라우트 `shadow` → `active`
- 배포: 아래 2·3단계

`target_workspaces` 는 **요청 범위**다. 연결이 아니다. 2단계부터 배포·연결 요청을 이 범위
안으로만 받는 데 쓴다(「배포는 자기 워크스페이스 것만」, B-38).

## 단계

1. **등록** (이번) — `bot_registration` 표, `POST /api/bots`, `GET /api/bot-developers`,
   `GET /api/bot-registration-workspaces`, 콘솔 「봇 추가」. 개발자는 자기 이메일과 배정된
   워크스페이스로만 등록하고, 관리자는 다른 활성 개발자를 지정할 수 있다
2. **버전 제출·빌드 상태** (구현, `bot_versions.py`)
   - `POST /api/bots/{key}/versions` — **태그만** 받는다. 주소는 등록한 것을 쓴다(제출 때
     주소를 받으면 승인한 저장소와 빌드하는 저장소가 갈린다). 움직이는 ref·같은 태그 재제출 거절.
     결과는 `specialist_source` 한 행(`uploaded`)뿐이다
   - 권한: **관리자, 또는 그 봇의 담당 개발자.** 개발자는 콘솔에서 「내 봇」(`GET /api/my-bots`)을 본다
   - 비공개 저장소 읽기 열쇠: `POST /api/bots/{key}/deploy-key` — 서버가 ed25519 키 쌍을
     만들고 **공개 키만** 돌려준다. 개인 키는 Fernet 암호문(`bot_repository_key`), 복호화
     API 없음. 개발자는 공개 키를 GitHub Deploy key(읽기 전용)로 등록한다. 열쇠 없이는
     비공개 저장소 버전을 받지 않는다
   - Python 런타임 `python312`: entrypoint 는 `python` 으로 시작. 의존성은 `requirements.txt`
     가 있을 때만, **모든 줄이 `==` + `--hash`**. 빌드는 `pip --require-hashes
     --only-binary=:all:`(wheel 만 — sdist 는 설치 중 코드를 실행한다), PyPI 전용 네트워크
     `TYBOT_PYPI_NETWORK`. 의존성이 없으면 네트워크를 열지 않는다
   - 화면은 `executorReady=false` 동안 「제출해도 아직 빌드·실행되지 않는다」 를 맨 위에 말한다
3. **실행 배선** (구현, `bot_executor.py` + `deploy/tybot-bot-executor`)

   ```
   tybot-bot-executor.timer (1분, 콘솔 배치 관리에서 켜고 끈다)
     └ root: deploy/tybot-bot-executor
         ├ runuser tybot: bot_executor prepare   DB·Fernet·Git — 지시 파일(*.job)·desired 만 쓴다
         ├ root: 지시 값을 정규식으로 다시 검사 → 고정 helper
         │     build → tybot-specialist-build <key> <root 소유로 복사한 소스(-P, 링크 거절)>
         │     stage → tybot-specialist-deploy stage → 시험 실행 → 승인된 상태로 복원
         ├ root: desired 대로 reconcile(승인 digest) / disable(승인 없음)
         └ runuser tybot: bot_executor record    결과를 DB 로
   ```

   - **root 는 tybot 이 쓸 수 있는 Python 을 root 로 돌리지 않는다.** spool 파일은 신뢰하지
     않는 입력이다
   - 가져오기: 태그 하나 `--depth 1`, 훅·서브모듈 없음. 비공개는 deploy key + **GitHub 호스트 키
     고정**(TOFU 안 함). 트리 검사는 ZIP 검역과 같은 기준(링크·`.env`·키·`node_modules` 거절)
   - 독립 실행: v2 매니페스트 key = 등록 key, version = 태그. Python entrypoint 는
     `python -m tybot_bot.server` 고정(이미지 CMD 로 박는다 — 셸이 배열을 옮겨 적지 않는다)
   - Master 종속: v1 계약 검사까지(`source_verified`). Master 에 적용하는 것은 B-53
   - 배포: 담당자 「배포 요청」(standby) → 실행기 시험 실행(health ok|error) → **다른 관리자**
     「승인·실행」(`check_separation`) → reconcile 로 서버에서 돈다. 중지는 담당자도 할 수 있다
   - 배포마다 HMAC 키를 새로 만든다: DB 에는 Fernet 암호문(Master 용), root 에는 0600 파일
   - **콘솔에서 등록한 독립 실행 봇만** 다룬다. Hermes 등 기존 전문 봇은 desired 에 없다

   독립 봇의 Slack 직접 연결은 런타임 쪽 토큰 전달·Slack egress 가 없어 아직이다
4. **Master 연결** (구현, `specialist_runtime_adapter.py`, 2026-12-02)
   - `execution_mode='http'` → `RuntimeSpecialist`: 권한 필터를 끝낸 근거와 질문만 v2 규격으로
     보낸다(`request_from_authorized`). 응답은 서명·형식·**승인 버전**(태그 = v + 매니페스트
     버전)을 보고, 하나라도 어긋나면 예외 → Master 가 답한다. 재시도 없음, circuit breaker 공유.
     근거가 없으면 부르지 않는다
   - 서명 키는 배포 때 실행기가 만든 `specialist_runtime_secret(hmac)` 를 Fernet 으로 푼다.
     운영 중(active·ok) 배포가 없으면 부르지 않는다. 60초 캐시
   - **연결은 배포 승인과 따로**다. 관리자가 「Master 연결」 에서 등록 범위 안의 워크스페이스를
     고르면 `specialist_bot(execution_mode='http', enabled)` + `specialist_workspace` 가 생기고
     `bot_catalog.internally_invokable` 이 켜진다. 같은 key 의 프롬프트형 행은 덮지 않는다.
     v2 라우팅 워크스페이스는 라우팅 탭에서 그림자 → 실제 호출을 한 번 더 거친다. 중지하면
     `specialist_bot.state='disabled'` 라 즉시 후보에서 빠진다
   - 소켓 접근: 실행기가 tybot 을 `specialist-<key>` 그룹에 넣는다. **tybot 이 다음에 시작할 때**
     적용된다(새 봇마다 한 번). 소켓 파일은 0666, 디렉터리 0750 이 막는다 + HMAC

## 템플릿

`templates/tybot-bot/` 가 정본이다. 콘솔이 `GET /api/bot-template.zip[?key=]` 로 내려준다
(관리자·개발자, `key` 는 그 봇의 담당자만). `key` 를 주면 key·name·domain 을 채우고,
등록된 실행 형태에 맞는 v1 또는 v2 Manifest를 루트 `tybot-specialist.toml` 로 제공한다.
`AGENTS.md`·`CLAUDE.md`에는 SlackBot의 원문·권한·시크릿 규칙을 서브봇 경계에 맞게 담는다.
규격 상수가 Master 와 같은지 `tests/test_bot_runtime_calls.py` 가 고정한다

## 하지 않는 것

- 등록과 함께 연결·라우트·런타임을 켜지 않는다
- 저장소 주소에 붙은 자격증명을 저장하지 않는다(거절 문구에도 싣지 않는다)
- 행을 지우지 않는다 — 그만 쓰는 봇은 `bot_catalog.state='retired'`
- 콘솔이 저장소를 체크아웃하거나 실행하지 않는다(specialist-runtime-v2 §하지 않는 것)
