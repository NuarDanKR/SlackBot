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
| 누가 등록하나 | **관리자.** 담당 개발자(활성 콘솔 사용자)를 지정한다 |
| 실행 형태 | 등록 때 고른다: `master_dependent` / `independent` |
| 저장소 | github.com HTTPS. 공개·비공개 둘 다 받는다(비공개는 표시만, 읽기 열쇠는 빌드 단계) |
| 독립 봇 언어 | **Python 하나로 시작.** Node 는 기존 Hermes 용으로만 남긴다 |
| 시작 뼈대 | 별도 템플릿 저장소(`tybot-bot-template`)에서 받는다 |

### 실행 형태

| | Master 종속 | 독립 |
|---|---|---|
| 런타임 | 없음 — Master 가 계약(프롬프트·규칙)을 불러 쓴다 | 격리 컨테이너 |
| Slack | 직접 안 붙음 (`slack_connectable=false`) | 자기 Slack 앱으로 붙을 수 있음 |
| Master 내부 호출 | 대상 (`internally_invokable=true`) | 대상 아님 |
| 아카이브·DB | 접근 없음 — Master 가 권한 필터한 근거만 받는다 | **접근 없음.** 사내 자료가 필요하면 Master 에 묻는다 |

독립 봇이 Slack 에 직접 답하더라도 **아카이브·DB 를 직접 읽게 하지 않는다**(절대 원칙 3).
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
   콘솔 「봇 추가」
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
3. **실행 배선** — 콘솔은 요청 파일만 쓰고, path 유닛이 root helper
   (`tybot-specialist-build`·`-deploy`)를 부른다. 기존 배포(`deploy-request.json`)와 같은
   모양. 요청자 ≠ 승인자, 잠금, 쿨다운, 감사 기록. 독립 봇 Slack 토큰은 봇별 SECURITY
   DEFINER 함수로만 런타임에 건넨다

## 하지 않는 것

- 등록과 함께 연결·라우트·런타임을 켜지 않는다
- 저장소 주소에 붙은 자격증명을 저장하지 않는다(거절 문구에도 싣지 않는다)
- 행을 지우지 않는다 — 그만 쓰는 봇은 `bot_catalog.state='retired'`
- 콘솔이 저장소를 체크아웃하거나 실행하지 않는다(specialist-runtime-v2 §하지 않는 것)
