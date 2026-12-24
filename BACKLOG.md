# BACKLOG — TYBot

_최종 갱신: 2026-11-12_

이 파일은 **다른 세션·다른 에이전트(Codex 등)·다른 사람에게 넘기는 인계 문서**다.
아이디어는 여기 쌓고, 구현은 준비된 순서대로 한다.

최신 상태 감사: [2026-09-16 백로그 상태 감사](docs/verification/2026-09-16-backlog-audit.md)

## 🔴 인계 (2026-08-31, Claude → Codex)

이번 세션에서 **Oracle 연동을 처음부터 끝까지 뚫었다.** 아래는 이미 끝난 것이니
다시 하지 말 것. 다음 착수는 **B-33**(알림 중계) 또는 **B-05**(사번↔Slack 매핑)이다.

### 끝난 것 — 실제 서버에 반영됨

| | 상태 |
|---|---|
| PostgreSQL `pg_bigm`·`pgvector` 설치, `raw_line_bigm` 인덱스 | 완료 |
| Oracle `TYSLACK` 스키마 + `V_TYSLACK_ORG`/`V_TYSLACK_EMP` 뷰 | 완료 |
| Oracle `TYSLACK_BOT` 계정 (뷰 2개 SELECT 만) | 완료 · 원본 차단 확인(`ORA-00942`) |
| `org_unit` 1,370행 / `employee` 1,129행 실제 반영 | 완료 (2026-08-31) |
| 인프라 요청서 → 담당자 전달 | 완료 · 방화벽 심사 대기 |

### 새로 생긴 파일

| 파일 | 역할 |
|---|---|
| `deploy/sql/oracle_tyslack_setup.sql` | Oracle 뷰·계정 (A: DBA / B: TYSLACK / C: 확인) |
| `scripts/oracle_export.py` | **내부망 실행.** 뷰 → JSONL + manifest(sha256) |
| `src/tybot/orgsync.py` | **봇 서버.** `sudo -u tybot /opt/tybot/.venv/bin/python -m tybot.orgsync`. Oracle 을 import 하지 않는다 |
| `scripts/oracle_probe.py` | 원본 구조 조사. SELECT 만. 민감 컬럼은 값을 안 본다 |
| `scripts/check_search_index.py` | `--compare` 로 pg_bigm vs pg_trgm 재측정 |
| `docs/deploy/oracle-checklist.md` | Oracle 담당자용. 진행 상황 표 포함 |
| `docs/design/notify-relay.md` | **B-33 설계 + 실측.** 착수 전 반드시 읽는다 |

### 이 세션에서 배운 것 — 되풀이하지 말 것

1. **측정 말뭉치를 대충 만들면 결론이 뒤집힌다.** pg_trgm/pg_bigm 비교에서 어휘를 16개만
   써서 검색어가 전체 행의 절반에 나왔고, 그러면 인덱스를 안 쓰는 게 정상이라 엉뚱한
   결론이 나왔다. 채움말 800개에 검색어를 0.5%만 심어야 실제와 비슷하다.
   `scripts/check_search_index.py --compare` 로 재현된다
2. **`SELECT enable_seqscan = off` 를 켜고 측정하지 말 것.** 인덱스를 강제로 쓰게 만든다
3. **권한은 "준 것"이 아니라 "막힌 것"으로 확인한다.** `dba_tab_privs` 만 보면 실수로 더
   열린 걸 못 잡는다. 봇 계정으로 원본을 실제 `SELECT` 해서 `ORA-00942` 를 확인했다
4. **Bash heredoc 안에서 `
` 과 백슬래시가 깨진다.** 파이썬 문자열 치환을 heredoc 으로
   할 때 여러 번 파일을 망가뜨렸다. `chr(92)`·`chr(10)` 을 쓰거나 Write 도구를 쓴다
5. **12.1 에는 `JSON_OBJECT` 가 없다.** 문자열 연결로 JSON 을 만들면 조직명의 큰따옴표
   하나에 그 줄이 조용히 깨진다. `deploy/sql/export_*_12_1.sql` 은 대비책으로만 남겨 두고,
   상시 경로는 `scripts/oracle_export.py`(파이썬 직렬화)를 쓴다

### 2026-08-31 오후 — 전송 방식이 B → A 로 바뀌었다

인프라 담당자가 SFTP 방식을 반대했고, **DMZ 에서 사내 DB 를 직접 조회하는 서버가 이미
사내에 있다**는 선례가 확인됐다. 그래서 방식 A 로 확정했다.

- 방화벽은 규칙 1건: 봇서버 → `172.16.10.20:1523/tcp`
- 내부망 배치서버·SFTP 계정·chroot·bind mount 전부 불필요
- `docs/deploy/infra-request-snapshot-push.md` 를 A안으로 교체했다(378줄 → 158줄)
- **추출 → 파일 → 반영 두 단계는 유지한다.** 직접 조회여도 파일 사이의 검사가 필요하다

### 접속 정보 (`.env`, 커밋되지 않음)

- `ORACLE_USER=TYSLACK_BOT` — 봇·배치가 쓰는 최소 권한 계정. **여기를 바꾸지 말 것**
- `GW_PROBE_USER`/`GW_PROBE_PASSWORD` — GWUSER. **조사 전용.**
  `DROP ANY TABLE` 을 가진 강한 계정이라 B-33 조사가 끝나면 지운다

---

## 이 파일을 읽는 에이전트가 먼저 할 일

1. [`AGENTS.md`](AGENTS.md) — 절대 원칙 8개. **위반하면 리뷰에서 반려된다**
2. `git config core.hooksPath .githooks` — 커밋 가드 활성화 (도구 무관)
3. `pip install -e ".[dev]"` → `pytest` (전부 통과해야 시작) → `ruff check src tests scripts`
4. 아래에서 **`상태: 준비됨`** 인 항목 중 우선순위 높은 것을 고른다
5. 작업 전 이 파일의 해당 항목을 `상태: 진행중 (담당/날짜)` 로 바꿔 커밋 → **중복 작업 방지**
6. 완료하면 `상태: 완료 (커밋해시)` 로 바꾸고, 배운 것을 `참고` 에 남긴다

### 상태 값
| 값 | 뜻 |
|---|---|
`준비됨` | 의존성 해결됨. 지금 착수 가능 |
`대기` | 앞선 항목이나 외부(보안·DBA·플랜) 결정을 기다림 |
`진행중` | 누가 잡고 있음. 담당·날짜 표기 |
`완료` | 커밋 해시 표기 |
`보류` | 하지 않기로 결정. **이유를 남긴다**(다시 제안되는 것을 막기 위해) |

---

## 우선순위 요약

| ID | 제목 | 우선 | 상태 | 의존 |
|---|---|---|---|---|
| [B-114](#b-114) | **봇별 도구 서버 — 대화는 공통 런타임, 업무 도구는 승인된 도구 서버** | **최우선** | 진행중 (Codex·Claude/2026-12-22 · 업무 코드 템플릿·격리 빌드/배포·TYBot 호출 구현, 로컬 시험 통과 · 운영 서버 격리 검증 전) | B-105, B-104 |
| [B-113](#b-113) | **파일명 단서·파일 정체성·HWP 수집 제외** | **최우선** | 진행중 (Claude 구현·Codex A 단독 분리/2026-12-14 · 배포 검증중, B 별도) | B-111, B-112 |
| [B-112](#b-112) | **파일명을 몰라도 내용으로 찾기 — 구조 구간 검색·표 문맥·혼합 검색** | **최우선** | 진행중 (Codex/2026-12-14 · 1단계 배포 가능 · 2단계 의미검색 운영 연결 구현·검증중) | B-111, B-12 |
| [B-99](#b-99) | **섀도 수집 완전 제거 — 옛 `workspaces/` 쓰기 차단과 단일 Archiver 경로** | **최우선 (긴급·운영 장애)** | 진행중 (Claude 총괄/2026-11-20 · **1단계 완료, 배포 대기** · **2단계 코드 완료, 배포 대기** — 전환 절차 `docs/deploy/archiver-unit-switch.md`) | B-65, B-68, B-94, B-98 |
| [B-100](#b-100) | **B-94 확장 — 이미지 Vision 처리 상태를 Slack 스레드 댓글 하나(고쳐 가며)와 콘솔에서 확실히 보이기** | **높음** | 진행중 (Claude/2026-11-26 · 코드·시험 완료, 커밋·배포 대기) | B-94, B-99, B-81 |
| [B-102](#b-102) | **Vision 처리 실패 이미지를 Slack 「재처리」 답글·콘솔 단추로 다시 보내기** | **높음** | 진행중 (Claude/2026-11-30 · 코드·시험 완료, 배포 대기) | B-81, B-100, B-101 |
| [B-103](#b-103) | **Slack 사용자 목록에서 콘솔 역할(게스트·개발자·관리자) 변경** | **높음** | 완료 (SlackBot `676fa53` · console-web `1593d37` · 배포 대기) | B-08, B-05 |
| [B-104](#b-104) | **개발자 셀프 봇 등록과 AI 에이전트용 봇 템플릿·가이드** | **높음** | 완료 (Codex/2026-12-03 · 코드·시험 완료, 커밋·배포 대기) | B-38, B-53, B-103 |
| [B-105](#b-105) | **공유 봇 런타임 원칙 — 봇별 독립 런타임 금지, 선언형 profile 로만** | **최우선** | 진행중 (Claude/2026-12-08 · 1단계 검증기·독립 등록 차단 · 2단계 DB 정본·콘솔 API · 3단계 독립 런타임 종료 완료, 서버 스키마 적용 대기) | B-104, B-38 |
| [B-106](#b-106) | **TYBot·VIPBot 요약의 Hermes 호출 폐지 — 내부 요약 한 경로** | **최우선** | 진행중 (Claude/2026-12-08 · 1단계 요약 경로 스위치·golden eval·`/채널 상태` Hermes 선택화·RPC 0회 시험 완료, 서버 eval 대기) | B-105 |
| [B-107](#b-107) | **사람 요약 승인 폐지 — active 전 채널 일일 자동 digest·주간 digest·소급·예산 분리** | **최우선** | 진행중 (Claude/2026-12-09 · 1단계 섹션 요약·항목 좌표 · 2단계 원장·예산 풀·소급 큐 · 3단계 검토 퇴역 · 4단계 항목 좌표 재개봉 · 5단계 주간·전 채널 현황 완료) | B-93, B-106 |
| [B-108](#b-108) | **부분 근거 답변(answered_partial)·채널 전체 문맥·확인 질문 재개** | **최우선** | 진행중 (Claude·Codex/2026-12-14 · 1단계 부분 근거 답변 기록 · 2단계 0건 되물음·재개 · 3a 실시간 권한 공통화 · 3b 채널 질문 실시간 후보 · 3c 채널 요약 실시간 · 4단계 채널 root 문맥 완료) | B-107 |
| [B-109](#b-109) | **본사 조직장 일일·주간 자동 보고(Slack DM + 이메일)** | **최우선** | 진행중 (Claude/2026-12-09 · 1단계 Slack DM 보고·콘솔 정책 완료, 이메일 보류) | B-107 |
| [B-110](#b-110) | **VIPBot 관점 보고(CEO·CFO·본부장) — 본사 팀별 중요사항** | 높음 | 진행중 (Claude/2026-12-10 · 1단계 조립·발송·콘솔 API 완료, 서버 스키마·콘솔 화면 남음) | B-109 |
| [B-111](#b-111) | **첨부 우선 검색 lane — 채팅이 첨부 본문을 밀어내지 않게** | **최우선** | 진행중 (Claude/2026-12-11 · 1·2단계 구현 완료 · 운영 성능 실측 대기) | B-108 |
| [B-101](#b-101) | **비용 가드가 끈 Vision 무료 카탈로그를 콘솔에서 재검증(다시 켜기)** | **높음** | 진행중 (Claude/2026-11-27 · 코드·시험 완료, 배포 대기) | B-81, B-100 |
| [B-85](#b-85) | **답변 캐시와 사용자별 TYBot/VIPBot 일일 성공 답변 10회 제한** | **최우선** | 완료 (Codex/2026-11-10) | B-19, B-27b, B-83 |
| [B-86](#b-86) | **PII·민감정보 결정적 마스킹 후 아카이브·답변 허용** | **최우선** | 완료 (Claude/2026-11-10) | B-07, B-49, B-70 |
| [B-87](#b-87) | **`/채널 상태` 필수 앱 참여 진단 — Archiver·TYBot·rhwp·Hermes** | **최우선** | 완료 (Claude/2026-11-11) | B-37, B-65, B-72 |
| [B-88](#b-88) | **전역 화·금 17시 요약 검토와 미검토 후보 자동 봇 요약 전환** | **최우선** | 진행중 (Codex/2026-11-10) | B-37, B-50, B-56, B-79 |
| [B-89](#b-89) | **매일 새벽 변환 재점검·소급과 요약 검색 색인 배치** | **최우선** | 진행중 (Claude/2026-11-11, 변환 쪽부터) | B-12, B-45, B-46, B-66 |
| [B-90](#b-90) | **Slack Lists 행 첨부 파일 수집·소급·검색 근거 연결** | **높음 (최우선 다음)** | 진행중 (Claude/2026-11-10) | B-45, B-46, B-65, B-86, B-89 |
| [B-91](#b-91) | **피드백 기반 개인화 기억과 후속 대화 맥락 연결** | **높음** | 진행중 (Codex 구현·Claude 설계/2026-11-11 · Claude 자유 요청·공유 정정/2026-11-20) | B-56, B-83, B-85, B-86 |
| [B-92](#b-92) | **rhwp 변환 기능 내재화와 과거 HWP/HWPX 소급 전환** | **높음** | 대기 (현 외부 rhwp 운영 유지·오너/2026-11-12) | B-46, B-80, B-89 |
| [B-93](#b-93) | **전 봇 공통 근거 폭 확대 — 전수 탐색·채널×일 요약 길잡이·후속 확장** | **최우선** | 진행중 (Claude/2026-11-12, 1단계부터) | B-56, B-57, B-83, B-88, B-89 |
| [B-94](#b-94) | **이미지 인식 완료 상태의 Archiver 스레드 알림** | **높음** | 진행중 (Codex/2026-11-12) | B-81, B-86 |
| [B-95](#b-95) | **VIPBot 다중 워크스페이스 DB 연결** | **최우선** | 완료 (Codex/2026-11-12) | B-83 |
| [B-96](#b-96) | **봇 등급별 모델 — VIPBot 한 단계 위(판단 Sonnet·Hermes Opus)** | **높음** | 대기 (오너/2026-11-12) | B-44 |
| [B-97](#b-97) | **Google Drive 승인 폴더를 TYBot/VIPBot 공통 근거로 — 0단계 Slack 토큰 외부 전송 차단 포함** | **0단계 긴급 · 나머지 높음** | 설계 초안 (Claude/2026-11-18) · **0단계 완료(2026-11-20)** · 1단계~ 오너 결정 대기 | B-46, B-73, B-81, B-83, B-86 |
| [B-72](#b-72) | **PF·TY 공용 Hermes의 수집 제거와 단일 아카이브 계약** | **최우선** | 운영 적용·사용 중 (오너 보고/2026-10-27, 범위별 검증 기록 대기) | B-65, B-42, B-68 |
| [B-74](#b-74) | **단일 서버 Hermes 배포·점검의 전문봇 웹 콘솔 인계** | **최우선 (B-72 다음)** | 준비됨 (오너 결정 2026-10-08) | B-72, B-16, B-38 |
| [B-75](#b-75) | **Hermes 인스턴스 설정·시크릿의 DB/credential 전환** | **높음 (B-74 연계)** | 준비됨 (오너 결정 2026-10-08) | B-72, B-74, B-16 |
| [B-76](#b-76) | **LLM 마스터 라우팅과 외부 전문봇 호출 전환** | **최우선** | 운영 적용·사용 중 (오너 보고/2026-10-27, 범위별 검증 기록 대기) | B-44, B-47, B-72 |
| [B-77](#b-77) | 토픽별 누적 요약 저장소 | 중 | 대기 (오너 요청/2026-10-15) | B-37, B-50, B-56, B-76 |
| [B-78](#b-78) | 일정 DM의 명시적 개인 캘린더 ACL 반영 | 높음 | 구현 진행중 · 서버 검증 대기 (Codex/2026-10-15) | B-05, B-33 |
| [B-79](#b-79) | 검토자별 여러 채널 요약 검토 DM 통합 | 중 | 대기 · 발송 시각 정책 결정 필요 (오너/2026-10-15) | B-50 |
| [B-80](#b-80) | Archiver PDF/HWP 복구와 Vision 모델·예산 관리 | 높음 | 진행중 (Claude/2026-11-19, 요금표 정산·정책 콘솔·PII 판정 충돌 보류 커밋 · 콘솔에서 정책 입력 → 소량 apply 대기) | B-46, B-65, B-73 |
| [B-81](#b-81) | 건설 현장 사진 검색 색인·원본 질의응답 | **높음 (다음 작업)** | 진행중 (Codex+Claude/2026-11-12, 운영 연결 재개) | B-80, B-41, B-53 |
| [B-82](#b-82) | 전문봇 조회 시간 예산·긴 XLSX 분할 열람 | 높음 | 코드 구현·운영 검증 대기 (Codex/2026-10-21) | B-41, B-76 |
| [B-83](#b-83) | **VIPBot — TYBot 공통 답변과 별도 사용자·근거 채널 권한** | **최우선** | 진행중 (Codex+Claude/2026-11-05) | B-05, B-41, B-44 |
| [B-84](#b-84) | **모든 봇 — 질문에 함께 첨부한 파일을 즉시 근거로 답변** | **최우선** | 진행중 (Codex+Claude/2026-11-06) | B-41, B-56, B-83 |
| [B-73](#b-73) | **첨부 변환에서 표 구조를 Markdown 표로 보존** | **최우선 (B-74 다음)** | 준비됨 | B-72, B-41 |
| [B-01](#b-01) | 정리 잡 — 스키마 검사·수집 밀림 경보 | **높음** | 완료 (08-25) | 없음 |
| [B-02](#b-02) | 운영 관리 채널(`#운영_tybot`) 리포트 | 높음 | 준비됨 | B-01 |
| [B-03](#b-03) | PostgreSQL 인덱서 (원문 → `raw_line`) | **높음** | 구현 완료·재빌드 운영 검증 대기 | 없음 |
| [B-04](#b-04) | 조직·인사 스냅샷 반영 잡 | 높음 | 진행중 (반영 잡 구현 완료 · 전송 경로 대기) | B-03 |
| [B-05](#b-05) | Slack 이메일 → 사번 매핑 | 중 | 대기 | B-04 |
| [B-06](#b-06) | 조직 트리 기반 권한 상속 | 중 | 대기 | B-05 |
| [B-07](#b-07) | PII 사후 스캔 + 승인 큐(묘비) | 중 | 대기 | B-02 |
| [B-08](#b-08) | 관리 콘솔 (React + FastAPI) | 중 | 진행중 | 승인됨(2026-08-25) |
| [B-09](#b-09) | 중앙 아카이브 Git 저장소 연결 | 중 | 준비됨 | 없음 |
| [B-10](#b-10) | 일일·주간 요약 정기 발행 | 낮음 | 준비됨 | B-02 |
| [B-11](#b-11) | 스캔 PDF·구형 hwp 변환 | 낮음 | 구현 완료·실문서 검증 대기 | 사람 승인 흐름 |
| [B-12](#b-12) | 임베딩 검색(pgvector) | **높음** | 보류 — 임베딩 모델 사용 불가 (오너/2026-11-09) · 키워드 검색 보강으로 대체 | B-03 |
| [B-13](#b-13) | 단일 인스턴스 락 | 낮음 | 완료 (2026-08-25) | 없음 |
| [B-14](#b-14) | 분류 프롬프트 비용 절감 | 낮음 | 완료 (Codex/2026-11-10) | 없음 |
| [B-15](#b-15) | Slack 표시 이름 일괄 변경 도구 | 낮음 | 보류 | — |
| [B-16](#b-16) | 콘솔 쓰기 API + 배포·규칙 반영 러너 | **높음** | 부분 구현·운영 중 (배포·워크스페이스 관리 완료) | 없음 |
| [B-17](#b-17) | 규칙 편집 QA — 수정 전후 답변 비교 | **높음** | 구현 완료·서버 검증 대기 (Codex/2026-09-17) | B-16 |
| [B-18](#b-18) | 워크스페이스 안내 절차화 + 화면 캡처 | 중 | 준비됨 | 캡처 이미지 |
| [B-19](#b-19) | 이상 사용량 감지 API | 중 | 준비됨 | 없음 |
| [B-20](#b-20) | 임시 기본 관리자 계정 제거 | **긴급** | 구현 완료·서버 검증 대기 | 없음 |
| [B-21](#b-21) | 캔버스 수집 실환경 검증 | **높음** | 준비됨 | 없음 |
| [B-22](#b-22) | 캔버스 편집 실시간 반영 | 낮음 | 대기 | B-21 |
| [B-23](#b-23) | 표준 업무 채널 생성 바로가기·명령 | 높음 | 진행중 (코드 완료·Slack 반영 대기, Codex/2026-08-27) | 없음 |
| [B-24](#b-24) | 관리자 환경변수 설정 화면 | 높음 | 완료 (Codex/2026-08-27) | B-08 |
| [B-25](#b-25) | 콘솔 '배포' 버튼 (요청 파일 -> root 러너) | 높음 | 완료·운영 사용 중 (2026-09-16) | B-08 |
| [B-26](#b-26) | 답변 파이프라인 2단계 — 도구 호출 + 모델 승급 | 높음 | 준비됨 | B-27 |
| [B-26b](#b-26b) | 복합 기억 질문의 하위 워크스페이스 조회 누락 | 높음 | 완료 (Codex/2026-08-27) | B-07 |
| [B-27a](#b-27) | 답변 불변식 회귀 하네스 | **높음** | 완료 (2026-09-02) | 없음 |
| [B-27b](#b-27) | 답변 품질 골든셋·전수 구조 감사 | **높음** | 진행중 (전수 구조 감사 보강/2026-11-04) | 없음 |
| [B-28](#b-28) | Hermes 를 요약 프로바이더로 검토 | **낮음** | 종결 → B-36·B-37 로 대체 | B-36 |
| [B-29](#b-29) | **Hermes 아카이브 병합** (옛 안) | **높음** | 보류 · B-72의 Archiver 소급/읽기 계약 우선 | B-72 |
| [B-30](#b-30) | 투표 마감 자동 반영 · 명령 늘리기 | 중 | 준비됨 | 없음 |
| [B-31](#b-31) | 콘솔 선택 의존성 설치를 배포에 포함 | 중 | 대기 (콘솔 운영 결정) | B-16 |
| [B-32](#b-32) | 아카이브 v2 전환 — 워크스페이스/채널ID/일자별 원문·첨부 분리 | **높음** | 완료 (Codex/2026-08-31) | 없음 |
| [B-33](#b-33) | 그룹웨어 알림 → Slack DM 중계 | **높음** | 설계 완료 · 착수 대기 | B-05 |
| [B-34](#b-34) | 팀 일정 공지 + `/일정` 명령 | **높음** | 추출기 완료 · 수신기·명령 대기 | 없음 |
| [B-35](#b-35) | 콘솔 TLS — nginx 앞단으로 옮기기 | **높음** | 구성 완료·서버 적용 대기 (Claude/2026-09-22) | 없음 |
| [B-36](#b-36) | **봇 체계 확정** — 마스터 TYBot + 전문 봇 | **높음** | 설계 완료 (2026-09-02) | B-27a |
| [B-37](#b-37) | **요약 검토 승인 흐름** (Hermes 흡수) | **높음** | 후보·승인·Canvas 구현 완료·운영 검증 대기 | B-36 |
| [B-38](#b-38) | 팀 개발자가 전문 봇 배포 — **저장소 분리** | 중 | HTTP v2 기반 구현 완료·실행 배선/운영 검증 대기 | B-36 |
| [B-39](#b-39) | 공식 법령 조회 도구 — 외부 MCP 연동 | 중 | 조사 완료·B-55 선행 도구로 확정 | B-36 |
| [B-40](#b-40) | **검색을 DB 인덱스로** — raw_line 이 비어 있다 | **높음** | 색인·검색 완료 (2026-09-04) · 측정 대기 | 없음 |
| [B-41](#b-41) | 첨부 문서를 답변이 실제로 읽는가 | **높음** | 변환·게이트 완료 (2026-09-08) · 실측 대기 | 없음 |
| [B-42](#b-42) | TYBot·Hermes 공통 기능의 단일 책임화 | **높음** | 준비됨 · Hermes 변경 가능 시 착수 | B-37, B-38 |
| [B-43](#b-43) | 채널 권한 DB 통합과 콘솔 전체 채널 관리 | 높음 | 부분 구현·운영 검증 대기 | B-08, B-23, B-37 |
| [B-44](#b-44) | **마스터 판단·전문 봇 전용 답변 오케스트레이션** | **긴급** | 보완 완료·Linux/운영 검증 대기 (Codex/2026-09-14) | B-36, B-27a |
| [B-45](#b-45) | 운영 경고 복구·변환 재처리·스레드 진행 안내 | **긴급** | 핵심 구현 완료·운영/잔여 검증 대기 (Claude·Codex/2026-09-15) | B-41, B-44 |
| [B-46](#b-46) | **채널 파일 목록·Canvas 첨부·링크 수집** | **긴급** | 구현 완료·운영 검증 대기 (Codex/2026-09-15) | B-45 |
| [B-47](#b-47) | **의도 분류를 LLM 이 한다 — 규칙은 검증·폴백만** | 높음 | 구현 완료·운영 검증 대기 (Codex/2026-09-15) | B-44 |
| [B-48](#b-48) | XLSB 문서 변환 지원 | 높음 | 진단 완료·착수 대기 (오너 지시 2026-09-15) | B-41 |
| [B-49](#b-49) | **PII 오탐 개선·AI 제목·Canvas 산출물 렌더링** | **높음** | 코드 QA 완료·운영 검증 대기 (Claude+Codex/2026-09-15) | B-41, B-44, B-46 |
| [B-50](#b-50) | **요약 검토 Canvas + DM 승인 혼합형** | 높음 | 코드 QA 완료·운영 검증 대기 (Claude+Codex/2026-09-16) | B-37, B-49 |
| [B-51](#b-51) | **보관·삭제된 채널을 근거에서 뺀다** | 높음 | 구현 완료·운영 검증 대기 (Claude/2026-09-16) | B-37 |
| [B-52](#b-52) | **Clio 발표문·장문 보고서 전문 봇 연계** | 중 | 대기 · Clio 소스·계약 수령 후 착수 | B-44, B-49, B-53 |
| [B-53](#b-53) | **외부 개발 전문 봇 공통 계약 v2·근거·도구 권한** | 높음 | 설계 완료·구현 대기 | B-38, B-44 |
| [B-54](#b-54) | **최신 공식정보 조사 전문 봇** | 중 | 설계 완료·공식 웹 도구 선행 | B-53 |
| [B-55](#b-55) | **공종별 법령·준수사항 전문 봇** | 높음 | 설계 완료·법령 조회 도구 선행 | B-39, B-53 |
| [B-56](#b-56) | **승인 요약을 원문 검색 길잡이로 사용** | 높음 | 구현 완료·운영 검증 대기 (Claude/2026-09-17) | B-37, B-40, B-50 |
| [B-57](#b-57) | **봇과의 DM — 개인 작업공간(수집·본인 전용·강한 맥락)** | **높음** | 구현 완료·운영 검증 대기 (Claude/2026-09-18) | B-40, B-44 |
| [B-58](#b-58) | **2026-09-18 답변 문제 패킷 수정(분류 폴백·범위 복귀·피드백 재시도)** | **높음** | 구현 완료·운영 검증 대기 (Claude/2026-09-18) | B-44, B-47, B-57 |
| [B-65](#b-65) | **Archiving Bot 분리·PF 원본 Hermes 직접 호출** | **긴급** | 진행중 (Codex/2026-09-23, 그림자 수집만 구현) | B-38, B-42, B-63 |
| [B-66](#b-66) | **소급 원문 완료와 첨부 미완료 분리·실패 좌표 보존** | **높음** | 준비됨 | B-65 |
| [B-67](#b-67) | **첨부 실패 Master 안내·Hermes Slack 수동 검토** | 높음 | 준비됨 | B-45, B-63, B-66 |
| [B-68](#b-68) | **TYBot-사람 1:1 DM 보존을 Archiver로 인수** | **높음** | 진행중 (Codex/2026-10-01, 계약 정리·런타임 미구현) | B-57, B-65, B-66 |
| [B-69](#b-69) | **같은 분·동일 본문인 별개 Slack 메시지 누락 방지** | **긴급** | 준비됨 (Claude 검증 요청 예정) | B-65 |
| [B-70](#b-70) | **봇 대화·DM 원문·첨부 90일 보존 집행** | **높음** | 준비됨 (오너 결정 2026-10-02, 구현 전) | B-57, B-68 |
| [B-71](#b-71) | **콘솔 보존 기간 설정·영구 보관 선택** | 중 | 준비됨 (콘솔 분리 작업 후) | B-08, B-70 |

---

## B-99
### 섀도 수집 완전 제거 — 옛 `workspaces/` 쓰기 차단과 단일 Archiver 경로

**최우선 (긴급·운영 장애) · 진행중 (Claude 총괄/2026-11-20) · 의존 B-65, B-68, B-94, B-98**

**왜 (2026-11-20 장애).** `tybot-archiving-shadow@tyit` 가 16:14부터 10초마다 재시작했다
(`ArchiverConfigError: live archive root still contains legacy workspace: tyit`). Archiver 는
운영 루트에 옛 `ARCHIVE_DIR/workspaces/<ws>` 가 있으면 기동을 거부하는데, **Master 가 그
디렉터리를 계속 만든다.** 11-19 15:16 사용자 DM 1건이 `workspaces/tyit/dm/<user>/raw` 로
쓰였고 그 뒤 첫 재시작에서 수집·이미지 알림이 모두 멈췄다. 5개 워크스페이스 전부에 같은
디렉터리가 있었다(civil·mgmt·tyit `dm`, archi·invest `channels`). 지금 떠 있는 Archiver 는
그 디렉터리가 생기기 전에 기동해서 살아 있을 뿐 **재시작하면 같이 죽는다.**

**임시 조치(오너 서버 실행, 2026-11-20).** 옛 디렉터리 20개 파일을
`/var/lib/tybot/archive-legacy-quarantine-20261120/workspaces` 로 **이동**(삭제 없음).
B-98 이행 도구로 병합할 대상이다. 서버 유닛이 옛 판이라 `ReadWritePaths` 에
`/var/lib/tybot/image-description-notify` 가 없어 B-94 알림이 조용히 실패했다 → 저장소
유닛을 다시 설치.

**재발(2026-11-24 확인).** 1단계 코드가 서버에 들어가기 전인 11-23 07:27(archi `channels/…/raw`)과
13:09(tyit `channels/…/raw`·`attachments/<fid>/…md`)에 옛 코드가 `workspaces/` 를 다시 만들었다.
모양으로 보아 Master 채널 쓰기(소유 기록 없음 허용, B)와 변환 재처리의 옛 배치 분기(C)다.
archi Archiver 가 기동 거부로 재시작을 반복했다. 3개 파일을
`/var/lib/tybot/archive-legacy-quarantine-20261124/workspaces` 로 **이동**(삭제 없음, B-98 병합 대상)하고
archi 를 재시작해 복구했다. 같은 날 배포(`31e3a07`)로 1·2단계 코드가 깔렸다 — 다음에 다시
생기면 아직 막지 못한 쓰기 경로가 있다는 뜻이다.

**재재발(2026-11-26 확인) — 막지 못한 경로였다.** 11-25 15:32 Master 가 **DM 첨부 정본** 한 건을
`workspaces/tyit/channels/<D…>/attachments/<fid>/<rev>.md` 에 썼다. DM 원문은 11-20 에 개인 배치로
옮겼지만, 원문보다 먼저 도는 첨부 정본 쓰기(`pilot._write_attachment_docs`)는 위치를 넘기지 않았고,
첨부 writer(`attachment_writer.write_docs`)에는 원문 writer 의 가드가 없었다. 11-26 Archiver 재시작에서
tyit 가 기동 거부로 재시작을 반복했다. 고침: 첨부 writer 도 운영 루트에서 위치 없는 쓰기를
`LegacyLayoutRefused` 로 거절하고, Master 는 DM 첨부를 그 사람의 DM 배치(`<ws>/dm/<user>/archive`)에
쓴다(`tests/test_master_dm_layout.py`). 그 1개 파일은 `archive-legacy-quarantine-20261126` 으로
**이동**한다 — DM 첨부라 B-98 로 채널 배치에 병합하지 않는다.
- [ ] 후속: 개인 DM 배치의 첨부 정본을 읽는 쪽이 없다(`attachment_reader.SHADOW_ATTACHMENT_GLOB`
  은 채널 배치만 본다). 본인 DM 에서 지난 첨부를 근거로 쓰려면 reader 에 `dm_user` 권한과 함께
  붙여야 한다 — 권한 설계가 필요해 이번에 하지 않았다

**2026-12-10 문제 패킷 — archi 수집 공백 의심(서버 확인 필요).** archi 의 일부 채널 원문이 11-23(위 재발일)에서 멈춰 있고, 12-09 질문의 답이 그 뒤 자료를 실시간 조회로만 찾았다. 다른 워크스페이스는 12월 원문이 있다. Archiver 가 11-24 재시작 뒤에도 그 채널을 다시 받지 못하는지 `diagnose_collection.py` 와 유닛 로그로 확인하고, 비었으면 소급한다. 판정·명령: `docs/verification/2026-12-10-answer-issue-fixes.md` 묶음 E.

**배포 순서 주의.** 콘솔 배포는 **이미 깔린** `/opt/tybot/deploy/update.sh` 를 실행한다. 그래서
`update.sh` 에 넣은 Archiver 유닛 전환은 그것을 깐 배포가 아니라 **그다음 배포**에서 돈다.

**오너 결정(2026-11-20).** 섀도는 없앤다. 「옛 writer 가 정본이고 Archiver 는 비교용」 인
구조가 남아 있는 한 두 쓰기 경로가 서로를 죽인다.

#### 지금 옛 배치에 쓰는 곳 (조사 2026-11-20)

| 쓰는 곳 | 프로세스 | 막는 장치 |
|---|---|---|
| `slack/pilot.py` `_ingest_dm` → `writer.dm_dir` | Master | **없음** — DM 마다 |
| `slack/pilot.py` `_ingest_live`·`_ingest_channel`, `collect.py` `collect_workspace` | Master·`tybot-collect` 타이머 | `master_may_write` — 소유 기록 없음·DB 실패면 **허용** |
| `scripts/drain_conversion_queue.py` 원문 줄 추가(비분리 분기)·`write_docs(channel_archive=None)` | `tybot-convert-retry`·`-nightly` | **없음** |
| `scripts/backfill_channel_history.py`·`sync_channel_files.py`·`convert_staged_attachments.py` | 수동 | 기본 `--archive=ARCHIVE_DIR` |

#### 1단계 — 장애 재발 차단 (긴급)

- [x] **A. Master DM** — `_ingest_dm` 을 운영 루트의 새 DM 배치(`shadow_paths.dm_archive_dir`,
      `<ws>/dm/<user>/archive`)로 쓴다. 검색(`store._files`)은 두 배치를 이미 읽는다. 옛
      `writer.dm_dir` 기본 경로는 **운영 루트에서 쓰지 못하게** 막는다 — Claude 2026-11-20
      (`tests/test_master_dm_layout.py`)
- [x] **B. Master 채널 쓰기 fail-closed** — `write_owner.decide` 에서 소유 기록 없음·DB 조회
      실패를 Master 허용이 아니라 **거절**로. 2026-11-18 전 채널이 Archiver 소유다.
      `collect.py`·`_ingest_live`·`_ingest_channel`·수동 스크립트 기본값 — 하위 에이전트 2026-11-20.
      `write_owner.decide` 는 행 없음·조회 실패에 `no-owner-row`·`owner-lookup-failed` 로 거절.
      `writer.ingest` 는 운영 루트(`ARCHIVE_DIR` 또는 `<root>/<ws>/` 존재)에서 옛 배치 기본
      경로로 떨어지면 `LegacyLayoutRefused`. collect·backfill·sync·convert_staged 는 미리
      물어 실패로 센다(`tests/test_no_legacy_workspaces_writes.py`). `convert_staged_attachments.py
      --apply` 는 이제 운영 루트에서 항상 거절된다(오프라인 사본 `--archive` 만)
- [x] **C. 변환 재처리의 옛 배치 분기 차단** — `drain_conversion_queue.py` 비분리 분기·
      `channel_archive=None` 일 때 옛 경로로 쓰지 말고 건너뛰며 코드로 남긴다 — 하위 에이전트
      2026-11-20. `channel_archive_for` 가 채널별 경로를 직접 찾고, 못 찾으면
      `channel_archive_unresolved`(재시도 없음). 쓰기는 항상 채널별 경로
      (`tests/test_drain_conversion_channel_layout.py`)
- [x] **D. Archiver 관측** — 이미지 알림 drain 이 잠금/IO 실패를 삼키지 말고 경고 로그.
      옛 디렉터리 감지 시 오류 메시지에 경로와 「B-98 격리 후 재시작」 안내 — 담당 Claude
- [x] **E. 배포 점검** — 설치된 systemd 유닛이 저장소 판과 다르면 진단에서 드러나게
      (`scripts/check_env.py` 또는 배포 확인 스크립트) — Claude 2026-11-20.
      **`deploy/install.sh` 가 Archiver 유닛을 설치하지 않았고** 알림 디렉터리도 만들지 않았다 →
      둘 다 추가. `scripts/check_unit_drift.py` 가 설치된 유닛과 `deploy/` 를 대조
- [x] 회귀 시험: 어떤 Master 경로도 운영 루트 아래 `workspaces/` 를 만들지 않는다(쓰기 경로 목록
      `tests/test_write_paths_inventory.py` 갱신 포함)

#### 2단계 — 섀도 제거

**2단계 설계 결정 (Claude/2026-11-24 — 분담 작업의 계약).**

- **D1 루트 하나.** Archiver 는 `ARCHIVE_DIR` 에만 쓴다(채널 `<ws>/<cid>__<name>/archive`).
  `ARCHIVER_SHADOW_DIR`·`ARCHIVER_SHADOW_LAYOUT` 은 런타임이 읽지 않는다. 남아 있으면
  기동 로그에 「무시함」 한 줄을 남긴다. `ARCHIVER_LIVE_WRITES_ENABLED` 는 이제 필수가 아니다.
  다만 명시적으로 끈 값(`0`·`false`·`off`)이면 기동을 거부한다 — 운영 쓰기가 아닌 모드가 없다.
  운영 스위치는 DB 의 Archiver live 플래그와 채널 소유 기록이다.
- **D2 `shadow` 모드는 읽기 전용 과거값.** 수집하지 않는다(`refused`). 멤버십 동기화가
  `active` 로 올린다(2026-11-18 결정 그대로). 상태 전이: `off → active`(인수 좌표 필수),
  `active ↔ paused`. 옛 `shadow` 행은 `active·paused·off` 로만 나간다.
- **D3 DM 쓰기는 Master 하나.** 1단계에서 Master 가 운영 루트의 개인별 배치에 쓴다.
  Archiver 의 DM 인계 소비자가 같은 경로에 쓰면 한 파일에 쓰는 프로세스가 둘이 된다.
  그래서 인계 거울(`ARCHIVER_DM_MIRROR_ENABLED`)과 소비자(`ARCHIVER_DM_CONSUME_ENABLED`)를
  은퇴시킨다 — 켜져 있어도 「무시함」 경고만 남긴다. 섀도 루트의 DM 사본은 Master 가 옛 배치에
  쓴 원문(격리분)과 같은 것이다. 그 원문은 B-98 병합으로 되살린다.
- **D4 유닛 `tybot-archiver@`.** `Conflicts=tybot-archiving-shadow@%i.service` 로 옛 유닛과
  동시에 돌지 못하게 한다. `LOCK_DIR=/var/lib/tybot/archiver/%i/.locks`, 잠금 이름은
  `archiving-bot-<ws>` 이다. `ReadWritePaths` 에서 섀도 루트를 뺀다. `check_unit_drift` 는 새
  유닛을 필수로 보고, 옛 유닛이 남아 있으면 `retired-present` 로 알린다.
- **D5 ACK.** `written_to` 는 항상 `live` 다. `SHADOW` 상수는 과거 행을 읽는 데만 남긴다.
  스키마의 `written_to` CHECK 는 과거 행 때문에 그대로 둔다. `archive_channel_mode.mode` 와
  supervisor `desired_mode` 의 `shadow` 는 **남은 행이 0일 때만** 빼는 가드 블록으로 지운다.
- **D6 콘솔.** 섀도 루트 집계와 shadow 모드 선택지를 없앤다.
- **D7 운영 도구.** 단일 루트로 바꾼다: `ack_reconcile`·`retention`·`file_inventory`·
  `file_audit*`·`file_recovery`·`drain_conversion_queue`(항상 채널별 배치). `shadow_root.py` 와
  `migrate_shadow_root.py` 는 삭제한다. 서버의 섀도 루트 **데이터는 지우지 않는다**(보관).
- `shadow_paths` 모듈 이름은 운영 배치도 쓰므로 그대로 둔다(이름 변경만 하는 churn 금지).

- [x] Archiver `shadow` 모드 수집·섀도 루트 제거(`ArchiveCollector`, `archive_root`). ACK 는 항상
      `live`. `SHADOW` 상수는 과거 행 읽기용으로만 남김(D5)
- [x] DM 인계: 일원화 대신 **은퇴**(D3). Master 거울·Archiver 소비자 제거, Master 가 단독 writer
- [x] 콘솔·스키마: shadow 선택지·섀도 집계 제거. `mode`·supervisor `desired_mode` CHECK 는 남은 행
      0일 때만 좁히는 가드 블록. `written_to` CHECK 는 과거 행 때문에 유지. supervisor 희망 상태는
      `off|live`
- [x] 유닛 `tybot-archiver@`(`Conflicts=` 옛 유닛), `LOCK_DIR=/var/lib/tybot/archiver/%i/.locks`,
      `check_unit_drift` 의 `retired-present`, 전환 절차 `docs/deploy/archiver-unit-switch.md`
- [x] `shadow_root.py`·`migrate_shadow_root.py` 삭제, 운영 도구 단일 루트(D7)
- [ ] 서버 전환(절차 문서 순서) — 오너
- [ ] 남은 정리: `supervisor_state.PILOT_MODES` 문서·`handover.py` 의 「역인수 → shadow」 문서,
      콘솔 `PILOT_BLOCKED_FLAGS` 의 `archiver_writes_live`, 섀도 루트 데이터 보관 방식.
      `active·paused → off` 길이 없다(운영 정지는 `paused`) — 필요하면 따로 정한다
- [ ] 격리한 `archive-legacy-quarantine-20261120` 을 B-98 도구로 dry-run → apply

**완료 조건.** Master·타이머·스크립트 어느 것도 운영 루트에 `workspaces/` 를 만들지 않고,
5개 Archiver 를 동시에 재시작해도 모두 `active`, 섀도 경로·모드가 코드와 DB 에 없다.

---

## B-97
### Google Drive 승인 폴더를 TYBot/VIPBot 공통 근거로

**0단계 긴급 · 나머지 높음 · 설계 초안 (Claude/2026-11-18) · 의존 B-46, B-73, B-81, B-83, B-86**

설계: [`docs/design/google-drive-evidence.md`](docs/design/google-drive-evidence.md) ·
위협 모델: [`docs/design/google-drive-threat-model.md`](docs/design/google-drive-threat-model.md)

**왜.** 현장·본부는 문서를 Slack 에 올리지 않고 Drive 링크로 공유한다. 지금은 링크 한 줄만
남아 「그 문서에 뭐라고 돼 있었지」 에 근거가 없다. Slack Google Drive 앱을 설치해도 본문은
봇이 받을 수 없다 — Slack 원격 파일은 포인터이고, 본문을 내려주는 Slack 메서드가 없다.

**지키는 선.**
- Slack 외부 파일·`external_url`·Drive URL 에 Slack `Authorization` 헤더를 절대 보내지 않는다
- Drive 본문은 **Drive API 전용 자격**으로만. 평문은 저장소·DB·로그 어디에도 없다
- **콘솔에서 승인한 Shared Drive·폴더만.** 루트마다 `(workspace, channel_id)` 를 DB 에 둔다(`.env` 정책 아님)
- Drive 문서는 **결속 채널 ACL 을 상속**. 다른 채널에 링크가 올라와도 넓어지지 않는다
- 변환·PII 마스킹·정본(`AttachmentDoc`)·revision·색인은 기존 경로 재사용
- 삭제·권한 철회·다운로드 제한 → 근거에서 제외. revision 변경 → 새 판, 옛 판은 근거에서 내림
- 출처는 원본 Drive 링크 + 파일명(마스킹) + 수정 시각
- TYBot(`visible_docs`)·VIPBot(`bot_source_channel`)은 같은 수집본을 각자 기존 권한으로 읽는다
- 초기 범위 밖: 개인 My Drive 전체, domain-wide delegation, Drive 쓰기, 답변 시점 실시간 조회

**발견(2026-11-18).** `archive/files.py` 의 `download_bytes`·`download_text` 가 호스트 검사 없이
`url_private_download or url_private` 에 Slack Bearer 토큰을 붙인다. Slack 문서상 원격 파일의
`url_private` 은 임의 호스트일 수 있다. 수집(`stage_attachments`)·DM 인계(`slack/pilot.py`)·Canvas
세 경로가 같은 함수를 쓴다. 질문 첨부 경로(`question_files.py`)만 `files.slack.com` 으로 막혀 있다.
→ **0단계는 Drive 기능과 무관하게 먼저 고친다.**

#### 단계 (설계 §11)

- [x] **0 (긴급)** Slack 다운로드 호스트 가드: `mode=external`/`is_external`/`filetype=remote`
      거부, https + `files.slack.com` 정확 일치, 리다이렉트로 호스트가 바뀌면 헤더 제거·실패,
      `external_skipped` 로 흔적 남김. 세 호출 경로 회귀 시험 — Claude 2026-11-20.
      `files.authorized_download_url` 가 요청 전에 판정하고, 모듈 `urlopen` 은
      `_SlackOnlyRedirect` opener 다(Slack 밖으로 가는 리다이렉트는 따라가지 않고 실패).
      원격 파일은 `[첨부:외부파일] 이름 (gdrive)`·`status=external_skipped`·재처리 큐 없음,
      추적에는 `code=external-file`(SKIPPED). 시험 `tests/test_slack_download_guard.py`(20)
- [ ] 1 스키마·역할(`tybot_drive` 신규), `DriveClient` 프로토콜 + 가짜 클라이언트, 자격 저장소(전용 키) — Claude
- [ ] 2 Archiver 링크·원격파일 감지 → `gdrive_link_sighting`(좌표만) — Claude
- [ ] 3 범위·다운로드 제한 판정, export(Docs→docx, Sheets→xlsx, Slides→pptx)·download, staging 출력 — Codex(B-81 종료 후)
- [ ] 4 정본 발행(`gd_<id>`, `source_kind: gdrive`)·출처 형식·`EvidenceRef` 확장 — Claude
- [ ] 5 변경 로그 동기화·일일 전수 대조·철회 표식·색인 삭제 — Codex
- [ ] 6 콘솔 「근거 소스 > Google Drive」(연결 상태·승인 루트·마지막 동기화·실패·철회·소급 dry-run) — Claude
- [ ] 7 systemd 유닛(설치 시 비활성)·배포 — Codex
- [ ] 8 운영 착수: 자격 생성·egress·시범 루트 1개·철회 3종 실측 — 오너+인프라+Claude

1~7 은 **가짜 Drive 클라이언트로만** 시험한다. 실제 Google 호출과 운영 자격 생성은 8단계에서 사람이 한다.

#### 오너 결정 대기 (설계 §12)

D1 자격 종류(서비스 계정 키 / OAuth / WIF) · D2 Drive 권한 < 채널 멤버일 때 · D3 루트↔채널 1:1 ·
D5 철회 반영 주기 · D6 철회 본문 삭제 시점 · D7 다운로드 제한 파일 · D8 콘솔 자격 입력 방식 ·
D9 시범 범위 · D11 서비스 계정 Shared Drive 멤버 가능 여부(인프라) · D12 egress 방화벽 · D13 키 회전 책임자

#### 하지 않는 것

이 작업은 B-81 파일(`src/tybot/archive/image_description_store.py`, `tests/test_image_description_store.py`)과
B-81 세부 항목을 고치지 않는다. Drive 이미지는 B-81 이 받는 staging 형식으로 넘기기만 한다.

---

## B-85
### 답변 캐시와 사용자별 TYBot/VIPBot 일일 성공 답변 10회 제한

**최우선 · 완료 (Codex/2026-11-10) · 의존 B-19, B-27b, B-83**

오너 결정(2026-11-10): 토큰 사용을 줄이고 한 사용자의 과도한 호출을 막는다. 제한은
**Slack 사용자별·KST 날짜별**로 TYBot 10회, VIPBot 10회를 각각 계산한다. 회사 전체
10회로 묶지 않으며 두 봇의 횟수도 합치지 않는다.

#### 성공 답변의 정의

- 답변 생성과 Slack 전달이 모두 성공한 회차만 1회다. `answered`·`advice`와 근거 있는
  정상 Canvas 전달을 포함한다. 캐시 적중도 사용자가 답변을 받았으므로 1회다.
- timeout, provider 오류, `no_hits`, `no_access`, 권한 확인 실패, Canvas와 메시지 전달이
  모두 실패한 회차는 세지 않는다.
- 동시 요청이 10회를 넘기지 않도록 시작 전에 DB에서 예약하고, 위 실패면 환급한다.
  Slack 재전송 이벤트는 `qa_record_id`/event 좌표로 멱등 처리해 두 번 세지 않는다.
- 제한 도달 안내는 남은 횟수·초기화 시각을 말하되 API 비용·내부 토큰 수를 노출하지 않는다.

#### 캐시 계약

- 1차는 변환 결과·검색 후보·원문 열기처럼 사실을 만들지 않는 결정적 단계부터 캐시한다.
- 최종 답변 캐시는 `bot variant + 사용자 권한 fingerprint + 정규화 질문 + 대화 힌트 +
  EvidenceRef/source revision + model/prompt revision`이 모두 같을 때만 허용한다.
- 적중 시에도 현재 ACL과 원문 revision을 다시 열어 확인한다. 좌표가 하나라도 바뀌면 폐기한다.
- 사용자 피드백·개인화 힌트가 다른 요청끼리 답변 캐시를 공유하지 않는다. 캐시 본문을 원문이나
  새 근거로 저장하지 않는다.

- [x] 성공 전달 예약·확정·환급 DB 원장과 날짜 경계(KST), 멱등 키 구현
- [x] TYBot/VIPBot 별도 10회와 오류 미차감, 동시 11개 요청 회귀 시험
- [x] Anthropic 정적 시스템 프롬프트 5분 캐시와 cache write/read 비용·적중 로그
- [x] 결정적 검색/변환 캐시부터 적용하고 적중률·절약 토큰·무효화 사유를 감사 로그에 기록
- [x] 최종 답변 캐시는 ACL·원문 revision·프롬프트 판이 모두 결속된 뒤 별도 활성화

---

## B-86
### PII·민감정보 결정적 마스킹 후 아카이브·답변 허용

**최우선 · 완료 (Claude/2026-11-10) · 의존 B-07, B-49, B-70**

오너 결정으로 기존 「PII가 있으면 전체 아카이브 금지」를 완화한다. **평문 민감정보를
보관한다는 뜻은 아니다.** 수집 시 결정적 마스킹을 먼저 적용하고, 평문은 파일·DB·로그·감사
기록 어디에도 쓰지 않는다. 마스킹할 수 없는 바이너리·이미지·불확실 문서는 기존처럼 격리한다.

- 주민·외국인번호, 계좌·카드, 전화·이메일, 주소, 사람 이름과 계약자 명단 등 유형별 마스크를
  한 모듈에서 정의한다. 같은 원문은 같은 마스킹 결과를 내되 원문 복원이 가능한 키는 저장하지 않는다.
- 아카이브에는 `masked=true`, 탐지 유형, 정책 revision, 원문 좌표와 원문 hash만 남긴다.
  마스킹 전 문자열과 주변 원문은 진단 메시지에도 남기지 않는다.
- 봇 답변도 전달 직전 같은 마스커를 거친다. 모델이 평문을 반환해도 Slack·Canvas·QA 로그에는
  마스킹본만 나간다. **봇 답변 자체를 원문 아카이브에 넣지는 않는다**(재귀 금지 유지).
- 마스킹본은 사실 근거가 될 수 있으나 가려진 값을 추론·복원하지 않는다. 중요한 식별값 질문은
  「가려져 확인할 수 없음」으로 답한다.

완료(2026-11-10, Claude):

- [x] 공통 `mask_sensitive()` 와 정책 revision (`src/tybot/sensitive_mask.py`)
- [x] writer 가 마스킹 전 본문을 쓰지 않는지 — 실패 주입·로그·NUL 주입 시험
- [x] 답변·Canvas·근거 보기 전달 직전 마스킹 (`Answer.to_slack`·`evidence_view`)
- [x] 가릴 수 없는 것은 계속 격리하는 경계 시험
- [x] AGENTS.md 원칙 5 · CLAUDE.md 갱신

되돌릴 수 없게 만들었다 — 짧은 해시 토큰을 쓰지 않는다. 전화번호 경우의 수가
1억 남짓이라 해시를 돌려보면 역산되고, 소금이 같은 저장소에 있으면 같은
이야기다. 대신 **문서 안에서만** 번호를 붙여 두 사람을 구분한다.

보안 검토가 찾은 네 구멍을 닫았다 — 구분자 없는 주민번호, NUL 주입으로 수집이
죽는 것, 손으로 쓴 토큰이 번호를 밀어내는 것, 근거 줄의 검색어·첨부 파일명.

**남은 결정 하나(오너):** 평범한 문서 안에 주민번호가 **한 건** 있으면 지금도
첨부 전체가 `pii_refused` 다(`pii_screen.screen_document`). 대화 줄은 가려서
보관하는데 첨부는 아니다. 50쪽 사양서가 한 줄 때문에 빠지는 것을 그대로 둘지,
문서 분류(명단·등기부등본)만 격리로 남길지는 별도 판단이 필요하다.

---

## B-87
### `/채널 상태` 필수 앱 참여 진단 — Archiver·TYBot·rhwp·Hermes

**최우선 · 완료 (Claude/2026-11-11) · 의존 B-37, B-65, B-72**

현재 상태 화면은 일부 봇만 확인해, HWP 변환 앱이나 전문봇이 빠져도 정상처럼 보일 수 있다.
채널별로 **Archiver, TYBot, rhwp, Hermes** 네 역할의 참여 여부를 각각 표시한다.

- 앱 ID는 이름으로 추측하지 않고 콘솔/DB의 활성 service binding과 검증된 Slack app/bot ID를 쓴다.
- 역할별 `참여`, `미초대`, `확인 불가`, `해당 없음`을 구분한다. Slack API 실패를 미초대로 단정하지 않는다.
- VIPBot은 해당 채널의 필수 앱이 아니므로 별도 관리 범위에서만 표시하고 네 역할 판정을 흐리지 않는다.
- rhwp는 HWP 변환을 쓰는 운영 채널에서 필수로 표시한다. Hermes가 외부 RPC만 쓰고 Slack 앱이 필요 없는
  구성이라면 `해당 없음(외부 전문봇)`으로 사실대로 표시한다.

진행(2026-11-10, Claude):

- [x] 네 역할 identity 조회와 채널 membership 대조 구현
      (`channel_apps.py` 판정 · `channel_app_probe.py` 수집)
- [x] 누락 앱 이름과 초대 방법을 한 화면에 표시 (`/채널 상태` 의 「필수 앱」 줄)
- [x] private channel·Slack API 오류·DB binding 누락·외부 Hermes 모드 회귀 시험
      (`tests/test_channel_apps.py` 40건 · 돌연변이 11종)

정체성은 `bot_connection` 의 검증된 `bot_user_id`(state=`enabled` 만)와 콘솔이
관리하는 변환 앱 ID 뿐이다. 이름은 보지 않는다. 멤버 목록을 끝까지 읽지 못하면
통째로 버리고 `확인 불가` 로 적는다 — 반쪽 목록은 뒤 페이지의 앱을 「미초대」 로
만든다.

남은 것: 실제 워크스페이스에서 `/채널 상태` 를 쳐 네 줄이 사실과 맞는지 확인
(서버에서 사람이 해야 한다).

---

## B-88
### 전역 화·금 17시 요약 검토와 미검토 후보 자동 봇 요약 전환

**최우선 · 진행중 (Codex/2026-11-10) · 의존 B-37, B-50, B-56, B-79**

채널별·날짜별 예약을 폐지하고 등록된 전역 대상 채널을 **매주 화요일·금요일 17:00
Asia/Seoul** 한 회차로 묶는다. 검토자가 기한 안에 처리하지 않은 후보는 자동으로 봇 요약 상태로
전환한다. 기존 「사람 승인 전에는 요약을 발행하지 않는다」 정책은 폐기한다.

단, 생성 요약은 계속 **파생 자료**다. 원문을 대체하거나 봇 답변을 원문으로 되먹이지 않고,
검색에서는 B-56처럼 원문을 찾는 길잡이로만 사용한 뒤 현재 ACL로 원문을 다시 연다.

- [x] 전역 timer와 회차 ID, 중복 실행 락, 휴일에도 실행할지 정책을 명시
- [x] 검토 유예시간을 설정으로 두고 만료 시 `auto_bot_summary`로 전환; 승인 요약과 구분
- [x] 검토자 없음·DM 실패·미응답·일부 채널 실패가 다른 채널을 막지 않게 구현
- [x] 자동 요약도 원문 EvidenceRef·정책/model revision·생성 시각을 보존
- [x] 기존 채널별 예약 설정 migration 및 UI/API 정리 — Slack 채널 생성·수정에서 시각·주기
      입력 제거, 콘솔 API·`/채널 상태` 는 「매주 화·금 17:00 KST」 만 표시(`scheduleSource:
      "global"`). DB `send_at`·`schedule_kind`·`weekday` 는 호환용으로 남기고 실행 판단에 쓰지
      않으므로 데이터 migration 은 없다 (Claude/2026-11-11)

---

## B-89
### 매일 새벽 변환 재점검·소급과 요약 검색 색인 배치

**최우선 · 진행중 (Claude/2026-11-11, 변환 쪽부터) · 의존 B-12, B-45, B-46, B-66**

매일 새벽 등록 채널의 변환 실패·미지원·rhwp 위임 미완료를 다시 확인하고, 변환기가 새로
지원하는 파일을 소급 적용한다. 같은 배치 계열에서 생성 요약을 DB 검색 색인에 올려 반복 질문의
검색량과 지연을 줄인다.

- 변환 배치는 원본 revision·converter revision·실패 코드를 비교해 **바뀐 것만** 재시도한다.
  PII/권한 거절은 변환 실패처럼 자동 재시도하지 않는다.
- 성공 전에는 cursor를 완료로 넘기지 않고, 실패 좌표·다음 재시도 시각·시도 횟수를 남긴다.
- 요약은 원문과 다른 derived 테이블에 저장하고 FTS/키워드 후보 축소에 즉시 사용한다.
  답변 근거는 요약이 아니라 현재 ACL로 다시 연 원문 좌표다.
- pgvector 생성은 B-12의 임베딩 provider 승인 전에는 실행할 수 없다. 그 전에는 DB 저장과
  `pg_bigm`/FTS 색인까지만 운영하고, provider 승인 뒤 같은 derived revision에 벡터를 추가한다.

- [x] 새벽 실행 시각·동시성·회차 상한을 timer 설정으로 제공 — `tybot-convert-nightly.timer`
      03:20(±10분), oneshot 이라 회차는 하나씩이고 작업은 큐 lease 로 한 프로세스만 잡는다.
      처리 상한은 unit `--limit`. 한 밤 소급 상한(기본 50)·rhwp 대기(기본 6시간)는 아래
      「변환 정책 DB 이전」 으로 DB 정본에 옮겼다. 실행 시각 03:20 은 timer 에 남긴다
- [x] 변환 inventory 비교, 선택 재처리, rhwp 결과 대조, 실패 좌표 원장 구현 —
      `--nightly` 한 회차 = 일시 실패 재시도 → **판정 변경**(미지원인데 지금 변환 가능,
      또는 암호·손상·빈 출력인데 기록된 변환기 판이 지금과 다름) → 구버전 성공 재변환 →
      rhwp PDF 미확인 집계(직접 변환하지 않음). `pii_refused`·`original_changed`·
      `original_missing` 은 열지 않는다. 큐 키에 변환기 판이 들어가 같은 판으로는 4회까지만
      돈다. 실패 좌표·시도 횟수·다음 재시도 시각은 `conversion_job` 이 원장이다
      (`conversion_recheck.py`, Claude/2026-11-11)
- [x] 요약 derived 스키마와 원문 EvidenceRef, 키워드 색인·ACL 재검증 구현 — derived 표
      (`approved_summary_item`)·원문 좌표·현재 ACL 재개봉은 B-56 그대로. 새로 더한 것은 **DB 키워드
      거르기**: 예전엔 최근 500건만 읽어 501번째부터는 맞아도 길잡이가 못 됐다. 이제 질문 낱말로
      `lower(replace(body, ' ', ''))` 를 LIKE 로 먼저 거른다(점수 기준과 같아 맞을 항목은 빠지지
      않음). `summary_index_schema.sql` 이 pg_bigm 식 인덱스(없으면 pg_trgm)를 만든다
      (Claude/2026-11-11)
- [x] 임베딩 미설정이면 키워드 색인만 성공하고 vector 상태는 `parked`로 남기는 시험 —
      `approved_summary_item.vector_state`(기본 `parked`, CHECK parked·pending·ready·failed).
      길잡이는 벡터 상태를 보지 않는다. 실DB 시험은 `TEST_DATABASE_URL` 이 있을 때만 돈다
- [ ] 처리량·재처리 성공률·검색 후보 감소·절약 토큰을 운영 지표로 기록 — **변환 쪽 완료**:
      회차별 처리량·성공률·소급·이월·rhwp 미확인을 `staging/_reports/convert-nightly-last.json`
      과 journal `convert_nightly_metrics` 줄에 남기고 콘솔 「아카이브 진단」 에 표시(전체
      워크스페이스 권한만). 요약 길잡이 후보 축소는 `승인 요약 길잡이 후보 읽음=N 선택=M` 로그로
      남김. **절약 토큰은 미측정** — 길잡이는 원문 줄을 더할 뿐이라 토큰 절감을 따로 셀 기준이 없다

#### 변환 정책 DB 이전 (rhwp 정체성·야간 숫자, Claude/2026-11-11)

rhwp Slack 앱 ID 와 야간 숫자 정책이 `console-managed.env`·환경변수에 흩어져 있었고, 값이
비면 「위임 꺼짐」 으로 읽혔다. DB 가 잠깐 안 보이면 TYBot 이 HWP 를 직접 변환해 같은 문서가
rhwp PDF 와 두 벌의 근거가 될 수 있었다. 정본을 DB 한 행(`conversion_runtime_policy`)으로
옮기고, **모르면 꺼짐이 아니라 「모름」** 으로 다룬다(`src/tybot/conversion_policy.py`).

| 상태 | 뜻 | HWP/HWPX 직접 변환 | 야간 `--apply` |
|---|---|---|---|
| `db` | DB 행을 읽었고 값이 바르다. 빈 목록 = 위임 꺼짐 | 꺼짐일 때만 | 가능 |
| `legacy` | DB 행 없음·DB 안 보임 + 옛 설정에 앱 ID 가 있음(전환 기간) | 막힘 | 거절(종료 3) |
| `unknown` | DB 미접속·표 없음·행 없음·잘못된 값, 옛 설정도 증명 못 함 | 막힘 | 거절(종료 3) |

- [x] 스키마 `deploy/sql/conversion_policy_schema.sql` — 정본 한 행(`id=1`)과 append-only 감사 표.
      기본 행을 넣지 않는다. 값 범위는 CHECK(상한 0~1000, 대기 1~168시간, 앱 ID 10개). GRANT:
      `tyslackai` SELECT·INSERT·UPDATE(감사는 INSERT 만), `tybot_archiver` SELECT. `apply-schema.sh`
      에서 `conversion_queue_schema.sql` 뒤
- [x] 단일 정본 — 수집기·변환·질문 첨부·채널 앱 상태·야간 배치가 `conversion_policy.current()`
      (60초 캐시) 하나를 본다. DB 값이 있으면 언제나 DB 가 이긴다. DB 값이 틀리면 옛 설정으로
      내려가지 않고 `unknown(invalid_value)`
- [x] fail-closed — `unknown`·`legacy` 에서 `can_convert`·`convert()` 입구가 HWP/HWPX 를 막는다
      (큐 재처리는 `converter_policy_unknown` 로 `held`). 수집은 원본을 보관하고 `[첨부:변환보류]`
      로 남긴다. 질문 첨부 HWP 는 PDF 로 다시 물어 달라고 안내한다. 격리 변환 워커는 DB 가 없어
      정책 대신 처리기 유무(`has_handler`)만 본다
- [x] 전환 기간 fallback — DB 가 답하지 못할 때만 옛 `console-managed.env` → `TYBOT_CONVERTER_APP_IDS`
      → `TYBOT_CONVERT_RECHECK_LIMIT`·`TYBOT_CONVERT_RHWP_GRACE_HOURS` 를 읽는다. 앱 ID 가 하나 이상일
      때만 쓰이고(빈 값 = 모름), `TYBOT_CONVERT_POLICY_LEGACY=0` 이면 읽지 않는다. 상태가 바뀔 때
      `변환 정책 state=… sources=…` 로그를 한 번 남긴다(`db` 는 INFO, 나머지는 WARNING)
- [x] 콘솔 — 「환경변수 설정 > 변환 정책」: 상태·사유·필드별 출처·직접 변환/야간 실행 가능 여부,
      옛 값 미리 채움, 앱 ID·두 숫자·사유 저장(판 번호로 충돌 409), 감사 이력. `GET/PUT
      /api/conversion-policy`(admin, 저장은 전체 워크스페이스 관리자, CSRF, 모르는 칸 422). 환경변수
      화면은 앱 ID 를 더 받지 않고, 저장할 때 옛 값은 fallback 용으로 그대로 옮겨 쓴다
- [x] 야간 배치 — 회차 시작에 정책을 새로 읽어 상태·출처를 출력하고 지표(`policy`·`blocked_reason`)
      에 남긴다. `db` 가 아니면 `--apply` 를 거절(종료 3)하고 거절 지표를 쓴다. dry-run 은 돌되
      모르는 상한은 0 으로 센다. rhwp 미확인 집계는 위임 상태를 모르면 하지 않는다
- [x] readiness `scripts/check_conversion_policy.py` — 종료 0 = DB 정본(야간 가능) · 3 = 옛 설정 ·
      1 = 모름. 고치지 않고, 타이머를 켜지 않고, 시크릿을 찍지 않는다
- [x] 타이머 자동 재시작 금지 — `deploy/update.sh` 가 더는 `tybot-convert-nightly.timer` 를
      `enable --now` 하지 않는다(재처리 큐 timer 만 켠다). 실행 시각 03:20 은 timer 에 둔다
- [x] 회귀 시험 `tests/test_conversion_policy.py` — DB 장애·표 없음·행 없음·잘못된 값 14종,
      fallback 우선순위·전환 종료, 캐시·로그, 저장 충돌·감사, 야간 거절·dry-run, readiness 종료
      코드, 콘솔 API 권한·CSRF·오류 매핑, 배포 스크립트. 핵심 가드 변이 16개 모두 잡힘. 실DB
      시험은 `TEST_DATABASE_URL`(또는 `TYBOT_SCHEMA_TEST_DSN`)이 있을 때만 돈다 — 아직 못 돌림
- [ ] 운영 전환(사람) — 아래 순서. **현재 멈춘 `tybot-convert-nightly.timer` 는 5단계 전까지
      켜지 않는다**
  1. 배포 후 `sudo /opt/tybot/deploy/apply-schema.sh` (표·GRANT. 행은 생기지 않는다)
  2. readiness 로 지금 상태 확인 — 보통 `legacy`(옛 앱 ID 로 동작, 종료 3) 또는 `unknown`(종료 1)
     `sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python /opt/tybot/scripts/check_conversion_policy.py`
  3. 콘솔 「환경변수 설정 > 변환 정책」 에서 미리 채워진 옛 값을 **실제 rhwp 앱 ID**(Slack 앱
     관리 화면의 App ID)와 대조하고 사유를 적어 저장. 위임을 끌 때만 앱 ID 를 비운다
  4. readiness 가 종료 0·`state: db`·의도한 위임 상태인지, 야간 dry-run 이 정책 출처 `db` 를
     찍는지 확인: `… /opt/tybot/scripts/drain_conversion_queue.py --nightly`
  5. 그 뒤에만 사람이 `sudo systemctl enable --now tybot-convert-nightly.timer`
  6. 며칠 `db` 로 안정되면 `/etc/tybot/tybot.env` 의 옛 키 셋을 지우고
     `TYBOT_CONVERT_POLICY_LEGACY=0` 을 넣어 fallback 을 닫는다. 수집기(Hermes archiver)의 DB
     역할에 `conversion_runtime_policy` SELECT 가 있는지 먼저 확인한다 — 없으면 `table_missing`
     으로 읽혀 rhwp PDF 를 받지 못한다

---

## B-90
### Slack Lists 행 첨부 파일 수집·소급·검색 근거 연결

**높음 (최우선 다음) · 진행중 (Claude/2026-11-10) · 의존 B-45, B-46, B-65, B-86, B-89**

운영 제보: Slack 채널에 연결된 **List의 행에 첨부한 파일**이 아카이브와 답변 근거에서
빠지는 것으로 보인다. 현재 수집기는 메시지의 `files`, 채널별 `files.list`, Canvas가
명시한 파일 ID는 처리하지만 Slack Lists 행을 읽는 경로와 `lists:read` 권한이 없다.
따라서 먼저 읽기 전용 실측으로 누락을 확인하고, 확인된 파일 ID만 기존 단일 writer·변환·
마스킹 파이프라인에 연결한다.

#### 수집·권한 계약

- 워크스페이스 전체 Lists를 훑지 않는다. 콘솔에 등록된 관리 채널의
  `files.list(channel=...)`에서 보이는 `filetype=list`만 시작점으로 삼는다.
- 각 List는 `slackLists.items.list`를 끝까지 페이지네이션하고, 행 필드의 명시적
  `attachment`와 `link.file.file_id`에서만 파일 ID를 얻는다. 행 텍스트나 URL을
  정규식으로 추측하지 않는다.
- `files.info`로 파일 존재와 현재 요청 채널의 공유·가시성을 다시 확인한다. List 또는
  파일의 권한을 확인하지 못하거나 페이지가 일부만 읽히면 `없음`이 아니라 `확인 불가`로
  기록하고 그 회차에는 적용하지 않는다.
- Archiver만 `lists:read`를 받아 수집한다. `lists:write`는 금지하고 TYBot/VIPBot 답변
  런타임에 수집 책임을 추가하지 않는다. VIPBot은 기존 중앙 아카이브만 읽는다.
- 파일은 기존 `stage_files`·변환·중복 제거·B-86 마스킹을 그대로 거친다. 별도 writer나
  원문 저장 형식을 만들지 않는다. 출처에는 channel/list/row/column/file 좌표를 보존한다.
- 1차 범위는 **행 첨부 파일**이다. List 행의 일반 텍스트를 원문으로 아카이빙할지는
  별도 결정 전까지 포함하지 않는다.

#### 실행·검증 계약

- 기본은 dry-run이다. 실제 반영은 B-89 새벽 소급 배치에 연결하고 회차·cursor·rate limit·
  재시도 좌표를 남긴다. 이벤트가 문서화되지 않은 동작에 기대지 않는다.
- 같은 파일이 메시지, 채널 파일 탭, Canvas, List에 동시에 있어도 파일 revision은 한 번만
  쓴다. List 좌표는 추가 provenance로만 남긴다.
- 삭제·보관된 행이나 제거된 첨부는 과거 원문을 지우지 않는다. 다만 현재 검색 후보 여부는
  기존 source revision과 채널 ACL 계약으로 다시 판정한다.
- 실제 Slack 검증 전에는 완료로 표시하지 않는다. 승인된 테스트 List 한 개에서 첨부 1개를
  읽기 전용으로 발견하고, 적용 후 첨부 정본·검색·출처 좌표까지 이어지는지 확인한다.

- [ ] 설치된 Slack SDK의 Lists API 지원과 실제 응답 모양을 승인된 List 한 개에서 비식별 실측
- [ ] 등록 채널 List 발견, 전체 페이지 순회, attachment/link 파일 ID 추출과 닫힌 권한 판정
- [ ] 기존 첨부 staging·변환·마스킹·정본 writer 연결과 경로 간 중복 제거
- [ ] Archiver manifest의 `lists:read` 최소 권한, `lists:write` 및 VIPBot scope 금지 시험
- [ ] B-89 소급 배치 연결, dry-run·rate limit·부분 실패·재개 cursor·운영 지표 구현
- [ ] 실제 Slack List 첨부의 아카이브·검색·출처 회귀 검증

검증·구현 인계: [`docs/verification/2026-11-10-slack-lists-attachments.md`](docs/verification/2026-11-10-slack-lists-attachments.md)

---

## B-91
### 피드백 기반 개인화 기억과 후속 대화 맥락 연결

**높음 · 진행중 (Codex 구현/2026-11-11 · Claude 설계 완료) · 의존 B-56, B-83, B-85, B-86**

사용자가 답변 뒤에 주는 정정·선호·용어 설명과 같은 사람의 연속 질문을 다음 답변의
맥락으로 사용한다. 외부 LLM 가중치를 온라인 학습시키지 않고, 감사·삭제 가능한
**사용자별 구조화 기억**을 검색해 프롬프트에 넣는다. 답변 전문을 다시 근거로 삼지 않는
원칙과 원문 좌표를 현재 권한으로 다시 여는 계약은 그대로 유지한다.

- 기억을 `표현/형식 선호`, `사용자 용어 정정`, `사실 주장`으로 구분한다. 사실 주장은
  원문 `EvidenceRef`가 없으면 답변 사실로 승격하지 않고 다음 검색의 힌트로만 쓴다.
- 피드백성 발언은 같은 사용자·DM/스레드의 직전 질문, 답변 record ID, 원문 좌표에
  연결한다. 단순 새 질문이나 수집 명령으로 오분류하지 않는다.
- 개인 기억은 다른 사용자에게 전파하지 않는다. 조직 공용 용어집 승격은 관리자 승인과
  별도 감사 이력이 있어야 한다.
- 저장 전 B-86 마스킹을 적용하고 생성자·근거·생성 시각·마지막 사용·만료·철회 상태를
  보존한다. 사용자는 자신의 기억을 조회·수정·삭제할 수 있어야 한다.
- 매 요청마다 현재 ACL로 원문을 다시 열고, 권한이 사라졌거나 원문 revision이 바뀐
  사실 기억은 사용하지 않는다. 기억 주입량에는 별도 상한과 비용 지표를 둔다.

- [x] Claude: 오염·프롬프트 주입·교차 사용자 누출 위협 모델, 스키마 초안, 운영 문구와
      독립 평가 세트 작성(B-90 완료 뒤 착수)
- [x] Codex: 피드백 발언 판정, 직전 본인 QA record lineage 검증, 사용자별 기억 저장소와
      Slack 자연어·`/피드백` 저장 경로 연결(2026-11-11)
- [x] Codex: 기억 조회를 현재 ACL·원문 revision 검증 뒤 답변 프롬프트에 주입하고 개인화별
      응답 캐시를 분리(2026-11-11). 근거 없는 사실의 검색 힌트는 관련성 계약 전까지 비활성
- [x] Codex: `내 기억 보여줘`·`기억 삭제 <번호>`로 본인 활성 기억만 조회·철회하고,
      DB 장애를 빈 목록이나 없는 기억으로 오인하지 않게 구분(2026-11-11)
- [ ] 선호·용어·사실 주장 분류와 근거 없는 사실의 검색 힌트 제한 시험
- [ ] DM/스레드 연속 질문, 사용자 정정, 주제 전환, 다른 사용자/채널 격리 회귀 시험
- [ ] 현재 ACL·원문 revision·PII 마스킹·철회/만료·프롬프트 예산 검증
- [ ] 운영 QA 로그에서 비식별 표본으로 맥락 성공률·오연결률·추가 토큰을 측정
- [x] 오너 결정(2026-11-20) · Claude: **자유 형식 요청을 본인 답변에 반영**(`instruction`).
      「결론부터」·「친근하게」·「답변 끝에 요약 한 줄」 같은 열거형 밖 요청을 120자·3건·180일로
      저장한다. 근거·출처·권한·마스킹을 끄는 말은 저장 전·주입 때 두 번 막는다.
      설계 [personal-memory-threat-model.md](docs/design/personal-memory-threat-model.md) §8.1
- [x] 오너 결정(2026-11-20) · Claude: **사실 정정을 원문 권한자 모두에게 표시**(`fact_correction`).
      「15억이 아니라 12억」 처럼 전 → 후가 읽히는 정정만. 답변 끝에 「✏️ 정정자 · 날짜 · 「질문」
      답변: 전 → 후」 를 붙이고 원문은 바꾸지 않는다(원칙 7). 저장은 정정자가, 표시는 보는 사람이
      정정한 답변의 원문 좌표를 **지금 전부** 열 수 있을 때만. DM 질문은 「무엇을」 에 싣지 않는다.
      철회: 본인 `정정 삭제 번호`, 관리자 콘솔 「질문·답변 원본 › 사람이 남긴 정정」. 설계 §8.2
- [ ] 서버: `sudo /opt/tybot/deploy/apply-schema.sh` 로 `fact_correction_schema.sql` 적용 → 배포
- [ ] 운영 확인: 정정 → 다른 사람 같은 질문에 표시 · 권한 없는 사람 미표시 · 철회 후 미표시
- [x] 오너 결정(2026-11-26) · Claude: **사실·용어 정정 영구 보관**(`fact_correction`·`term`·`claim`
      `expires_at IS NULL`). 쌓여도 읽히도록 질문으로 DB 에서 먼저 거른다. 퇴사자 정정은 그대로 표시.
      설계 [personal-memory-threat-model.md](docs/design/personal-memory-threat-model.md) §9
- [x] 오너 결정(2026-11-26) · Claude: **DM 맥락 12시간 → 7일 · 20문답**, 분해기 맥락에
      `[문답 N] (N일 전)`, `reference_turn` 으로 직전이 아닌 문답 지목.
      설계 [thread-follow-up-evidence.md](docs/design/thread-follow-up-evidence.md)
- [ ] 서버: `sudo /opt/tybot/deploy/apply-schema.sh` 재적용(만료 NOT NULL 해제·기존 행 영구화)
- [ ] 정정자 이름 보존 기간을 `archive_retention_policy` 로 콘솔에서 정하게 하기(지금 보존
      집행은 파일 단위 — DB 행 집행 신설 필요). 기본은 영구
- [ ] 2단계 검토: 7일 밖 DM 문답 중 같은 주제어인 것 최대 3건 추가(운영 오연결 관찰 후)

---

## B-92
### rhwp 변환 기능 내재화와 과거 HWP/HWPX 소급 전환

**높음 · 대기 (현 외부 rhwp 운영 유지·오너 결정 2026-11-12) · 의존 B-46, B-80, B-89**

현재 운영은 바꾸지 않는다. Slack의 외부 rhwp 앱이 HWP/HWPX를 PDF로 변환하고,
Archiver가 그 PDF를 원문 첨부 수집 경로로 보관한다. TYBot과 VIPBot은 같은 중앙
아카이브를 읽는다. 이 경로가 정상 동작하므로 즉시 자체 변환으로 절체하지 않는다.

오너 결정(2026-11-12): 악성 앱 운영자는 조직 정책으로 별도 차단하므로, rhwp 후보를
사람이 건별 승인하는 큐는 만들지 않는다. 앱·봇 표시 이름에 `rhwp`가 들어간 경우를
정책상 신뢰할 수 있다. 다만 예외는 계속 좁게 유지한다.

- 받는 것은 그 앱이 올린 **PDF 파일만**이다. 메시지 본문은 봇 출력이므로 버린다.
- PDF는 사람 첨부와 같은 PII 마스킹·ACL·중복 방지·원문 보존 경로를 거친다.
- 이름 규칙과 활성화 여부는 환경변수가 아니라 DB 변환 정책의 감사 가능한 필드로 둔다.
- 정책을 읽지 못한 `unknown` 상태에서는 이름으로 추측하지 않고 계속 fail-closed 한다.

장기적으로는 오픈소스 `postmelee/rhwp-slack`의 변환 기능을 TYBot 배포에 포함할 수 있다.
이는 Slack 수집기 프로세스에 변환 코드를 직접 넣는다는 뜻이 아니다. Chromium/WASM 등
무거운 의존성과 비신뢰 문서를 격리한 별도 `tybot-rhwp-worker`가 기존 변환 큐를 소비하고,
Archiver는 원본·결과·lineage만 관리한다. 외부 인바운드 포트와 Slack/API 시크릿을 worker에
주지 않으며, 버전·이미지 digest와 라이선스 고지를 고정한다.

#### 할 일

- [ ] 대표 HWP/HWPX 30~50건으로 외부 rhwp 결과와 고정한 upstream worker 결과를 비교한다.
      표·도형·글꼴·페이지 수·빈 출력·암호/손상 문서까지 확인하고 절체 기준을 문서화한다.
- [ ] DB 변환 정책에 감사 가능한 이름 규칙과 활성화 상태를 추가하고 콘솔에서 조회·변경한다.
      이름 정규화, PDF 전용, 봇 본문 폐기, `unknown` fail-closed 회귀 시험을 포함한다.
- [ ] 별도 비권한 worker를 만든다. non-root·읽기 전용 root filesystem·작업별 임시 디렉터리·
      CPU/메모리/시간 제한·네트워크 차단·동시성 제한을 적용하고 수집기 장애와 분리한다.
- [ ] 원본 HWP/HWPX와 결과 PDF를 잇는 lineage와 멱등 키를 저장한다. 같은 원본의 재시도는
      중복 근거를 만들지 않고 converter revision이 바뀔 때만 새 결과를 만든다.
- [ ] 과거 자료 inventory를 만든다. 이미 rhwp PDF가 있는 원본은 그 PDF를 current로 연결하고,
      rhwp 초대 전이라 PDF가 없는 원본만 내부 worker 소급 대상으로 분리한다.
- [ ] 과거 TYBot 직접 변환 결과와 rhwp 결과가 함께 있으면 원본은 보존하되 직접 변환 결과를
      `superseded`로 내리고 rhwp PDF만 current 검색 근거로 재색인한다. 자동 대조가 모호한
      경우만 사람 확인 대상으로 남긴다.
- [ ] 콘솔에 전체·대기·성공·실패·중복·모호 건수, converter revision, dry-run과 제한 배치
      실행을 제공한다. 소량 소급 검증 뒤 전체 소급하며 그동안 외부 rhwp 경로는 유지한다.
- [ ] 자체 worker의 품질과 운영 안정성이 확인된 뒤에만 외부 rhwp 의존 제거 여부를 다시
      결정한다. 절체 전에는 두 변환기가 같은 원본의 current 근거를 동시에 만들지 못하게 한다.

---

## B-93
### 전 봇 공통 근거 폭 확대 — 전수 탐색·채널×일 요약 길잡이·후속 확장

**최우선 · 진행중 (Claude/2026-11-12, 1단계부터) · 의존 B-56, B-57, B-83, B-88, B-89**

**오너 지시(2026-11-12).** 「근거 없음」 이 나오지 않도록 가능한 한 전수 근거로 답한다.
모든 봇에 공통으로 적용한다. MD 를 저장하는 의미가 거기 있다.

**계기.** VIPBot 이 같은 질문 「2026년 연말까지 달성해야 할 재무목표 Top5」 에 07:29 에는
답했고, 09:34 부터는 「근거를 찾을 수 없다」 를 냈다. `scripts/diagnose_vip_answers.py` 로
본 결과, 검색이 빈 회차는 없었다(8회 모두 20~40줄). 원인은 **근거 묶음**이었다.
- 새로 수집된 ESG 첨부 두 개가 질문 낱말(2026년·연말·달성)과 요청 표현(정리·표·설명)을
  더 많이 맞혀 근거 20줄을 독차지했다
- 그래서 경영계획수립·조직성과관리 문서가 밀려났다
- 시험(`tests/test_vip_exhaustive_search.py`)에서 같은 모양을 재현했다. 전수 탐색만 켜서는
  못 막고, **문서당 상한**이 핵심이다

**원칙(변경 없음).** 요약은 **길잡이**이고 답변 근거는 끝까지 원문 줄이다(CLAUDE.md 원칙 1,
B-56). 요약 문장을 근거로 인용하지 않는다. 권한은 `visible_docs(ctx)` 하나가 정한다.

#### 1단계 — 공통 검색 폭 (진행중)

- [x] VIPBot: 전수 탐색·문서당 4줄·근거 60줄·요청 표현 제거 (`9ff9dd3`)
  - `ArchiveStore.search(exhaustive=, per_document=)`
  - `answer.focus_query`, `AnswerEngine(exhaustive_search=, per_document_hits=)`
  - `vipbot_engine.VIP_*`
- [x] TYBot: 문서당 4줄·`focus_query`·근거 40줄을 켜고, **보이는 채널 원문 줄 수가
      `TYBOT_EXHAUSTIVE_MAX_LINES`(기본 150,000) 이하면 전수 탐색**, 넘으면 DB 색인을 쓴다
      (`slack/pilot.py`). `vip_workspace.py` 의 두 번째 VIP 엔진 경로에도 VIP 설정을 넣었다.
      공통 값은 `answer.BOT_*`·`VIP_*` 한 곳에 있다
  - TYBot 전체 권한 질문은 아카이브 전체(약 110만 줄)가 범위다. 매 질문 파이썬 전체 스캔은
    수 초~수십 초이고, 2026-11-02 에 같은 종류의 전체 처리로 OOM 이 났다. 그래서 문턱을 둔다
  - Hermes(외부 전문봇)는 자기 검색을 한다. 이 변경은 Master 가 넘기는 근거에만 적용된다
- [ ] **서버 측정 후 문턱 조정**: 로그 `검색 경로 전수|색인 visible_lines=` 와
      `answer 전수 탐색 hits= docs=`, 응답 시간을 일주일 본다. 문턱은 env 로 바꾼다
- [ ] 색인 경로의 후보 창(`search_index.CANDIDATE_LIMIT` 500) 확대 — 측정 뒤 결정
- [ ] QA 기록에 검색 경로(전수/색인)와 근거 문서 수를 남긴다(콘솔 「질문·답변 원본」에서 보이게)
      — **기록·콘솔 표시 완료, 운영 검증 완료 (heartwriter/2026-11-26, PR #22·#24)**
  - 구현: `QARecord.search_path`(목록). 값은 `exhaustive`(전수) · `index`(색인) ·
    `scan_no_index`(색인을 못 읽어 파일 훑음) · `scan_index_empty`(색인 0건이라 파일 재훑음).
    한 질문이 검색을 여러 번 하면 순서대로 쌓인다(상한 16)
  - 방식: `archive.store` 의 **ContextVar 질문별 메모장**(`begin_search_trail`/`search_trail`).
    전역 계수기(`cache_metrics` 전후 비교)는 동시 질문이 섞여 쓰지 않았다.
    `pilot` 이 질문 처리 전에 메모장을 열고 정상·오류 두 기록 자리에 값을 넣는다
  - **근거 문서 수는 넣지 않았다** — `Answer.doc_count`(답변의 「문서 N건」)가 이미 있고
    기록의 `citations` 로 셀 수 있다
  - 시험: `tests/test_search_path_trail.py`(12건, 동시 질문 비혼합 포함)
  - [x] **운영 검증** (2026-11-26): 배포 후 콘솔에서 검색 질문의 상세가
        `채널 11개 · 검색 48건 · 경로: 전수` 로 나오는 것을 확인했다
  - [x] 콘솔 「질문·답변 원본」 화면에 `search_path` 표시 (PR #24, `console/answer_records.py` ·
        `console-web` — 상세의 「권한·근거」 칸 끝에 `경로: 색인` 식. 옛 기록은 「기록 없음」)
  - **요약(`kind=summary`) 질문은 이 경로를 타지 않아 `경로: 기록 없음` 으로 나온다.** 고장이
    아니다 — `AnswerEngine.summarize()` 는 `store.search` 를 부르지 않고 기간(날짜)으로 문서를
    거른다. Hermes 가 답하는 요약도 같다(아래 「요약 측정」)
  - 참고: 수집 단계 PII 마스킹이 「재무목표」 같은 한글 낱말을 `[이름1]` 로 가려 검색에서
    빠뜨린다(시험 중 발견, 이 항목과 별개 — 확인 필요)
- [ ] **검색 줄 수·검색 시간 기록 — 진행중 (heartwriter/2026-11-27)**
      (위 「서버 측정 후 문턱 조정」 의 재료. `elapsed_ms` 는 분류·답변 LLM 시간이 섞여 있어
      검색만의 시간과 문턱에 쓰인 줄 수를 알 수 없다)
  - 구현: `QARecord.search_stats` — 검색마다 `{"visible_lines", "ms"}`, `search_path` 와 같은
    순서·같은 길이. `visible_lines` 는 질문자 권한·채널 범위를 적용한 **채널 원문 줄 수**이고
    경로와 무관하게(VIPBot 전수 강제 포함) 남긴다. `ms` 는 `search()` 한 번의 시간(파일
    재훑기 포함, LLM 제외). 숫자뿐이라 본문이 가려진 VIP 기록에도 보인다
  - 방식: 기존 ContextVar 메모장에 같이 쌓고, `_timed_search` 데코레이터가 끝날 때 시간을 채운다
  - 콘솔: 같은 칸에 `경로: 전수(12.4만 줄 · 800ms)` 식. 옛 기록은 이름만 보인다
  - 시험: `tests/test_search_stats.py`
  - [ ] 운영 검증: 배포 후 검색 질문 상세에 줄 수·시간이 붙는지 본다
  - [ ] 1~2주 모은 뒤 **줄 수 구간별 검색 시간**, **경로별 「근거 없음」 비율·피드백** 을 같이 보고
        문턱(15만)·후보 창(500)을 조정한다(값은 한 번에 하나만 바꾸고, 나빠지면 되돌린다)
- [ ] **요약 측정 — 기록 구현됨(2026-11-27), 운영 검증·60줄 판단 대기**: 요약은 위 문턱·경로 밖이라 같은 방식의 숫자가 없었다
  - 구현: `QARecord.summary_stats` — 기간 스캔 요약 한 번마다 `visible_lines`(읽은 줄) →
    `window_lines`(기간·주제어로 거른 뒤) → `used_lines`(채널당 상한 뒤), `channels`(후보가 있던
    채널 수), `capped_channels`(그중 상한에 잘린 채널 수), `ms`(스캔만의 시간). 잘린 줄은
    window − used. **동작은 바꾸지 않고 센다.** 콘솔에 「요약 스캔: 읽은 12.4만 줄 → 기간 안 480줄
    → 쓴 120줄 · 상한에 360줄 잘림(채널 3/8개)」 식으로 보인다. 시험: `tests/test_summary_stats.py`
  - **대상은 기간 스캔 요약뿐이다.** 문서 집합 요약(`document_query`)과 좁혀 묻는 후속
    (`evidence_hits`)은 이 루프를 안 타 숫자가 없다(채널당 N줄이 아니라 문서 몫이라 대상이 아님)
  - [ ] 운영 검증: 요약 질문 하나의 상세에 「요약 스캔」이 나오는지 본다. **Hermes 가 답하는
        요약에서도 나오는지 로컬에서 확인하지 못했다**(`summarize()` 가 질문과 같은 작업 줄에서
        도는지) — 비어 있으면 알려 달라
  - 확인한 사실(2026-11-27, 코드): `summarize()`(`answer.py`)는 `store.search` 를 부르지
    않고 볼 수 있는 모든 문서를 기간으로 거른다. 채널당 최대 `max_lines_per_channel=60` 줄이고
    운영 봇(`pilot.py`)은 이 값을 따로 주지 않아 기본값이 쓰인다. 줄 수 문턱은 없다
  - **60줄의 근거는 없다**(봇 개발자 확인, 2026-11-27, 구두). 코드·문서에서도 찾지 못했다 —
    그래서 바꿔도 되는 값이지만, 어느 값이 나은지도 모른다
  - 요약이 실제로 느린지, 60줄에 얼마나 잘리는지는 **측정한 적이 없다**
  - 1~2주 모은 뒤 **잘린 줄 비율**(window 대비 used)과 스캔 시간을 보고 60줄을 판단한다
  - **요약을 측정 범위에 넣는 것에 대한 팀 합의는 아직 확인하지 못했다.** 기록만 추가하고
    답변 동작은 그대로이므로 PR 에 그 사실을 적어 검토자가 판단하게 한다. 60줄 값 자체를
    바꾸는 것은 합의 뒤 별도로 한다
  - 찾기 기록(`search_stats`)과 **한 PR 로 나간다**(같은 메모장·같은 기록 자리를 쓴다).
    요약 부분만 되돌리려면 `summary_stats`·`note_summary_scan`·`answer.py` 의 `scan_*` 세기를 뺀다
- [x] 회귀 시험: 작은 범위는 전수·큰 범위는 색인, 문서 폭 확대, 기본 순서 보존, 세 엔진 설정
      (`tests/test_vip_exhaustive_search.py`)

#### 2단계 — 채널×일 자동 요약 길잡이 (설계 완료, 구현 대기)

**오너 결정(2026-11-12):** 요약 단위는 **일**, 첫 대상은 **VIPBot 근거 채널**.
설계: [`docs/design/channel-day-digest.md`](docs/design/channel-day-digest.md).
그 문서 §7 의 구현 순서 1~6 을 체크박스로 진행한다.

- [ ] §7-1 스키마·입력 수집·입력 지문
- [ ] §7-2 생성(프롬프트·출력 검사·마스킹·저장)
- [ ] §7-3 배치 스크립트(dry-run 분량)·timer(설치 시 비활성)
- [ ] §7-4 `digest_guide` 와 `AnswerEngine` 연결
- [ ] §7-5 콘솔 API·화면(분량 미리보기·소급)
- [ ] §7-6 서버 dry-run → 오너 확인 → VIPBot 근거 채널 소급

(아래는 결정 전 메모)

- 채널마다 일자 MD(와 그날 첨부)를 묶은 자동 요약을 DB 에 둔다(새벽 배치, B-89 계열)
- 요약마다 자기가 묶은 원문 좌표(일자 파일·첨부 revision·해시)를 저장한다. 원문이 바뀌면
  `stale` 로 표시하고 재생성 대상으로 둔다(B-56 `mark_stale` 와 같은 축)
- 질문 → 요약 대조로 「어느 채널·어느 날짜·어느 첨부」 를 고른다 → 그 범위의 원문을 전수 탐색
- 요약 단위(일·주)와 대상 채널 범위는 **오너 결정 대기**. 소급은 콘솔에서 채널을 고르고
  분량을 먼저 센 뒤 실행한다(CLAUDE.md 운영 원칙). LLM 비용이 든다
- 파생 요약 다섯 조건(CLAUDE.md 원칙 1 2026-09-17)과 충돌하지 않게, 자동 요약은 근거가 아닌
  길잡이 전용으로 두고 `auto_bot_summary`(B-88)와 출처 표시를 구분한다

#### 3단계 — 후속 질문 넓히기

- [x] 후속 질문도 이전 범위에 갇히지 않는다(2026-11-12 오너 결정, 후속 설계 §10 폐기).
  자기 낱말이 있으면 현재 권한으로 새로 찾아 이전 근거와 합친다 — `AnswerEngine._widen_followup`
- [x] 회사 이름(태영건설)은 검색어에서 뺀다 — `answer.COMPANY_WORDS`
- [x] 부분 근거로 답하기(프롬프트 규칙 4)·질문 메아리 거르기 — `61fde67`
- [ ] (남음) 같은 문서·날짜·첨부의 주변 줄로 넓히는 좌표 확장

- 후속 질문이 이전 답이 연 원문 좌표(`EvidenceRef`, B-57·B-83)에서 출발해, 같은 문서·
  같은 날짜·같은 첨부의 주변 줄로 넓혀 다시 탐색한다
- 확장도 매번 현재 권한으로 다시 연다. 지난 답의 문장은 쓰지 않는다

#### 이어받는 사람에게

- 진행 위치는 위 체크박스다. 진행 중인 작업은 커밋 메시지에 `(B-93)` 을 붙인다
- 1단계 코드 위치:
  - `src/tybot/archive/store.py`: `search`·`_rank(per_document)`·`_scan_attachment_fallback`
  - `src/tybot/answer.py`: `focus_query`·`REQUEST_WORDS`·`AnswerEngine._search`
- 진단은 서버에서 `scripts/diagnose_vip_answers.py` 로 한다(같은 질문의 회차별 근거 묶음 비교)
- 측정 없이 전수 범위를 넓히지 않는다. 서버에서 `answer 전수 탐색 … hits= docs=` 로그와
  응답 시간을 먼저 본다

---

## B-83
### VIPBot — TYBot 공통 답변과 별도 사용자·근거 채널 권한

**최우선 · 진행중 (Codex+Claude/2026-11-05) · 연계 B-05, B-41, B-44**

오너 결정: 별도 답변 제품을 복제하지 않고 TYBot의 분류·검색·출처·전문봇·게이트웨이
로직을 공유한다. Slack 신원은 별도 `VIPBot` 앱으로 분리하고, 모델·프롬프트와 권한
프로필만 명시적으로 가른다.

- 호출 권한은 콘솔 `bot_access(bot='vipbot')`의 살아 있는 개인 권한만 인정한다.
- 답변 근거는 콘솔 `bot_source_channel(bot='vipbot')`에 등록된 정확한
  `(workspace, channel_id)`만 인정한다. 질문자의 Slack 채널 멤버십, `exec`, `root`,
  `visibility: public`은 이 범위를 넓히지 않는다.
- 등록 근거가 없거나 DB 판정을 못 하면 답변하지 않는다. 개인 DM 원문은 VIP 근거
  채널로 등록하거나 우회해 열 수 없다.
- 채널에서 `@vipbot`으로 호출해도 상세 답변은 질문자 DM으로만 보낸다. 호출 채널에는
  근거 내용이 없는 전달 상태만 남겨, 다른 채널 자료가 주변 사람에게 노출되지 않게 한다.
- VIPBot은 읽기 전용이다. 원문 수집·백필·첨부 보관·채널 관리 writer가 되지 않는다.
- 답변 모델과 경영진용 프롬프트는 `vip` 프로필로 분리하되, 숫자·날짜·이름·판단의
  사실 근거와 출처 계약은 TYBot과 동일하다.
- 과거 대화는 AI 답변 문장을 근거로 재사용하지 않고, 이전 답변의 `EvidenceRef`를 현재
  VIP 권한으로 다시 연다.

분담: Codex는 명시적 근거 컨텍스트·검색 ACL·모델/프롬프트 프로필·런타임 연결을,
Claude는 최소 Slack manifest·읽기 전용 이벤트/전달 경계와 시험을 맡는다.

진행(2026-11-05):

- [x] `bot_access` 사용자 판정과 전역 `bot_source_channel` 좌표를 한 요청 권한으로 결속
- [x] 일반 검색·첨부·전문봇 검증·후속 `EvidenceRef` 재개방에 같은 exact 좌표 ACL 적용
- [x] 거절·DB 오류·근거 0건이면 검색·분류·LLM 호출 전에 종료하는 요청 게이트
- [x] 별도 Slack manifest와 채널 호출의 상세 답변 DM 전달 경계(Claude 제출, 통합 검토 중)
- [x] `bot_catalog` 등록과 검증된 VIPBot 토큰 쌍만 읽는 전용 런타임 설정 경계
- [x] 별도 Socket Mode 런타임에서 요청 게이트 → 공통 TYBot 답변 → DM 전달 연결
      (2026-11-06, 단일 인스턴스 잠금·신원 결속·이벤트 중복 제거 포함)
- [x] VIP 전용 모델·경영진 프롬프트 revision과 비용 상한 확정
      (2026-11-06, 승인 모델 고정·전용 일일 비용 상태·사용자 model override 제거)
- [x] 전용 PostgreSQL 역할·SECURITY DEFINER 창구의 실제 권한 격리 시험
      (2026-11-06, PostgreSQL 18 격리 클러스터 65/65 통과)
- [x] 사용자별 30일 기록에서 과거 AI 답변을 제외하고 질문·`EvidenceRef`·첨부 좌표만 읽는 코어
      (2026-11-06, 좌표 없는 회차 제외·동일 사용자/워크스페이스 결속·현재 권한 재개방 전제)
- [x] 위 30일 좌표를 VIP 답변 계획에 연결하고 현재 `bot_source_channel` 권한으로 재개방
      (좌표가 열리지 않으면 빈 제한 범위로 끝내고 전체 검색으로 넓히지 않음)
- [x] 성공한 VIP 답변의 질문·`EvidenceRef`·첨부 좌표를 VIP 전용 QA 디렉터리에 기록
      (2026-11-09, DM 전달 성공 뒤에만 기록하고 과거 AI 답변 문장은 저장·재사용하지 않음)
- [x] 활성화 전 readiness 점검과 명시적 준비 설치 경계
      (2026-11-09, 기존 설정 보존·시크릿 생성 없음·정적 유닛만 배치·자동 start/enable 금지)
- [x] 웹콘솔 장애 시 같은 저장소 계약으로 권한·근거 채널을 관리하는 서버 CLI
      (2026-11-09, 감사 사유 필수·원시 SQL/토큰 입력 없음·적용 뒤 실제 판정 확인)
- [ ] 별도 답변 런타임을 제거하고 TYBot `WorkspaceBot`의 VIP 구성 분기(모델·사용 권한·
      근거 채널·채널 호출 시 DM 전용 전달만 차이)로 전환. Canvas·첨부·후속 질문·
      출처·전문봇·QA 기록은 같은 코드 경로를 사용하고, 기존 `tybot-vipbot.service`는
      동등성 검증 뒤 한 번만 교체
  - [ ] 전문봇 성공 조기 반환에도 VIP 경영진 답변 계약을 적용하되 원문 근거와 출처를
        변형하지 않는 계약 확정
- 질문 첨부의 공통 경계와 VIP 읽기 전용 연결은 [B-84](#b-84)에서 추적한다.
- [ ] 실제 Slack 앱 설치·허용/거절/교차 워크스페이스 근거 운영 시험

---

## B-84
### 모든 봇 — 질문에 함께 첨부한 파일을 즉시 근거로 답변

**최우선 · 진행중 (Codex+Claude/2026-11-06) · 연계 B-41, B-56, B-83**

TYBot과 VIPBot 모두 질문 메시지에 직접 첨부된 자료를 그 질문의 임시 근거로 사용할 수
있어야 한다. 봇별로 다운로드·크기·변환 상한을 따로 만들지 않고 공통 경계를 사용한다.

- 파일은 이미 신원·중복·호출 권한을 통과한 **현재 질문 이벤트의 `files` 배열**에서만 받는다.
- 다운로드 URL은 Slack HTTPS 호스트만 허용한다. 봇 토큰을 다른 호스트로 보내지 않는다.
- 질문 한 회차의 파일 수·개별/전체 바이트·변환 텍스트 상한을 먼저 적용한다.
  변환 결과가 120,000자를 넘으면 일부만 잘라 전체 자료를 읽은 것처럼 답하지 않는다.
- 답변 출처는 Slack 파일 permalink다. 확인 가능한 permalink가 없으면 근거로 쓰지 않는다.
- TYBot은 기존 수집과 즉시 답변을 유지하되, 답변 입력 판정은 공통 경계를 지난다.
- VIPBot은 질문 첨부를 임시로만 읽고 중앙 아카이브 writer가 되지 않는다.
- `files:read`는 실제 답변 연결과 시험이 끝난 뒤 각 Slack 앱에 필요한 최소 범위로만 추가한다.
  `files:write`는 허용하지 않는다.

진행:

- [x] 공통 파일 수·바이트·Slack URL·permalink·120,000자 fail-closed 코어와 시험
- [x] TYBot 기존 질문 첨부 경로를 공통 판정에 연결하고 수집·즉시 답변 회귀 시험
      (2026-11-09, 실제 다운로드 바이트 상한·성공 파일만 입력/출처·DM 선권한 판정 포함)
- [x] VIPBot 임시 근거 연결과 `files:read` 최소 스코프 추가
      (권한 승인 뒤에만 읽고, Slack permalink를 출처로 남기며 아카이브에는 쓰지 않음)
- [ ] 실제 Slack에서 텍스트·PDF·XLSX·이미지 첨부 질문 운영 시험

---

## B-82

**우선 높음 · 코드 구현·운영 검증 대기 (Codex/2026-10-21) · 연계 B-41, B-76**

2026-10-27: 긴 XLSX의 이어 읽기 offset이 반환 한도 때문에 보이지 않은 본문을
건너뛰지 않도록 수정했다. 머리말만으로 한도가 찬 경우는 범위 확인 성공으로 세지
않는다. 실제 네 XLSX에 대한 운영 답변 검증은 아직 별개다.

TYIT 정기보고 채널의 XLSX 네 건은 변환·아카이브에 성공했지만, 공유 Hermes 요청의
`read_document` 호출이 도구 시간 예산에 막혔다. 모델 대기 시간과 실제 도구 실행
시간을 분리하고, 콘솔에서 조회 시간 상한을 관리하며, 긴 XLSX를 시트·구간별로
열람할 수 있게 한다. 총 요청 시간·도구 호출 수·반환량 상한은 유지한다.
서버 확인 절차는 `docs/verification/2026-10-21-specialist-tool-budget-xlsx.md`.

## B-81
### 건설 현장 사진 검색 색인과 원본 질의응답
**우선 높음 (다음 작업) · 진행중 (Codex+Claude/2026-11-12, 운영 연결 재개) · 연계 B-80, B-41, B-53 · 콘솔 WC-30**

> **2026-11-19 오너 결정 — 일반 업무 문서의 Google Vision 전송 허용.** 당사는 일반 업무 문서를
> 별도 기밀로 분류하지 않는다. 일반 업무 이미지·PDF 는 정책/카탈로그 민감도 표기 불일치로
> 막지 않는다(`public`·`internal` = 같은 일반 업무 단계, `confidential` 은 그대로 차단).
> PII·민감 문서 차단, OCR 불완전 ≠ 안전, 원본 불변, 파생 전사, 페이지별 중복 호출·재청구 금지,
> provider 오류 시 자동 재시도 금지는 **완화하지 않는다.** B-80·B-81 공통 계약:
> [vision-sensitivity-contract.md](docs/design/vision-sensitivity-contract.md)

> **2026-11-20 오너 결정 — B-81 이미지의 전송 전 PII 판별·건별 승인을 폐지한다.**
> Archiver가 정본으로 수집한 PNG/JPEG/WebP는 운영자가 켠 Vision 정책 아래에서
> 별도 clearance/approval 없이 승인된 Google 모델로 보낼 수 있다. 현재 ACL·정본 좌표와
> 원본 해시·봇 출력 제외·무료 모델 및 quota 확인은 그대로다. 반환된 설명·OCR 텍스트는
> 저장·Slack 전달 전에 기존 마스킹과 출력 가드를 거치며 얼굴 신원 식별·차량번호 전사는
> 계속 금지한다. PDF/HWP·스캔 문서와 대화·추출문에는 이 예외를 적용하지 않는다.
> 기존 clearance/approval 원장은 감사 호환용으로 남길 수 있으나, 이미지 worker의 필수
> 전제나 사람이 처리해야 하는 큐로 두지 않는다. `pii_cleared=true`인 가짜 자동 승인 행을
> 만드는 방식도 금지한다.

2026-10-27 오너 결정: HWP는 rhwp 앱의 PDF 변환 경로를 사용하므로 이 항목의
선행 조건에서 제외한다. 이번 구현의 중심은 Archiver가 보관한 PNG/JPEG/WebP 원본을
별도 비동기 worker가 승인된 무료 Vision LLM으로 짧게 설명해 검색용 파생 색인을
만드는 것이다. 수집 프로세스는 모델을 기다리지 않고 원본 보관을 먼저 끝낸다.

여기서 `무료`는 운영자가 적은 모델 이름이나 가격 숫자 0이 아니다. 서버 모델
카탈로그가 `supports_vision=true`, `zero_cost_verified=true`, 민감도·리전·credential
준비를 모두 확인한 모델만 후보가 된다. 후보가 없거나 무료 조건을 다시 확인하지
못하면 호출하지 않는다. 무료 한도 소진 시 유료 모델로 조용히 폴백하지 않는다.

문서 페이지 전사(B-80)와 분리한다. 수집 시 원본을 불변 보존하고, 승인된 범위에
한해 비동기로 짧은 설명·태그를 만들어 사진을 찾는 데 사용한다. 설명은 파생 색인이며
원문이나 답변의 사실 근거로 재사용하지 않는다. 모든 사진 자동 해석은 기본 OFF다.

2026-11-12 오너 결정: 기존 로컬 OCR을 없애지 않고, 수집 시 원본 보존과 로컬 OCR을
먼저 끝낸 뒤 무료 Vision LLM이 이미지 설명과 텍스트 인식을 보완한다. LLM 장애·무료
한도 소진·정책 차단은 원본 수집 성공을 되돌리지 않는다. 이미지 설명용 API 자격은
`.env`의 평문이나 일반 TYBot 전역 키로 관리하지 않고 **Vision 전용 DB 비밀 항목**으로
관리한다.

- API 키는 DB에 Fernet 암호문·mask·활성 상태·교체자·교체 시각만 저장한다. Fernet
  복호화 키는 DB 밖 `/etc/tybot/workspace-secret.key`에 두고 복호화 조회 API는 만들지 않는다.
- provider/model·무료 조건·Vision 지원·리전·민감도·quota는 비시크릿 모델 카탈로그가
  소유한다. API 키가 있다는 사실만으로 모델을 활성화하거나 무료라고 판정하지 않는다.
- Vision worker는 전용 DB 역할로 자기 scope의 자격만 읽는다. DB·복호화 키·카탈로그 중
  하나라도 확인하지 못하면 환경변수나 유료 모델로 내려가지 않고 해당 작업만 보류한다.
- 무료 API의 입력 보관·학습 이용 조건이 사내 자료 정책과 맞는지 모델별로 검증한다.
  무료라는 이유만으로 `internal`·`confidential` 이미지를 외부 전송하지 않는다.

#### 2026-11-12 현재 진척

- **구현됨:** 무료 모델 fail-closed 카탈로그, 전역/workspace 정책, clearance와 외부 전송
  승인, 현재 ACL·PII·사람 업로드 provenance 재검사, 원본 로더, 예약·quota·동시성 원장,
  one-shot 호출, 출력 안전 게이트, 불변 파생 revision 발행, 읽기/정책 변경 콘솔 API,
  비활성 기본의 15분 worker timer와 Vision 전용 DB 역할/DSN.
- **운영 미연결:** Google 무료 Vision API 실호출 검증, 콘솔 화면의 모델·
  자격·작업 목록, workspace별 timer 활성화.
- **검증:** 2026-11-12 이미지 설명 코어·worker·원장·systemd·콘솔 라우트 집중 시험
  `211 passed`. 이는 실제 provider 호출이나 실제 이미지 설명 품질을 검증한 결과는 아니다.

#### 이번 분담

- **Codex:** Vision 전용 암호화 API 자격 스키마·저장소·관리 API, worker의 exact provider
  자격 주입과 env/전역 키 fallback 차단, 배포/readiness 및 회귀 시험.
- **Claude:** 수집된 이미지 후보 → 정책/ACL/정본 검증 → worker → 파생 revision → 검색 후보 →
  현재 ACL 원본 재개봉 end-to-end 감사와 연결. 합성 이미지 OCR·설명 품질 평가 세트 및
  불확실/봇 생성 이미지에서 외부 호출 0회 계약을 담당한다.
- 서로 겹치지 않게 Codex는 자격·DB·provider 경계만, Claude는 후보·파생 색인·검색·평가
  경로만 수정한다. 정책 OFF와 timer 비활성 기본은 양쪽 모두 유지한다.

- [ ] 검색 설명과 사진 질의응답의 용도별 모델·예산·전송 정책을 분리한다.
- [ ] 전역 기본과 workspace override로 이미지 설명 모델을 라우팅한다. 모델 ID 자유
      입력은 금지하고 서버 카탈로그 후보만 선택한다. 저장 revision과 worker 적용
      revision을 분리하며 Q&A·문서 전사 모델 변경이 이 경로를 바꾸지 않는다.
- [ ] 원본 SHA-256·file ID·설명 prompt revision·실제 model/provider를 파생 색인
      identity에 넣는다. 같은 원본을 다시 설명해도 기존 원본·설명을 덮지 않는다.
- [ ] 설명은 `[AI 이미지 설명·검색용]` 파생 자료로 분리한다. 원문 메시지나 사람이
      작성한 첨부 본문으로 저장하지 않고, 그 설명 문장 자체를 사실 근거로 인용하지 않는다.
- [ ] 수집 ACK와 이미지 설명 작업 상태를 분리한다. 모델 장애·무료 한도 소진·정책
      OFF여도 원본 수집은 성공할 수 있고, 설명은 `대기/완료/불확실/실패/차단`으로 남긴다.
- [ ] 질문 시 현재 권한으로 원본 사진을 다시 열어 설명·비교하고 사진 좌표를 출처로 붙인다.
- [ ] PF Hermes 이미지 열람 RPC 계약을 설계한다. 현재 텍스트 RPC만으로 지원된다고 보지 않는다.
- [x] 이미지 전송 전 PII 판별·건별 승인 없이 동작하게 하되 원본 열람 감사는 유지하고,
      반환 텍스트의 얼굴 신원 식별·차량번호 전사 금지를 검증한다. — Claude 2026-11-20.
      `run_cleared_batch` 는 clearance·approval 을 조회하지 않고 `verify_current_access`
      (정본 좌표·원본 해시·현재 visibility/ACL 을 **아는지**)만 본다. 예약은 승인이 없으면
      `policy_scope` 로 **정책 판에 결속**되고(`archiver_image_description_job.approval_id`
      NULL 허용, 스키마 ALTER), preflight·dispatch 가 지금 정책 판·모델·프롬프트 판과
      어긋나면 호출하지 않는다. 옛 승인 행이 주어지면 예전 규칙 그대로(호환). 가짜
      `pii_cleared` 행은 만들지 않는다. OCR 전사에 번호판 모양이 남으면 전사를 저장하지
      않는다. 시험 `tests/test_image_description_policy_bound_e2e.py`(정상 1회 호출 →
      revision·투영·B-94 알림, 정책 OFF·ACL 모름·해시 변경·봇 산출물·quota 소진 0회)
- [ ] 게시 시각·실제 촬영 시각·작성자 설명·모델 관찰을 구분하고 EXIF를 확정 사실로 쓰지 않는다.
- [ ] 공정률·치수·수량·하자·안전 여부를 사진만으로 확정하지 않는다. 불확실 영역을 표시한다.
- [ ] 기간 비교는 같은 현장/구역/대상이 확인된 사진끼리 수행하고 사진 밖의 진척을 추측하지 않는다.

분담 문서: `docs/verification/2026-10-27-archiver-image-description-handoff.md`.
Claude는 설명 코어·프롬프트·구조 검증을, Codex는 모델 카탈로그·정책·원장·비동기
worker·파생 색인·API와 콘솔 계약을 맡는다. B-80 문서 페이지 전사 정책·예산·승인을
재사용하거나 같은 스위치로 켜지 않는다.

- [x] Codex: 무료 Vision 후보의 capability·검증 시각·민감도·리전·credential·quota를
      모두 확인하고 정확한 model/provider만 고르는 fail-closed 카탈로그 경계 구현
      (2026-10-27, worker·API 미연결).
- [x] Codex: 호출 직전에 정책·현재 ACL·PII·봇 생성 여부·원본 해시·prompt/model·
      외부 전송 승인·1회 dispatch 영수증을 다시 대조하는 순수 preflight 구현
      (2026-10-27, 영속 원장·worker 미연결).
- [x] Claude: 관리 objects 저장소에서 PNG/JPEG/WebP 원본을 다시 열어 좌표·사람 업로드
      provenance·SHA-256·MIME·크기·symlink 경계를 확인하는 fail-closed 로더 구현
      (2026-10-28, 모델·DB·네트워크 호출 없음).
- [x] Claude: 승인 한 건을 원본 로드 → 예약 → one-shot worker → 파생 revision으로
      잇는 runner 구현. ACL·PII는 호출자가 실행 직전에 명시하지 않으면 닫힌다
      (2026-10-28, 서비스/API 미연결).
- [x] Codex: PostgreSQL에서 `available + quota_remaining NULL`이 CHECK의 NULL 판정으로
      통과하는 문을 닫고 실제 DB 회귀시험을 정상 시험으로 전환 (2026-10-28).
- [x] Codex: 사진 한 장의 원본 해시·provider/model·정책 revision·당시 ACL과 명시적
      PII 확인을 결속하는 별도 clearance 원장 스키마 구현. 전송 승인이 clearance를
      대신하지 않으며, 런타임은 scope를 수정하지 못하고 철회 칸만 갱신한다
      (2026-10-28).
- [x] Codex: clearance 생성·정확 범위 조회·사유 있는 철회 저장소와 시크릿 없는
      `tybot_vision NOLOGIN` 권한 그룹의 선행 설치 구현. 실제 worker LOGIN 계정과
      관리자 API는 아직 만들지 않음 (2026-10-28).
- [x] Codex: 기본 OFF인 무료 모델 카탈로그·전역/workspace 정책·승인·1회 작업·
      불변 파생 revision 스키마와 `tybot_vision` 전용 권한·드리프트 검사를 추가
      (2026-10-27, 저장소·API·worker 미연결, 운영 DB 미적용).
- [x] Claude: 모델 응답의 식별자·숫자·민감 uncertainty를 결정론적으로 다시 검사해
      `allow`/`withhold_description`/`block`으로 가르는 저장 전 안전 게이트 구현
      (2026-10-27, 40건 및 전체 회귀 통과).
- [x] Codex: 정책·카탈로그 revision, 승인, 무료 quota·일일/동시 상한, 1회 dispatch,
      안전 게이트 뒤 파생 revision 발행을 잇는 영속 저장소 구현
      (2026-10-27, 74건 검토 통과 · 실제 DB 시험 대기, worker·API 미연결).
- [x] Codex: 저장소 리뷰의 withhold 상태 불일치·과금 후 연속 호출·`available+NULL`
      무제한 해석을 수정. 비용 미확정도 무료로 보지 않고 모델을 자동 차단
      (2026-10-27, 실제 DB 31건은 격리 DSN 대기).
- [x] Codex: 예약 commit 뒤 정확히 한 번 코어를 호출하고, 호출 전 거절·안전 게이트
      발행·결과 미확정을 각각 영속 상태로 닫는 one-shot worker 연결
      (2026-10-27, 큐 소비·원본 로더·서비스/API 미연결).
- [x] Codex: worker 반환·재던지기에서 설명/DB 행 본문을 제거하고, 오래 남은
      `dispatching`을 재시도 불가 `unknown`으로 닫는 reconciliation 경계 추가
      (2026-10-27, 주기 실행 서비스 미연결).
- [x] Claude+Codex: Archiver 정본에서 이미지 후보를 고르는 selector와 사람 업로드
      provenance를 연결하고, 파생 revision 좌표 조회로 이미 처리한 원본의 자동
      재전송을 막음 (2026-10-27, 과거 provenance 없는 파일은 fail-closed).
- [x] Codex: 현재 ACL·PII·봇 생성 여부를 원본 열기 전에 재검사하고, 기존 승인에
      한해서만 예약한 뒤 one-shot worker를 부르는 배치 coordinator 구현
      (2026-10-27, 자동 승인·자동 재시도·서비스 스케줄러 없음).
- [x] Codex: 현재 정책·exact clearance·exact 전송 승인을 원본 접근 전에 결속하고,
      정책·무료 모델 카탈로그·최근 작업을 원문/설명 없이 내리는 관리자 읽기 API 구현
      (2026-10-28, 전용 LOGIN DSN 미설정은 빈 목록이 아니라 503).
- [x] Claude: `tybot_vision` NOLOGIN 그룹은 그대로 두고 접속 주체
      `tybot_vision_runtime` 을 멱등하게 세우는 프로비저닝 스크립트, Master/Archiver
      `DATABASE_URL` 폴백이 없는 전용 DSN 해석, 속성·멤버십·상속 권한·철회 3칸을
      대조하는 읽기 전용 검사기 구현 (2026-10-28, 운영 DB 미적용·계획 모드와
      단위시험만 실행).
- [x] Codex: 현재 원본 SHA와 실효 provider/model·policy/prompt revision을 서버가
      직접 결속하는 외부 전송 approval 생성·사유 있는 workspace별 철회 API 구현.
      approval 원장은 생성·철회 사유를 필수로 남기고 런타임은 철회 3개 컬럼만
      갱신한다 (2026-10-28, 정책 변경·서비스 기동은 별도).

- [x] Claude: `expectedRevision` 충돌·사유/실행자 감사·전역/워크스페이스 override·
      서버 카탈로그의 무료 Vision 모델만 선택·필수 상한 누락 시 활성화 거절을 묶는
      정책 변경 경계와 미리보기 구현 (2026-10-28, 저장이 모델 호출·소급 작업을
      시작하지 않음. 라우트 미연결).
- [x] Claude: 정책 변경·미리보기 콘솔 라우트 연결. 관리자·워크스페이스 가시성·
      CSRF 를 서버에서 강제하고, 실행자는 로그인 세션에서만 정하며, 충돌 409·
      요청 오류 422·자격/DB 503 으로 가른다 (2026-11-02, 순환 import 없이
      `build_router` 주입. 화면 미연결).
- [x] Codex: 승인된 후보만 처리하는 one-shot worker와 15분 timer 유닛, 집계 전용
      상태 파일을 추가하고 설치 시에는 **비활성 상태**로 둔다 (2026-11-03,
      정책 OFF·전용 DSN 없음·승인 없음에서는 외부 호출 0회).
- [x] Codex: Google Gemini Developer API 이미지 입력 어댑터, Vision 전용 암호화 provider
      자격 표·mask 전용 관리 API, worker exact-key 주입과 일반 키/env fallback 차단을 구현.
      Rocky 8 systemd 239에서 지원하지 않는 `LoadCredential=`도 0600 파일 경로 방식으로
      교체 (2026-11-12, 집중 54건·관련 250건 및 Ruff 통과, 실제 Google 호출은 아직 안 함).
- [x] Claude: Google 출력으로 **검색 설명**과 **OCR 전사**를 분리한 계약을 만들고,
      후보 → worker → 파생 revision → 검색 → 현재 ACL 원본 재개봉을 end-to-end로 연결 (2026-11-12).
      프롬프트 판 `2026-11-12.1`이 한 번의 호출로 `description`과 `transcript`를 따로 받는다.
      전사는 마스킹(`sensitive_mask`)과 최종 관문(`pii_screen`)을 지나 별도 원장
      `archiver_image_transcript_revision`(`[AI 텍스트 인식·검색용]`, Vision 전용)에 저장한다.
      설명에 전사가 옮겨지면 설명을 보류한다. Master는 안전 판정을 지난 텍스트만 담은 투영
      `image_search_entry`만 읽는다(drift 예외 `MASTER_READ_ONLY`). `image_guide`는 답변 직전에
      다음을 다시 확인하고 원문 줄(로컬 OCR·채널 첨부 줄)만 근거로 돌려준다.
      - 투영 PII
      - 원본 존재·해시·사람 업로드(`load_original`)와 가장 새 정본
      - 현재 ACL(`visible_docs`)

      모델 실패·timeout·무료 한도 소진이면 revision이 없고 로컬 OCR 검색으로 복귀한다.
      콘솔 「운영 > 이미지 설명」은 Codex 자격 API(마스크·교체·사용 중지·사유)와 현황을 쓴다.
      E2E 47건, 변이 16건 검출. 실제 Google 호출과 실DB는 미검증.
      운영 절차와 남은 판단: `docs/verification/2026-11-12-b81-image-transcript-e2e.md`
- [x] Codex: 호출 예외(timeout·429)는 provider 영수증을 꾸며 내지 않고
      `failed/model_timeout` 또는 `failed/model_error`로 닫는다. 사용량·비용을 확인할 수 없으므로
      파생 revision은 만들지 않고 해당 무료 카탈로그를 자동 차단한다(2026-11-18).
- [x] 자동 보안 리뷰 3건 반영(2026-11-12, 오너 승인으로 Claude가 Codex 소유 자격 경로 수정)
  1. **전용 키:** Vision provider 키는 `VISION_PROVIDER_SECRET_KEY_FILE`
     (`/etc/tybot/vision-provider-secret.key`, 0400) 전용 Fernet 키로만 암호화한다.
     - 워크스페이스 키로 내려가지 않는다.
     - worker unit 에서 `WORKSPACE_SECRET_KEY_FILE` 을 뺐다.
     - install.sh 가 키가 없을 때만 만든다.
  2. **마스크:** 끝 4자와 SHA-256 지문 8자만 보인다. 최소 길이는 20자다.
  3. **역할 분리:** worker(`tybot_vision`)는 `provider·ciphertext·enabled` 열 SELECT 만 갖는다.
     - 콘솔은 Vision DSN 대신 콘솔 `DATABASE_URL`(`tyslackai`)로 쓴다.
     - 콘솔은 마스크·상태 열 SELECT 와 INSERT·UPDATE 만 갖고, **암호문 열은 못 읽는다**.
     - drift 검사기가 두 역할의 정확한 열 권한을 대조한다.
  - **운영 전환:**
    1. 배포한다. 이때 install/update 가 키 파일을 만든다.
    2. `sudo /opt/tybot/deploy/apply-schema.sh` 로 권한을 회수하고 다시 준다.
    3. `check_schema_drift.py` 로 대조한다.
    4. **콘솔 「운영 > 이미지 설명」 에서 Vision 키를 다시 넣는다.** 예전 키는 워크스페이스 키로
       암호화돼 있어 새 키로 풀리지 않는다(`provider_secret_unreadable` → 작업 보류, 외부 호출 0).
    5. `/etc/tybot/archiver.env` 에 `WORKSPACE_SECRET_KEY` 가 있는지 확인한다. 있으면 worker 가
       여전히 그 값을 환경으로 받으므로, 수집기에 필요한지 먼저 확인한 뒤 뺀다.
- [ ] 오너 결정: AI OCR 전사를 로컬 OCR처럼 **인용 가능한 기계 추출**로 올릴지
      (지금은 검색 길잡이 전용)
- [ ] VIPBot 답변 엔진에 사진 길잡이 연결, 실제 현장 사진 품질 평가 세트(정책 ON 이후)

> **「LOGIN 계정 준비」 와 「worker 활성화」 는 같은 완료가 아니다.**
>
> 접속 계정이 서고 자격이 설치돼도 정책은 OFF 이고 worker timer는 비활성이다.
> 유닛 설치와 worker 활성화를 한 줄로 적으면 배포한 날 기능이 켜진 것으로 읽힌다. 활성화는
> 정책·카탈로그·worker 를 각각 따로 확인한 뒤의 **다른 항목**이다.
>
> 지금 상태를 가르는 명령: `check_vision_runtime.py` 는 계정이 없으면
> 「준비 상태」 로 `exit 0`, `--require-login` 을 붙이면 같은 상태를 실패로 본다.
> 절차와 서버 명령은 `docs/verification/2026-10-28-vision-runtime-login-handback.md`.

---

## B-94
### 이미지 인식 완료 상태의 Archiver 스레드 알림

**높음 · 진행중 (Codex/2026-11-12) · 의존 B-81, B-86**

사진 설명/OCR worker가 안전한 파생 검색 자료를 발행한 뒤, 원본이 올라온 Slack
스레드에 처리 상태를 알린다.

> **2026-11-20 (오너 결정) — 「상태만」 에서 「어떻게 인식했는지」 로.**
>
> 올린 사람이 인식 결과를 **확인할 수 있어야** 한다. 상태 문구만으로는 틀린 인식을
> 아무도 모른 채 검색 보조 자료가 된다. 그래서 원 스레드 답글에 **발행된** 인식 결과를 싣는다.
> - 싣는 것은 저장된 revision 뿐이다 — 출력 가드(`image_description_output_guard`)를 지난
>   설명·태그와 `guard_transcript` 를 지난 OCR 줄. 모델 원문 응답은 outbox 에도 안 쓴다
> - outbox 에 넣기 전, Slack 문구가 되기 직전 **두 번** `sensitive_mask` 를 거친다.
>   가린 뒤에도 민감해 보이는 줄은 빼고, Slack 제어 문자(`<`·`>`·`&`)는 이스케이프한다
> - 크기 상한: 설명 600자, 태그 12개, OCR 12줄(넘으면 「외 N줄」)
> - **원 스레드**라 그 사진을 이미 볼 수 있는 사람에게만 간다. 봇 발언이라 재수집되지
>   않는다(원칙 1). 사람이 스레드에 바로잡으면 그 말이 원문이 된다
> - 파일명·원문은 여전히 싣지 않는다. 인식 결과를 못 읽으면 예전 고정 문구로 보낸다

- worker는 Slack 토큰을 갖지 않는다. 좌표와 고정 상태 코드만 든 로컬 outbox에
  알림 요청을 내고, Archiver만 자신의 검증된 Slack token으로 보낸다.
- 성공: `✅ 이미지를 이렇게 인식했습니다 — …` + 설명·태그·읽은 글자 (2026-11-20 결정, 구현
  `image_description_notification.recognition_fields`·`load_recognition`). 인식 결과가 없으면
  `✅ 이미지 설명·텍스트 인식 완료 — 검색 보조 정보로 반영되었습니다.`
- 불확실: `🟡 이미지를 이렇게 인식했습니다 (일부 불확실) — …`
- ~~승인 대기·정책 OFF·차단·quota 소진은 채널에 알리지 않는다.~~ **2026-11-24 오너 결정으로
  [B-100](#b-100) 이 대체** — 이미지당 댓글 하나를 두고 상태(접수·처리 중·완료·보류·미처리)를
  `chat.update` 로 고쳐 간다.
- 원 메시지 좌표가 없거나 현재 Archiver가 해당 채널의 멤버가 아니면 보내지 않고
  outbox를 실패 코드로 닫는다. Slack API 실패를 성공으로 기록하지 않는다.
- 알림은 수집 경로에서 봇 발언으로 제외되는지 회귀시험으로 확인한다.

완료 조건: worker 단독 실행에는 Slack 토큰이 없고, 완료 상태 하나당 안전한 알림
요청 하나만 생기며, Archiver 재시작·API 실패·중복 drain에도 같은 상태가 반복 게시되지
않는다.

---

## B-100
### B-94 확장 — 이미지 Vision 처리 상태를 Slack 스레드에서 확실히 알리기

**높음 · 진행중 (Claude/2026-11-26 · 코드·시험 완료, 커밋·배포 대기) · 의존 B-94, B-99(2단계), B-81**

**구현(2026-11-26).** `src/tybot/archive/image_status_notice.py` ·
`deploy/sql/image_status_notice_schema.sql`.
- 상태 표 `image_status_notice` — 이미지 하나 = 행 하나 = 댓글 하나. 단계가 실제로 앞으로 갈
  때만 `version` 이 오르고, Archiver 는 `version > delivered_version` 만 Slack 에 반영한다.
  단계는 `accepted`·`processing`·`completed`·`uncertain`·`deferred`·`failed`, 전달 상태는
  `pending`·`retrying`·`delivered`·`failed_delivery`.
- 게시 뒤 `reply_ts` 를 못 적고 죽는 경우를 위해 댓글 metadata 에 좌표 해시를 싣고, 앞선
  시도가 있던 행은 게시 전에 스레드에서 먼저 찾는다(`conversations.replies`).
- Archiver 는 Vision 표를 못 연다. 「Vision 처리 대기」 와 「기본 OCR 만 씀」 을 가르려고
  참·거짓만 돌려주는 `image_notice_vision_enabled()`(SECURITY DEFINER)를 둔다.
- **재시도 문구는 사실대로.** 예약 전에 멈춘 후보(`provider_temporarily_unavailable`·한도)만
  「다음 배치에서 재시도」 다. 한 번 provider 에 나간 job 의 일시 오류는 중복 과금 방지로
  같은 원본을 다시 보내지 않으므로(`duplicate_job`) 「자동으로 다시 보내지 않음」 으로 보인다.
- 소급 수집은 접수 댓글을 달지 않는다(옛 이미지 스레드마다 댓글이 생기지 않게).
- 옛 JSONL outbox 는 새로 쌓지 않고, 배포 전에 남은 줄만 비운다.

**오너 지시 차이(2026-11-26).** 아래 「댓글에 원문 파일명을 넣지 않는다」 와 달리, 이번
지시는 여러 첨부를 구분하도록 파일명을 보이라고 했다. **가린 뒤(`sensitive_mask`) 80자로
자르고, 못 가린 모양이면 빼고** 보인다. 콘솔 표에는 파일명을 싣지 않는다.

**왜.** B-81 Vision 변환·검색 저장은 운영 검증됐지만, 사용자에게는 이미지가 접수됐는지,
처리 중인지, 성공·실패했는지가 보이지 않는다. 지금 `image-description-notify` JSONL outbox 는
완료 알림만 비동기로 보내고, 실제로 전달됐는지 운영자도 알기 어렵다(2026-11-20 유닛
`ReadWritePaths` 누락 때 로그 없이 실패 — B-99 D 참조). 원본 이미지 스레드에서 처리 상태와
결과를 확인할 수 있게 만든다. Canvas 는 만들지 않는다.

**선행 조건.** B-99 2단계(섀도 제거)가 `src/tybot/archiving_bot.py` 를 크게 바꾼다. 그 작업을
병합한 뒤 착수한다.

> **2026-11-24 (오너 결정) — B-94 의 알림 정책을 B-100 으로 대체한다.**
>
> B-94 의 「승인 대기·정책 OFF·차단·quota 소진은 채널에 알리지 않는다」 는 폐기한다.
> 상태 알림은 이 항목을 따른다.
>
> **댓글은 이미지당 하나다.** 상태마다 새 댓글을 다는 것이 아니라, 처음 단 댓글을
> `chat.update` 로 **고쳐 가며** 진행 상황만 보여 준다. 스레드를 상태 로그로 채우지 않는다.
> - 첫 상태에서 `chat.postMessage` 로 댓글을 하나 만들고, 그 댓글의 `ts` 를 DB 에 이미지
>   좌표별로 저장한다. 이후 상태는 모두 그 `ts` 에 `chat.update` 한다.
> - 상태는 앞으로만 간다(`accepted → processing → completed|deferred|…`). 늦게 도착한 옛 상태가
>   새 상태를 덮지 않는다.
> - 같은 이미지에 작업이 다시 돌아도(재시도·재실행) 새 댓글을 만들지 않고 같은 댓글을 고친다.
> - 댓글이 지워졌거나 `ts` 를 잃었다면(`message_not_found` 등) 새로 하나 달고 `ts` 를 바꾼다.
>   이 경우만 예외다.

#### UX 계약 — 원본 이미지의 `thread_ts` 에 댓글 하나를 두고 고쳐 간다

1. 수집·대상 판정 통과 직후: `이미지 접수됨 · AI 인식 대기 중입니다.`
2. Vision worker 가 dispatch 를 확정한 뒤: `이미지 인식 처리 중입니다.`
3. 성공: `이미지 인식 완료 · 검색 보조 정보로 반영했습니다.`
   - 짧은 설명과 허용 태그
   - 마스킹된 OCR 최대 12줄, 나머지는 「추가 N줄은 검색에 반영됨」
   - 「AI 인식 결과이며 원본 이미지를 확인해 달라」 는 고정 안내
4. 재시도할 수 있는 외부 일시 오류(예: Google 503):
   `이미지 인식이 일시 보류되었습니다. 자동 재시도 예정입니다.`
   provider 예외 본문·키·URL·파일명은 싣지 않는다.
5. 정책·권한·원본 검증 같은 재시도 불가 차단:
   `이미지 인식이 처리되지 않았습니다. 관리 콘솔에서 상태를 확인해 주세요.`
   민감한 내부 코드나 원문은 싣지 않는다.

#### 유지하는 원칙

- 봇 댓글은 아카이브 근거로 다시 수집하지 않는다(원칙 1).
- 댓글에 원문 파일명·원본 본문·raw model output 을 넣지 않는다.
- OCR·설명은 저장된 guard-approved 값만 쓰고, 전달 직전에 다시 마스킹한다.
- Slack 실패를 성공으로 기록하지 않는다.

#### 내구성·운영 계약

- 이미지별 Slack 알림 상태를 JSONL 이 아니라 **DB** 에서 조회할 수 있다.
  최소 상태는 `accepted`, `processing`, `completed`, `deferred`, `failed_delivery`.
- 각 상태는 `(workspace, channel_id, message_ts, file_id 또는 job_id)` 기준으로 멱등이다.
  Slack 에 한 번만 표시한다.
- delivered watermark 는 `chat.postMessage` 가 성공한 뒤에만 기록한다.
- Slack API 오류·네트워크 오류는 outbox 에 남겨 재시도한다.
- 등록 해제·멤버십 없음은 버리지 않는다. 콘솔에 `failed_delivery` 로 보인다.
- 콘솔 이미지 설명 운영 화면과 API 에 최근 작업별로 다음을 보인다(콘솔 원칙):
  Slack 알림 상태, 마지막 시도, 안전한 오류 코드, 재전송 가능 여부.
- 이전 작업과 새 작업 사이의 중복 댓글을 막는다.
- 댓글은 Archiver bot 만 게시한다. Vision worker 에는 Slack 토큰을 주지 않는다.

#### 시험

- [x] 접수 → 처리 중 → 완료 순서 — `chat.postMessage` 1회 뒤 같은 `ts` 에 `chat.update` 만, 스레드 댓글 수 1
- [x] 늦게 온 옛 상태가 새 상태를 덮지 않는다. 댓글이 지워졌을 때만 새 댓글을 달고 `ts` 를 바꾼다
- [x] 성공 댓글에는 guard-approved·마스킹된 OCR 만 들어 있다
- [x] Slack API 일시 오류 뒤 재시도해 성공한다
- [x] 등록 해제·멤버십 없음은 콘솔에 실패로 남고 성공 처리되지 않는다
- [x] worker 재시작, 중복 outbox 행, 같은 job 재실행에도 같은 상태 댓글이 중복되지 않는다
- [x] 봇 댓글이 Archiver 수집 경로에 다시 들어가지 않는다
- [x] Slack 실패·DB 실패에서 원문·토큰·API 키가 로그·댓글·DB 상태에 노출되지 않는다
- [x] PostgreSQL 격리 DB 시험 — `tests/test_image_status_notice_schema.py` 12건, 폐기 PostgreSQL 16.4 에서 통과(2026-11-26). Vision 열 권한 거부·접수 지연 병합·동시 첫 INSERT 병합·재전송 함수 포함
- [x] `ruff check src tests scripts` 0건, 관련 pytest 와 전체 pytest 결과를 보고한다

#### 후속 (2026-11-26, 오너 요청)

- **전사 속 표 → Slack 표 블록.** 오너가 캔버스를 제안했으나 표 블록으로 정했다 — 캔버스는
  `canvases:write` 추가·재설치가 필요하고, 이미지마다 아카이브 밖 Slack 문서(OCR 사본)가 생긴다.
  표 블록은 같은 `chat:write` 로 댓글 하나를 고치는 구조를 그대로 쓴다. Vision 프롬프트
  `2026-11-26.1` 이 표를 ` | ` 로 나눈 한 행 한 줄로 적으므로, 이어진 두 줄 이상을 첫 표로
  본다(메시지당 1개, 20열 초과·민감 칸이면 표를 만들지 않는다). Slack 이 블록을 거부하면
  (`invalid_blocks`) 표 없는 글 블록으로 한 번 더 보낸다. 전사 12줄 상한은 그대로다.
- **배포가 Archiver 를 다시 띄운다.** 「봇 배포」 는 `tybot` 만 재시작해서, 이미
  `tybot-archiver@` 로 돌던 Archiver 가 옛 코드에 남았다(11-24 기동). 그대로 두면 새 worker 는
  DB 로만 적고 옛 Archiver 는 JSONL 만 읽어 **댓글이 아예 안 달린다.** `update.sh` 가 봇 배포 때
  돌던 Archiver 를 재시작하게 했다. 러너는 설치된 옛 `update.sh` 를 돌리므로 **이번 배포 한 번은
  손으로 재시작**한다.
- [ ] 실측: 표가 든 이미지에서 표 블록이 보이는지(공개·비공개 채널 각 1)

**범위 밖.** Canvas 생성. PDF/Word 전체 추출 텍스트를 Slack 댓글로 게시. Vision worker 에
Slack 토큰 부여. B-99 섀도 제거 로직 변경.

---

## B-102
### Vision 처리 실패 이미지를 Slack 「재처리」 답글·콘솔 단추로 다시 보내기

**높음 · 진행중 (Claude/2026-11-30 · 코드·시험 완료, 배포 대기) · 의존 B-81, B-100, B-101**

**왜(2026-11-30).** tyit 일정표 이미지가 「⚠️ Vision LLM 처리 안 됨 · 인식 결과를 검색에 쓸 수
없었습니다」 로 끝났다. 원장은 `blocked · digits_present` — 모델이 「설명에 숫자 금지」 지시를
어겼고 출력 가드가 버렸다(정상 동작). 같은 사진도 응답은 매번 달라 다시 보내면 통과할 수 있는데,
한 번 끝난 이미지는 같은 조건으로 다시 보내지 않으므로(`duplicate_job` — 중복 호출·과금 방지)
사람이 할 수 있는 것이 없었다.

**구현.**
- 스키마 `deploy/sql/image_description_retry_schema.sql` — 표 `image_description_retry`(이미지·회차
  1~2·요청자·출처 slack/console·소비한 job) + 함수 `image_description_request_retry()`.
  함수가 판정한다: 상태 댓글이 `failed` 인 이미지만, 대기 하나, 회차 상한 2. 받으면 상태 댓글을
  `deferred`(reason=retry, 「재처리 요청을 받아 다음 배치(15분 안)에서 다시 보냅니다 (1/2회)」)로
  바꾸고 판을 올린다. Archiver 는 Vision 표 권한 없이 **함수 EXECUTE 만** 받는다.
- 예약 — `dispatch_identity(retry_generation=)`: 회차가 식별값에 들어가 한 번 더 보낼 수 있다.
  회차 0 은 키를 넣지 않는다(넣으면 끝난 이미지 전부의 식별값이 바뀐다). `reserve` 가 요청 행을
  잠그고 같은 트랜잭션에서 job_id 로 닫는다. 권한·비용·무료 한도·정본은 전부 다시 본다.
  배치는 대기 요청 이미지를 한도 앞에 세운다.
- Slack — 이미지 스레드에 사람이 `재처리`(「재처리 해줘」·「다시 처리」 등, 문장 통째 일치)라고
  답하면 Archiver 가 함수를 부르고 요청자에게만 ephemeral 로 결과를 알린다. 실패 댓글에
  「이 스레드에 `재처리` 라고 답해 주세요」 안내를 붙였다. 새 Slack 권한·재설치 없음(chat:write).
- 콘솔 — 이미지 설명 화면 상태 댓글 표의 실패 행에 「재처리」 단추(확인 창, 워크스페이스 관리자,
  CSRF, 감사 `image_description_retry_request`).

**남은 것.**
- [x] 배포 시 `sudo /opt/tybot/deploy/apply-schema.sh` 로 새 스키마 적용 → Archiver·Vision 재시작
- [x] 실DB 검증(2026-11-30) — 답글 → 표 행 → 다음 배치가 회차를 실어 예약 → `job_id`·`consumed_at`
  기록까지 동작. 1차 `model_timeout`(20초, 같은 이미지 첫 호출은 4.9초), 2차 `digits_present`
- [x] `digits_present` 반복 → 아래 후속으로 처리

**후속(2026-11-30 오너 결정) — 설명의 숫자는 「차단」 이 아니라 「설명 보류」.**
일정표 이미지는 모델이 설명에 「12월 …」 을 거의 매번 써서, 재처리 두 번 모두 막혔다. 통째로
막으면 날짜가 정확히 담긴 **전사본까지 버려진다** — 재처리로는 풀리지 않는 설계 문제였다.
- 출력 가드: 설명에 **숫자만** 걸리면 `withhold_description`(설명 비움, 태그·전사 저장,
  상태 `uncertain`, 코드 `digits_present`). 주민번호·이메일·전화·번호판 모양은 전처럼 `block`.
  전사는 따로 마스킹·최종 관문(`guard_transcript`)을 지난다.
- 프롬프트: 「description 에는 숫자(0-9)를 쓰지 않는다. 날짜·금액은 transcript 에만」 명시.
  **`PROMPT_REVISION` 은 올리지 않았다** — 올리면 처리된 모든 이미지가 다시 후보가 되어 무료
  한도를 한꺼번에 쓴다. 판 번호가 같아도 이번 변경은 금지 규칙의 재강조라 출력 계약은 같다.
- 실패 댓글: 남은 재처리 횟수를 보이고, 한도를 다 쓰면 「재처리」 를 권하지 않는다.
- [ ] 배포 후 tyit 일정표 이미지 — 한도(2회)를 다 썼으므로 요청 기록 정리 SQL 로 한 번 더 보내 확인
- [ ] 아무 응답 없이 끊긴 실패(`model_timeout`·`model_error`, provider 영수증 없음)는 회차에서
  빼는 것을 검토

---

## B-103
### Slack 사용자 목록에서 콘솔 역할(게스트·개발자·관리자) 변경

**높음 · 완료 (SlackBot `676fa53` · console-web `1593d37` · 2026-12-02 · 배포 대기) · 의존 B-08, B-05**

**요청.** 「콘솔 관리 › 사용자 · 봇 권한 › Slack 사용자」 목록에서 사람을 고르고도 콘솔
역할을 바꿀 수 없어, 별도 「수동 등록」 탭에서 다시 찾아야 했다. 계정이 없는 Slack 사용자도
같은 행에서 역할을 정하면 자동 계정을 만들 수 있어야 한다.

**구현 범위.** 관리자 전용 역할 선택(게스트·개발자·관리자)과 명시적 변경 단추, 역할만 바꾸는
좁은 API, 계정 미존재 시 비밀번호 없는 자동 계정 생성, 검증된 Slack 워크스페이스 범위 부여,
현재 관리자 자기 강등·마지막 관리자 강등 차단, CSRF·감사 기록·인증 계정 즉시 재조회.

**검증.** `console-web` TypeScript+Vite 빌드, 역할 API·권한·감사 시험, 전체 Ruff,
전체 pytest(`9217 passed, 238 skipped`) 통과. 격리 PostgreSQL 전용 시험은 DSN이 없어 조건부
스킵됐으며, 커밋·배포 후 실제 계정 1명으로 게스트→개발자→게스트 왕복 확인이 남았다.

## B-104
### 개발자 셀프 봇 등록과 AI 에이전트용 봇 템플릿·가이드

**높음 · 완료 (Codex/2026-12-03 · 코드·시험 완료, 커밋·배포 대기) · 의존 B-38, B-53, B-103**

**요청.** 콘솔 역할이 개발자인 사람이 「운영 › 봇 관리」에서 직접 봇을 추가하고 템플릿을
내려받을 수 있어야 한다. 개발 가이드는 회사 공용 Git이 아니라 개인 GitHub 가입부터 시작하고,
Codex·Claude Code 같은 AI 에이전트가 SlackBot의 원문·권한·시크릿 원칙을 지키며 개발하는
절차와 실제 Manifest 파일을 템플릿에 포함해야 한다.

**권한 경계.** 개발자는 담당자를 자신으로만 지정하고 콘솔 계정에 허용된 워크스페이스만
요청할 수 있다. 관리자만 다른 개발자를 지정할 수 있다. 등록은 catalog 기록일 뿐 배포·Master
연결을 켜지 않으며 기존 관리자 승인 절차를 유지한다. 개발자용 워크스페이스 API는 key·label만
내려 관리자용 토큰 mask·비용 설정을 노출하지 않는다.

**템플릿.** `AGENTS.md`·`CLAUDE.md`와 루트 `tybot-specialist.toml`을 포함한다. 등록한 봇용
ZIP은 실행 형태에 맞춰 Master 종속은 v1, 독립 실행은 v2 Manifest를 루트에 자동 배치한다.
서브봇은 Slack에 직접 연결하지 않으므로 Slack 앱 Manifest가 아니라 서버가 검사하는 TYBot
전문 봇 Manifest를 제공한다.

**검증.** 권한·템플릿·UI 계약 시험 116개, 전체 pytest(`9224 passed, 238 skipped`), 전체
Ruff, console-web TypeScript+Vite 빌드가 통과했다. Vite의 기존 큰 번들 경고 외 오류는 없다.

## B-105
### 공유 봇 런타임 원칙 — 봇별 독립 런타임 금지, 선언형 profile 로만

**최우선 · 진행중 (Claude/2026-12-08 · 설계 조사 끝, 오너 확인 대기) · 의존 B-104, B-38**

**개정(2026-12-18, B-114):** 업무 도구는 승인된 도구 서버(별도 프로세스)로 둘 수 있다 — 대화는 여전히 공통 런타임만.

**오너 결정(2026-12-08).** 새 봇은 별도 프로세스·서비스·Socket Mode·RPC worker·archive
writer·LLM gateway 를 갖지 않는다. 공유 `WorkspaceBot` 위에서 선언형 profile 과 제한된
순수 hook 으로만 다르다(VIPBot 이 본보기). 예외는 오너 승인과 BACKLOG 결정 번호가 있어야 하며
계약 시험이 막는다. 설계·영향 파일·migration·롤백: [`docs/design/shared-runtime-auto-digest.md`](docs/design/shared-runtime-auto-digest.md) §A·J.

**할 일.** `bot_profile` 표·validator(모르는 키 거절, 레지스트리 모델만, hook 은 이름 선택),
VIPBot 을 첫 profile 로 이관(동작 불변), B-104 `independent` 신규 등록 차단(자산은 롤백용 보존),
`deploy/*.service`·`*.timer`·`SocketModeHandler(` 허용 목록 계약 시험.

**1단계(2026-12-08).** `tybot.bot_profile`(스키마 `tybot-bot-profile/v1`, 모르는 키·런타임 키·미등록 모델/hook/capability·프롬프트 문자열 거절)과 TYBot·VIPBot 기본 profile. VIPBot 의
`WorkspaceBot` 구성은 profile 에서 온다(동작 불변). `register_bot` 이 `independent` 를 거절.
`tests/test_shared_runtime_contract.py` 가 systemd 단위·Socket Mode 자리 허용 목록을 고정.
**2단계(2026-12-08).** DB 정본 `deploy/sql/bot_profile_schema.sql` — 판 원장(append-only)·봇별
적용 판(0 = 코드 기본)·적용 감사·런타임 로드 기록. `tybot.bot_profile_store` 가 저장·적용·되돌리기
(낙관적 잠금)와 기동 때 로드를 맡는다. 런타임이 DB 판에서 받는 칸은 **배선된 것만**
(`summary_engine`·`models.summary`) — 다른 칸이 기본과 다른 판은 `runtime-field-fixed`, tybot·vipbot
외 key 는 `runtime-unsupported` 로 적용 거절(초안 저장은 됨). 로드 실패는 기본 profile 로 뜨고
`bot_profile_runtime.load_ok=false` 로 남는다. 반영은 재시작 뒤(`pending_restart`). 콘솔 API
`/api/bot-profiles`(목록·catalog·상세·validate·draft·rollout·rollback·revisions), 쓰기는 전체 관리자+CSRF.
`/채널 상태` 는 기동 때 읽은 profile 을 본다. hook 구현은 `bot_profile_hooks` 로 분리(콘솔이 봇 코드를
끌어오지 않게). B-106 절체는 이제 콘솔에서 `summary_engine=internal` 판 적용 + 재시작이다.
**3단계(2026-12-09) — 독립 런타임 종료.** 라우팅이 `execution_mode=http`(독립 실행 봇)를 고르지
않는다 — 마스터가 답한다. 어댑터도 `independent-runtime-retired` 로 거절(프롬프트로 내려가지 않음).
`install.sh` 는 배포 때 `tybot-bot-executor.timer`·`tybot-specialist@*`·`tybot-specialists.target` 을
`disable --now` 하고(`RETIRED_TIMERS`), 콘솔 배치 화면에서 실행기 타이머를 뺐다. 파일·코드는 롤백용으로
남긴다(오너 결정 + BACKLOG 번호 없이 다시 켜지 않음).
**남은 것:** 서버 스키마 적용, 적용 칸 확대(TYBot 근거·전달 배선), 새 봇을 공유 런타임에 올리는 경로,
preview, 안정화 뒤 독립 런타임 자산 삭제(B-106 Hermes 자산 제거와 함께).

## B-106
### TYBot·VIPBot 요약의 Hermes 호출 폐지 — 내부 요약 한 경로

**최우선 · 진행중 (Claude/2026-12-08 · 설계 조사 끝, 오너 확인 대기) · 의존 B-105**

`summarize()` 의 master 관문(`TYBOT_MASTER_V2_WORKSPACES` 안에서만 탐)을 profile 의
`summary_engine` 으로 바꾸고, Hermes 표·금액·날짜·기관 보존 규칙을 공통 summary 프롬프트로
옮긴다. 모델은 TYBot `claude-sonnet-5-5`, VIPBot `claude-opus-5-5`(현행 동등). golden eval
통과 전에는 Hermes 자산을 지우지 않는다. Hermes 외 전문봇·공통 hook·v3 브리지는 유지.
PF 직접 Hermes 와 `gateway/hermes_review.py` 는 inventory 만. 설계 문서 §B.

**1단계(2026-12-08).** `AnswerEngine(summary_engine=specialist|internal, summary_model=)` —
`internal` 이면 전문 봇을 부르지 않고 rollout 관문(`TYBOT_MASTER_V2_WORKSPACES`)도 보지 않는다.
TYBot·VIPBot 은 profile 에서 값을 받는다(아직 `specialist` — 동작 불변). `SUMMARY_PROMPT` 에
Hermes 보존 규칙(합계 행·단위와 기준 시점·발언/문서 구분·정례 자료 한 줄·OCR 금액 인용 금지) 이식.
golden eval: `tybot.summary_eval` + `scripts/summary_golden_eval.py` — QA 로그의 Hermes 요약이
읽은 원문 좌표를 다시 열어 같은 질문으로 내부 요약을 만들고, 지어낸 숫자·날짜, 금액·날짜
재현율, 합계 행, 분류 표지, 호출 수·비용·지연을 비교한다(본문은 남기지 않음, DM 제외).
`/채널 상태` 는 TYBot profile 의 `summary_engine=internal` 이면 Hermes 를 `해당 없음`
(`summary_internal`)으로 본다 — Slack 연결이 남아 있어도. 운영 훅(`pilot.specialist_hook`)을
그대로 끼운 internal 요약이 `specialist_router.serve` 를 0회 부르는 시험이 있다.
**다음:** 서버에서 eval(TYBot 30·VIPBot 20, 배포 없이 브랜치 체크아웃에서) → 통과 시 profile 을
`internal` 로. 안정화 뒤 Hermes 자산 제거.
**P0-1(2026-12-10, Codex 지시) — Hermes 요약 런타임 폐지.** TYBot·VIPBot 기본 profile 이 `summary_engine=internal`(DB 판 없음·판 0 포함). DB 에 `specialist` 판이 명시 적용돼 있으면 덮지 않고 그대로 돌되 `bot_profile_runtime.load_error=legacy_specialist_rollout`(load_ok 참)·콘솔 `/api/bot-profiles` `warnings`·`load.warning`·`/채널 상태` Hermes 줄에 표시. 배포용 멱등 CLI `python -m tybot.bot_profile_store --migrate-internal [--apply]`(dry-run 기본, 옛 판 복사→summary_engine 만 internal 인 새 판 append+rollout, 감사). 공통 설치(install.sh, update.sh 가 부름)는 Hermes RPC unit 을 더 깔지 않고 `retire_hermes_summary_runtime` 이 `hermes-rpc@*`·`hermes-rpc-shared`·`hermes`·`hermes-archive-pull`(service·timer)을 `disable --now`(멱등). unit 파일·helper 는 롤백용으로 남는다. 필수 앱 초대·`/채널 상태` 는 DB 적용 판(`bot_profile_store.current`)을 보고 internal 이면 Hermes 를 넣지 않고 `해당 없음(내부 요약)`. TYBot·VIPBot 각각 운영 훅을 끼운 internal 요약에서 `specialist_router.serve` 0회 시험, 저장소 전체 문자열 계약 시험(공통 경로 enable/start 금지). P0-3: AGENTS.md 를 새 계약과 동기화, `tests/test_agents_md_sync.py` 로 고정. **배포 순서 결함 수정(2026-12-11).** install.sh 안의 `retire_hermes_summary_runtime` 이 profile 이전보다 먼저 RPC 를 꺼서, 이전이 실패한 서버의 요약이 멈출 수 있었다. 종료를 `deploy/retire-hermes-summary.sh`(검증 표지 `TYBOT_HERMES_CUTOVER_VERIFIED=1` 없으면 거절)로 떼고 update.sh 순서를 고정: 설치 → 스키마 → `--migrate-internal --apply --require-internal`(none/internal/migrated 외면 3) → TYBot 재시작 → `--verify-runtime --since <재시작 직전>`(재시작 뒤 기록·load_ok·legacy 아님·적용 판 internal, 1분 재시도, 기록을 못 읽으면 막음) → 통과 시에만 RPC 종료. 실패면 Hermes RPC 유지·배포 종료 코드 6. hermes-archiver@ 등 PF 직접 Hermes 는 다루지 않는다. `tests/test_deploy_hermes_cutover.py`(순서·셸 실행 3시나리오·검증 상태·폐기 DB).
**배포 전:** 서버 `specialist_route` 에 hermes 행(disabled 아님)이 있으면 콘솔에서 먼저 끈다 — RPC 를 끄면 그 질문은 unavailable. **남은 것:** 서버 golden eval(TYBot 30·VIPBot 20), 안정화 뒤 Hermes 자산 삭제.

**2026-12-15 런타임 전수 점검.** 운영 QA 에서 일반 질의로 분류된 재요청이 비활성 Hermes RPC 로 향해 `transport` 가 난 것을 확인했다. 내부 요약 설정은 `summarize()` 에만 적용돼 사실 질문·조언·근거 0건 경로가 Hermes 를 호출할 수 있었다. 공유 런타임의 내부 문서 질의·요약은 TYBot/VIPBot 자체 엔진에 맡기고, planner 목록과 전문 봇 실행 후보에서 Hermes 를 제외한다. TYBot 의 근거 기반 내부 답변은 master-v2 rollout 과 무관하게 허용한다. 법률·세무·시공 등 별도 기능의 전문 봇 라우팅과 PF 직접 Hermes 는 유지한다. 과거 `specialist` DB profile 은 배포 이전 절차로 옮긴다. **남은 운영 확인:** 실제 profile 이 `internal` 로 로드됐는지, QA `attempted_specialists` 에 Hermes 가 다시 찍히지 않는지, 서버 golden eval 결과.

## B-107
### 사람 요약 승인 폐지 — active 전 채널 일일 자동 digest·주간 digest·소급·예산 분리

**최우선 · 진행중 (Claude/2026-12-08 · 설계 조사 끝, 오너 확인 대기) · 의존 B-93, B-106**

새 표가 아니라 **B-93 `channel_day_digest` 를 확장**한다(섹션·EvidenceRef·source hash·
토큰·비용·stale 사유). 대상은 VIPBot 원천 채널 → active 전 채널. 검토 타이머·DM/Canvas·
`promote_unreviewed` 는 끄고 검토 표는 REVOKE 로 읽기 전용 보존. 소급은 `conversion_queue`
식 lease 큐 + `deferred_budget`, 전체 apply 는 콘솔 승인 뒤. 대화형·배치·보고 예산을 DB
원장으로 분리하고 대화형 reserve 를 둔다. 검색은 digest 후보 → 원문 재개봉 → 원문 fallback.
CLAUDE.md 원칙 1 의 「사람 승인 전제」 를 구현 커밋에서 고친다. 설계 문서 §C~F.

**1단계(2026-12-09) — 섹션 요약·항목별 원문 좌표·전 채널 대상.** `channel_day_digest` 에
`sections`·`input_tokens`·`output_tokens`·`cost_usd` 추가(`deploy/sql/auto_digest_schema.sql`, 추가만).
입력 줄마다 `[L n]`·`[A n]` 번호와 원문 좌표(`EvidenceRef`·`AttachmentRef`)를 같이 모으고, LLM 은
색인(body·terms)과 함께 섹션(중요사항·성과·현안·문제점·위험요인·일정·금액수치) 항목마다 가리키는 줄을
적는다. 항목은 **그 줄에 있는 숫자만** 쓸 수 있고 좌표를 잃으면 버린다(항목 단위). 저장 때 줄 번호는
원문 좌표로 바뀐다. 프롬프트 판 `2026-12-09.1` — 옛 색인 행은 다음 실행에서 다시 만든다. 배치 기본
대상은 `archive_channel_mode.mode='active'` 전 채널(`--bot vipbot` 은 옛 범위).
**2단계(2026-12-09) — 실행 원장·예산 풀·소급 큐.** `digest_run`(실행마다 수량·토큰·비용·거절/버림 코드),
`model_budget_ledger`·`model_budget_policy`(풀 interactive·batch·report, 행 없음 = 코드 기본값,
batch 는 `TYBOT_DIGEST_DAILY_LIMIT_USD` 승계), `digest_backfill_job`(채널×날짜, 최신 날짜부터).
배치는 호출 **전에** 추정 비용으로 풀 상한을 보고, 닿으면 멈춰 남은 일을 `deferred_budget` 으로 넘긴다.
실행은 advisory lock 으로 한 번에 하나. 밤 타이머는 `--backfill` 로 큐도 비운다. 콘솔 API
`/api/digest/{runs,budget,backfill}` — 소급은 견적(쓰지 않음) → apply(견적 뒤 분량이 늘면 409, 만들 날만
큐에) → 밤 실행. 쓰기는 전체 관리자. interactive 풀 지출 기록은 답변 경로 연결 때 붙인다.
**3단계(2026-12-09) — 사람 요약 검토 퇴역.** 스위치 하나(`summary_review.RETIRED`)로 멈춘다.
`tybot-review-dm` 은 `RETIRED_TIMERS`(배포가 끄고 `update.sh` 는 더 켜지 않음, 콘솔 root 헬퍼에서도
뺌 — 퇴역한 `tybot-bot-executor` 도 함께 뺐다). 타이머가 남아 돌아도 `daily_review` 는 아무것도
보내지 않고 끝난다. 옛 DM 버튼(승인·일괄 승인·보류·반려)과 `/채널 검토자` 는 종료 안내만 하고
쓰지 않는다. 콘솔 소급·발송 실행(`/api/channels/review-jobs`)은 409. `/채널 상태` 에서 검토자·검토
DM·검토 Canvas 항목을 뺐다. 옛 동작 테스트는 스위치를 내린 채 그대로 지킨다.
**검토 표 REVOKE 는 하지 않았다.** 표 소유자가 봇 역할이라 REVOKE 로 막히지 않고, 답변 경로
(`summary_guide` 의 stale 표시)가 `approved_summary_item` 을 UPDATE 한다 — 막으면 답변이 깨진다.
쓰는 코드가 멈췄으므로 데이터는 사실상 읽기 전용이다.
**4단계(2026-12-09) — 답변 경로가 항목 좌표를 다시 연다.** `digest_guide` 가 섹션 항목 문장을
질문 낱말과 대조하고, 맞은 항목의 `EvidenceRef` 를 `ArchiveStore.resolve_refs` 로 **현재 권한·현재
지문**으로 다시 열어 그 줄을 먼저 더한다(질문당 8줄). 낱말이 원문 줄에 없어도 항목이 가리킨 줄을
찾는다. 반환은 원문 줄뿐 — 항목 문장은 줄을 고르는 데만 쓴다. 지문이 바뀐 줄·권한 밖 채널 줄은
열리지 않는다. 같은 커밋: `/api/digest/{runs,budget,backfill}` 조회는 전체 관리자만(전 워크스페이스
집계·실행자 이메일이 있어 워크스페이스 관리자에게 걸러 보일 수 없다).
**5단계(2026-12-09) — 주간 digest·전 채널 현황.** `channel_week_digest`(채널×주, 월요일 KST,
`auto_digest_schema.sql`). 입력은 **그 주의 원문 줄·첨부**를 이어 붙인 것이고 일일 digest 문장은 읽지
않는다(세대 상한) — 검사·좌표 변환은 일일과 같은 코드, 프롬프트(「한 주」)와 입력 상한(12만 자)만 다르다.
좌표 수가 줄 수와 어긋난 날은 통째로 뺀다. 밤 타이머가 `--weekly` 로 끝난 최근 주를 만들고, 지문이
같으면 다시 부르지 않는다. 예산은 batch 풀. 콘솔 `GET /api/digest/channels` — active 전 채널의 일일
(current·stale·latestDay)·주간(weeks·latestWeek) 수량, 부분 관리자는 자기 워크스페이스만. 같은 커밋:
기존 VIP 근거 채널 현황(`/api/channel-digest`)도 부분 관리자에게 다른 워크스페이스 행을 숨긴다.
주간은 아직 답변 길잡이에 붙지 않았다(일일 항목 좌표로 충분한지 F 측정 뒤 정한다).
**대화형 예산 원장(2026-12-10).** 봇 라우터(TYBot·VIPBot)의 `CostGuard.record` 훅이 호출마다 `budget_ledger.SpendRecorder` 에 넘기고, 기록기가 30초마다 (날짜 KST·워크스페이스)별로 모아 `model_budget_ledger` 의 `interactive` 풀에 더한다. 답변 경로에서 DB 를 열지 않고, 원장 장애는 답변을 막지 않는다(못 적은 칸은 다음 회차, 적힌 칸은 두 번 안 적음). 배치 라우터에는 훅이 없다(배치는 스스로 batch 풀에 적는다). 권한: `tyslackai` 에 원장 INSERT·UPDATE(calls, cost_usd, updated_at)만 — 서버 스키마 재적용 필요. 대화형 상한은 여전히 워크스페이스 비용 한도(`CostGuard`)가 건다.
**6단계(2026-12-10) — 주간 소급.** 소급 큐가 처리한 날(만든 날·이미 현재인 날)의 주를 모아, 밤 실행이 그 **채널의 끝난 주만** 주간으로 만든다(`channel_week_digest.backfill_starts`, 최신 주부터). 전 채널×전 주로 넓히지 않고, 지문이 같은 주는 호출 0회. 상한·예산은 같은 실행의 남은 몫.
**7단계(2026-12-10) — 채널 화면의 검토자 칸 정리.** 퇴역 스위치가 켜져 있으면 Slack 채널 생성·수정 모달에서 검토 승인자 칸과 검토 일정 안내를 빼고 「봇이 매일 자동으로 만든다」 한 줄을 보인다. 생성은 검토자 없이 된다(전에는 필수). 수정 모달에 칸이 없으면 「그대로 두기」 라 옛 검토자 행은 지워지지 않는다. 콘솔 채널 관리표는 「검토자 없음」 을 할 일로 세지 않고(`needsReviewer=false`, `missingReviewer=0`) `summary.reviewRetired=true` 로 화면이 칸을 숨길 수 있게 한다.
**8단계(2026-12-10) — F 주별 답변 품질 지표.** `answer_quality.weekly` 가 QA 감사기록·피드백 원장을 KST 주(월요일)별로 센다 — 결말 비율(답함·부분·근거 없음·전문 봇 실패·되물음·예산·오류), 근거 0건, **요약 길잡이 사용**(검색 경로의 `approved_guide`·`digest_guide`, 이 커밋부터 기록), p50/p90 지연, 비용, 피드백(틀림·못 찾음 ±). 본문·이름은 읽지 않는다. 콘솔 `GET /api/quality/weekly?bot=tybot|vipbot&weeks=1..26`(관리자, 부분 관리자는 자기 워크스페이스, VIPBot 은 전체 관리자). 서버 진단 `scripts/diag_answer_quality.py` 는 같은 표에 수집 신선도(워크스페이스별 최근 원문)와 주별 요약 생산(승인 항목·일일 digest·검토 대기)을 나란히 놓는다 — 「요즘 답이 안 된다」 가 근거 부족인지·전문 봇 장애인지·수집 정지인지 가른다.
**9단계(2026-12-10) — 자동 digest 기본 운영(Codex P0-4, `0c19aef`→cherry-pick).** `update.sh` 가 스키마 적용 뒤, 전용 DSN 이 있을 때 `tybot-channel-digest.timer` 를 **처음 한 번** 켠다(표지 `/var/lib/tybot/deploy-defaults/…`, 콘솔에서 끈 것은 배포가 되살리지 않음). 재배포해도 중복 실행 없음: oneshot·advisory lock·같은 지문이면 호출 0(시험). 일일·주간·소급·당일 확정은 batch 풀만 쓰고, 소진되면 digest 만 다음 회차로 넘어가며 원문 검색은 계속된다(시험). 콘솔 배치 표에 이 타이머 추가. 운영 숫자 `digest_health.snapshot` 은 서버 `scripts/diag_digest.py` 와 콘솔 `GET /api/digest/health`(전체 관리자)가 같이 쓴다: 마지막 성공, 어제 채널 처리/원문 없음/미완, 소급 잔량, 비용·캐시 적중률, stale.
**남은 것:** 조직장 보고(B-109)가 주간 행을 받는 사람 권한으로 거르기(이미 채널 블록 단위로 보낼 때 거른다 — 확인만).

## B-108
### 부분 근거 답변(answered_partial)·채널 전체 문맥·확인 질문 재개

**최우선 · 진행중 (Claude·Codex/2026-12-14 · 4단계 채널 root 문맥 완료) · 의존 B-107**

포괄 「근거를 찾지 못했습니다」 대신 확인한 부분 먼저·나머지만 「확인되지 않음」.
`answered_partial` reason 신설. 0건이면 검색 확대 → 확인 질문, 답하면 `pending_clarification`
으로 같은 요청을 잇는다(현재 재개 저장소 없음). 채널 전체 문맥은 `recent_messages` 에
ACL 이 없어 `_pick_channel` 기준을 붙인 뒤에 쓴다. 설계 문서 §G·H.

**1단계(2026-12-09) — 부분 근거 답변을 기록에서 구분.** 답변 프롬프트 규칙 4 는 이미 「확인한 부분은
답하고 나머지만 끝에 『원문에서 확인되지 않음: …』」 을 요구한다. 그 표시가 있는 근거 답변을
`Answer.coverage = "partial"`(없으면 `full`, 근거 답변이 아니면 빈 값)로 나눠 QA 기록(`coverage`)과
콘솔 답변 기록(목록·상세 `coverage`, 요약 `partial` 수)에 싣는다. **`reason` 은 `answered` 그대로다** —
출처·Canvas·피드백 버튼이 `answered` 를 보고 붙고 부분 답변도 그 흐름이 같아서, 값을 바꾸면 그 곳들을
모두 고쳐야 한다. 설계의 `answered_partial` 은 이 `coverage` 로 대신한다.
**2단계(2026-12-10) — 0건이면 범위를 되묻고, 답하면 원래 질문을 잇는다.** 검색 확대는 이미 있다(핵심어 0건 → 질문 낱말 재검색, 마스터 0건 → 전문 봇 자체 검색). 그래도 0건이고 **읽을 문서는 있는** 경우 답변 끝에 대상·기간을 되묻는다(`answer.SCOPE_ASK`). 문서 자체가 없으면 되묻지 않는다 — 수집·권한 안내가 맞다. `Answer.awaiting_clarification`(`clarify` 결말이거나 되물음 문구가 있음)을 QA 기록에 남기고, 같은 스레드·DM 문맥이 그 문답에 「봇이 범위를 되물음」 표지와 되물음 문장(지칭 해석 전용, 300자)을 싣는다. 분해기 규칙: 그 뒤의 짧은 대상·기간 답은 새 질문이 아니라 원래 **사용자 질문**의 범위 보충이고 `reference_mode=none`. **`pending_clarification` 표는 만들지 않았다** — 스레드·DM 문답 기록이 이미 재개 저장소이고, 따로 두면 두 기록이 갈린다. 이어 붙일지 판단은 규칙이 아니라 분해기(LLM)가 한다(B-47).
**3a단계(2026-12-10) — 실시간 채널 대화의 권한 기준을 한 함수로.** `specialist_tools.live_channel_messages` 가 `pick_visible_channel`(`visible_docs` 정확 일치 → 부분 일치 하나일 때만)로 채널을 고르고, 볼 수 없으면 Slack 을 부르지 않으며, 봇 발언을 뺀다. 전문 봇 도구 `fetch_recent_slack` 이 이 함수를 쓴다. `WorkspaceBot.recent_messages` 는 여전히 판정하지 않는다 — 실시간 대화를 쓰는 자리는 모두 이 함수를 거친다.
**3b단계(2026-12-10) — 채널 질문의 실시간 후보.** `AnswerEngine(live_reader=)` — 채널 질문이면 그 채널의 최근 50건을 `live_channel_messages` 로 읽어, 질문 낱말이 걸린 사람 발언 최대 8건을 아카이브 근거 **뒤에** 후보로 붙인다(`answer.LiveHit`). 이미 아카이브된 메시지(`message_ts`)·좌표 없는 것(Canvas)·봇 발언은 빠지고, 본문은 같은 마스커를 거친다. 출처는 `🔴실시간 <Slack 링크>`, 좌표는 `live_message` — 다음 요청은 현재 권한으로 다시 가져온다. 실시간 후보가 하나라도 있으면 응답 캐시를 쓰지 않는다. 조회 실패는 아카이브만으로 답한다. DM 질문·VIPBot 엔진에는 아직 붙이지 않았다. 아카이브에 쓰지 않는다.
**3c단계(2026-12-10) — 「요약해줘」 의 실시간 대화.** 채널에서 기간 요약을 하면 같은 관문(`live_reader` → `live_channel_messages`)으로 그 채널 최근 50건을 읽어, **기간 안**(주제어가 있으면 걸린 것만)의 아직 아카이브 안 된 사람 발언 최대 30건(`LIVE_SUMMARY_MAX`)을 `채널 X [실시간]` 블록으로 근거 **앞에** 둔다 — 요약에는 걸릴 질문 낱말이 없어 3b 의 낱말 기준을 쓰지 않는다. 출처는 Slack 링크, 응답 캐시 안 씀, 조회 실패는 아카이브만으로 요약. 아카이브가 아직 빈 새 채널도 요약된다. 워크스페이스 필터가 이 채널을 빼면 붙이지 않는다. 남은 것: DM(채널이 없다 — DM 개인 기록은 수집 후 근거), VIPBot(근거 채널이 다른 워크스페이스라 B-106 과 함께).
**P1-3·P1-4(2026-12-10, Codex 지시) — 부분 답변 문구·채널 문맥 계약.** 답변 프롬프트 규칙 4 가 고정 면책 문구를 더는 강제하지 않는다 — 확인한 내용부터, 빠진 요구가 해석에 중요할 때만 끝 `미확인 항목: …` 한 줄, 대상·기간이 애매하면 끝 `확인 질문: …` 한 줄(`awaiting_clarification` → 다음 답은 범위 보충). 부분 답변 첫 줄의 포괄 「근거를 찾지 못했습니다」 는 코드가 뗀다(`_strip_blanket_lead`, 전문 봇 출력에도). 여러 하위질문 중 일부만 0건이면 끝 `미확인 항목: 「하위질문」` 한 줄로 접고 `answered_partial`(전에는 마지막 하위질문의 `no_hits`). QA 기록 `outcome`(answered·answered_partial·clarify·no_hits), `reason` 은 그대로. 지칭을 풀 근거 없는 후속 질문은 `clarify`. 채널 문맥 계약(이력 전체 검색 / 실시간 최근 50 / 후보 질문 8·요약 30 / 봇 발언 제외 / Slack 링크 출처 / 재수집 금지 / 애매한 지칭은 되물음)을 `answer.py` docstring·설계 §G·H·`tests/test_channel_context_contract.py` 로 고정. 실시간 출처가 아카이브 근거 5줄 뒤로 밀려 빠지던 버그 수정(답에 쓰인 것만 최대 3). QA 기록 `live_stats`(숫자만)·`live_used`·`live_hit`, 주간 지표 `live`·`rates.liveHit`. 남은 것: 콘솔에 outcome·live 표시, VIPBot·DM 실시간.
**4단계(2026-12-14) — 일반 채널 root 문답 문맥.** 새 스레드 질문에도 같은 채널 최근 24시간 QA 최대 20건(사용자 질문·결말·원문 좌표만, 봇 답변 문장 없음)과 최근 사람 메시지 최대 50건을 분해기 문맥으로 준다. 「방금 전 대답 못했던 것」은 모델이 문답 번호만 제안하고 코드가 기록의 원래 사용자 질문을 복원해 새로 검색한다. 이전 원문 좌표는 현재 ACL·최신 판으로 다시 열며 대상이 모호하면 후보를 보여 주고 되묻는다. TYBot은 채널 문답과 실시간 층, VIPBot은 자기 QA 기록 층만 쓴다. 월간 QA JSONL은 요청마다 통째로 읽지 않고 끝에서 64KB 청크로 거꾸로 읽어 24시간 경계에서 멈춘다. 잘린 마지막 줄·월 경계·UTF-8 블록 경계·대형 파일 제한 읽기를 회귀시험으로 고정했다.
**다음:** `summarize()`(내부 요약 경로)에도 같은 후보 — B-106 전환과 함께 측정.

## B-109
### 본사 조직장 일일·주간 자동 보고(Slack DM + 이메일)

**최우선 · 진행중 (Claude/2026-12-09 · 1단계 완료, 이메일 보류) · 의존 B-107**

일일 17:00·주간 월 07:30 KST, 일정은 DB `report_policy`. 대상은 `org_unit.kind IN ('team','hq')` 조직, 조직장은
그 조직 소속 `employee.position = '공통'`(오너 결정 2026-12-08, `manager_emp_no` 안 씀) →
`user_identity`(추정 금지). 이메일(그룹웨어 알림)은 보류 — Slack DM 먼저. 보고는 조직·기간·
digest revision 당 1회 생성, 전달은 `org_report_delivery`(채널별 독립 상태·재전송 시 모델
재호출 0). **막힌 것:** 사내 메일 발송 경로가 저장소에 없다, `manager_emp_no` 절반 NULL,
조직 동기화 타이머 없음, 「본사」 판정 기준 미정. 설계 문서 §I.

**1단계(2026-12-09) — Slack DM 보고·콘솔 정책.** `deploy/sql/org_report_schema.sql`(`report_policy`
기본 **꺼짐** · `org_report` · `org_report_delivery`), `src/tybot/org_report.py`, 타이머
`tybot-org-report`(5분, 정책을 읽기만). **보고는 새로 요약하지 않는다** — 조직(본부면 하위 조직까지,
채널 이름의 조직 코드로 묶음) 채널들의 일일(어제)·주간(끝난 주) digest 섹션 항목을 채널 블록으로 묶는다.
모델 호출이 없어 세대가 늘지 않고 재전송이 공짜다. 받는 사람마다 **보내는 순간의 Slack 멤버십**으로
채널 블록을 거르고(못 읽으면 보내지 않고 재시도, 볼 블록 0 이면 `empty`), 항목은 원문 날짜, 블록은
조직 이름 출처를 단다. 같은 기간을 이미 받은 사람에게는 다시 넣지 않는다. 콘솔(전체 관리자만)
`GET/PUT /api/org-reports/policy[/{kind}]` · `GET /api/org-reports`(수량만) · `GET /api/org-reports/targets`.
**「본사」 판정(2026-12-09 오너 결정):** `kind IN (team, hq)` 이면서 `company_code = 'TY'` 만. 계열사·SPC 조직은 대상도, 하위 범위도 아니다(`orgsearch.OWN_COMPANY_CODE` 공유).
**조직 동기화 타이머(2026-12-10).** `tybot-org-sync`(매시, `python -m tybot.orgsync`) — 내부망이 inbox 에 올린 조직·인사 스냅샷을 반영한다. 새 스냅샷이 없으면 아무것도 안 하고, 의심스러운 스냅샷은 반영하지 않아 직전 조직이 유지된다(실패로 표시). 콘솔 배치 화면에서 켜고 끈다. 조직장 변경이 다음 보고 회차에 반영된다 — 스냅샷이 실제로 올라오는지는 내부망 push 설정(`docs/deploy/infra-request-snapshot-push.md`)에 달렸다.
**콘솔 재전송(2026-12-10).** `POST /api/org-reports/{id}/resend`(전체 관리자·CSRF·사유·감사) — 그 보고의 `failed`·`empty` 전달만 `queued` 로 되돌린다(시도 0). 다음 5분 회차에 받는 사람의 **그때 권한**으로 다시 걸러 보낸다. 모델 호출 0, 본문 재생성 없음. `sent` 는 다시 보내지 않는다.
관점 profile(CEO·CFO)은 받는 사람 정의가 필요하다(오너 확인 대기 — CEO·CFO 는 팀·본부 조직장이 아니라 지금 대상 규칙에 안 든다). 이메일은 그룹웨어 알림 호출 방식을 받은 뒤.


**2단계(2026-12-10) — 17시 일일 보고를 당일로(Codex P1-1).** `period_of("daily")` = 오늘. 보고 직전 `report_day_digest` 가 보고 대상 조직 채널의 그날 digest 를 같은 batch 경로·batch 풀로 하루 한 번 확정한다(`digest_run.kind='report_day'`, 스키마 CHECK 확장). 다른 실행이 잠금을 쥐면 그 회차는 일일을 미룬다. 17시 이후 원문은 다음 날 밤 정규 digest 가 그날을 다시 만들고(당일 판 stale), 보고는 다시 보내지 않는다. 주간은 월 07:30 직전 주 그대로. `tybot-org-report.service` 에 digest DSN env, Timeout 3600. 이메일은 이번 범위에서 제외(Codex 지시).


## B-114
### 봇별 도구 서버 — 대화는 공통 런타임, 업무 도구는 승인된 도구 서버

**최우선 · 진행중 (Codex/2026-12-22 · 저장소·템플릿·profile 제출 구현 및 검증, 후속 단계 남음) · 의존 B-105, B-104**

**오너 결정(2026-12-18).** B-105 의 「새 봇은 별도 프로세스를 갖지 않는다」를 고친다 — 대화(Slack·ACL·LLM·비용·기록)는
공통 `WorkspaceBot` 만, 봇마다 다른 계산·외부 시스템 조회·MCP·RPA 는 봇 개발자가 별도 git 저장소에서 만드는
**승인된 도구 서버**로 돌린다. 도구 서버는 봇이 도는 같은 서버에서 돌린다. 개발 템플릿을 준다.

설계: [`docs/design/bot-tool-servers.md`](docs/design/bot-tool-servers.md) — 신뢰 경계, 템플릿, 격리 실행기 재사용,
MCP 호출 계약, 프롬프트 출처 조건, 쓰기 도구 확인, 개발자 권한, 4단계 계획.
§11에 웹콘솔 관리자 승인, 사번 기본 전달, 결과 본문 기본 미보존·승인 시 최대 30일,
관리자 승인 시 공통 게이트웨이를 통한 LLM 사용을 기록했다.

**2026-12-22 구현 진행.** 새 공유 profile 템플릿, GitHub 저장소 연결, 비공개 Deploy key,
태그/commit 검역, 출처와 지침을 포함한 판 저장, 자기 봇 제출 권한, 별도 관리자 승인,
공유 런타임 지침 반영과 지침별 캐시 구분, 웹콘솔 경로를 구현했다.
원문 메모리 시험은 전체 실행에서 peak 한도 실패 후 독립 실행에서 파일 전체 16개가 통과했다.
해당 파일을 분리한 나머지 전체 회귀는 10,180 passed / 342 skipped, 최종 저장소·API 시험은
16 passed, Ruff 및 TYBot·PF 화면 typecheck/build가 통과했다. DB 전용 시험 일부는 설정이
없어 조건부 스킵됐다.

**오너 범위 정리(2026-12-22).** RPA·MCP·ERP는 예시다. 이번 성공 조건은 템플릿에서 만든
업무 코드를 콘솔의 저장소·태그 제출로 들이고, 관리자가 승인하면 격리 배포하여 TYBot이
호출하고 결과를 사용하는 공통 경로다. 현재 지침·설정 반영까지 구현했고, 업무 코드 템플릿과
공통 빌드·배포·호출·결과 전달이 남았다. 예시별 연동 기능은 이번 필수 범위에서 제외한다.

**2026-12-22 업무 코드 수명주기 구현(Claude, 미커밋·운영 검증 전).** 템플릿 `business/handler.py`·
계약 `tybot-business/v1`·가짜 사례, 태그 제출 시 불변 소스 묶음 저장(`bot_business_build`), root 실행기
(`tybot-business-executor` 타이머)와 고정 helper(`tybot-business-build`·`tybot-toolserver-run/-deploy`·
`tybot-toolserver@.service`)의 네트워크 없는 격리 빌드·배포·health, 빌드 완료 판만 승인·되돌리기,
콘솔 끄기/켜기·TYBot 연결(`bot_business_binding`), profile 봇과 **TYBot 본 봇**의 `AnswerEngine.respond`
에서 승인 판·해시가 일치할 때만 호출, 시간·동시·크기 상한과 실패 시 결과 없이 답하고 밝힘, 사번 기본
전달·모델 입력 제외, 결과 본문 미저장. 격리는 같은 root 이미지 저장소 + 봇별 host UID 범위 user
namespace(리뷰 반영, 봇별 rootless 계정 없음). 설계 문서 「업무 코드 수명주기」 참고.
Windows 에서는 명령 계획·계약·호출 경로·콘솔 API·화면 빌드만 확인했다. **Podman·systemd·user
namespace 소켓 권한은 Linux 운영 서버에서 확인해야 한다.** 업무 코드의 네트워크·LLM·시크릿·결과
보존은 열지 않았다(선언 시 거절).

## B-113
### 파일명 단서로 보고서 본문 재개방 — A 단독 배포

**최우선 · 진행중 (Claude 구현, Codex A 분리·검증/2026-12-14)**

오너 승인: A를 먼저 커밋·배포하여 실제 질문으로 검증하고 B는 Claude가 별도로 보완한다.
`SlackBot-cues`의 미커밋 A+B 작업은 보존한다. `rhwplegacy` 변경은 포함하지 않는다.

A 포함: 현장명·문서 종류·기준월 단서 검색, 현재 ACL·최신 판을 통과한 파일의
`(workspace, channel_id, file_id)` 정체성 유지, 동일 이름·다수 후보 되묻기,
봇에게 한 질문을 사실 근거에서 제외, 문서 지목 시 업로드 기간 잘림 방지, KST 오늘 처리.

**2026-12-14 오너 결정:** HWP/HWPX는 다운로드·직접 변환·첨부 정본 생성 대상에서
제외한다. 원래 메시지와 PDF 연결용 메타데이터는 보존하며, 기존 HWP 파일·정본은
삭제하거나 덮어쓰지 않는다. 문서 본문은 승인된 rhwp 앱의 PDF로 수집한다.

B 미포함: 첨부 재확인 피드백 분류·재개, 미수집 상태 안내, 채널 파일 탭 sweep 및
해당 안내문. B는 미리보기/실행 범위 일치·기간 제한·재개·실패 집계·rhwp PDF·삭제/수정
추적을 보완한 뒤 별도 검증한다. 자동 주기·상한의 DB 관리도 남아 있다.

A 단독 집중시험: `test_attachment_cues`, `test_rhwp_bare_question`, `test_files`,
`test_converter_bots`, `test_conversion_policy`, `test_attachment_writer` — 184 passed,
1 skipped. 전체시험은 커밋 hook에서 별도 검증한다. 운영 질문 검증은 배포 후 수행한다.

배포 시험에서 `test_attachment_doc_cache::test_forty_two_searches_stay_flat`이 전체 pytest
실행 중 메모리 고점 증가로 한 번 실패했다. 서버에서 같은 시험만 분리 실행하면 2건 모두
통과했고, A의 답변 경로 변경은 이 시험의 직접 검색 경로에 들어가지 않는다. 다른 시험의
할당이 섞였는지는 확정하지 못했다. `tracemalloc`과 고점 초기화가 프로세스 전역인 점을
고려해 측정만 자식 프로세스로 격리했다. 기존 검색 42회·상한·증가 판정은 유지하고,
캐시 축출과 고점 증가를 일부러 주입한 역검증도 확인한다. 제품 검색 코드는 변경하지 않았다.

## B-112
### 파일명을 몰라도 내용으로 찾기

**최우선 · 진행중 (Codex/2026-12-14) · 의존 B-111, B-12**

오너 요청: 사용자는 파일명보다 본문 일부와 대화 맥락으로 질문한다. 파일명 매칭 예외를
늘리는 대신 본문 검색 → 관련 구조 구간 재개방 → 요구별 누락 보완으로 개선한다.

- 1단계: 추가 모델 호출 없이 검색 표현 확장, 본문의 절·표 단위 관련도와 헤더·단위 상속,
  파일명 없는 합성 회귀(TYBot·VIPBot), ACL·삭제·최신 판·입력 상한 방어.
- 2단계: 기존 B-12 의미검색·구조 청크의 운영 연결과 키워드 결과 혼합, DB 정책·콘솔 운영,
  일일 digest 원문 좌표 길잡이 및 소급 색인. 원문을 수정하거나 요약 본문을 원문으로 쓰지 않는다.
- 3단계: 복합 질문 요구별 근거 충족 검사와 부족한 요구만 1회 보완 검색, 모호한 대상·기간
  되물음과 사용자 답에 따른 재개. 운영 패킷 평가로 누락률·지연·모델 비용을 함께 측정한다.

완료 판정은 파일명을 쓰지 않는 질문의 정답 구간 전달률·요구별 답변률을 분리해서 평가한다.
수집 누락/전사 누락/후보 누락/입력 상한 제외/답변 누락은 서로 다른 원인으로 기록한다.

**1단계 구현(2026-12-14).** `content_retrieval`이 실제 본문 일치 줄의 점수에 해당 절 제목·표
헤더를 함께 반영한다. 파일명은 문맥 점수에 포함하지 않고, 원문 줄과 좌표는 그대로 유지한다.
한 문서씩 기존 검색 경로에서 처리하고 문맥 메모리는 제목 6단계·각 512자로 제한한다.
검색 확장어는 추가 모델 호출 없이 검토된 자료 용어(못 받은 돈→미수금, 추정 이익→손익 등)만
더한다. 헤더만 일치해 본문 금액 행이 빠지던 경우에는 제한된 표 본문을 함께 연다.
구조 구간 예산을 문서 첫머리부터 쓰던 결함도 수정: 관련도가 높은 구간부터 예산을 배정하고
출력은 원래 줄 순서로 복원한다. 파일명을 말하지 않는 질문·문서 뒤쪽 표·표 헤더/단위/합계·
TYBot/VIPBot·색인 누락 경로를 시험하며, 문맥 점수화를 제거하면 정답 표를 놓치는 비교도 고정한다.
**2단계 구현(2026-12-14).** `semantic_retrieval.SemanticReader`가 DB 질의 정책의
`answer_enabled`와 기존 `allow_query`·모델 활성/외부 전송 승인을 읽고, 공통 gateway에서
마스킹한 질문을 한 번만 임베딩한다. 키워드와 다른 표현의 후보도 현재 ACL·정본 revision·
구간 해시를 다시 검증한 원문 줄로만 복원한다. 실제 전송 경계는 provider와 대조한다.
검색 후보만 원문으로 만들도록 `VisibleSources(paths=…)`를 추가해, 한 질문이 보이는 채널
전체 이력을 정본 문자열로 복제하지 않게 했다. 소급 색인은 기존 `embedding_index_cli`와
`tybot-embedding-index.timer`를 재사용한다(이미 current이면 재호출하지 않고, 회차 상한으로 이어감).

- 공통 answer·advise·후속 재검색과 주제어 있는 기간 요약에 연결. 좁힌 후속 질문·명시한 문서
  집합·주제어 없는 기간 요약은 새 의미검색으로 범위를 넓히지 않는다.
- 혼합은 앞의 키워드 3줄을 유지한 뒤 새 의미검색 1줄을 넣는 방식이며, 같은 좌표가 양쪽에
  있으면 원래 키워드 객체·순위를 유지한다. 의미검색에 낱말 일치를 다시 요구하지 않는다.
- 질문 길이·후보 수·호출당 비용 상한은 DB 정책. 같은 gateway 비용 가드에 UTF-8 바이트
  기준 견적을 원자적으로 예약하고, 성공은 실제 비용·실패는 보수적 견적으로 한 번만 원장에
  기록한다. SDK 자동 재시도는 끈다. DB/API/예산 실패는 키워드 검색으로 계속 답한다.
- 콘솔 API `GET/PUT /api/embedding/query-policy/{workspace}`(관리자·워크스페이스 권한·CSRF·
  CAS·사유·감사). frontend 연결은 WC-32에 인계. `.env` 변경 불필요. 새 열은 기본 OFF라
  예전 섀도 질의 승인이 운영 답변을 자동으로 켜지 않는다.
- QA/콘솔 lane 숫자: `semanticCandidates`, `semanticReopened`, `semanticSelected`, `semanticMs`,
  고정 상태 `semanticState`. 질문·벡터는 기록하지 않는다.

**운영 전환 남음:** 스키마 배포 → 실제 embedding 모델/키·단가 확인 → 기존 콘솔의 워크스페이스
색인 정책·외부 전송 승인 → 제한된 소급 색인 → query 정책 활성화. 운영 원문·외부 API로는
아직 실측하지 않았다. 별도 DB에 저장된 Vision 전사 자체의 벡터 색인은 이번 단계에 포함하지
않는다(기존 Vision 키워드 길잡이·전사 우선 계약은 유지).
**다음 구현:** 3단계 요구별 누락 보완 검색·모호성 되물음·회귀 평가 확장.

## B-111
### 첨부 우선 검색 lane — 채팅이 첨부 본문을 밀어내지 않게

**최우선 · 진행중 (Claude/2026-12-11) · 의존 B-108**

2026-12-11 문제 패킷(운영 증거, 저장소 밖)에서 확인한 구조적 원인:
1. `ArchiveStore.search` 가 채팅 원문과 첨부 본문을 한 순위표에서 점수·최신순으로 정렬한다
2. 색인에 채팅 후보가 하나라도 있으면 색인에서 빠진 첨부는 fallback scan 을 타지 않는다
3. `AnswerEngine._with_image_guide`·PDF Vision guide 가 기본 검색 뒤에 붙어 첨부 우선 계약이 없다
4. 문서당 4줄·이미지당 4줄 제한으로 표 헤더·관련 행·합계·주변 조항이 갈린다
5. 기존 시험은 「첨부를 찾을 수 있음」 만 보고 「채팅이 첨부를 밀어내지 않음」 을 보지 않는다

**계약.** (A) 후보를 독립 lane 으로 — 현재 질문 첨부 · 명시 파일 · 일반 첨부/PDF·Vision 본문 · digest 재개방 원문 ·
채팅/실시간. 채팅 후보가 있어도 첨부 lane 색인 누락 보완을 생략하지 않는다. 파일명만 적힌 채팅 줄은 첨부 본문이
아니다. (B) 파일·표·보고서·계약·금액·수치·첨부 질문은 첨부 lane 먼저, 현재 질문 첨부·명시 파일이 최우선, 채팅은
남은 자리. 대화·논의·발언 질문은 채팅 우선이되 첨부 몫 0 금지. TYBot·VIPBot 공통 경로. ACL 을 넓히지 않는다.
(C) 일치 줄만이 아니라 구조 구간 재개방 — Markdown 표는 제목·헤더·구분선·일치 행·주변 행·합계, 「전체·모두·
비교·순위·표로」 는 표 전체(예산 안), 크면 헤더 보존 분할, 협약서·회의록은 조항 제목·주변 문단. 추가 LLM reranker
금지(결정적 코드). (D) 최신 revision 만, 삭제·failed/withheld 면 옛 성공판 부활 금지, EvidenceRef 재개방 시 ACL·
해시·revision 재검사, Vision 전사가 로컬 OCR 보다 우선(원본 좌표·해시 유지), 봇 출력·digest 재수집 금지.
(E) 변환 실패·빈 본문·상한 제외·색인 누락을 구분해 표시, 확인된 부분 먼저·끝에 미확인 파일과 이유, 질문 첨부
`file_read_empty` 를 아카이브 검색 성공으로 처리 금지. (F) QA 기록(본문 없이 숫자·좌표): attachment/chat
Candidates·Selected, currentQuestionAttachmentSelected, namedAttachmentSelected, attachmentFallbackScanned,
tableExpandedLines, attachmentRejectedByReason, 단계별 elapsedMs, 최종 모델 입력의 첨부/채팅 근거 수.
(G) 회귀시험 12종 + 패킷 형태를 합성한 회귀 평가 세트(원본 패킷·운영 본문 커밋 금지).
**1단계(2026-12-11, 7cf7370·b3c9586·5c3b18e).** 원인 5개 모두 코드로 확인. `ArchiveStore.search_lanes` 가 채팅·첨부 lane 을 따로 수집·정렬하고(`search()` 는 `merged()` 로 하위호환), 첨부 lane 은 첨부 전용 색인 후보(`search_index.attachment_candidates`)와 색인 누락 파일(보이는 채널만 조회)을 보완하며 확인이 안 되면 첨부 전수 훑기. `evidence_lanes.arrange` 가 질문 첨부 → 지목 파일 → 우선 lane(파일·표·금액은 첨부, 대화·발언은 채팅, 상대 lane 최소 몫 보장) → 나머지 → 실시간 순으로 세우고, 같은 문서에서는 Vision 전사가 로컬 OCR 보다 먼저. 일치한 표·조항은 구조 구간(제목·헤더·구분선·이웃 행·합계, 「전체·표로·비교·순위」 면 예산 안의 표 전체, 크면 헤더 보존 분할)으로 결정적으로 다시 연다 — LLM 재정렬 없음. 업로드 안내·파일명만 맞은 줄은 본문으로 세지 않는다. 최신 revision·삭제·failed/withheld 거름 사유를 센다. 지목한 파일을 못 쓰면 끝 한 줄 `미확인 항목: 파일(변환 실패|변환 대기|일부만 변환|본문 없음)`. TYBot·VIPBot 같은 경로. 관측: QA `lane_stats`(숫자·고정 코드만), 콘솔 API `laneStats`, 주간 `lanes`·`attachmentInputRate`. 합성 회귀 세트(`scripts/attachment_lane_eval.py`, 패킷 형태 6사례·원문 없음) 정답 줄 선택률 TYBot 0.538→1.0, VIPBot 0.923→1.0, 올바른 lane 맨 앞 2/6→6/6, 평균 시간 22.8→24.8ms(TYBot). **남은 것:** 운영 색인에서 첨부 전용 후보 SQL·색인 누락 확인 지연 실측(`lane_stats.searchAttachmentMs`), 요약·조언·scoped 후속 경로에 lane 적용, 콘솔 화면 `laneStats` 표시.
**2단계(진행중, 2026-12-11).** 1단계 합성 사례 `named-hwp-vs-filename-chat` 은 .hwp 에서 본문이 직접 나온 형태라 운영 계약(HWP 는 `[첨부:변환앱위임]`, 승인된 rhwp 앱이 올린 PDF 만 수집·MD 변환)을 재현하지 않는다. 또 `evidence_lanes.name_matches` 는 확장자까지 같아야 해 `보고서.hwp` 질문이 `보고서.pdf` 정본을 못 찾고, `unresolved_named` 가 위임 HWP 를 「변환 실패」 로 표시할 수 있다. 범위: rhwp 실제 흐름 회귀 시험(실시간·정기·소급 동일), 승인 App ID provenance 보존(원문 raw MD 불변, derived), HWP/HWPX↔rhwp PDF 별칭은 확정 관계에서만(정확히 하나·같은 채널·`conversion_recheck._stem`·허용 시간), 미확인 사유 세분화(rhwp 변환 대기·연결 미확인 등 고정 코드), summarize·advise·후속 확대·scoped·하위질문에 공통 lane, 첨부 많은 범위의 성능 방어(캐시는 ACL 을 대체하지 않음), 패킷 형태 회귀 확대·변이 시험, 콘솔 `laneStats` 계약. 운영 성능 검증 전까지 진행중 유지.
**2단계 구현(2026-12-11, b27e07f·53a8031·88d3115·745d0aa·b56fc14).**
- *rhwp 실제 경로:* 수집 입구(실시간·정기·소급 공통 `collect._messages_from`)가 DB 변환 정책(`conversion_policy`, state=db)으로 App ID 를 다시 확인해 staging metadata 에 `converter_origin`·`converter_link`(same_channel_stem_v1)를 남긴다 — 원문 raw MD 불변, 스키마 변경 없음. 답변은 `archive/rhwp_link.resolve` 로 관계를 매번 다시 계산(같은 채널·`conversion_recheck._stem`·PDF 가 HWP 뒤 168h 안·사이에 다른 rhwp PDF 없음·후보 정확히 하나·삭제 제외·최신 원본만). 확정 관계에서만 HWP/HWPX→PDF 별칭(`evidence_lanes.alias_matches`, xlsx·docx↔pdf 금지). 미확인 사유 `rhwp_pending`(rhwp 변환 대기)·`rhwp_link_ambiguous`(변환 PDF 연결 미확인) 추가, 그 밖은 연결 PDF 실제 상태. 과거 PDF 는 `rhwp_link.reconcile_legacy`(derived 사이드카만).
- *전 답변 경로:* `AnswerEngine._collect_evidence` 하나가 answer·advise·`_widen_followup` 새 검색의 근거를 모으고 `arrange`; 다시 연 좌표(scoped·요약 evidence_hits)는 `_arrange_reopened`(새로 고르지 않고 lane 순서·Vision 우선만). 하위질문은 같은 엔진 경로. 기간 요약은 첨부를 꼬리가 아니라 `attachment_window`(전부·일치 구조 구간·첫머리+합계)로, 파일 질문이면 첨부 블록 먼저, 전문 봇 예산 lane 별 몫. out_of_scope 탐침을 질문 첨부로 넘기던 구멍 막음.
- *성능:* `archive/attachment_inventory.py` — 보이는 채널 디렉터리만 mtime 으로 확인(2초 미만 변경은 기억 안 함), 「색인에 있다」 만 60초 기억. 합성 3,000장 warm 11.6s→0.6s, DB 질의 경로 3,030→31, 결과 동일. 캐시는 ACL 을 대신하지 않는다(매 요청 visible 범위로 다시 거름).
- *관측·콘솔:* `laneStats` 에 path·reopen·attachmentIndexUnknown·attachmentInventoryFiles·namedUnresolvedByReason(=ByCode)·namedRhwpAliasDocs. 화면 계약 `docs/web-console-handoff.md` WC-31(코드표 확정).
- *평가:* 합성 19사례 × TYBot·VIPBot — 정답 줄 선택률 1.0, latestRevisionRate 1.0, unresolvedReasonAccuracy 1.0, forbiddenLeaks 0, 경로별 advise·summarize·scoped·followup 전부 정답. 변이 21종(rhwp 11·lanes 10) 모두 시험에 걸림.
- *운영 사례 B(2026-12-14):* 「안산장상 현장의 11월 업무보고」처럼 확장자 없이 이름 줄기로 가리킨 질문도 현재 ACL로 거른 첨부 lane 안에서 같은 줄기의 PDF 정본을 최대 3개까지 지목한다. 정리·요약 요청이면 일치 줄뿐 아니라 문서 첫머리 24줄을 함께 열어 제목만 모델에 가던 결함을 막는다. 지목 승격은 **사용자의 실제 질문 문장**만 보고, 분해기(LLM)가 만든 검색어로 새 파일을 지목하지 못한다. 근거·출처는 rhwp PDF이고 HWP 원본은 근거가 아니다. 정상 수집·색인 누락 fallback·TYBot·VIPBot 및 패킷 평가 회귀로 고정했다.
**남은 것:** 운영 Linux 에서 `searchAttachmentMs` 실측(완료 판정 조건), `reconcile_legacy` 콘솔 화면·Slack App ID 조회 실행기, 파일 목록 복구 경로 provenance, 콘솔 화면 WC-31, 「색인에 있다」 60초 기억의 재색인 사고 창.
## B-110
### VIPBot 관점 보고 — 본사 팀별 중요사항을 CEO·CFO·본부장 관점으로

**높음 · 진행중 (Claude/2026-12-10 · 1단계 완료) · 의존 B-109**

**오너 결정(2026-12-10).** 기획팀(`ABB110`)·프로젝트금융팀(`N12001`)·법무팀(`ABB270`) → CEO 관점,
회계팀(`ABB210`)·자금팀(`ABB220`) → CFO 관점, 토목(`ABB300`)·건축(`ABB500`)·투자사업본부(`ABB1300`) →
각 본부장 관점. 받는 사람은 **관점 주인에게 DM** — CEO·CFO 는 콘솔에서 사번 지정, 본부장은 그 본부
`position='공통'`. **LLM 없이 조립**(관점 = digest 섹션 선택·순서; 다시 요약하면 3세대·다채널이라 원칙 1
조건 4 위반). 조직 코드는 로컬 DB `org_unit` 에서 확인(이름이 바뀌어도 코드로 묶는다).
**1단계(2026-12-10).** `tybot.perspective_report` — 조직장 보고(B-109)의 채널→조직 매핑·digest 조립을
그대로 쓰고, 관점 섹션만 관점 순서로 세운다(CEO: 중요·위험·문제·현안·성과, CFO: 금액·수치 먼저,
본부장: 성과·현안 먼저). 보고·전달 행은 `org_report`·`org_report_delivery` 를 같이 쓴다
(`org_code='view:ceo|view:cfo|view:hq_head:<본부>'`, `channel='vipbot'`) — 콘솔 보고 목록·재전송이 그대로
된다. 조직장 보고 발송기는 `channel='slack'` 만 읽는다. 보내는 순간 **VIPBot 과 같은 두 문**으로 거른다:
받는 사람 VIPBot 사용 권한(`bot_access.may_use_bot`, 없으면 영구 실패) + VIP 근거 채널(`bot_source_channel`)
안의 블록만. stale digest 블록은 빠진다. 발송은 VIPBot 연결 토큰의 DM. 일정: 같은 `tybot-org-report`
타이머, 시각·요일은 `report_policy` 를 따르되 그 켜짐과는 무관(`perspective_policy` 가 켠다, 기본 꺼짐,
기본 종류 weekly). 스키마 `deploy/sql/perspective_report_schema.sql`(org_report 뒤). 콘솔 API(전체 관리자,
CSRF·감사): `GET /api/perspective-reports`(관점·조직·섹션·정책·받는 사람 사번과 VIPBot 판정 코드, 이름 없음),
`PUT /api/perspective-reports/{key}/policy`, `PUT /api/perspective-reports/{key}/recipients`(CEO·CFO만, 재직 사번만).
**(2026-12-16 폐기 — 아래 「보고 일정·조직장 관점」 참고)** ~~본부장은 한 통(2026-12-10 오너 결정).~~ 본부장 관점이 켜져 있으면 조직장 보고(B-109)는 토목·건축·투자사업본부를
건너뛴다(`org_report.view_owned_orgs`) — 본부장은 VIPBot 관점 보고 하나만 받는다. 관점 정책을 못 읽으면 조직장
보고가 전처럼 간다. 범위는 그 본부와 하위 조직뿐(`org_scope`). 권한은 VIP 근거 채널 그대로(오너 선택 a) —
**본부 하위 팀 채널을 VIPBot 근거 채널로 등록해야 보고에 실린다.** 등록 안 된 채널만 있으면 빈 보고(`empty`).
**보고 일정·조직장 관점 (2026-12-16 오너 결정, fix/report-dm)** — 월 07:30 주간 · 화~금 07:30 전날 일간
(`report_policy.weekdays`), 당일 17시 확정은 보고 경로에서 제외, nightly 완료까지 대기(일 3h·주 1d 유예).
TYBot 조직장 보고는 늘 발송(「본부장 한 통」 폐기). VIPBot `org_head` 로 권한 있는 '공통' 조직장에게 조직별
요약(두 통). 남은 일: 웹 화면 WC-35(요일 칸·org_head 행·단계 표), 서버의 digest DSN·타이머·정책 활성화,
운영 일일 시각 17:00 → 07:30(콘솔).
**2단계(2026-12-10) — 관점 머리 요약(LLM, 원칙 1 조건 4 오너 예외).** Codex 검토 후 오너가 「원칙 예외로 LLM
적용」 을 골랐다(CLAUDE.md 원칙 1 에 기록). `tybot.perspective_summary` — 보고마다 관점 문장 ≤6줄(CEO: 성과·현안·
문제·위험·의사결정 / CFO: 금액·현금흐름·회수·지급·재무 위험·의사결정 / 본부장: 사업·현장별 성과·일정·문제·위험·후속조치).
문장마다 digest 항목 번호를 인용해야 하고, 숫자·날짜는 인용 항목 안에, 조직 이름은 인용 항목의 조직만 — 어긴 문장은
버린다. 공통 gateway(`DIGEST_MODEL`), `report` 예산 풀, 지문(`report_revision`)+관점+기간+프롬프트 판 캐시(같으면
호출 0). 예산 부족은 저장 없이 미룸(다음 회차 재시도), 모델 실패·가드 전멸은 결말 저장(같은 돈 두 번 안 씀). 저장은
derived 표 `perspective_summary` 뿐(검색·답변·digest 가 읽지 않음). 보낼 때 수신자에게 보이는 블록만 인용한 문장만
「핵심 요약」 으로 싣고, 출처는 인용 항목의 채널 이름·원문 날짜. 요약이 없으면 조립만 간다.
**폐기 DB 검증(2026-12-10).** `scripts/pg_disposable.py`(개발 PC 전용, 기본 포트 55499, 서버·55432 거부) +
`scripts/verify_b110_pg.py` — 실제 PostgreSQL 19 에서 19/19: 스키마 최초·재적용, 기존 전달 행 위 제약 교체, 잘못된
경로 거절, 정책 기본 꺼짐, CEO·CFO·본부장 수신자, 요약 1회·가드(지어낸 숫자 문장 제거)·report 풀 기록, 중복 계획
(보고·전달·호출 0), VIPBot 권한 회수(영구 실패), 근거 채널 회수(본문·요약 모두 제외), stale(빈 보고), DM 실패 재시도,
예산 소진 fallback(조립만). pgvector 2개 파일은 로컬 확장이 없어 제외.
**남은 것:** 서버 스키마 적용, 콘솔 화면(console-web — 요약 결말 수 표시), 본부 하위 채널의 VIP 근거 채널 등록(운영).
**팀별 중요사항(`exec_teams`) 시험 발송 뒤 (2026-12-23 오너 결정).** ① 첨부 링크·출처 줄을 싣지 않는다 — 다른
워크스페이스 파일이 열리지 않는다(CLAUDE.md 원칙 1 B-110 블록). 근거 좌표는 보고 블록에 남고 권한·근거 채널·stale
거르기는 그대로 ② 머리는 제목 한 줄 ③ 「외 N건」 없이 다 싣고 길면 팀 경계(한 팀이 넘치면 섹션·항목 경계, `이어서`)
에서 여러 통 ④ VIP 근거 채널이 있는 팀은 항목이 없어도 `내용 없음` 으로 보인다. 채널 → 팀은 채널명 규칙 → 이름 속
코드 → 조직표 팀·본부 이름, 이름은 아카이브 원문 → 근거 채널 등록 이름(`exec_team_report.resolve`). 조직표에 없는
코드(오타)는 싣지 않는다. 못 묶는 채널 진단: `scripts/vip_team_mapping_check.py`(코드·채널 ID·개수만).
**확인필요 칸 (2026-12-24 오너 결정).** 문서 간 수치 불일치·계산 오류·누락·검토 요청 같은 **원문에 적힌** 검토·대조
지적은 현안이 아니라 digest 새 섹션 `check`(「확인필요」)로 간다 — 모델이 스스로 찾은 불일치는 쓰지 않는다(숫자·좌표
검사 동일). 프롬프트 판 `2026-12-24.1` — 밤 배치는 최근 3일·끝난 최근 주만 다시 만들고 옛 digest 는 섹션 없이 그대로 쓴다.
팀별 칸 순서: 성과·현안·확인필요·문제점·위험요인. TYBot 조직장 보고·조직장 관점은 같은 이름(`[확인필요]`)으로 보이고
CEO·CFO·본부장 관점은 싣지 않는다(섹션 목록이 정해져 있다).
## B-101
### 비용 가드가 끈 Vision 무료 카탈로그를 콘솔에서 재검증(다시 켜기)

**높음 · 진행중 (Claude/2026-11-27 · 코드·시험 완료, 배포 대기) · 의존 B-81, B-100**

**왜(2026-11-27 장애).** tyit 에 올린 새 이미지가 「⚠️ Vision LLM 처리 안 됨 · 처리 조건을
통과하지 못했습니다」 로 끝났다. 워커 로그는 15분마다
`codes=zero_cost_not_verified:44,original_outside_root:5,doc_coordinate_mismatch:1`.
- 11-24 11:46 Gemini 호출 한 건이 **타임아웃**(응답·토큰·비용 전부 NULL)으로 끝났고, 당시
  코드는 그것을 `cost_unverified` 로 판정해 비용 가드가 카탈로그
  `google/gemini-3.1-flash-lite` 를 `zero_cost_verified=false`·`quota_state=unknown`·
  `updated_by=runtime-cost-guard` 로 닫았다(`image_description_store.finish_and_publish`).
- 판정 오류는 `cf0ebf5`(11-26)에서 고쳤지만 **이미 닫힌 행은 되살리지 않는다.** 처음 켠 것도
  SQL 이었고 다시 켤 자리가 서버 SQL 뿐이라, tyit Vision 이 사흘간 통째로 꺼져 있었다.
- 「운영 기능은 콘솔에 둔다」 위반 — 서버 담당자 없이는 아무도 못 켠다.

**구현(2026-11-27).** `src/tybot/console/image_catalog_reverify.py` · 콘솔 이미지 설명 화면
「현황」 카탈로그 표의 **다시 켜기/재검증** 단추.
- `GET /api/archiver/image-description/catalog/reverify` — 쓰지 않는다. 누가 껐는지
  (`disabledByGuard`), 비용 가드가 막은 최근 작업 5건(사유 코드·금액, 실제 과금이면
  `chargeSeen`), 이 모델로 **정책이 켜진 워크스페이스**(다시 켜면 다음 배치에서 막혔던
  이미지가 한꺼번에 나가는 범위)를 먼저 보인다.
- `POST` — 무료 확인·한도(`unlimited` 또는 남은 횟수)·검증 시각·검증 판
  (`console-reverified-<UTC>`)만 새로 적는다. Vision 지원·자격·민감도·지역은 안 바꾸고,
  Vision 미지원·자격 없음이면 **거절**한다(켰다고 믿고 안 도는 상태 방지).
  사유·「프로바이더 콘솔에서 과금 없음 확인」 체크 필수, `verification_revision` 충돌 시 409,
  저장은 `ImageDescriptionStore.save_catalog`(전역 정책 행 잠금 후 revision 재비교).
- 카탈로그는 전역이라 **전체 워크스페이스 관리자만**(일부만 보는 관리자 403). CSRF 검사.
  감사 `image_model_catalog_reverify` 에 이전 판·이전 실행자·사유를 남긴다.
- 현황 표에 「마지막 변경」 칸 — `runtime-cost-guard` 면 「비용 가드가 닫음」 칩.
- 모델·worker 를 부르지 않는다. 다음 15분 배치가 현재 사실로 다시 판정한다.

**후속(2026-11-30) — 유효기간 만료로 다시 멈춤.** SQL 로 되살린 다음 날
`codes=verification_stale:17` 로 tyit Vision 이 또 멈췄다. 전역 정책
`catalog_verification_ttl_seconds=86400`(**1일**)이라 매일 사람이 재검증해야 하는 설정이었고,
콘솔에는 그 값을 볼 자리도 고칠 자리도 없었다. 서버 SQL 로 30일(`2592000`)로 늘리고 재검증.
- 현황 응답에 `catalogExpiry`(`image_description_admin.catalog_expiry`) — 정책 모델의 무료 확인
  만료 시각·남은 시간·상태(`ok`·`soon`=3일 안·`expired`·`unverified`·`missing`), DB 시각 기준.
  화면은 표 위에 경고(만료=빨강, 곧 만료=노랑)와 카탈로그 행 칩, 「재검증」 단추.
- `PUT /api/archiver/image-description/policy/verification-ttl` — 전역 정책의 **이 칸만** 바꾼다
  (1~90일, 사유 필수, 전체 워크스페이스 관리자·CSRF, 감사 `image_description_verification_ttl_save`).
  config 통째 교체(`save_policy`)를 화면에 맡기면 낡은 값으로 덮으므로 서버가 지금 행을 읽어
  한 칸만 바꾼다. 켜기 판정은 하지 않는다(카탈로그가 닫혀 있어도 기간은 고칠 수 있어야 한다).
  워크스페이스 행이 같은 칸을 덮으면 응답·화면이 그 사실을 알린다.

**남은 것.**
- [ ] 만료 전 운영 채널 알림(지금은 콘솔에서만 보인다)
- [ ] 배포 후 콘솔에서 tyit 카탈로그 다시 켜기(SQL 복구를 먼저 했으면 「재검증」 으로 보임) →
  다음 배치 로그에서 `zero_cost_not_verified` 사라짐 확인
- [ ] `original_outside_root`·`doc_coordinate_mismatch` 는 별건 — 원본 좌표가 격리된 옛
  `workspaces/` 를 가리키는 건으로 보인다(B-98/B-99). 건별 확인 후 처리

## B-96
### 봇 등급별 모델 — VIPBot 한 단계 위(판단 Sonnet·Hermes Opus)

**높음 · 대기 (오너/2026-11-12) · 의존 B-44**

**오너 결정(2026-11-12).** VIPBot 은 TYBot 보다 모든 단계가 한 단계 위다.

| 단계 | TYBot | VIPBot |
|---|---|---|
| 판단(분해·어느 봇을 부를지) | Haiku (`intent.CLASSIFIER_MODEL`) | **Sonnet** |
| Hermes 답변(요약·내부 기록) | **Sonnet** | Opus |
| VIPBot 직접 답변 | — | Opus (`vip_profile.APPROVED_MODEL`, 현행 그대로) |

**현재 코드 사실(2026-11-12 확인).**
- TYBot 판단 모델은 `intent.plan` 이 `CLASSIFIER_MODEL` 로 하드코딩한다. 엔진별로 바꿀 손잡이가 없다
- Hermes 는 두 길이다. RPC worker(`subbots/hermes/src/rpc/profiles.js`)는 **서버 profiles 의
  workspace 항목 `model`** 이 정하고(요청 본문이 고르지 못하게 설계됨), 프로세스 내 어댑터는
  DB `specialist_bot.model` 을 쓴다
- VIPBot 은 공유 경로(`vip_workspace.build_engine`, B-95) 하나다. TYBot 과 같은 파이프라인에
  권한(`vip_access`)·근거 채널·모델·예산만 VIP 것으로 바꾸며 Hermes 훅도 붙어 있다.
  2026-11-12에 독립 런타임과 전용 systemd 유닛을 삭제해 두 구현이 다시 갈라질 여지를 없앴다
- **오너 목표(2026-11-12): VIPBot 은 TYBot 과 같고 권한·출처 채널만 다르다.** B-96은
  공유 경로에 손잡이 둘(판단 모델·Hermes 등급)만 넣으면 된다

**할 일.**
1. TYBot→Hermes Sonnet: 서버 Hermes RPC profiles 의 각 workspace `model` 을
   `claude-sonnet-5-5` 로(설정 변경. 프로세스 내 어댑터를 쓰는 곳은 DB `specialist_bot.model`)
2. `intent.plan(model=)`·`AnswerEngine(planner_model=)` 손잡이. 기본값은 지금과 같다
3. VIPBot 에 판단(Sonnet)과 Hermes 훅을 붙인다. Hermes RPC 는 요청이 모델을 못 고르므로
   **호출자 등급(tier)** 을 서버 허용 목록으로 둔다 — 예: profile 에 `models: {default, vip}`.
   요청은 `tier: "vip"` 만 말하고, 서버가 허용한 값만 쓴다(profiles.js 설계 원칙 유지)
4. 직접 답변은 현행 Opus를 유지하고, 분해·전문봇 선택과 Hermes 호출 등급만 분리한다

## B-95
### VIPBot 다중 워크스페이스 DB 연결

**최우선 · 완료 (Codex/2026-11-12) · 의존 B-83**

공유 TYBot 런타임 안에서 VIPBot을 한 워크스페이스로 제한하던
`VIPBOT_WORKSPACE` 선택을 제거한다. 콘솔 DB의 `bot_connection` 가운데
`bot_key='vipbot'`, `state='enabled'`, `identity_ok=true`이고 bot/app 토큰 쌍이
완전한 워크스페이스를 모두 기동한다.

- 모델·답변 엔진·예산·QA 저장소는 같은 VIPBot 제품 분기로 공유한다.
- Slack Socket Mode 연결과 요청 컨텍스트/권한 판정은 워크스페이스별로 분리한다.
- 비활성·신원 미검증·토큰 불완전 연결은 기동하지 않는다.
- 한 연결의 복호화·설정 오류는 해당 워크스페이스만 제외하고 TYBot과 다른 VIPBot
  연결은 계속 기동한다.
- TYBot 토큰과 같거나 다른 VIPBot 연결이 이미 쓰는 bot/app 토큰 중 하나라도
  같으면 중복 Socket Mode 세션을 만들지 않는다.
- 공유 런타임의 워크스페이스 정본은 DB다. `.env`의 `VIPBOT_WORKSPACE`는 읽지 않는다.
- 기존 단독 `tybot-vipbot.service`와 전용 실행 코드는 삭제했다. 배포 시 서버에 남은
  유닛도 중지·제거해 같은 Slack 토큰의 두 번째 소비자가 다시 뜨지 못하게 한다.

완료 조건: `tyit`, `mgmt` 등 둘 이상의 검증된 VIPBot 연결이 한 TYBot 프로세스에서
각각 Socket Mode 세션을 만들고, 한 연결 실패가 다른 연결을 막지 않으며, 각 요청이
자기 워크스페이스의 사용자 권한과 DM 전달 정책을 적용한다.

---

## B-80
### Archiver PDF와 HWP 복구 및 Vision 모델 관리
**우선 높음 · 진행중 (Codex/2026-10-19) · 연계 B-46, B-65, B-73 · 콘솔 WC-21**

> **2026-11-19 오너 결정 — 일반 업무 문서의 Google Vision 전송 허용.** 당사는 일반 업무 문서를
> 별도 기밀로 분류하지 않는다. 일반 업무 이미지·PDF 는 정책/카탈로그 민감도 표기 불일치로
> 막지 않는다(`public`·`internal` = 같은 일반 업무 단계, `confidential` 은 그대로 차단).
> PII·민감 문서 차단, OCR 불완전 ≠ 안전, 원본 불변, 파생 전사, 페이지별 중복 호출·재청구 금지,
> provider 오류 시 자동 재시도 금지는 **완화하지 않는다.** B-80·B-81 공통 계약:
> [vision-sensitivity-contract.md](docs/design/vision-sensitivity-contract.md)

2026-10-19 오너 승인: 로컬 OCR 뒤 Vision LLM 변환을 보완 경로로 추가하고,
아카이버용 모델을 웹콘솔에서 관리한다. 수집 프로세스 안에서 LLM을 동기 호출하지
않는다. 별도 비동기 변환 worker가 gateway를 이용하며, Master 없는 workspace도
자체 Archiver 등록·정책·전송 승인 조건을 충족하면 사용할 수 있게 한다.

- [x] 콘솔 모델·예산·외부 전송 승인·작업 상태 요구사항: WC-21에 기록.
- [x] Claude/Codex 담당 파일과 페이지 입력/출력 초안 계약을 작성.
- [x] Claude: 페이지 전사 코어와 fake 시험 구현 (독립 회귀 재검증 진행중).
- [x] Codex: 단일 승인 모델 Router와 fail-closed 페이지 사전 판정 구현 (아직 운영 미연결).
- [x] Codex: Vision 호출 전에 승인 provider/model로 Router를 제한하고 응답 신원을 재검사 (2026-10-27, 집중 시험 통과; 실제 전송 미검증).
- [x] Codex: 예약 원장의 실행 직전 재검사·커밋 뒤 1회 호출·비용 정산을 잇는 one-shot worker 경계 구현 (2026-10-27, 큐/발행/API 미연결).
- [x] Codex: DB 정책·변경 이력·실효 설정·승인·예약/전송/정산 원장 구현 (실제 DB 검증 대기).
- [x] Codex: 배포 대조기의 Vision 전용 역할 계약 반영 (Master 권한 확대 없이 검사).
- [x] Codex: 명시적 HWP 로컬 PDF 복구 준비·도구/폰트/렌더링 신원·세대 보존 구현 (발행 미연결).
- [ ] Codex: 실제 DB 동시성/권한 검증, 서버 카탈로그·요금표·원본/PII 재검증과 worker/API 연결.
- [x] Claude: 페이지 이미지 전사·표 추출 코어, 구조 검증·실패 코드·독립 시험.
- [x] Codex/Claude: 혼합 PDF 이미지 누락 탐지와 coverage 기록, PDF 변환기 판 4로 revision 분리 (운영 실측 대기).
- [ ] Codex: 미해독 쪽의 페이지 렌더링·Vision 승인 worker 연결. 현재 `partial` 정본은 일반 검색 근거가 아니다.
- [x] Claude(2026-11-19, `a96280f`): 운영 연결 코어.
  - 후보 `archive/vision_candidates.py`: staged metadata 의 `missing_units`·`unverified_units` 쪽만.
    원본 없음·XLS 등 비 PDF·PII/정책 격리·PII 알림(부분 검사 fail-closed)·검사 결과 모름·쪽 판정 없음·
    목록 상한(50) 도달은 대기열에 넣지 않는다
  - 렌더 `archive/vision_pdf_render.py`: 요청 쪽만 PNG. `pypdfium2==4.30.0` 을 배포 의존성에 고정,
    실제 렌더 smoke 시험
  - 실행 `archive/vision_pdf_batch.py`(`dry_run`·`apply` 분리) + `scripts/vision_pdf_backfill.py`
    (기본 dry-run, apply 는 실행자·사유·쪽 상한·쪽당 예약 금액 필수). 전송 전 등록 채널·수집 범위
    (`archive_channel_mode`, Master 읽기 전용)·원본 좌표를 실제 조회한다
  - 파생 revision `archiver_vision_page_revision`(job 당 1건, 마스킹→최종 관문, 원문 불변) →
    Master 읽기 전용 투영 `pdf_page_search_entry`(성공 전사만, `--project` 로 멱등 소급)
  - 민감도: 공통 계약 [vision-sensitivity-contract.md](docs/design/vision-sensitivity-contract.md)
- [x] Claude(2026-11-19, `8e802ac`): 폐기 PostgreSQL 16 에서 DB 시험 실행(B-81 5건 + Vision 16건 통과).
  시험 준비 결함 2건(B-81 정책 씨앗 행 TRUNCATE, 전용 스키마의 pg_trgm 검색 경로)만 고쳤다
- [x] Claude(2026-11-19, `c2f903e`): **답변 근거 연결.** `pdf_vision_guide` 가 최초 질문에서 투영을
  찾고, TYBot·VIPBot 공통 답변 경로(`_with_pdf_vision_guide`)로 들어간다.
  - `extracted` 만 근거(같은 쪽 최신 revision 이 아니면 옛 extracted 로 되돌아가지 않음)
  - 직전 재검증: 현재 visible 채널·정본 ACL(VIP `evidence_sources` 포함) · 현재 AttachmentDoc 의
    file_id·original_sha256·상태 · 원본 PDF 자리·해시·`%PDF` · PII 재검사
  - 근거 줄 `[AI 문서 전사·파생 · PDF N쪽]`, 출처 `📄원본.pdf N쪽(날짜) · [AI 문서 전사·파생]`
  - 후속 질문: `EvidenceRef(kind=vision_page)` 에 revision_id·file_id·page·original_sha256 만
    (전사 문장·지문 없음). 다음 질문에서 DB·권한·원본을 처음부터 다시 확인
  - DB 오류·투영 누락/대체·좌표 불일치·권한 변경은 fail-closed, 기존 검색은 그대로
- [x] 오너 결정(2026-11-19): **PDF 쪽 전사는 「사람 업로드 확인」 을 요구하지 않는다.**
  - 그 값(`human_upload_confirmed`)은 실시간 수집이 Slack 이벤트에서 `user` 가 있고 `bot_id`·`app_id`·
    변환 앱 표식이 없을 때만 참으로 적는다. 2026-10-27 이전 문서·파일 목록 소급·변환 앱 PDF 는 거짓이다
  - 수집 입구가 이미 봇·앱 메시지를 버리고 **지정 변환 앱의 PDF 만** 받는다(`collect`·`converter_bots`).
    그 PDF 는 사람이 올린 HWP 의 변환본이다. 이 값을 요구하면 HWP 계열과 옛 PDF 전부가 빠져
    「가능한 모든 문서를 정확한 텍스트로」 라는 목표와 반대가 된다. 봇 출력 되먹임은 수집 입구가 막는다
- [x] 오너 결정(2026-11-19) · Claude(`7200ca1`): **B-81 이미지도 같은 기준.** 판정은
  `archive/vision_provenance.admitted_by_collection` 한 곳 — 좌표가 온전하고 TYBot·VIPBot 답변
  Canvas 표식이 없는 정본. 선별기·원본 로더·승인/clearance 콘솔이 이것을 부른다. 옛 사진·히스토리
  재수집·파일 목록 소급 사진이 범위에 들어온다. `human_upload_confirmed` 는 기록만 하고 판정에
  쓰지 않는다. 오류·건너뜀 코드 이름은 콘솔·원장 호환을 위해 그대로 둔다.
  우리 봇이 이미지·PDF 를 올리는 기능이 생기면 **그 입구에서** 표식을 남기고 이 함수가 거절해야 한다
- [x] Claude(2026-11-19, `3061fe8`): **배포 차단 결함 수정**(c2f903e 검증 지적).
  - 실패·보류 revision 도 `pdf_page_search_entry` 에 **본문 없는 묘비**로 투영(body·unreadable 항상 빈 값,
    DB 제약 `pdf_page_search_entry_body_by_status`). 최신 판이 failed·withheld·uncertain 이면 옛
    extracted 는 최초 검색·후속 복원 양쪽에서 빠진다
  - 투영 `created_at` = 원장 revision 시각. 스키마 재적용이 기존 행 시각 정정·제약 교체·묘비 소급을
    멱등으로 한다
  - `active_entries` 를 (workspace, channel) **정확한 좌표 쌍**(unnest)으로 LIMIT 전에 제한
  - `summarize()`(명시적 `terms`·`document_query` 일 때만, 상한 4쪽)·`advise()` 의 사내 사실 근거에도
    연결. TYBot·VIPBot 공통. `EvidenceRef.kind` Literal 에 `vision_page`
  - 폐기 PostgreSQL 16: extracted→failed/withheld 검색·옛 참조 복원 0건, 투영 삭제 후 소급해도 원장
    순서 유지, 옛 투영 표 제자리 업그레이드 — 통과. 변이 시험(묘비 제거·투영 시각·최신판 무시) 모두 검출
- [x] 서버 스키마 재적용·드리프트 확인 완료(오너, 2026-11-19)
- [x] 서버 dry-run(2026-11-19): 문서 436 · 보낼 문서 200 · 보낼 쪽 812(같은 채널 중복 제외 약 796).
  eligible 200 · not_pdf 107 · screen_unknown 111(대부분 mgmt `C0BRAE7B3KN`·`C0BRMFMT8T0` 옛 metadata) ·
  screen_notice 14 · list_truncated 4. 쪽 사유는 missing 약 650 · unverified 약 160
- [x] Claude(2026-11-19, `3681068`·`07226a5`): **실제 비용이 0 원으로 정산되던 결함.** Vision Router 는
  단가 0 ModelSpec 으로 만들고 Google provider 는 늘 `cost_usd=0.0` 이라, 정산 `actual_usd` 가 0 → 일일
  예산(정산분은 실제액 합산)이 사실상 무력했다.
  - 정책 설정에 요금표 `input_usd_per_mtok`·`output_usd_per_mtok`. 없으면 예약 거절(`tariff_unconfigured`),
    예약액이 출력 상한 비용보다 작으면 거절(`reservation_below_tariff`)
  - 정산 = 예약 때 묶인 요금표 × 응답 토큰. gateway `cost_usd` 는 쓰지 않는다. 토큰이 없거나 0 이면
    0 원이 아니라 `unknown`(예약액 유지). Google 사고 토큰(`thoughtsTokenCount`)을 출력에 포함
  - B-81 이미지 설명은 무료 한도(건수) 카탈로그 설계라 이 결함과 무관하다
- [x] Claude(2026-11-19): **B-80 정책 콘솔.** 정책 행을 쓰는 길이 콘솔·스크립트 어디에도 없어 apply 가
  `policy_unavailable` 로 막혔다. 운영 › 이미지 설명 화면에 「PDF 쪽 전사 (B-80)」 섹션 —
  모델·요금표·쪽당 상한·하루 예산·동시 상한, 켜기 전 차단 사유, 오늘 사용액, 작업 좌표·예약/실제 금액.
  API `GET /api/archiver/pdf-vision`·`PUT /api/archiver/pdf-vision/policy`(관리자·CSRF·사유 필수·감사).
  전역 행은 전체 권한 관리자만. 저장은 허가가 아니다(모델 호출·소급 시작 없음)
- [x] Claude(2026-11-19): **PII 판정이 엇갈린 파일은 보류**(`screen_conflict`). 같은 파일의 한 정본은
  `passed`, 다른 정본은 알림·모름·격리면 통과한 쪽도 보내지 않는다(dry-run 의 `F0C8HETC917`·
  `F0C0MFB44MR`·`F0C0TM2TU8J`·`F0C0FMK9MLJ`·`F0C0KCK984C`). 같은 채널의 같은 계획은 한 번만 센다
- [ ] 콘솔에서 전역·`tyit` 정책 입력(요금표는 provider 공식 가격표로 확인) → 소량 apply(문서 2건·6쪽,
  missing·unverified 각 1건) → 원장 실제액·로그 토큰으로 쪽당 비용 실측
- [ ] **여러 채널에 공유된 같은 파일**은 원장 identity 에 채널이 없어 첫 채널에만 revision·투영이 생긴다
  (`F0CDT782V7V`·`F0C0FMK9MLJ`·`F0C0KCK984C`). 투영 키를 (revision, channel) 로 넓히고 답변 직전
  검증을 채널별로 — 재청구 없이 다른 채널에도 근거가 되게
- [ ] **`screen_unknown` 111건 로컬 재검사**를 콘솔에서: 채널을 고르고 분량을 먼저 센 뒤
  `file_reconversion` 으로 재변환·PII 재검사(외부 전송 없음). 통과분만 다음 dry-run 대상
- [ ] `list_truncated` 4건: metadata 쪽 목록 상한(50) — 재변환으로 전체 목록을 얻은 뒤 다룬다
- [ ] 남은 것: 원본과 수치·표 대조(아래 운영 승인 항목) → 범위 확대
- [ ] Claude: HWP 단일 kordoc 실패 경로의 오류 진단, 로컬 추출/검증된 PDF 렌더링 우회.
- [ ] 콘솔 담당자: WC-21 화면. API는 아직 없으므로 운영 활성화 버튼은 막는다.
- [ ] 대표 실패 PDF로 로컬 OCR과 Vision 결과·페이지 범위·수치·표를 비교하고 운영 승인.

시작은 기본 OFF다. OCR 실패는 외부 전송 승인도 PII 안전 증명도 아니다.
전송 전 승인을 원본 해시·workspace·페이지·provider에 묶고, 차단/반려는 항상 우선한다.
출력은 원문·요약과 분리한 변환 파생 revision으로 보관하고 검증·PII 검사 후 색인한다.
페이지 처리 성공을 전사 정확성 검증으로 세지 않으며, 불확실·누락은 partial로 남긴다.
답변 시 PF Hermes가 PDF 원본을 직접 읽는 RPC 확장은 이번 1차 범위에서 제외한다.

분담과 초안 계약:
[2026-10-19 Archiver Vision 변환 인계](docs/verification/2026-10-19-archiver-vision-claude-handoff.md).
전사 코어·전송 전 판정·단일 모델 Router에 DB 원장 코드를 추가했다.
API/worker/실제 모델 호출은 미연결이며, 스키마 적용만으로 LLM 호출이 시작되지 않는다.
DB 예약과 전송 시작은 전역 제어 행 잠금으로 직렬화하며, 전송 중/비용 미확정 작업은
자동 재전송·예약 해제하지 않는다. 실제 PostgreSQL 동시성·권한 검증은 별도로 필요하다.
상세: [DB 원장 진행 상황](docs/verification/2026-10-19-archiver-vision-ledger-status.md).
앞선 코어/정책/gateway 집중 시험 138건 통과는 오너가 직접 보고한 결과다.

추가 요청(2026-10-19): HWP 업무보고 두 건이 처리 실패해 기간 비교 답변을 만들지
못한 사례를 같은 범위에 포함한다. 현행 `_hwp`는 kordoc 실패 뒤 폴백이 없고,
HWPX만 안전 XML 폴백이 있다. 두 파일의 서버 오류 코드는 `converter_crashed`로
확인됐지만 실제 종료 코드/환경 원인은 아직 확인 전이다. Claude에 오류 진단·로컬
렌더링 경로 검증을 병렬 위임한다. DB/정책/gateway 담당 파일과 분리한다.
HWP를 그대로 Vision 모델에 보내거나 확장자를 PDF로 바꾸지 않는다. 지원이 검증된
로컬 변환기로 PDF를 만든 뒤 공통 페이지 추출 코어를 사용한다. 렌더링 실패는 LLM으로
숨기지 않으며, 렌더링본 페이지 번호를 원본 HWP 페이지 번호로 단정하지 않는다.

---

## B-79
### 검토자별 여러 채널 요약 검토 DM 통합
**우선 중 · 대기 (오너 결정/2026-10-15) · 연계 B-50**

여러 채널의 요약 검토를 수신자별 한 메시지로 모으는 기능이다.
오너 확인: 수신 범위는 **해당 채널의 활성 등록 검토자만**이다. 채널 참여자 전체로
넓히지 않으며, 담당자/개설자라는 이유로 수신·승인 권한을 자동 부여하지 않는다.

채널마다 예약 시각과 일일/주간 주기가 달라 통합 발송 시각 정책부터 결정해야 한다.
이번에는 백로그에만 남기고 구현하지 않는다. 기존 채널별 예약·DM·상태 알림은 유지한다.

- [ ] 하루 한 번 수신자별 시각 또는 기존 예약 회차별 통합 중 정책 결정
- [ ] 주간/일일 혼합, 늦게 생성된 후보, 정상 0건/오류 상태의 통합 기준 결정
- [ ] 수신자가 실제 검토자로 등록된 채널만 결합하고 워크스페이스 간 내용은 섞지 않음
- [ ] 채널별 원문 근거·후보 ID·승인 권한과 발송 이력을 보존하는 통합 화면 설계
- [ ] 메시지 크기 상한·중복 방지·부분 실패/응답 유실·검토자 해제 회귀 시험

일반적인 참여 채널 전체 요약이나 토픽별 누적 저장소(B-77)와는 별개다.

---

## B-78
### 일정 DM의 명시적 개인 캘린더 ACL 반영
**우선 높음 · 구현 진행중 · 서버 검증 대기 (Codex/2026-10-15) · 연계 B-05, B-33**

오너 요청: 한 사람이 실제로 소속된 모든 조직의 일정 폴더를 수신 대상으로 삼는다.
한 폴더를 더 구체적인 폴더로 교체하거나 상하위 조직을 추론해 넓히는 것이 아니다.
운영에서 대표 조직에 연결된 폴더만 조회되고, 실제 일정이 등록되는 별도 조직의
폴더는 대상에서 누락된 사례가 있다. 원본 개인별 멤버십은 아직 확인하지 않았다.

현재 `V_TYSLACK_EMP`는 `DEPARTMENTMANAGECODE` 한 컬럼을 `org_code`로 내보내고,
`schedule_dm.RECIPIENT_CTE`는 그 값과 `schedule_folder_org.org_code`를 일치시킨다.
원본 Oracle의 실제 소속 컬럼/다대다 멤버십을 확인한 뒤 수정한다. 폴더 ACL만으로
특정 개인의 소속을 역추론하지 않으며, 폴더 ID·이름·직급 기반 하드코딩은 금지한다.

**2026-10-15 Oracle 읽기 전용 실측으로 가설 정정:** 원본의 부서 소속은 하나이고,
다른 조직의 일정 폴더와 개인 일정 폴더에 `SUBJECTTYPE='UR'` 개인 읽기 권한이
직접 부여된 사례였다. `SYS_OBJECT_USER_BASEGROUP`과 `SYS_OBJECT_GROUP_MEMBER`
양쪽에서 확인했으며, 숨은 복수 부서 소속을 찾은 것이 아니다. 따라서 개선 범위는
"복수 소속 추정"이 아니라 **명시적 개인 폴더 ACL도 개인 일정 DM에 반영**하는 것이다.
현행 `V_TYSLACK_SCHEDULE_FOLDER`는 의도적으로 `GR/Dept`만 가져오므로 개인 ACL만
있는 폴더는 일정 원본 조회 범위에서도 빠질 수 있다. 수신 SQL만 바꿔서는 끝나지 않는다.

제한 뷰·일정 동기화·개인별 수신 자격·철회·큐 취소를 함께 설계한다. 개인 폴더를
조직 전체에 허용하거나 Slack 채널 공지/MD 원문 아카이브로 흘리지 않는다.
기존 공용 채널 공지와 개인 DM 조회 범위를 분리하고, 권한 충돌/상속의 실제 의미는
추가 확인한다. 이번 실측은 메타데이터/소속 코드/폴더 ACL뿐이며 일정 본문은 읽지 않았다.

- [x] Oracle 컬럼/멤버십 표와 대상의 실제 소속·개인 ACL 대조 (Codex/2026-10-15, 읽기 전용)
- [ ] 개인 ACL의 충돌/철회/상속 의미와 수집·DM·공용 채널 분리 계약 확정
- [x] 직접 개인 ACL 제한 뷰 SQL 작성. 봇 계정은 제한 뷰 SELECT만 허용 (DBA 적용 대기)
- [x] 개인 ACL 전용 동기화·철회 처리. 완전한 버전 스냅샷만 반영하고 오래된 스냅샷 거부
- [x] 큐 생성·수신 자격·큐 취소·발송 직전 재검사에 동일한 권한 조건 적용
- [x] 중복 권한·철회·스냅샷 신선도·공용 조회 차단 회귀 시험 추가
- [ ] 실제 PostgreSQL 통합 시험과 Oracle 제한 뷰 배포 후 대상자 DM 확인
- [ ] 개인·커뮤니티 ACL만 있는 폴더는 부서 권한으로 우회하지 않고 별도 계약으로 판단

기존 `employee.org_code`를 전역 변경해 Slack/아카이브 ACL까지 함께 넓히지 않는다.
Oracle 조회와 그룹웨어 연동은 읽기 전용을 유지한다. 운영 권한·소속·발송 큐는
아직 변경하지 않았다. 구현은 `SCHEDULE_PERSONAL_DM_ENABLED` 기본 OFF로 보호한다.
배포 순서와 제한은 `docs/design/schedule-dm-reminders.md`의 2026-10-15 절을 따른다.

---

## B-77
### 토픽별 누적 요약 저장소
**우선 중 · 상태 대기 (오너 요청/2026-10-15, 설계·구현 전) · 연계 B-37, B-50, B-56, B-76**

PF Hermes 원본의 토픽별 누적 정리에 대응하는 파생 요약 저장소를 검토한다.
현재 TYBot의 채널별 검토 후보·승인 항목 DB와 별개로 토픽 식별·연결·변경 이력을
관리하는 기능이며, 이번 요청은 백로그 등록만이다. 실제 구현은 별도 착수한다.

- [ ] 토픽 생성·병합·종료와 승인 요약 항목 연결 규칙을 설계한다.
- [ ] 누적 갱신은 이전 요약 문장을 다시 요약하는 방식이 아니라, 연결된 원문 좌표를
      현재 권한으로 재개봉해 수행한다. 승인 요약도 원문 아카이브에 되먹이지 않는다.
- [ ] 토픽마다 근거 좌표·원문 해시·승인자·버전 이력을 보존하고 원문 정정/삭제를 반영한다.
- [ ] 여러 채널을 묶을 때 비공개 정보가 제목·요약·토픽 존재 여부로 노출되지 않게 한다.
      크로스 워크스페이스는 기존 화이트리스트와 요청자 권한을 유지한다.
- [ ] 콘솔에서 토픽별 조회·검토·승인과 원문 이동을 제공한다.

---

## B-76
### LLM 마스터 라우팅과 외부 전문봇 호출 전환

**최우선 · 운영 적용·사용 중 (오너 보고/2026-10-27, 범위별 검증 기록 대기) · 연계 B-44, B-47, B-72**

2026-10-27 오너 보고: 운영에 반영해 사용 중. 워크스페이스별 실제 적용값·호출 결과의
증거를 이 항목의 수용 조건과 대조해 기록하기 전까지 범위 전체를 완료로 바꾸지 않는다.

> **2026-10-08 오너 결정.** TYBot 프로세스 안의 `PromptSpecialist`와
> `ToolSpecialist`는 최종 구조에서 제거한다. TYBot은 마스터로서 한 번의 LLM
> 판정으로 직접 답할지 등록된 외부 전문봇을 호출할지 고른다. 사내 문서 조회·요약은
> 수정된 Hermes 런타임을 내부 RPC로 호출한다. 워크스페이스에 맞는 전문봇이 없으면
> TYBot이 현재 권한 범위의 근거로 직접 답한다.

이 결정은 B-44의 "마스터 업무 답변 금지"와 B-47의 "규칙 폴백 유지"를 대체한다.
권한·워크스페이스 배정·쓰기 승인·출처 검증은 LLM 분류가 아니므로 결정적 코드로
계속 강제한다. LLM 판정이 실패하거나 출력 계약을 어기면 정규식으로 추측하지 않고
명시적 `routing-unavailable`로 끝낸다.

### 단계적 전개

- 새 경로는 `TYBOT_MASTER_V2_WORKSPACES`의 명시적 allowlist에서만 켠다. 기본값은
  빈 목록이며 `*`를 허용하지 않는다.
- 첫 운영 대상은 `tyit` 하나다. `mgmt`, `pilot`, `invest`, `archi`, `civil`은
  allowlist에 넣기 전까지 기존 경로를 유지한다.
- 전문봇 라우트는 `specialist_route.route_mode`가 `active`인 배정만 실제 답변에 쓴다.
  `shadow`는 비교 기록만 남기고 사용자 답변을 바꾸지 않는다.
- `@TYbot`은 Slack 메시지로 `@Hermes`를 멘션하지 않는다. 같은 호스트의 Unix socket
  RPC로 호출하고, Hermes는 답변과 실제 사용한 근거 ID만 반환한다. 최종 Slack 발송과
  출처 부착은 TYBot이 맡는다.
- 직접 `@Hermes`를 부르는 Socket Mode 경로는 별도로 유지한다. 내부 RPC 요청은
  Slack에 직접 게시하지 않는다.

### 작업 분리

**2026-10-12 공유 RPC 확장: 진행중 (Codex+Claude/2026-10-12).** TYIT의 외부 RPC
답변 검증은 완료했다. 다음은 워크스페이스별 프로세스 복제 대신 공유 Hermes worker를
기본으로 추가한다. 기존 개별 worker는 유지하고 명시적으로 선택한 워크스페이스만
공유 경로로 전환한다. 요청별 ACL·도구 토큰·근거·취소 상태는 계속 분리한다.
Codex는 Python 연결/인증 선택, Claude는 Node 다중 워크스페이스/동시성/배치를 맡는다.
상세 계약: [공유 worker 작업 인계](docs/verification/2026-10-12-hermes-shared-rpc-handoff.md).

- **Codex:** TYBot의 workspace allowlist, LLM-only 판정 실패 계약, `active/shadow`
  라우팅, 전문봇 없음 시 마스터 답변, Python RPC 클라이언트와 회귀시험.
- **Claude:** `subbots/hermes` 질문 코어의 RPC worker 진입점, v3 도구 계약 호환,
  Unix socket/HMAC/health, Node 시험과 systemd 배치. Python 라우터 파일은 수정하지 않는다.

세부 인계는
[`docs/verification/2026-10-08-hermes-external-router-claude-handoff.md`](docs/verification/2026-10-08-hermes-external-router-claude-handoff.md)에 둔다.

### 완료 조건

- `tyit`에서 사내 문서 질문은 한 번의 LLM 판정 뒤 외부 Hermes RPC로 가고,
  `@TYbot`이 근거를 검증해 답한다.
- allowlist 밖 워크스페이스의 배포 전후 동작이 동일하다.
- 활성 전문봇이 없는 새 경로 워크스페이스에서는 TYBot이 권한 내 원문으로 직접 답한다.
- LLM 장애·잘못된 JSON에서 정규식 의도 분류나 임의 전문봇 선택이 실행되지 않는다.
- Hermes 실패·timeout·근거 ID 위조에서 TYBot이 전문봇 답변을 폐기하고 감사 기록을 남긴다.
- 봇 발언을 원문으로 재수집하거나 두 Slack 앱이 같은 요청에 중복 답하지 않는다.

---

## B-72
### PF·TY 공용 Hermes에서 원문 수집을 떼고 Archiver를 정본으로 삼는다

**최우선 · 운영 적용·사용 중 (오너 보고/2026-10-27, 범위별 검증 기록 대기) · 연계 B-65, B-42, B-68**

2026-10-27 오너 보고: 원문 writer의 Archiver 인수를 운영에 반영해 사용 중.
채널별 단일 writer·ACL·PF 기능 동등성의 검증 기록은 아직 이 문서에 모으지 못했다.

조사 대상: `subbots/hermes/` (2026-10-02 제공본). 당시에는 Hermes 런타임을
바꾸기 전이었으며, 2026-10-27에는 오너가 운영 적용·사용을 보고했다.
PF팀도 수정된 같은 Hermes를 계속 쓴다. 따라서 TY 전문 봇 모드만 고쳐서 PF의
질문·DM·일일/주간 요약을 끊거나, PF Git 자료를 검증 없이 새 루트에 복사하지 않는다.

> **2026-10-08 오너 결정 — PF 전용 서버와 GCP Hermes 운영을 두지 않는다.**
> PF가 쓰는 변경된 Hermes도 TYBot·Archiver가 있는 우리 서버에서 운영한다. 아래와 다른
> 과거 문서의 "PF 서버 실측", "GCP 유지", "서버 간 manifest 전달"은 이 결정 전의
> 이력이며 현재 배포 전제가 아니다. 단일 호스트라고 프로세스·서비스 계정·워크스페이스
> ACL까지 합치는 것은 아니다. `tyit`와 PF 워크스페이스는 같은 Archiver 정본 루트의
> 서로 다른 namespace를 읽고, Hermes 인스턴스별 설정·Slack 토큰·쓰기 가능 경로를
> 분리한다.

| 현재 겹치는 자리 | 확인한 경로 | 전환 뒤 책임 |
|---|---|---|
| Slack 채널 원문·수정/삭제·소급, Git 자료 writer | `src/scheduler.js`의 `ingest`/`ingestPre`, `src/ingest/**`, `scripts/run-{ingest,backfill}.js`, `slack-sync` | Archiver만 원문·첨부·좌표·revision을 쓴다. TYBot과 Hermes의 원문 writer는 각각 인수 후 중지 |
| 첨부 수집·문서 변환과 사람이 고치는 자료 | `doc-archive`, `archive-run`, `archive-inbox`, `issue-trim`; PF `documents/`에는 수작업 문서도 있음 | 원본/변환 정본은 Archiver, 실패 검토·파생 요약은 사람/TYBot/Hermes. 수작업 문서는 별도 inventory 후 읽기 계약 결정 |
| 검색·권한·실시간 Slack 읽기·근거 출처 | Hermes `src/{archive,documents,slack-live}.js`, `src/llm/tools.js`; TYBot `ArchiveStore`/`ToolBox` | TY 호출은 TYBot의 현재 ACL 도구와 EvidenceRef만 사용. PF 직접 호출은 동등한 권한 있는 Archiver reader가 준비될 때 전환. 실시간 조회는 답변 입력일 뿐 원문 저장 금지 |
| Slack 응답·DM·정기 요약·대화 감사 | Hermes `src/index.js`, `src/scheduler.js`, `src/convo-log.js`; TYBot `pilot.py`·DM 인계·감사 | PF 직접 Hermes는 질문/요약을 유지한다. TY에서는 TYBot이 진입·발송을 한 번만 맡고 Hermes는 전문 답변/요약만 한다. Hermes-사람 DM의 수집·90일 보존은 TYBot DM과 별도 계약으로 확정 |

`health`/`healthPre`의 `sync: true`는 확인 결과 **Slack 원문 writer가 아니라
`syncForRead()`의 Git pull/fetch**다. 그렇더라도 PF Git 동기화 상태와 첨부 스캔에
의존하므로 Archiver 전환 시 대체해야 한다. `ingest` 일정만 끄면 수동 CLI·스킬·
자료 저장소 Git writer·대화 로그 렌더가 남는다. 현행 `src/index.js`는 기동 시
`assertArchive()`, Slack Socket Mode, 전체 scheduler를 무조건 시작한다.

### 순서와 완료 조건

0. [ ] **우리 서버의 PF 대상 Hermes 한 인스턴스를 먼저 적용한다.** `pf-archiver`에서
   Archiver 정본만 읽고 원문 writer가 모두 막히는지, PF 질문·DM·일일/주간 요약과 ACL·출처가
   유지되는지 확인한다. 점검은 별도 PF 서버나 GCP를 전제로 하지 않고 같은 호스트 안에서
   서비스 계정·환경 파일·워크스페이스·읽기 루트를 분리해 실행한다. TY 전문봇의
   `execution_mode=tools` 경로는 별도 계약이므로 이 전환 때문에 끄지 않는다.
1. [ ] PF 현행 Q&A·DM·요약/검토의 골든 시험과 **쓰기 호출부 전수 목록**을 먼저 고정한다. cron, CLI, 스킬, Git commit/push, `convo-log`/렌더, 자료 pull timer를 각각 읽기·파생 쓰기·원문 쓰기로 분류한다.
2. [ ] 전송 방식(직접 Slack/PF vs TYBot 호출)과 원문 writer 소유권을 분리한 명시적 런타임 모드를 만든다. PF 임시 레거시 writer를 유지하더라도 TY 전문 봇과 PF 전환 후 읽기 전용 모드에서는 모든 수집 진입점이 fail-closed여야 한다. 같은 Slack 토큰의 두 Socket Mode 인스턴스와 같은 채널의 두 원문 writer를 금지한다.
3. [ ] Hermes reader를 채널 ID·좌표·수정/삭제·첨부 정본·검색 가능 상태·ACL을 포함한 Archiver 계약에 연결한다. TY는 `ToolBox`를 통한 제한된 도구 호출만, PF 직접 모드는 별도 권한 검증된 읽기 경로만 허용한다. 옛 `slack-export/`와 `documents/` 의존, 이름 기반 채널 매핑, 일일/주간 요약의 자료 범위를 실제 데이터로 대조한다.
4. [ ] PF의 수작업 문서·수정 전/삭제 기록·미지원 첨부와 Hermes-사람 DM의 보존 주체를 inventory한다. 새 Archiver가 읽을 수 없는 자료는 누락으로 보고하고 구 Git 자료는 읽기 전용 백업으로 보존한다. 봇 답변·검토 산출물을 원문으로 재수집하지 않는다.
5. [ ] PF 한 채널과 TY 한 채널에서 읽기/ACL/출처·요약 동등성 및 단일 발송을 검증한다. Archiver 소급·첨부 원본/실패 좌표·실시간 인수가 확인된 채널만 Hermes/TYBot writer를 순서대로 끈다. 미검증 채널은 기존 PF 경로를 유지하고 전환·롤백 기준을 기록한다.
6. [ ] writer-off 모드에서 예약 작업·수동 CLI·스킬 어느 경로로도 Slack 원문/첨부 다운로드, Git 원문 commit/push, 자체 소급이 실행되지 않는 회귀시험을 둔다. TY 전문 봇에는 Slack 토큰·아카이브 전체 경로를 주지 않고, 권한 없는 근거/중복 답변/두 writer 상태에서 실패하게 한다.
7. [x] TYBot의 `/채널 상태`·`/수집상태`를 Archiver 등록·참여·모드·writer 소유권·실제 ACK/최근 기록에 맞춘다. TYBot 참여는 답변 가능 여부로 따로 보여 준다. 이름 규칙 위반, TYBot writer 정지, 옛 `REALTIME_INGEST` 값만으로 Archiver 수집 실패라고 단정하지 않으며, DB/ACK를 못 읽으면 정상 대신 `확인 불가`로 표시한다. shadow/active/paused/미등록과 첨부 원본 실패를 시험한다.

완료는 **TYBot·Archiver·PF/TY Hermes가 같은 채널에서 서로 다른 원문 정본을
만들지 않고**, PF 직접 이용과 TY 전문 봇 호출이 각각 권한 있는 새 근거를 읽으며,
PF의 질문·DM·정기 요약이 회귀하지 않은 때다. 관련 계약은
[PF Hermes 수정 작업지시](docs/design/pf-hermes-archiver-integration-request.md)를 따른다.

---

## B-74
### 단일 서버 Hermes 배포·점검을 전문봇 웹 콘솔에 인계한다

**최우선 (B-72 다음) · 준비됨 (오너 결정 2026-10-08) · 연계 B-72, B-16, B-38**

웹 콘솔은 별도 프로젝트와 담당자가 관리하므로 이 저장소에서 화면을 직접 수정하지 않는다.
Hermes 적용이 끝난 다음, 담당자가 구현할 수 있는 Markdown 인계 문서를
`docs/verification/`에 작성해 전달한다. PF 전용 서버는 없고 PF Hermes도 우리 서버에서
운영되므로, 화면과 배포 러너는 "서버 선택"이 아니라 **Hermes 인스턴스·워크스페이스·
런타임 프로필 선택**을 기준으로 삼아야 한다.

### 인계 문서에 반드시 담을 계약

1. 전문봇 배포 화면에서 대상 Hermes 인스턴스, 워크스페이스, `HERMES_MODE`, domain profile,
   Archiver root, privacy manifest를 명시하고 서로 다른 인스턴스의 토큰·ACL·쓰기 경로가
   섞이지 않게 한다.
2. `pf`와 `pf-archiver` 점검 묶음을 분리한다. 운영 프로필에서 제외한 개발 fixture,
   Git 저장소, legacy `slack-export`, writer 검사는 이름과 제외 사유를 화면에 남기고
   조용히 통과시키지 않는다.
3. 배포 전 검사 진행 단계·현재 자식 검사·경과 시간·상한·CPU/RSS를 표시하고,
   timeout·signal·일반 실패를 구분한다. 실패 로그와 실행한 commit SHA를 보존한다.
4. privacy manifest 생성·갱신·신선도·workspace 일치와 Archiver reader ACL 점검을 배포
   게이트로 둔다. 게이트 실패 시 기존 Hermes 프로세스는 유지하고 새 프로세스를 올리지 않는다.
5. 적용·재시작·health·rollback을 같은 인스턴스 단위로 제공하되 TYBot 전문봇
   `execution_mode=tools`와 독립 Node Hermes를 같은 스위치로 끄지 않는다.
6. 웹 콘솔은 원문을 편집하거나 표시하지 않는다. 상태·건수·좌표·오류 코드만 보여 주고,
   시크릿·DSN·Slack 토큰·원문 경로의 내용은 API와 로그 양쪽에서 가린다.
7. manifest 첫 갱신 실패부터 경보하고, 만료로 `hermes-archiver@<instance>`가 failed가 된
   경우 manifest 복구 뒤 재기동됐는지 표시한다. CLI 템플릿은 failed 인스턴스만 자동
   복구하며, 의도적으로 stop한 인스턴스는 다시 켜지 않는다.

### 완료 조건

- [ ] 독립 웹 콘솔 담당자에게 전달할 Markdown에 API 입력/출력, 상태 전이, 버튼별 사전조건,
      실패·롤백 동작, 권한 경계, 서버 설치 순서와 smoke test가 들어 있다.
- [ ] 동일 서버의 TY용/PF용 Hermes를 잘못 선택하거나 설정을 교차 적용하는 회귀시험이 있다.
- [ ] 화면 구현 전까지는 서버 CLI·systemd 절차가 정본이며, 콘솔이 준비됐다고 간주하지 않는다.

---

## B-75
### Hermes 인스턴스 설정·시크릿을 DB와 credential로 전환한다

**높음 (B-74 연계) · 준비됨 (오너 결정 2026-10-08) · 연계 B-72, B-74, B-16**

`/etc/hermes/<instance>/hermes.env`를 장기적인 설정 원장으로 쓰지 않는다. 일반 설정은
TYBot 운영 DB에서 관리하고, Slack 토큰·모델 API 키는 평문 DB가 아닌 암호화 저장소 또는
systemd credential 참조로 전달한다. 설정 변경 화면은 별도 프로젝트인 웹 콘솔이 맡으며,
이 저장소에서는 API·스키마·런타임 계약과 콘솔 담당자 인계 문서까지만 제공한다.

### 경계

1. DB에는 `instance`, `workspace`, `domain`, 사용 여부, 예상 Slack team/bot ID처럼 비밀이
   아닌 설정을 둔다. 파일 경로와 상태 디렉터리는 서버가 안전한 규칙으로 계산한다.
2. `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `ANTHROPIC_API_KEY`는 평문 열에 저장하지 않는다.
   기존 암호화 저장소를 재사용하거나 credential 식별자만 DB에 두고, 실행 시
   `LoadCredential=` 또는 동등한 root 전용 경로로 주입한다.
3. API·감사 로그·`systemctl status`·프로세스 명령행·오류 메시지는 시크릿 원문을 반환하거나
   기록하지 않는다. 저장 후 화면에는 설정 여부와 마지막 검증 시각만 보인다.
4. 전환 중 `env`와 DB를 조용히 섞지 않는다. 설정 원본을 명시하고 DB 읽기·복호화·identity
   검증 실패 시 fail-closed 한다. 제한된 롤백 기간의 파일 fallback도 운영자가 명시적으로
   선택하고 감사 기록을 남길 때만 허용한다.
5. 한 호스트의 여러 Hermes 인스턴스가 서로의 workspace·manifest·state·credential을 읽지
   못해야 한다. 같은 Slack bot identity의 중복 기동도 기존 런타임 락으로 계속 차단한다.
6. DB 스키마 변경은 격리 DB 검증과 새 schema verification artifact 설치를 거친다.
7. 웹 콘솔 화면은 이 저장소에서 수정하지 않는다. 필드, 마스킹, 검증, 감사, 롤백, 재시작
   흐름을 Markdown 인계 문서로 작성해 콘솔 담당자에게 전달한다.

### 완료 조건

- [ ] 비시크릿 인스턴스 설정의 DB 스키마·읽기/쓰기 API·권한·감사 시험이 있다.
- [ ] 세 시크릿이 암호화 저장 또는 credential 참조로만 보존되고 평문 회귀시험을 통과한다.
- [ ] 생성·교체·폐기·키 유실·복호화 실패·재부팅·롤백이 fail-closed로 시험된다.
- [ ] 두 인스턴스 교차 오염과 같은 토큰 중복 기동이 회귀시험으로 차단된다.
- [ ] 외부 웹 콘솔 담당자용 구현·배포·복구 인계 문서가 작성된다.
- [ ] 운영 전환 뒤 `/etc/hermes/<instance>/hermes.env`의 시크릿 사본을 안전하게 폐기한다.

---

## B-73
### 첨부 변환에서 표 구조를 Markdown 표로 보존한다

**최우선 (B-74 다음) · 준비됨 · 연계 B-72, B-41**

실측(2026-10-06): PDF 표가 변환 성공·정본 발행·색인까지 완료됐지만 행과 셀이
한 줄로 붙었다. `매 출 액25,184...13,810`처럼 저장되면 검색은 파일을 찾아도
열과 연도를 안정적으로 대응시키지 못하고, Hermes 답변과 요약 검토의 원문 인용도
실패한다. MD가 표를 지원하므로 표로 판정된 영역은 Markdown 표로 보존한다.

### 구현 원칙

1. PDF·Excel 등 원본에서 표로 판정된 영역은 헤더·행·열 순서를 유지한 Markdown
   pipe table로 만든다. 숫자·부호·단위·연도 표기는 원문 그대로 두고 추론·환산하지
   않는다.
2. 병합 셀, 다단 헤더, 페이지 반복 헤더, 빈 셀의 규칙을 하나로 정하고 셀 좌표를
   잃지 않는다. 표 밖의 본문과 각주도 순서를 보존한다.
3. 표 구조를 확정할 수 없으면 그럴듯한 열을 만들어 내지 않는다. 선형 원문을 함께
   보존하고 `partial`과 구체적인 사유를 남겨 사람이 원본을 확인할 수 있게 한다.
4. 원본·기존 정본은 수정하지 않는다. 개선된 변환기는 새 revision을 만들고 reader가
   최신 유효 revision 하나를 선택하게 한다.
5. 변환 성공은 파일 생성으로 판정하지 않는다. 셀 값 보존, 표 구조, 정본 reader,
   검색 색인, Hermes `read_document`, 요약 후보 원문 대조까지 한 흐름으로 시험한다.

### 완료 조건

- [ ] 실측 PDF `00. 22~26년 매출손익 추이_부사장님 공유.pdf` fixture에서 연도별
      `매출액`, `매출총이익`, `영업이익`, `세전이익` 행과 `26년(e)` 열이 Markdown
      표로 분리되고 `13,810`, `1,305`, `329`, `△815`가 올바른 셀에 남는다.
- [ ] 다중 페이지·반복 헤더·병합 셀·빈 셀·음수 기호·괄호 비율 fixture를 두고
      행/열 이동, 숫자 유실, 임의 보정이 없음을 검증한다.
- [ ] 표 판정 실패는 한 줄짜리 `succeeded`로 조용히 통과하지 않고 `partial` 또는
      구조 보존 경고로 기록되며 원본 좌표와 재처리 가능 상태가 남는다.
- [ ] 정본 MD 재색인 뒤 TYBot/Hermes가 문서명으로 표 전체를 읽고, 연도와 지표를
      함께 묻는 질문에 해당 셀을 근거로 답한다.
- [ ] 요약 검토가 표의 정확한 원문 구간을 인용해 후보를 만들며 공백 정규화 때문에
      후보가 전부 탈락하지 않는다.
- [ ] 기존 한 줄 변환본을 원본에서 멱등 재처리하는 dry-run/apply 절차와 영향 건수
      보고서를 제공한다.

---

## B-45
### 운영 경고 복구·변환 재처리·스레드 진행 안내

**핵심 구현 완료 (Claude·Codex/2026-09-15). 운영 변경·실측은 미실행.**

진행·검증: [B-45 구현 인계](docs/verification/2026-09-14-b45-implementation-handoff.md).
**다음 작업**: [Codex 인계](docs/verification/2026-09-14-b45-next-handoff-for-codex.md)
(partial coverage → 색인 연계 → 콘솔 재처리 버튼 → 알림 순, 모두 구현 완료).

후속 구현: 자동 Canvas·스레드 진행 안내, 변환 오류 코드 통합, 선택 활성화 worker/spool,
콘솔 첨부 상태 표시. worker 운영 준비는 [별도 절차](docs/deploy/conversion-worker.md) 참조.
DB 재처리 큐(claim/lease/backoff/circuit breaker)는 구현했다(Claude/2026-09-14).
부분 성공 coverage·색인 연계·관리자 재처리 버튼·채널 단위 알림을 구현했다. Codex 검증에서
알림 실행기가 채널 관리자 저장소를 전달하지 않아 검토자에게만 발송되던 배선을 보완했다.
서버 백필은 실행했으나 성공 0건이었다(원본 없음 3건·변환 실패 2건). 재처리할 수
없는 원본 없음·채널 미확인 항목을 백필 큐에서 제외하고 결과 코드를 정확히 표시하도록
보완했다. 실제 알림 전송, Node/V8 격리, v1 이전 및 무제한 변환 성능은 운영 검증 전이다.

상세 구현 계획: [운영 경고 복구와 답변 진행 안내](docs/design/operational-warning-recovery-and-answer-progress.md)

- [ ] specialist_call 스키마 복구·실제 앱 계정 검증·배포 fail-fast
- [ ] 단계별 지연 측정·같은 스레드 진행 안내·완료/실패 경합 처리
- [ ] Node/V8 서비스 제한 재현·변환 worker 격리
- [x] 첨부 단계별 상태·재처리 큐·부분 누락·색인 연계·기존 콘솔 확장
- [ ] v1 원문 보존 이전·과거 참조 호환·경고 집계

## B-46
### 채널 파일 목록·Canvas 첨부·링크를 근거로 삼는다

**우선 긴급 · 진행중 (Codex/2026-10-15: Archiver 파일 목록 누락 진단·복구) · 의존 B-45**

2026-10-16 정기 점검 착수 (Codex): 전체 Archiver 읽기 전용 진단을 별도 서비스·
타이머로 실행한다. 중복 실행·시간 초과를 제어하고 최근 실행과 최근 정상 완료를
구분해 아카이브 밖에 저장한다. 자동 다운로드·복구·멤버십 변경은 하지 않는다.
Claude는 B-02 웹콘솔 인계 문서를 별도로 담당한다.

2026-10-16 정기 점검 구현 (Codex, 서버 검증 대기): `file_audit_job`과
`tybot-file-audit.service/.timer`를 추가했다. 기본 1일 1회·1시간 상한이며 설치만으로
활성화하지 않는다. 상태는 `/var/lib/tybot/file-audit/status.json`에 원자 저장하고,
최근 실행 실패가 마지막 전체 완료를 덮지 않는다. 전체 완료와 누락 0건은 별개다.
수집기는 계속 실행하며 서비스의 아카이브 쓰기 권한은 열지 않는다.
전체 4,720 passed · 72 skipped 후 임시 결과 정리 실패의 종료 코드를 추가 보완했고,
배포·진단 포함 104건 재시험과 Ruff 통과. 결과 계약·활성화·freshness·권한 주의는
`docs/deploy/channel-file-sync.md`의 정기 누락 점검 절을 참조한다.
서버의 실제 Slack 전체 회차·소요 시간·unit 권한·타이머 활성화는 확인 전이다.
WC-20 계약 대조에서 정기 상태 경로·필드 대응·36시간 freshness를 통일하고,
전체 대상/시도/완료/미확인 범위와 목록 완료·메타데이터 건수를 보존했다.
전체 범위 미확인·채널 조회 실패는 null로 남긴다. 진단→요약 통합 포함 108건 통과.
MGMT 의사록 10건은 사용자 제공 서버 출력에서 복구·변환·색인 완료를 확인했고,
실제 봇 검색 답변과 수집 중단 구간의 소급 보완은 아직 확인 전이다.

2026-10-15 mgmt 이사회 채널에서 Slack 파일 목록에는 의사록 10개가 있으나
확인한 staging 경로에는 기록이 없었다. 대표 파일의 공유 메시지·스레드도
조회되지 않았다. 기존 메시지 소급만 재실행해 복구된다고 보장하지 않는다.
먼저 Archiver 토큰·현재 멤버십·DB 수집 정책을 확인하는 읽기 전용 미리보기를
구현한다. 이후 파일 기반 출처·보관 확인 계약을 연결해 누락을 복구한다.
메타데이터 존재를 변환·보관 완료로 세지 않으며, 채널 파일 수를 폴더 파일 수로
표시하지 않는다. 원문 메시지나 Slack timestamp를 만들어 넣지 않는다.

2026-10-15 파일 ID 명시형 복구 경로 구현 (Codex, 서버 검증 대기):
`recover_archiver_files.py`는 기본 미리보기이며, `--apply --by`에서만
Archiver 실행 락을 잡고 파일 기반 출처로 별도 정본을 만든다. 기존 정본·원본·
레거시 staging·원문 ID 참조가 있으면 자동 재다운로드하지 않는다.
원본 해시·현재 공유 권한을 확인하고, 파일 단위 영수증으로 장애 재개를 지원한다.
메시지 ACK와 원문은 변경하지 않는다. 색인은 권한을 확대하지 않고 기존 TYBot
자격증명의 `--index-only`로 분리한다. 자동 주기 수집 및 정확한 폴더 개수 질의는
아직 구현하지 않았다.

2026-10-15 병렬 후속 작업 (Codex, 구현·시험 진행중): 파일 복구 영수증이 있는
보관 원본을 `--reconvert`로 지정 재변환하고, 초기 staging·기존 정본을 덮지 않는
변환 이력과 영수증 포인터를 사용한다. PII를 다시 검사하고 unknown/partial을
성공으로 올리지 않는다. `audit_archiver_files.py --all-workspaces`는 Master
목록 대신 등록된 Archiver와 실제 참여·DB 수집 허용 채널의 교집합을 조회한다.
진단 결과는 파일별 레거시 기록까지 대조하며 다운로드·자동 등록·복구는 하지 않는다.
Claude 담당: PDF 페이지별 OCR·coverage·PDF 변환기 판. Codex 담당: 복구·재변환
연결과 전체 진단. 2026-10-16 Claude 인계 후 형식별 큐 판정과 새 대상 판의 큐 키,
OCR 실패 시 짧은 텍스트를 읽음으로 세지 않는 통합 보완을 했다. 관련 109건 통과.
실제 서버 대표 파일의 OCR·색인 검증은 아직 필요하다.

2026-10-16 통합 검토 완료: 전체 4,689 passed · 72 skipped, Ruff 통과.
운영 문서 명령 및 RPC 예산 시험의 난수 키 비결정성도 보완했다.
서버 반영 전 대표 PDF 재변환·새 revision 색인·수집기 재기동 상태를 검증한다.

> **오너 지시(2026-09-14):** 채널 폴더의 파일 목록을 읽을 수 있어야 한다.
> 우선순위를 긴급으로 올린다.

사용자 질문에서 드러났다 — "그럼 채널에 있는 폴더는?". 봇은 답하지 못했고,
코드를 확인해 보니 **셋 다 안 읽고 있었다.**

### 실측 (2026-09-14)

| 자료 | 읽나 | 근거 |
|---|---|---|
| 채널 파일 목록(파일 탭) | **아니오** | `files.list` 호출이 코드 전체에 0건 |
| Canvas 안에 걸린 **첨부 파일** | **아니오** | `canvas.py` 의 `download_bytes` 는 **캔버스 본문만** 받는다. 안에 걸린 파일은 받지도 변환하지도 않는다 |
| Canvas 안의 **링크** | **반만** | markdown 이면 URL 이 글자로 남고, **HTML 이면 URL 이 통째로 사라진다** |

마지막 줄이 특히 나쁘다. `_TextExtractor.handle_starttag()` 가 `<a href>` 의
속성을 버려서, `<a href="...">기성금 정산표</a>` 가 `기성금 정산표` 로만 남는다.
**라벨은 남고 대상은 사라진다** — 검색에는 걸리는데 열 수가 없다.

### 왜 고쳐야 하나

지금 답변이 「자료가 없다」 로 나가는 경우 중 일부가 **사실은 「우리가 안 본다」**
다. 둘은 사람이 할 일이 완전히 다르다. 특히:

- 봇을 **초대하기 전**에 올라온 파일은 아예 모른다. 채널 파일 탭에는 보이는데
  봇은 없다고 답한다.
- Canvas 에 정리해 둔 표·정산서가 근거에 안 들어간다. Canvas 본문에 파일
  **이름**은 남으므로 검색은 걸리고 **내용은 없다** — 가장 헷갈리는 모양이다.

### 할 일

1. **채널 파일 목록** — `files.list`(스코프 `files:read` 는 이미 있다)로 채널의
   파일을 조회하고, 수집 규칙에 맞는 채널의 **미수집 파일**을 staging 으로 넣는다.
   - 봇 초대 전 파일이 여기서 들어온다. 한 번에 수백 건일 수 있으므로 **기본은
     판정만**, 적용은 명시 실행. 기존 `stage_files` 경로와 중복 방지 키를 공유한다.
   - 페이지네이션과 rate limit 을 지킨다. 전체 워크스페이스 스캔은 하지 않는다.
2. **Canvas 첨부** — 캔버스 본문에서 Slack 파일 참조(`F...`)를 뽑아 같은 격리·
   변환·PII 검사 경로로 넣는다. **캔버스 본문 파싱으로 추측하지 않는다** —
   파일 ID 가 확실히 잡히는 형태만 받고, 나머지는 「미확인 첨부」 로 남긴다.
3. **Canvas 링크** — HTML 경로에서 `<a href>` 의 대상을 **버리지 않는다.**
   원문 줄에 `라벨 <URL>` 형태로 남긴다. 외부 URL 의 **내용을 가져오지는 않는다**
   (봇이 인바운드로 나가지 않는다는 규칙과 별개로, 사내 링크의 인증 문제가 크다).
   링크는 **출처 표시와 사람 확인용**이다.

### 하지 않을 것

- 외부 URL 본문 크롤링. 링크는 남기되 따라가지 않는다.
- 파일 목록을 답변에 그대로 나열하는 기능. 그건 Slack 파일 탭이 더 잘한다.
  우리는 **내용을 근거로 쓰는 것**이 목적이다.
- 승인 없이 대량 백필. 첨부 변환은 비용과 시간이 든다.

### 완료 조건

- [x] 봇 초대 전에 올라온 파일이 `files.list` 경로로 들어가고 즉시 재색인된다
- [x] Canvas 첨부가 기존 문서 변환 경로를 지나 답변 근거 원문에 들어간다
- [x] HTML Canvas 의 링크 대상이 원문에 남는다 — 회귀 테스트
- [x] 같은 파일이 메시지 첨부와 파일 목록 양쪽에서 들어와도 **한 번만** 수집된다
- [x] 대량 백필이 기본 동작이 아니다(판정 → 명시 실행)
- [x] PII 검사·권한 필터가 기존 경로와 **같은 함수**를 지난다

코드 검증은 완료했지만 실제 Slack `files.list` 응답과 대량 채널의 rate limit은 서버
운영 검증 전이다. Canvas 첨부는 `files.info`에서 현재 채널 공유가 명시된 파일만
허용하며, 공유 정보를 확인할 수 없으면 수집하지 않는다.

2026-09-15 후속으로 `scripts/backfill_channel_history.py`를 추가했다. 봇이 현재 참여한
수집 대상 채널에 한해 초대 이전 메시지와 스레드 답글을 페이지 끝까지 읽고, 현재 Canvas와
채널 파일 탭을 함께 동기화한다. 채널별 체크포인트와 실패 스레드 재시도 목록을
`STATE_DIR/history-backfill.json`에 남기며 기본 실행은 조회 전용이다. Slack이 제공하지
않는 Canvas 과거 수정 이력은 복원 범위가 아니다.

### 운영 명령

채널 파일 탭 백필은 기본이 조회 전용이다. 채널 없는 `files.list`는 호출하지 않는다.

```bash
sudo -u tybot /opt/tybot/.venv/bin/python \
  /opt/tybot/scripts/sync_channel_files.py --workspace tyit

# 조회 결과를 확인한 뒤 명시적으로 적용
sudo -u tybot /opt/tybot/.venv/bin/python \
  /opt/tybot/scripts/sync_channel_files.py --workspace tyit --apply
```

**주의** — 원칙 5(PII 아카이브 금지)와 원칙 3(권한)이 그대로 적용된다.
파일 목록으로 들어온 파일도 같은 검사를 지나야 한다. 새 입구를 만들면서 검사를
새로 짜면 그 입구만 헐거워진다.

---

## B-48
### XLSB 문서 변환 지원

**우선 높음 · 진단 완료·착수 대기 (2026-09-15) · 의존 B-41**

운영 백필에서 `.xlsb` 2건이 `unsupported`였고 강제 재처리도
`conversion_failed`로 끝났다. 현재 변환 가능 목록과 Hermes XLSX 변환기는 XLSB를
지원하지 않는다.

- 원본을 외부 서비스로 보내지 않는 서버 내부 변환 경로를 선정한다
- 수식·표·다중 시트 보존 수준과 PII 검사를 XLSX와 같은 fixture로 검증한다
- 지원 전에는 반복 재처리하지 않고 `unsupported`로 명확히 표시한다
- 임시 운영 방법은 사용자가 `.xlsx`로 변환해 다시 올리는 것이다

---

## B-49
### PII 오탐 개선·AI 제목·Canvas 산출물 렌더링

**우선 높음 · 코드 QA 완료·운영 검증 대기 (Claude+Codex/2026-09-15) · 의존 B-41, B-44, B-46**

`등기부등본`이라는 단어 하나만 있는 비민감 일정 이미지가 파일 전체 차단되고,
생성 Canvas 제목은 모두 `TYBot 정식 답변`이라 구별되지 않는다. 또한 “Canvas에
캘린더로 작성” 요청을 Hermes가 실행 요청으로 받아 역할 밖이라고 거절한다.

보안 기능을 끄지 않고 직접 식별자·실제 고위험 문서와 일반 용어 언급을 분리한다.
마스터는 문맥으로 Canvas·실제 캘린더·기존 문서 편집과 적절한 표 형태를 구분하고,
요청을 근거 조사와 표시 산출물로 나눈다. Hermes가 작성한 근거 답변을 TYBot이
AI 제목·Disclaimer·표를 갖춘 새 Canvas로 전달한다. 날짜·기간·금액·비율은 결정적
답변 하네스가 원문 정밀도와 값을 보존하며 형식을 통일한다. Hermes 소스는 수정하지 않는다.

상세 설계와 테스트 기준:
[PII 가드레일 오탐 개선과 TYBot Canvas 산출물](docs/design/pii-guardrail-and-canvas-artifacts.md)

구현 기록: [2026-09-15 B-49 구현](docs/verification/2026-09-15-b49-implementation.md)

Codex QA 및 남은 항목:
[2026-09-15 B-49 Codex QA](docs/verification/2026-09-15-b49-codex-qa.md)

남은 구현은 `HarnessCell.source_id`를 실제 `EvidenceRef`와 연결하는 구조화 출력 계약이다.
현재 숫자·날짜 역검증은 동작하지만 셀별 근거 좌표 검증은 운영 완료로 보지 않는다.

### 구현된 것 (2026-09-15)

2026-10-19 후속: **구현 완료·운영 검증 대기 (Codex/2026-10-19)**. PF Hermes v3
어댑터가 `display_hint`를 전달하지 않아 표 형식 안내가 소실되던 경로를 보완했다.
비교·순위·현황처럼 같은 필드가 반복되는 답변은 auto/report에서도 표를 우선하고,
단일 설명과 사용자의 명시적 다른 형식 요청은 유지한다. RPC 스키마·근거·ACL·
Canvas 공유 범위와 Hermes 소스는 변경하지 않았다.
서명된 RPC 요청의 다섯 layout 안내 전달·표 응답의 Canvas Markdown 보존·기존
무힌트 요청 호환성을 검증했다. 전체 4,804 passed · 72 skipped · 7 warnings
(Windows 가드 출력 디코딩), Ruff 통과. TYBot 배포·재시작 후 비교/순위 질문을
새 메시지로 실행해 실제 PF 모델의 표 사용·수치·출처와 Canvas 표시를 확인한다.
Hermes worker 재시작은 이 변경의 필수 절차가 아니다. 실제 모델 호출은 미검증이다.

| 축 | 자리 |
|---|---|
| A. 증거 기반 PII 판정 | `src/tybot/pii_screen.py` · `archive/writer.screen` 은 직접 식별자만 |
| B. 산출물 판정 | `intent.py` planner JSON + `master_planner.artifact_for()` |
| C. 전문 봇 요청 분리 | `MasterTask.research_question` · `specialist_router.display_hint_for()` |
| D. Canvas 생성 | `canvas_answer.create(title=, provenance=)` · `canvas_harness.py` |
| E. 추적 | `QARecord` 에 `delivery_mode`·`harness_result` 등 비민감 값만 |

### 남은 것 — 운영 확인

- [ ] 실제 Slack 에서 일반 용어 포함 이미지 통과 / 실제 PII fixture 차단
- [ ] 채널 Canvas 공유 범위와 동적 제목 Canvas 재수집 금지
- [ ] 이미 만들어진 `TYBot 정식 답변` Canvas 가 계속 제외되는지

**주의** — `create_calendar_events`·`edit_existing_canvas` 는 **판정만 되고 실행되지
않는다.** 지원 목록(`master_planner.SUPPORTED_OPERATIONS`)에 넣기 전에는 사람에게
지원하지 않는다고 답한다. 실행한 척하지 않는 것이 이 구조의 요점이다.

---

## B-51
### 보관·삭제된 채널을 근거에서 뺀다

**우선 높음 · 구현 완료·운영 검증 대기 (Claude/2026-09-16) · 의존 B-37**

> **오너 보고(2026-09-16):** "삭제된 채널에서의 문서도 출처로 가져오고 그걸 요약
> 내용에 집어넣고 있어."

### 진단

Slack 채널을 보관하거나 지워도 우리 아카이브에는 원문이 그대로 남는다. 그게
설계대로다(원칙 1 — 원문은 지우지 않는다). 그런데 **답변·요약 경로가 그 원문을
지금도 살아 있는 자료처럼 썼다.**

사람 입장에서는 없앤 채널의 이야기가 오늘 답에 섞여 나오고, 출처를 눌러도 채널이
없어 확인할 수 없다. 「자료가 틀렸다」 보다 나쁘다 — **확인할 방법이 없는 자료**가
답에 들어간다.

### 무엇을 했나

- 새 모듈 `src/tybot/channel_lifecycle.py` — 보관·삭제 기록(`STATE_DIR/retired-channels.json`)
- 기록은 **두 곳에서** 온다: Slack 이벤트(즉시) + 기동 시 대조(`retired_sweep`)
- 근거 제외는 두 자리에서: `ArchiveStore.visible_docs()`(답변·검색),
  `summary_review.channel_source()`(요약 후보)
- 콘솔 환경설정 `보관·삭제된 채널도 근거로 사용`(`INCLUDE_RETIRED_CHANNELS`)
- 켜면 출처에 `(보관 채널)`·`(삭제 채널)` 이 붙는다 — **조용히 섞지 않는다**

### 기본값의 방향

| 판정 | 기본값 | 왜 |
|---|---|---|
| 보관·삭제 채널을 근거로 쓸까 | **아니오** | 확인할 수 없는 자료는 안 넣는다(원칙 3) |
| 기록을 못 읽으면 | **아무것도 빼지 않는다** | 막는 쪽이면 디스크 오류 하나로 멀쩡한 자료가 사라진다 |
| 비공개 채널이 목록에서 사라지면 | **삭제로 적지 않는다** | 지워진 것과 봇이 나간 것을 구별할 수 없다 |
| 같은 이름의 새 채널 | **그대로 근거** | 신원은 ID 다. 이름은 바뀌고 재사용된다 |

### 남은 것 — 운영 확인

- [ ] 실제로 채널을 보관했을 때 그 채널 자료가 답변·요약에서 빠지는지
- [ ] 보관 해제하면 다시 들어오는지
- [ ] 봇을 껐다 켜면 그 사이 보관된 채널을 대조가 잡는지
- [ ] Slack 앱에 새 이벤트 6개를 다시 설치해야 반영된다
      (`channel_archive`·`unarchive`·`deleted`, `group_*`)

구현 기록: [2026-09-16 B-51 구현](docs/verification/2026-09-16-b51-implementation.md)

---

## B-50
### 요약 검토 Canvas + DM 승인 혼합형

**우선 높음 · 코드 QA 완료·운영 검증 대기 (Claude+Codex/2026-09-16) · 의존 B-37, B-49**

파일 변환 원문을 검토자 DM에 직접 노출하지 않는다. 검토자는 요약 후보만 받고,
숫자·금액·비율·날짜 후보를 먼저 확인한다. 긴 요약은 채널·날짜별 Canvas 하나에
표로 정리하고 DM은 Canvas 링크와 `맞다`·`틀렸다`·`나중에` 버튼을 제공한다.

- [x] `summary_review_artifact`·`_candidate`·`_delivery` 에 Canvas ID·상태·일자 저장
- [x] 여러 검토자가 같은 Canvas를 읽되 결정 권한은 **그 회차의 발송 기록**으로 검증
      (날짜 단위 이력이 아니다 — 그건 다른 회차의 권한이다)
- [x] 타이머 재실행·일부 수신자 실패에도 Canvas를 중복 생성하지 않음
- [x] Canvas 첫 블록에 AI 작성 고지, 당일 채팅·변환 첨부 핵심 요약,
      숫자 확인표, 근거 좌표와 채널 원문 링크 표시
- [x] 미응답 후보는 다음 검토일에 `expired`로 폐기하고 승인 요약에 넣지 않음
- [x] `틀렸다` 선택 시 정정사항과 오류 유형을 필수로 받음
- [ ] **검토자 해제 시 과거 Canvas 접근권한 회수와 보존기간** — 별도 정리 작업.
      지금은 검토자 변경이 다음 회차부터 적용된다
- [x] 승인 요약을 답변 검색의 길잡이로 연결하고 원문을 재확인하는 경로 — B-56
- [x] TYBot 생성 Canvas가 아카이브에 재수집되지 않는지 회귀 테스트

구현 기록: [2026-09-16 B-50 구현](docs/verification/2026-09-16-b50-implementation.md)

**주의** — `ambiguous` 회차는 **자동으로 다시 만들지 않는다.** Slack 이 이미 Canvas 를
만들었을 수 있어서다. 복구 절차는 위 구현 기록 §8 에 있다.

상세 구현 계약: [요약 검토 Canvas + DM 승인 설계](docs/design/summary-review-canvas.md)

Claude 구현 인계: [2026-09-16 B-50 구현 인계](docs/verification/2026-09-16-summary-review-canvas-handoff.md)

---

## B-52
### Clio 발표문·장문 보고서 전문 봇 연계

**우선 중 · 대기 (Clio 소스·계약 수령 후 착수) · 의존 B-44, B-49, B-53**

일반 TYBot/Hermes 답변은 본문 3,000자 이내의 압축 요약을 기본으로 한다. 사용자가
그보다 긴 정식 보고서, 상세 보고서 또는 다장 문서를 명시적으로 요청한 경우에는
Hermes 출력을 늘리지 않고 보고서 작성 전문 봇 `clio`로 라우팅한다.

- Clio 소스·계약·배포물을 현재 받을 수 없으므로 구현·등록·호출하지 않는다.
- 가짜 Clio 어댑터, 마스터 대필, Hermes 장문 폴백으로 완료 처리하지 않는다.
- 도입 시 마스터의 LLM 의도 분류가 `compact_summary`와 `long_form_report`를 구분한다.
- 분량 숫자만으로 기계적으로 라우팅하지 않는다. 질문의 목적과 산출물 형식을
  마스터가 판단한다.
- 업로드 PPT 기반 발표 스크립트는 `Hermes 근거 수집 -> Clio 작성`의 고정 pipeline으로
  처리한다. 봇끼리 자유롭게 대화하거나 서로를 직접 호출하지 않는다.
- Clio도 현재 채널/DM 권한 범위와 EvidenceRef만 사용하고, 출처는 마스터가 붙인다.
- 장문 결과는 Slack 메시지가 아니라 Canvas로 전달하며 TYBot 생성 문서 표식을 유지한다.
- Clio가 등록되기 전에는 장문 요청도 3,000자 이내 핵심 요약으로 답하고, 임의로
  Hermes 계약 상한을 늘리지 않는다.

상세 계약: [전문 봇 확장: Clio·공식정보 조사·법령 준수 분석](docs/design/specialist-expansion-clio-research-legal.md)

완료 조건:

- [ ] Clio 계약·capability·버전이 전문 봇 레지스트리에 승인된다
- [ ] PPT·첨부 원문은 Hermes가 현재 요청자 권한으로 다시 읽고 EvidenceRef를 확정한다
- [ ] Clio에는 승인된 근거와 산출물 지시만 전달되고 독자 검색 권한이 없다
- [ ] 발표문·보고서의 사실 문장이 전달된 EvidenceRef에서 검증된다
- [ ] 장문 보고서 의도만 Clio 후보가 되고 일반 요약은 Hermes를 유지한다
- [ ] Clio 장애 시 Hermes가 장문을 대신 쓰지 않고 명확한 상태로 종료한다
- [ ] 권한·출처·Canvas 재수집 금지 회귀 테스트가 통과한다

---

## B-53
### 외부 개발 전문 봇 공통 계약 v2·근거·도구 권한

**우선 높음 · 설계 완료·구현 대기 (2026-09-17) · 의존 B-38, B-44**

다른 개발자가 별도 저장소에서 전문 봇을 만들 수 있는 기반은 있으나, capability와
어댑터 키가 코드 allowlist에 고정되어 있고 외부 웹·법령 근거와 전문 봇별 도구 권한이
없다. 프롬프트 계약을 가져오는 것만으로는 Clio, 최신정보 조사, 법령 분석을 안전하게
연결할 수 없다.

상세 계약: [전문 봇 확장: Clio·공식정보 조사·법령 준수 분석](docs/design/specialist-expansion-clio-research-legal.md)

구현 범위:

- [ ] `tybot-specialist/v2` manifest와 capability/source/tool/output 열거형
- [ ] 전문 봇 key 하드코딩을 관리자 승인 레지스트리로 대체
- [ ] Archive·SlackLive·Web·Law EvidenceRef와 공통 출처 렌더러
- [ ] 전문 봇별 최소 tool scope와 외부 domain egress 제한
- [ ] `Hermes -> Clio`처럼 승인된 정적 pipeline 실행기
- [ ] 실제 모델 호출을 포함한 계약·근거 충실도 평가와 활성화 게이트
- [ ] 버전·manifest hash·workspace 승인·즉시 중지·롤백 감사 기록

완료 조건:

- [ ] 새 전문 봇 key를 TYBot 코드에 추가하지 않고 등록·승인할 수 있다
- [ ] 미승인 capability·근거 종류·도구·도메인은 호출 전에 거부된다
- [ ] 전문 봇은 Slack 토큰·DB·아카이브 자격 없이 동작한다
- [ ] 전문 봇이 반환한 모든 `used_evidence_ids`가 요청 근거 집합에 포함된다
- [ ] 장애 시 같은 capability 후보만 전환하고 마스터가 업무 답변을 대신하지 않는다

---

## B-54
### 최신 공식정보 조사 전문 봇

**우선 중 · 설계 완료·공식 웹 조회 도구 구현 대기 · 의존 B-53**

"Slack 평가판 종료 후 사라지는 기능"처럼 시점에 따라 바뀌는 외부 사실은 Hermes의
사내 문서나 모델 기억으로 답해서는 안 된다. 승인된 공식 도메인만 조회하는 공통 도구와
`external_product_research` 전문 봇을 추가한다.

- [ ] 공식 도메인 allowlist, redirect·SSRF 방어, 본문 크기·시간 상한
- [ ] WebEvidenceRef에 URL·발행자·게시/수정일·조회일·본문 hash 기록
- [ ] 사내 프로젝트명·사람·계약정보를 외부 검색어에서 제거
- [ ] 최신성 만료와 상충하는 공식 페이지 처리
- [ ] 3,000자 이하는 스레드, 비교표·장문은 Canvas로 전달
- [ ] 공식 자료가 없을 때 일반 웹이나 모델 기억으로 보충하지 않는 평가

완료 조건:

- [ ] 제품 기능·가격·라이선스 답변에 공식 출처와 조회 기준일이 표시된다
- [ ] 사용자에게 표시된 출처가 실제 사용한 WebEvidenceRef와 일치한다
- [ ] 허용하지 않은 도메인 및 PII 포함 외부 요청이 차단된다

---

## B-55
### 공종별 법령·준수사항 전문 봇

**우선 높음 · 설계 완료·법령 조회 도구 구현 대기 · 의존 B-39, B-53**

B-39의 외부 MCP 조사는 공식 법령을 읽는 도구 계층으로 한정한다. 그 위에
`regulatory_compliance` 전문 봇을 두어 사내 현장 사실과 공식 법령·고시를 분리해서
조회한 뒤 적용 후보와 준수 체크리스트를 작성한다.

- [ ] 공종·지역·발주 유형·공사 단계가 빠지면 확인 질문
- [ ] LawEvidenceRef에 법령명·조문·공포/시행일·관할·공식 URL·조회일 기록
- [ ] 현장 사실은 Hermes, 법령 사실은 공식 법령 도구로 분리
- [ ] 적용 후보·추가 사실·신고/교육/검사·담당자 확인 항목을 구분한 출력
- [ ] 개정 전 법령, 상충 조문, 적용 제외 조건을 포함한 회귀 평가
- [ ] 법무·안전 검토 없이 적법·위법·준수 완료를 단정하지 않는 계약

완료 조건:

- [ ] 외부 법령 조회에 사내 원문이나 PII가 전송되지 않는다
- [ ] 모든 법령 주장에 공식 LawEvidenceRef와 시행 기준일이 있다
- [ ] 고위험 판단은 사람 검토 대상으로 명확히 표시된다

---

## B-62
### 검토자 지정을 기다리느라 요약 생성이 멈춰 있다

**우선 높음 · 구현 완료·운영 검증 대기 (Claude/2026-09-18) · 의존 B-58, B-59**

설계: [`docs/design/summary-review.md`](docs/design/summary-review.md) §검토자 지정을 기다리지 않는다

2026-09-18 실측: `tyit` 79채널 · `mgmt` 68채널인데 검토자 지정은 채널마다 업무
협의가 필요하다. 그동안 후보 생성까지 멈춰 있었다 — `_channels()` 가 채널 목록을
`channel_reviewer WHERE enabled` 에서만 가져오기 때문이다. 정작 `run()` 안에서는
생성이 검토자 확인보다 먼저 끝난다. **막고 있던 것은 목록 하나였다.**

- [x] `--generate-only` — 아카이브에 원문이 있는 모든 채널을 돌아 후보만 만든다
- [x] `run(generate_only=True)` 는 검토자 조회 **전에** 멈춘다.
      「검토자 없음」 으로 기록하면 사실이 아니다 — 보내는 회차가 아니었다
- [x] 소급과 함께 쓸 때는 `--target` 으로 채널을 명시하게 한다(비용 상한)
- [x] `channel_id` 가 없는 문서는 목록에 넣지 않는다(B-61)
- [x] **콘솔 버튼** — 수집 > 채널 관리 > 요약 검토 DM 에 「검토자 없이 후보만 만들기」와
      「검토자 없이 소급해서 후보만 만들기」. 서버 명령을 전제로 두지 않는다
      (CLAUDE.md §운영 기능은 콘솔에 둔다, 2026-09-18 오너 결정)
- [x] 보내는 회차의 검토자 요구는 그대로다 — 생성만 열었다
- [ ] 운영: 검토자 미지정 채널에 대해 돌려 보고, 지정 후 DM 이 그대로 나가는지 확인

관련 권고 — 전 채널 협의는 비현실적이다. 콘솔 채널 화면이 **답변이 많은데 담당자가
없는 채널**을 맨 위로 올린다. 그 순서로 상위 10~20개만 먼저 붙인다.

---

## B-63
### Hermes 소스 분석과 TYBot Archive Specialist 개선

**우선 높음 · PF skill 계약 분석 완료·통합 importer/fixture 대기 (Codex/2026-09-22) · 의존 B-44, B-53**

> 2026-09-23 PF·IT 협의로 아래의 GCP 유지/수집 선행 실행 순서는
> [B-65](#b-65)의 TYBot → PF 원본 Hermes 호출 선행안으로 바뀌었다.
> 기존 조사 결과만 참고한다.

프금팀 Hermes 원본 runtime은 GCP에 유지한다. `archive-run`, `slack-sync`, `doc-archive`,
`archive-inbox`, `hermes-install`의 불변조건을 TYBot의 Master, worker, 콘솔과 사람 승인
경계로 나눠 이식한다. 통합본은 TYBot에서 먼저 검증하고 이후 프금팀에도 TYBot을 적용한다.

- [x] Hermes의 GCP, 비공개 Git 아카이브, systemd, 환경변수 의존 분석
- [x] 프금팀 개발자용 archive snapshot·skill fixture 인계 계약 작성
- [x] 프금팀 개발자/AI가 바로 구현할 파일·schema·fixture·검증 작업지시서 작성 —
      [`pf-hermes-developer-work-order.md`](docs/design/pf-hermes-developer-work-order.md)
- [x] TYBot 검색 결과에서 사람 대화와 문서·Canvas를 분리해 표시
- [x] 채널 좁힘을 권한 내 정확·유일 이름으로만 적용하고 모호한 이름은 거부
- [x] 별칭 재검색을 한 번으로 제한하고 실제 자료 없음과 탐색 실패를 구분
- [x] 관련 테스트 76건, 전체 pytest, Ruff 검증. 전체 중 WSL 의존 30건은 환경 실패
- [ ] PF archive source/derived/unknown inventory와 dry-run importer
- [ ] 다섯 skill의 비식별 회귀 fixture와 TYBot shadow QA
- [ ] TYBot pilot 승인 후 PF workspace rollout과 최종 delta import

내부 정본: [PF archive 이전과 Hermes 통합 — 내부 실행 계획](docs/design/pf-hermes-owner-plan.md)

---

## B-64
### PF archive 이전과 TYBot 통합 운영 화면

**우선 긴급 · 방향 변경 반영·archive snapshot 이전 대기 (Codex/2026-09-22) · 의존 B-35, B-63**

> 2026-09-23 협의: PF archive 복제는 Archiving Bot 개발용 격리 snapshot이며
> 운영 자료 전환은 아니다. Node Hermes TY DMZ 실행과 Archiving 분리는
> [B-65](#b-65)를 따른다.

2026-09-22 오너 결정으로 Hermes runtime의 Rocky 이전은 취소했다. GCP Hermes는 그대로
운영하고 PF archive의 불변 snapshot만 TYBot 서버의 live archive 밖으로 가져온다. `/pf/`
화면은 당분간 snapshot/import/QA 상태를 읽기 전용으로 보여 주며 GCP Hermes를 제어하지 않는다.

프금팀 전달본: [Hermes archive handoff and TYBot merge contract](docs/design/pf-hermes-migration-handoff.md)

내부 실행 계획: [PF archive 이전과 Hermes 통합 — 내부 실행 계획](docs/design/pf-hermes-owner-plan.md)

우리 측 단계:

- [ ] 자료 Git full SHA, read-only 전달, channel ID/visibility mapping 확정
- [ ] `/var/lib/tybot/imports/pf-hermes/<snapshot-id>`에 snapshot·manifest·inventory 생성
- [ ] live archive 직접 쓰기 방지와 immutable snapshot 검사
- [ ] source/derived/unknown·PII·ACL 관문을 가진 importer 구현
- [ ] TYBot shadow/pilot 검증 후 PF rollout과 최종 delta 계획 승인
- [x] `/pf/` 별도 backend·cookie·DB role·service-scope RBAC (2026-09-22)
      — [`src/tybot_pf/`](src/tybot_pf/), [`deploy/pf-hermes-console.service`](deploy/pf-hermes-console.service),
      [`deploy/sql/pf_console_schema.sql`](deploy/sql/pf_console_schema.sql)
- [x] PF 읽기 전용 상태·수집/Git·배치·비용·감사 화면
      — [`console-web/src/pf/`](console-web/src/pf/). 상태 파일이 없는 지금은
      「상태 없음」 으로 보인다(빈 화면이 아니다)
- [x] PF 계정의 TYBot env/archive/API/DB 접근 거부와 시크릿 비노출 **자동 검사**
      — [`tests/test_pf_isolation.py`](tests/test_pf_isolation.py),
      [`tests/test_pf_console_api.py`](tests/test_pf_console_api.py)
- [x] `/pf/` 를 nginx 없이 평문으로 연다 (오너 결정 2026-09-22). `install.sh` 안전장치가
      두 콘솔 모두 `0.0.0.0` 으로 유지하고, nginx 를 붙이면 다음 배포에서 저절로
      루프백으로 돌아간다. **방화벽에서 8787·8788 출발지를 좁혀 둔 상태여야 한다**
- [x] 과거 runtime 이관 runbook에 **사용 중지** 표시 —
      [`docs/deploy/pf-hermes-migration-runbook.md`](docs/deploy/pf-hermes-migration-runbook.md)
- [x] 전용 runtime host 준비 스크립트는 보존하되 이번 작업에서 실행하지 않음 —
      [`deploy/setup-pf-hermes-host.sh`](deploy/setup-pf-hermes-host.sh)
- [x] 상태 파일 계약 검사 — [`scripts/check_pf_health.py`](scripts/check_pf_health.py).
      화면은 새는 것을 막고 이 도구는 깨진 것을 말한다
- [ ] `/pf/`를 snapshot/import/QA 상태 모델로 조정하고 서버 smoke
- [ ] allowlist import action은 importer·lock·dry-run·감사 구현 후에만 개방

---

## B-65
### Archiving Bot 분리·PF 원본 Hermes 직접 호출

2026-10-14 TEC 운영 보완: **진행중 (Codex/2026-10-14)**. Master 없이
Archiver+Hermes만 운영할 수 있도록 DB 기동 함수와 runtime loader의 Master 필수
조건을 제거한다. 등록된 Master의 신원 검증과 앱 분리는 유지하고, Master 없는
workspace의 DM 인계만 비활성화한다. 채널 writer 인수와 운영 수집 게이트는 유지한다.
TEC 후속 기동 보완: 운영 root의 구형 레이아웃 검사를 workspace별로 제한한다.
`workspaces/mgmt`, `archi`, `invest`의 잔여 자료 때문에 새 TEC 수집을 차단하지 않되
TEC 자체 구형 자료가 있으면 기동을 막는다. 기존 원문 이동/삭제와 다른 수집기 재시작은 없다.

**긴급 · 진행중 (Codex/2026-09-23) · 의존 B-38, B-42, B-63**

결정: [Archiving Bot 분리와 Hermes 직접 호출](docs/design/archiving-bot-separation-2026-09-23.md).
PF 요청: [Hermes 수정 작업지시](docs/design/pf-hermes-archiver-integration-request.md).

- [x] 별도 Slack 앱·env·운영 archive와 격리된 **채널 그림자 수집** 실행본·테스트
- [x] 기존/새 아카이브의 읽기 범위를 원문 출력 없이 대조하는 점검 도구
- [x] PF Hermes v1.3에서 제거/유지할 기능과 Slack DM 검토 계약 문서화
- [ ] PF archive 개발용 snapshot의 SHA·ACL·출처 inventory 확인 후 DMZ 격리 반입
- [ ] Archiving Bot의 DM 좌표 전달, edit/delete, Canvas, 첨부 독립 정본·reader
- [ ] PF Node Hermes specialist 모드와 TYBot v3 도구/권한 계약·콘솔 실제 호출
- [ ] Hermes의 Slack Canvas/DM 검토·정정·승인/만료 구현
- [ ] TY workspace pilot 통과 후 TYBot 수집·변환·검토 writer 중지
- [ ] PF pilot 통과 후 PF GCP 수집·답변을 각각 drain하고 진입점 전환

콘솔의 프로세스·세션·DB role 격리는 유지한다. 다만 runtime restart/deploy 기능은 만들지
않고 archive snapshot, mapping, dry-run, QA 결과만 노출한다.

---

## B-66
### 소급 원문 완료와 첨부 미완료를 분리한다

**우선 높음 · 준비됨 · 의존 B-65**

2026-10-01 shadow 소급에서 `tyit` 266건 중 6건, `mgmt` 429건 중 12건이
`attachment-not-searchable`로 남았다. 두 작업은 각각 `partial`로 끝났지만, 해당
메시지의 raw 참조는 `archived`였다. 이 상태를 원문 누락 또는 근거 준비 완료로
읽지 않는다.

- [ ] Archiver는 원본 저장, raw 참조 기록, 변환, 검색 가능 여부를 각각 기록한다.
      미지원·부분 변환·원본 다운로드 실패를 파일 ID와 메시지 좌표로 구분하고,
      본문이나 민감정보를 실패 기록에 복제하지 않는다.
- [ ] 소급은 개별 첨부 실패 뒤에도 다른 메시지와 채널을 처리한다. 실패 좌표를
      내구성 있게 남기기 전에는 커서를 실패 지점 뒤로 옮기지 않는다. 완료 수치는
      원문 수집 완료와 첨부 근거 준비 완료를 별도로 보고한다.
- [ ] 실패 좌표만 재처리하는 경로와 멱등 시험을 만든다. `partial` 변환본을 일반
      검색 근거로 올리거나 PII 거절을 운영자가 모르게 우회하지 않는다.
- [ ] `tyit`·`mgmt`의 미완료 18건과 채널 커서를 재검증한 뒤 소급 완료를 선언한다.

## B-67
### 첨부 실패는 Master가 알리고 Hermes가 Slack에서 수동 검토한다

**우선 높음 · 준비됨 · 의존 B-45, B-63, B-66**

Archiver는 수집·변환 실패 사실과 좌표만 남긴다. 사용자 안내와 예외 처리는
Master 및 Hermes의 책임이다. PF Hermes의 `archive-inbox`·`archive-run` 운영
절차를 Slack에서 수행할 수 있도록 옮기되, 기존 원문을 직접 고치지 않는다.

- [ ] Master는 미지원 형식 또는 확정된 변환 실패를 업로더에게 원래 채널의
      업로드 메시지 스레드에서 안내한다. 같은 파일·revision·오류에 한 번만 보내고,
      파일 본문·민감정보·토큰은 메시지에 싣지 않는다. Master가 채널에 없거나
      업로더를 확인할 수 없으면 공개 채널에 추측해 게시하지 않고 운영자 검토로 남긴다.
- [ ] Hermes는 Slack에서 실패 목록 조회, 원본 접근권한 확인, 사람 검토·재처리
      요청·승인 이력을 다룬다. 미지원 `xlsb`와 부분 변환 `pdf`는 보관된 원본에서,
      원본 저장 실패 `html`은 재획득 가능 여부부터 확인한다.
- [ ] 재처리 성공 전에는 첨부를 검색 가능하다고 알리지 않는다. PII 차단은
      사람 검토를 이유로 자동 해제하지 않으며, 원문·봇 답변을 아카이브에 되먹이지 않는다.

## B-68
### TYBot-사람 1:1 DM 보존을 Archiver로 인수한다

**우선 높음 · 진행중 (Codex/2026-10-01, 본문 DM 인계 구현·운영 비활성) · 의존 B-57, B-65, B-66**

설계: [Archiver DM 인수](docs/design/archiver-dm-handover.md). 별도 Slack 앱인
Archiver는 TYBot Master가 받은 DM 이벤트를 직접 받지 못한다. Master는 계속
질문을 받고 답하지만, 보존할 사람 메시지는 안전한 내부 인계 경로를 통해
Archiver가 기록한다. 사람끼리의 DM, 다자 DM, 봇 답변은 수집하지 않는다.

- [x] Archiver 앱의 Messages 탭과 DM 이벤트 구독을 비활성 상태로 고정한다.
      설치된 Slack 앱에는 매니페스트 설정을 별도로 반영해야 한다.
- [x] 암호화된 DM 인계함 기본 동작(원문 비노출, 동일 좌표 재시도, 변조·범위 거부)을
      구현한다. 첨부 원본은 별도 암호화 금고에 저장하고 봉투에는 금고 키만 싣는다.
- [x] Master의 사람 1:1 DM을 기본 비활성 미러로 인계함에 넣고, 확인 전에는
      기존 DM 저장·답변을 유지한다. Master 토큰으로 DM 상대를 확인하며 `im:read`를
      설치된 Slack 앱에 재승인하기 전에는 미러를 켜지 않는다. Archiver는 별도 기본
      비활성 소비 루프로 본문만 기록한다.
- [x] Claude의 개인별 DM 경로·reader와 Archiver 소비자를 연결한다. 파일 공유는
      원본 바이트를 개인별 암호화 `objects`와 raw 참조로 내구성 있게 기록한 뒤 ACK한다.
      첨부 본문 변환·검색 연결은 아직 하지 않는다.
- [ ] Master DM 이벤트의 내구성 있는 인계와 Archiver ACK를 구현한다. 원문·첨부·토큰을
      평문 로그에 남기지 않으며, 재시도해도 같은 메시지나 revision이 중복되지 않는다.
- [x] Archiver의 1:1 DM writer와 새 개인별 경로를 구현한다. `dm_user` 기반 본인 전용
      접근, PII 차단, 채널/워크스페이스 검색에서의 기본 제외를 시험한다.
- [ ] Master 자격으로 지금 조회 가능한 기존 TYBot DM을 같은 경로로 소급한다.
      삭제된 메시지·과거 수정본을 복구했다고 주장하지 않는다.
- [ ] 인계 ACK와 답변 지연·장애 회귀를 확인한 뒤에만 Master의 DM 아카이브 쓰기를
      끈다. 채널 writer 인수와 DM 인수는 독립적으로 진행한다.

---

## B-69
### 같은 분에 올라온 동일 본문의 별개 Slack 메시지를 보존한다

**긴급 · 준비됨 (2026-10-01 점검 도구 시험에서 발견)**

`writer.dedupe_line()`은 Slack `source_ts`를 제거한 분 단위 시각·화자·본문으로
중복을 판정한다. 같은 사람이 1분 안에 같은 말을 두 번 쓰면 서로 다른 Slack
메시지여도 두 번째 줄이 빠진다. Archiver 소급·운영 모두에서 조용한 누락이다.

- [ ] 서로 다른 `source_ts`는 같은 분·화자·본문이어도 각각 남긴다.
- [ ] 같은 `source_ts` 재전달은 한 줄로 유지한다.
- [ ] 좌표 없는 옛 줄과 좌표 있는 새 줄의 호환 중복 제거를 유지한다.
- [ ] 본문·첨부 참조처럼 한 메시지에 여러 줄이 있는 경우도 회귀시험한다.

---

## B-70
### 봇 대화·DM 원문·첨부 90일 보존을 실제 자료에 적용한다

**우선 높음 · 준비됨 (오너 결정 2026-10-02, 구현 전) · 의존 B-57, B-68**

당장은 TYBot/Hermes와 사람의 대화 감사 기록, 봇-사람 1:1 DM 원문, 그 DM의
첨부 원본을 각각 90일 보존한다. 사람끼리의 DM은 수집 대상이 아니다.
`archive_retention_policy`의 `bot_conversation_audit`와 `bot_dm_attachment`에는
운영자가 90일을 설정했지만, 현재는 그 값을 적용해 만료·삭제하는 경로가 없다.
DM 원문도 같은 90일로 정했으나 별도 정책 항목과 집행 코드가 아직 없다.
**설정값이 있다는 사실을 90일 집행 완료로 표시하지 않는다.**

- [ ] 실제 보관처를 먼저 확정한다. 빈 `bot_conversation_audit` 표와 실제 QA
      JSONL·MD·피드백 파일, journald의 질문 로그를 구분해 누락된 사본이 없게 한다.
- [ ] DM 원문과 암호화 첨부 원본·인계 중인 사본의 90일 시작 시각과 만료 처리를
      명시한다. 소급 수집일로 기간이 새로 시작되지 않게 원래 좌표를 사용한다.
- [ ] 기본 읽기 전용 미리보기, 대상별 건수, 적용 감사 기록을 둔다. 만료 전 자료,
      다른 사용자 자료, 보존 예외 대상은 지우지 않고 아카이브 원문을 재작성하지 않는다.
- [ ] 백업·로그 사본까지 포함한 집행 여부를 시험하고, 검증 전에는 삭제 잡을
      설치하거나 실행하지 않는다. 운영 게이트는 정책값뿐 아니라 집행 준비를 확인한다.

---

## B-71
### 콘솔에서 보존 기간과 명시적 영구 보관을 관리한다

**우선 중 · 준비됨 (콘솔 분리 작업 후) · 의존 B-08, B-70**

웹 콘솔은 동료의 별도 프로젝트 작업과 겹치므로 지금 수정하지 않는다. B-70의
집행 계약이 정해진 뒤 콘솔에서 봇 대화, DM 원문, DM 첨부의 기간을 각각 조회·변경한다.

- [ ] 기본 운영값 90일과 변경 전 영향 범위·만료 예정 건수를 보여 준다.
- [ ] `NULL`은 계속 **미결정**이다. 영구 보관은 별도 명시적 상태로 두고 목적·근거,
      승인자·사유·시각을 기록한다. 미설정이나 숫자 `0`으로 우회하지 않는다.
- [ ] 승인되지 않은 영구 보관은 적용하지 않고, 기간 변경·철회·집행 상태와 마지막
      실행 결과를 감사 기록으로 확인할 수 있게 한다. 법령상 파기·삭제 요청을 막지 않는다.

---

## B-61
### 채널 간 근거 오염 — 다른 채널의 원문이 요약에 들어간다

**우선 긴급 · 원인 확정·수정 완료·운영 조치 대기 (Claude/2026-09-17)**

2026-09-17 QC. `#팀-전산_abb155-전산팀장보고` 요약 검토 Canvas `[3b216564]` 에
`#팀-전산_abb155-공지` 의 내용이 들어갔다.

**원인**: 프론트매터에 `channel: #이름` 을 따옴표 없이 적으면 파서가 `#` 를 주석으로
읽어 표시명이 빈 문자열이 된다. 표시명은 `channel_id` 없는 문서를 같은 이름의 진짜
채널에 붙이는 마이그레이션 별칭인데, 빈 문자열이면 **그런 문서 전부가 하나의 키를
공유한다.** 진짜 ID 가 하나뿐이면 관계없는 문서가 전부 그 채널로 편입되고 `_merge()`
가 한 문서로 합친다. v1 아카이브에 옛 모양이 남아 있다(운영 로그 기준 5개 파일).

- [x] 재현 테스트 5건 — [`tests/test_archive_channel_isolation.py`](tests/test_archive_channel_isolation.py)
- [x] 빈 표시명은 별칭이 되지 않는다
- [x] 진짜 ID 도 표시명도 없는 문서는 어느 채널에도 붙지 않고 경고 로그를 남긴다
- [x] 진단 수단 — `scripts/diagnose_collection.py` 가 어느 문서가 어느 채널에도
      안 붙는지 파일 경로와 조치까지 찍는다(표시명 잘림 🔴 / 옛 이름 🟡 구분)
- [ ] 운영: 식별 불가로 빠진 v1 문서를 찾아 `channel:` 에 따옴표를 붙이거나 v2 로 이전
- [ ] 운영: 오염된 요약을 받은 검토자에게 알리고 해당 회차를 다시 만든다
      (`--backfill --since` 로 그 구간만)

절차: [`docs/design/summary-abstraction.md`](docs/design/summary-abstraction.md) §선행 1

---

## B-60
### 생성 요약(abstract)과 기간 파생 요약

**우선 높음 · 1단계 구현 완료·실측 대기 (Claude/2026-09-17) · 의존 B-58, B-61**

설계·인계: [`docs/design/summary-abstraction.md`](docs/design/summary-abstraction.md)
원칙 개정: [`CLAUDE.md`](CLAUDE.md) 절대 원칙 1 (2026-09-17 오너 결정)

담당자 미지정 채널의 몇 달치를 소급하면 후보가 수십 건 나오는데 한 회차 DM 은
10건만 싣는다. **양이 문제지 깊이가 아니다.** 지금 요약은 원문을 그대로 오려 내는
추출 방식이라 같은 사실이 반복되면 그 수만큼 후보가 된다. 생성 문장을 허용하되
숫자·날짜는 원문 인용에 있는 것만 쓰게 하고 검토자가 인용과 나란히 보고 승인한다.

**선행 조건**

- [x] B-61 채널 간 근거 오염 — 코드 수정 완료(운영 조치는 B-61 에 남아 있다)
- [x] 파일 줄 시각을 파일이 올라온 시각으로. 모르면 화자에 그렇게 적는다
      (`files.staged_line_time()`, 두 수집 경로가 같은 함수를 지난다)

**1단계 — 생성 요약 후보 (코드 완료)**

- [x] `summary_review_candidate.form` (`quote` | `abstract`). 기존 행은 `quote`
- [x] 계약에 `form` 규정과 인용 필수 조항 추가
- [x] `parse_proposals` 에서 `abstract` 는 **「제안 == 인용」 하나만** 면제.
      인용 존재·숫자 상속·`current_text` 검사는 그대로
- [x] **모르는 `form` 은 `quote` 로 읽는다**(모르면 더 엄격한 쪽)
- [x] Canvas·폴백 DM 에서 생성 문장을 「정리 문장」 으로 표시하고 인용을 붙인다
- [x] 실측 수단 — `scripts/diagnose_summary_review.py`.
      승인률 분모는 **사람이 결정한 것뿐**(보류·자동 폐기 제외), 결정 0건은 `-`
- [ ] 배포 후 스키마 적용(`form` 컬럼)
- [ ] **실측** — 30일 소급 시 후보 수 감소분, `form` 별 승인·반려, 검토 소요 시간.
      이 수치 없이 2단계를 시작하지 않는다

**2단계 — 기간 파생 요약(1단계 실측을 보고 착수)**

- [ ] `approved_summary_item.generation` (1|2) 과 `derived_summary_source`
- [ ] 입력은 승인된 1차뿐. 2차를 입력으로 받는 경로를 만들지 않는다
- [ ] 좌표 상속 · 묶음 상한 · 연쇄 stale · 단일 채널 · 답변 시 권한 재확인

**3단계 — 중복 정리**

- [ ] 후보 유니크 키에서 `source_digest` 제거(채널당 한 번)

---

## B-59
### LLM 비용을 쓰고도 DM 이 못 가면 그 돈이 버려진다

**우선 높음 · 구현 완료·운영 검증 대기 (Claude/2026-09-17) · 의존 B-57, B-58**

소급 검토가 LLM 을 열 번 넘게 부르고도 DM 은 한 건도 안 갔다. 후보는 DB 에 남으니
산출물이 사라진 것은 아니지만, **사람은 그걸 모르니 생성 버튼을 다시 누른다.**
그러면 커서가 또 되돌아가고 같은 원문이 다시 LLM 으로 간다 — 돈만 두 번.

DM 실패 자체는 이미 5분 타이머가 재시도한다(`pending()` 이 다시 뽑고 실패한
delivery 는 `state='sent'` 가 아니라 다시 보낸다). 문제는 재시도가 아니라 **사람이
그 사실을 몰라 비싼 길로 돌아가는 것**이었다.

- [x] 같은 원문 구간을 두 번 요약하지 않는다(`summary_review_source_run`).
      두 번째 소급은 LLM 0회로 커서만 끝까지 전진한다
- [x] 후보가 0건이었던 구간도 기록한다 — 행이 없으면 「안 돌렸다」 와 구별되지 않아
      잡담뿐인 구간을 누를 때마다 다시 요약한다
- [x] 「만든 후보 다시 보내기」(`--deliver-only`) — 생성 단계를 통째로 건너뛰고
      대기 후보만 민다. LLM 호출 0회
- [x] 결과에 대기 후보 건수(`pending`)를 싣는다. `sent=0` 인데 `pending>0` 이면
      화면이 「만들어 둔 후보 N건이 대기 중 — 다시 보내기로 보냅니다」 라고 말한다
- [x] 재발송 체크가 소급 실행에도 걸린다

완료 조건:

- [x] 소급을 두 번 실행해도 두 번째는 모델을 부르지 않는다
- [x] 다시 보내기는 어떤 경우에도 생성기를 부르지 않는다
- [x] 다시 보낼 것이 없으면 「새 후보가 없다」 가 아니라 그렇게 말한다
- [ ] `apply-schema.sh` 적용 후 `summary_review_source_run` 이 생겼는지 확인
- [ ] 실제 채널에서 소급 재실행 비용이 $0 인지 확인

---

## B-58
### 수집됐지만 한 번도 검토되지 않은 과거를 소급 검토한다

**우선 높음 · 구현 완료·운영 검증 대기 (Claude/2026-09-17) · 의존 B-46, B-57**

설계: [`docs/design/summary-review.md`](docs/design/summary-review.md) §소급 검토

과거 전체 수집으로 몇 달치를 넣었는데 검토 DM 은 `오늘 검토할 새 후보가 없습니다`
만 돌려줬다. 후보 생성이 **세 겹으로 좁혀져** 있었기 때문이다.

| 게이트 | 코드 | 결과 |
|---|---|---|
| `start_at` | `channel_reviewer.set_at` 이후만 | 검토자 지정 전 수집분 전부 제외 |
| 24시간 클램프 | `max(configured_at, now-1일)` | 최초 회차가 최근 하루만 본다 |
| watermark | `key <= watermark` 건너뜀 | 한 번 돌면 그 앞은 영원히 못 본다 |

셋 다 「매일 새로 올라온 것만 본다」 를 위한 장치다. 틀리지 않았지만, 봇이 들어오기
전의 자료를 나중에 넣는 경우를 아무도 다루지 않았다.

- [x] 커서를 되돌려 같은 생성 경로를 다시 태운다(`Store.rewind`, `backfill_channel`)
      — **새 생성 경로를 만들지 않는다.** 후보 계약과 원문 대조가 갈라지면 안 된다
- [x] LLM 을 부르지 않고 대상 분량을 먼저 센다(`backfill_estimate`) — 비용을 보고 누른다
- [x] 회차 상한(기본 10, 최대 50). 회차마다 LLM 을 한 번 부른다
- [x] 상한에 걸리면 커서가 남고 다시 실행할 때 멈춘 지점부터 이어 간다(`--resume`)
- [x] **보여 준 적 없는 후보를 폐기하지 않는다**(`delivered_at`). 한 회차 DM 은 10건만
      싣는데 예전 규칙은 `run_date` 만 보고 나머지를 버렸다 — 소급이 시작하자마자 사라진다
- [x] 콘솔 「소급 검토」 — 시작일·회차 상한·분량 먼저 세기.
      **요약 검토 DM 섹션 안에 둔다** — 별도 섹션이면 「지금 발송」을 누른 사람이
      그게 소급이 아니라는 것을 모른다(2026-09-17 실제로 그랬다)
- [x] 「새 후보가 없다」를 셋으로 가른다 — 원문 없음(소급이 답) / 대조 전부 탈락
      (소급해도 같음) / 이미 다 결정. 원문 줄 수·제안 건수·통과 건수를 함께 보인다

완료 조건:

- [x] 검토자 지정 전에 수집된 원문이 소급으로는 후보가 된다
- [x] 시작일은 그날을 포함한다
- [x] 분량 추정이 자른 목록이 아니라 전체를 센다
- [x] 이어 가기는 커서를 되돌리지 않는다
- [ ] 실제 채널에서 몇 달치를 소급했을 때 후보 품질과 비용이 감당되는지 확인
- [ ] `apply-schema.sh` 적용 후 `check_schema_drift.py` 가 `delivered_at` 을 통과

---

## B-58
### 2026-09-18 답변 문제 패킷 수정

**우선 높음 · 구현 완료·운영 검증 대기 (Claude/2026-09-18) · 의존 B-44, B-47, B-57**

기록: [2026-09-18 답변 문제 수정](docs/verification/2026-09-18-answer-issue-fixes.md)

문제 후보 10건 중 처리 오류 0건·전문 봇 실패 0건이었다. **시스템은 정상 동작하면서
엉뚱한 답을 냈다** — 그래서 로그에 흔적이 없었고 아무도 몰랐다.

- [x] **규칙 폴백이 업무 질문을 도움말로 삼키지 않는다** — `CAPABILITY_ASK_RE`.
      `보고서`·`보여줘` 의 「보」 까지 걸려 "주간 업무보고 파일 보여줘" 가 도움말로
      나갔다. 분해 LLM 이 흔들릴 때마다 재현되는 경로였다
- [x] **찾아보기 전에 거절하지 않는다** — `out_of_scope` 도 한 번 검색하고,
      근거가 있으면 그것으로 답한다. 알면서 거절하는 것이 더 나쁘다
- [x] **좁힌 범위에서 되돌아 나오는 문** — 자기 주제어를 들고 온 후속 질문은
      복원 실패 시 현재 권한으로 재검색하고 **넓혔다고 답에 적는다.**
      권한 때문에 못 연 경우는 넓히지 않는다(`PERMISSION_MISS_CODES`)
- [x] **피드백 뒤에 실제로 뭔가 일어난다** — 실행 동사가 있는 정정은 다시
      실행하고, 직전 실패 사유와 다음 한 걸음을 함께 준다. 정정 문장은 근거로
      쓰지 않는다(원칙 7)
- [ ] 응답 지연 3건(29s·44s·44s) — **이번에 손대지 않음.** 위 수정으로 읽는 근거
      양이 바뀌므로 다음 회차 패킷에서 재측정한다
- [ ] 운영 검증 — 다음 회차 패킷에 같은 QA ID 가 다시 오는지
- [ ] 콘솔에서 미처리 피드백 2건에 처리 메모(커밋·달라진 점) 남기기

---

## B-57
### 요약 검토 DM 즉시 실행이 「실행 완료」로 거짓말하지 않게 한다

**우선 높음 · 구현 완료·운영 검증 대기 (Claude/2026-09-17) · 의존 B-50**

콘솔에서 요약 검토 DM을 실행하면 「실행 완료」가 떴는데 검토자는 DM을 받지 못했다.
작업 성공 판정이 **종료 코드 하나**였기 때문이다. `daily_review.main()` 은 후보가
없어도, 검토자가 없어도, 오늘 이미 보냈어도 0으로 끝난다. 실행기가 「아무 일도 안
했다」를 말할 방법이 없으니 화면은 성공만 보였다 — 선언과 현실이 갈라진 조용한 실패다.

- [x] `summary_review.run()` 이 채널마다 결과 코드를 남긴다
      (`no-candidates`/`no-reviewer`/`already-sent`/`no-client`/`generate-failed`/`dm-failed`)
- [x] `daily_review --result-json` 으로 채널별 결과를 파일에 남긴다
- [x] `review_jobs` 가 그 결과로 `outcome`(sent/partial/nothing-sent)을 판정한다
- [x] 결과 파일을 못 읽으면 **성공으로 치지 않는다**(`result-missing`)
- [x] 콘솔이 「DM이 한 건도 가지 않았습니다」와 채널별 사유를 보여 준다
- [x] 요약 검토 DM 발송에서 채널을 여러 개 선택한다(한 작업으로 한 번에 실행)
- [x] 운영자가 명시적으로 켠 회차만 오늘 이미 보낸 검토자에게 재발송한다(`--resend`)

완료 조건:

- [x] 보낸 것이 없는 회차는 발송 완료와 다른 문장으로 보인다
- [x] 모르는 채널이 섞이면 배치 전체를 거절한다(조용히 빼면 보낸 줄 안다)
- [x] 타이머 경로는 재발송을 켜지 않는다
- [ ] 실제 채널에서 채널 3개 이상을 골라 실행했을 때 채널별 사유가 맞는지 확인

---

## B-56
### 승인 요약을 원문 검색 길잡이로 사용

**우선 높음 · 구현 완료·운영 검증 대기 (Claude/2026-09-17) · 의존 B-37, B-40, B-50**

설계: [`docs/design/summary-review.md`](docs/design/summary-review.md) §승인 요약을 검색 길잡이로
구현 기록: [2026-09-17 B-56 구현](docs/verification/2026-09-17-b56-implementation.md)

검토자가 승인한 `approved_summary_item`은 사람이 확인한 파생 정보지만 원문은 아니다.
따라서 승인 문장을 답변 근거로 직접 LLM에 넘기거나 `raw_line` 색인에 넣지 않는다.
질문과 관련된 승인 항목을 찾는 검색 길잡이로만 사용하고, 연결된
`evidence_locator`의 원문을 요청 시점 권한으로 다시 연 뒤 그 원문으로 답한다.

- [x] 승인 상태이며 `superseded_at IS NULL`인 항목만 탐색한다 (`stale_at IS NULL` 도 함께)
- [x] 질문과 승인 항목의 일치 결과로 원문 후보 좌표만 확장한다
- [x] 원문을 현재 `RequestContext` ACL로 다시 열지 못하면 해당 항목을 버린다
- [x] 반려·미응답 폐기·보류 후보와 정정 모달 입력은 검색에 사용하지 않는다
- [x] 원문 hash 또는 좌표가 바뀌면 조용히 다른 문장을 쓰지 않고 길잡이에서 제외한다
      (`approved_summary_item.stale_at`)
- [x] 답변 출처에는 승인 요약 Canvas가 아니라 실제 원문 문서 또는 Slack 링크를 표시한다
- [x] 수집 시 Slack message `ts`와 permalink 생성에 필요한 좌표를 보존해 Canvas의
      채널 수준 링크를 개별 근거 메시지 링크로 교체한다

완료 조건:

- [x] 승인 전에는 못 찾던 표현을 승인 요약을 통해 찾되 답변 인용은 원문과 일치한다
- [x] 검토자가 응답하지 않아 폐기된 요약은 검색 결과와 답변에 영향을 주지 않는다
- [x] 질문자가 원문 채널 권한을 잃으면 과거 승인 요약으로도 내용을 볼 수 없다
- [x] Canvas의 후보별 출처 링크가 해당 Slack 메시지 또는 첨부 원본을 연다
      (좌표를 남기기 전에 수집한 옛 근거는 채널 링크로 내려간다)

운영 검증 전인 것 — 실제 채널에서 새 줄에 좌표가 붙는지, 승인 뒤 못 찾던 표현이
실제로 잡히는지, 스키마 적용(`apply-schema.sh`) 후 `check_schema_drift.py` 가
통과하는지.

---

## B-57
### 봇과의 DM — 개인 작업공간

**우선 높음 · 구현 완료·운영 검증 대기 (Claude/2026-09-18) · 의존 B-40, B-44**

설계: [`docs/design/dm-workspace.md`](docs/design/dm-workspace.md)
발단: 2026-09-18 답변 문제 패킷 — 질의문에 붙인 파일을 봇이 읽지 못했다

> **오너 결정(2026-09-18):** "봇 DM 도 아카이빙하자. 그래야 봇과의 DM 을 일반적인
> LLM 처럼 쓸 수 있으니까. 또 채널과 다르게 DM 은 맥락을 더 강력하게 작용시키자."

DM 은 지금까지 **질문을 받는 창구**였다. 올린 파일은 어디에도 저장되지 않았고,
오간 이야기는 다음 질문의 맥락이 되지 못했다. DM 을 **그 사람 한 명의 작업공간**으로
바꾼다. 채널이 조직의 기록이라면 DM 은 개인의 기록이다.

오너 확정 사항 셋(2026-09-18):

| 질문 | 결정 |
|---|---|
| 봇 답변도 원문으로 저장하나 | **아니오.** 사람 발언·첨부만. 봇 답변은 대화 맥락에만(원칙 1) |
| 누가 근거로 보나 | **본인만.** exec·root 도 예외 아님 |
| 맥락은 얼마나 | 최근 N턴 + 시간창(10턴 / 12시간). 끊는 판단은 분해기(LLM) |

- [x] `workspaces/<ws>/dm/<user-id>/raw/<날짜>.md` — 채널과 **다른 가지**에 저장
- [x] `ArchiveStore` 의 DM 기본 제외(`dm_scope`). 채널을 훑는 기존 소비자는 무수정
- [x] `can_access` 맨 앞 DM 관문 — 본인 + DM 질문 + 같은 워크스페이스일 때만
- [x] `RequestContext.user_id` — 없으면 DM 은 열리지 않는다(콘솔·배치 자동 제외)
- [x] DM 수집을 **답변보다 먼저** 실행(`route_message`)
- [x] 방금 올린 첨부를 이번 답변의 근거로 주입(`_uploaded_now` → `seed_hits`)
- [x] DM 맥락 게이트(지칭어 정규식) 제거 — 규칙이 LLM 판정을 가로채지 않는다(B-47)
- [x] 출처 `[DM]나와의 대화` — 내부 키(`DM:U…`)를 사람에게 보이지 않는다
- [x] 검색 색인에 DM 포함(사람마다 다른 `channel` 값)
- [ ] **DM 기록 삭제 경로** — 개인 공간이므로 본인이 지울 수 있어야 한다(설계 §7)
- [ ] 운영 검증 — 실제 DM 첨부 질의, 권한 경계, 토큰 사용량

완료 조건:

- [x] DM 에 파일을 붙여 물으면 그 파일 내용이 근거로 쓰인다
- [x] 다른 사람·exec·root·콘솔은 그 DM 원문을 볼 수 없다(파일을 열지도 않는다)
- [x] 같은 사람이 **채널에서** 물으면 자기 DM 자료도 나오지 않는다
- [x] 봇 답변은 DM 원문에 쌓이지 않는다
- [ ] 이틀에 걸친 DM 대화에서 이어 묻기가 자연스럽게 된다 — 운영 실측 필요

### 하지 않을 것

- **사람과 사람의 DM 수집.** 이 항목은 봇과의 DM 만 다룬다
- **DM 을 요약 검토 대상으로.** 검토자가 없고, 본인에게 매일 DM 을 또 보내는 것은 소음이다
- **봇 답변을 원문으로.** 사람이 확인하지 않은 봇 문장은 다음 답의 근거가 될 수 없다

---

## B-47
### 의도 분류를 LLM 이 한다 — 규칙은 검증·폴백만

**우선 높음 · 구현 완료·운영 검증 대기 (Codex/2026-09-15) · 의존 B-44**

설계: [의도 분류를 LLM 이 한다](docs/design/intent-classification-by-llm.md)

> **오너 질문(2026-09-15):** "`intent.py` 같은 단순 파이썬 파일보다 LLM 이 직접
> 분류를 판단하게 하는 게 우리 마스터봇의 목적 아닌가."

### 진단 — 질문은 옳고, 원인은 조금 다르다

`intent.plan()` 은 **이미 LLM 을 먼저 부른다.** 정규식은 폴백이다. 그런데 실제
사고 셋을 좇으면 원인이 한곳으로 모인다 — **LLM 판정 위에 덧댄 규칙.**

| 사고(2026-09-14 운영) | 원인 |
|---|---|
| 스레드 안 "…뭔지 **찾고** 답을 얘기해봐" → "이전 대화를 기억하지 못해요" | `ACTION_RE` 에 `찾아` 는 있고 `찾고` 가 없었다 |
| "그럼 채널에 있는 **폴더**는?" → 전체 사용법 | `CANVAS_CAPABILITY_RE` 가 LLM 앞에서 가로채는데 폴더를 몰랐다 |
| "**여태까지 수집된** 주간 보고" → `status` | `STATUS_RE` 가 관형형까지 삼켰다 |

셋 다 규칙이 LLM 을 **덮어쓰거나 가로챈** 자리다. 한국어는 활용형이 많아 표면형
목록은 반드시 샌다.

### 핵심 규칙

> **규칙은 LLM 판정을 덮어쓰지 않는다.** 규칙이 할 수 있는 것은 셋뿐이다 —
> (a) LLM 이 없을 때의 폴백, (b) 안전 게이트(쓰기·권한), (c) LLM 출력의 검증.

지금은 (d) 「LLM 이 틀렸을 것 같으니 고쳐 준다」 가 섞여 있고, 그 자리가 전부
사고의 출처였다.

### 할 일

1. 기준선 측정(골든셋). **지금 값을 먼저 재지 않으면 "좋아졌다" 를 말할 수 없다**
2. planner JSON 에 `reference_mode`·`asks_about_our_sources` 추가.
   **호출은 안 늘린다** — 이미 부르는 분해 호출에 필드를 더한다
3. 규칙과 LLM 값을 **함께 기록**해 얼마나 어긋나는지 본다(아직 안 지운다)
4. 어긋남을 표본 확인한 뒤 규칙의 가로채기·덮어쓰기를 지운다
5. 재측정 — 위 사고 셋이 재현되지 않는지

### 완료 조건

- [x] 위 사고 셋이 분류 단계에서 올바르게 갈린다
- [x] LLM 이 `reference_mode` 를 줘도 이전 문답이 없으면 `none` 으로 강제된다
- [x] LLM 이 준 `days`·`time_scope` 는 무시되고 **코드 계산값**이 쓰인다
- [x] 지어낸 `capability`·`specialist`·`parent_record_id` 는 거부된다
- [x] LLM 장애 시 `상태`·`도움말`·`수집` 은 규칙으로 처리된다
- [x] LLM 장애 시 **후속 질문을 규칙으로 흉내내지 않는다**(되묻거나 일반 검색)
- [ ] 같은 의미 다른 표현의 분류 일관성이 기준선보다 나빠지지 않는다 — 운영 골든셋 실측 필요

### 하지 않을 것

- **분류를 위해 LLM 을 한 번 더 부르지 않는다.** 호출을 늘리면 그게 바로
  「두 번의 확률적 판정」 — B-44 에서 방금 없앤 구조다
- 권한·기간·출처 판정을 LLM 에 넘기지 않는다
- 규칙을 전부 지우지 않는다. LLM 이 죽었을 때 「상태 어때?」 에 답하지 못하면
  하필 가장 필요한 순간에 봇이 침묵한다
- **후속 질문 해석을 규칙으로 흉내내지 않는다.** 한 번 해 봤고(2026-09-14 생략형
  규칙) 판정이 거의 항상 빗나가서 되돌렸다 — 반쯤 맞는 규칙은 안 맞는 규칙보다
  나쁘다

**주의** — 이 작업은 분류 **정확도**를 답변 **품질**과 같은 것으로 취급하지
않는다. 분류가 맞아도 근거가 없으면 답은 못 한다. 둘을 한 숫자로 합치면 어느 쪽이
나빠졌는지 알 수 없다.

---

## B-01
### 정리 잡 — 스키마 검사·수집 밀림 경보
**우선 높음 · 상태 완료 (2026-08-25) · 의존 없음 · LLM 불필요**

구현: `src/tybot/tidy.py` · `deploy/tybot-tidy.{service,timer}` · `tests/test_tidy.py`
운영 절차: [rocky8.md 7-A2](docs/deploy/rocky8.md)

**참고(배운 것)** — 검사 항목 중 실제로 잡히는 건 대부분 '수집 밀림'이다.
스키마 위반은 writer 가 게시 전 검증을 하므로 드물고, 나오면 사람이 손으로 고친 경우다.
`파싱 안 되는 원문 줄` 검사는 그 손편집을 잡으려고 넣었다.

지금은 아카이브가 조용히 고장나도 아무도 모른다. `상태` 를 사람이 물어야 드러난다.

**할 일**
- `src/tybot/tidy.py` — `python -m tybot.tidy`
- `ArchiveStore.broken()` 으로 스키마 위반 목록 수집
- 채널별 `last_ingested` 확인 → N일 이상 정지한 채널 목록
- 중복·깨진 원문 라인 탐지 (수정하지 말고 **리포트만**)
- `deploy/tybot-tidy.{service,timer}` — 15분 주기
- 결과를 `/var/lib/tybot/reports/tidy-<날짜>.md` 에 기록

**완료 조건**
- [x] 스키마 위반 파일을 일부러 만들고 리포트에 잡히는 테스트
- [x] 오래된 `last_ingested` 를 만들고 밀림 경보에 잡히는 테스트
- [x] **원문을 수정하지 않음**을 확인하는 테스트(파일 바이트 동일)
- [x] `journalctl -u tybot-tidy` 에 요약 1줄
- [x] 리포트가 아카이브 밖에 쓰이고 검색에 안 잡히는 테스트

**주의** — 원문 편집 금지([agent-architecture.md](docs/design/agent-architecture.md) 2절).
정리 잡은 **읽기만** 한다. 리포트는 `archive/` 밖에 쓴다.

---

## B-02
### 운영 관리 채널 리포트
**우선 높음 · 상태 준비됨 · 의존 B-01**

2026-10-16 콘솔·서버 역할과 B-46 정기 결과 연결은
[`WC-20`](docs/web-console-handoff.md#wc-20)에 인계했다. 판정·경보 API는 아직
구현 전이며, B-46 상태 파일의 최근 실행/최근 전체 완료/확인 범위 계약을 따른다.

B-01 결과를 사람이 보는 곳으로 보낸다. 마스터봇의 실질적 역할이 이것이다.

**할 일**
- `.env`: `OPS_CHANNEL=#운영_tybot`, `OPS_WORKSPACE=<키>`
- 발행 내용: 워크스페이스별 연결·수집 건수 / 오늘 LLM 비용·상한 대비 /
  스키마 위반 / 수집 밀림 채널 / 근거 못 찾은 질문 Top 10(`qa-log` JSONL 집계)
- 시각: 09:00 · 16:00 (밀림 경보), 17:30 (일일 요약)

**완료 조건**
- [ ] 채널이 없거나 봇이 초대되지 않았을 때 **기동을 막지 않고** 경고만
- [ ] 리포트 본문에 채널명이 들어가도 되는지 판단 — 운영 채널은 관리자 전용이라는 전제를 문서화
- [ ] 봇이 자기 리포트를 다시 수집하지 않음(운영 채널을 수집 제외 목록에)

**주의** — 마지막 항목이 핵심이다. 리포트가 아카이브에 들어가면 요약 재귀가 시작된다.

---

## B-03
### PostgreSQL 인덱서
**우선 높음 · 구현 완료 · 재빌드 운영 검증 대기 · 의존 DB 설치**

원문이 수천 파일로 늘면 매 질문마다 전부 읽을 수 없다.

**할 일**
- 스키마: [db-and-acl.md](docs/design/db-and-acl.md) 2절 (`raw_line`, `channel`, `audit_query`)
- `src/tybot/index/` — MD → `raw_line` 적재(`content_sha` 로 멱등), `pg_bigm` 검색
- `ArchiveStore.search()` 와 **같은 결과**를 내는지 대조 테스트
- `python -m tybot.index --rebuild` 로 전량 재빌드

**완료 조건**
- [ ] `DROP DATABASE` 후 재빌드로 동일 결과 (DB는 인덱스일 뿐)
- [ ] 출처가 `doc_path` + `line_no` 로 MD 를 가리킴(DB 텍스트가 근거가 아님)
- [ ] 권한 필터가 DB 쿼리 단계에서도 적용됨
- [ ] 한국어 부분일치 확인: `기성금` 으로 `기성금을` 이 검색됨

**주의** — DB 미설치 환경에서도 봇이 동작해야 한다. 인덱서는 **선택 경로**이고,
없으면 파일 스캔으로 폴백한다. DB 선택 근거는 [postgres-vs-mariadb.md](docs/design/postgres-vs-mariadb.md).

**검색 인덱스 완료(2026-08-31).** `pg_bigm` 1.2 · `pgvector` 0.8.6 설치, `raw_line_bigm` 생성.
같은 데이터에 인덱스만 바꿔 끼워 비교한 결과가 pg_bigm 선택의 근거다(행 2만):

| 검색어 | 글자 | pg_bigm | pg_trgm |
|---|---|---|---|
| 기성 · 타설 · 결재 | 2 | 인덱스 0.2~0.3ms | **전체 스캔 7~9ms** |
| 기성률 · 김해외동 | 3~4 | 인덱스 0.2~0.3ms | 인덱스 0.1ms |

`python scripts/check_search_index.py --compare --rows 20000` 으로 언제든 재현된다.
측정 데이터와 임시 인덱스는 트랜잭션 안에서만 쓰고 되돌린다.

---

## B-04
### 조직·인사 스냅샷 반영 잡
**우선 높음 · 상태 대기(오라클 확인) · 의존 B-03**

설계·요청서 완료. 담당자(류대안)가 [oracle-checklist.md](docs/deploy/oracle-checklist.md) 를
진행 중이다.

**원본 구조 확인 완료(2026-08-31).** 실제 DB(BPROD, 12.1.0.2.0)를 조회해 매핑을 확정했다.
뷰 SQL: [oracle_tyslack_setup.sql](deploy/sql/oracle_tyslack_setup.sql)

| 원본 | → | 우리 |
|---|---|---|
| `COVI_SMART4J.SYS_OBJECT_GROUP` (GROUPTYPE='Dept') | `V_TYSLACK_ORG` | `org_unit` |
| `COVI_SMART4J.SYS_OBJECT_USER` (ISHR='Y') | `V_TYSLACK_EMP` | `employee` |

- 접속은 **SID=BPROD** (서비스명 아님). `ORACLE_SID` 로 지정한다
- `JSON_OBJECT` 없음(12.2에서 추가) → `export_*_12_1.sql` 을 쓴다
- 트리 검증 통과: 고아 0 · 순환 0 · 최대 깊이 4 · 상위가 미사용인 사용중 조직 0
- `org_unit` 에 `company_code`·`org_path` 추가함 — 계열사(TY / SUB / SPC) 격리용

**반영 잡에서 반드시 지킬 것**
1. 퇴직자는 `ISHR` 이 'N' 으로 바뀌어 **스냅샷에서 사라진다.**
   "이번 스냅샷에 없는 사번 = `active=false`" 로 처리한다. 안 그러면 조회 권한이 남는다
2. `org_unit.parent_code` 는 자기 참조 외래키다. 부모부터 넣거나 제약을 지연시킨다
3. `kind`(hq/team/site/project)는 **이름 기준 추정이다.** 권한 판정은 트리로 한다

**Oracle 쪽 완료(2026-08-31).** `TYSLACK` 스키마 + `V_TYSLACK_ORG`/`V_TYSLACK_EMP` 뷰,
`TYSLACK_BOT` 계정 생성됨. 봇 계정으로 원본 테이블이 실제로 안 보이는 것까지 확인
(`ORA-00942`). 권한은 `CREATE SESSION` + 뷰 2개 SELECT 뿐.

**방식 B(push) 채택.** Oracle 은 사내 사설망(172.16.x)이고 봇 서버는 공인 IP 라,
방식 A 는 공인 서버에서 사내로 들어가는 구멍을 뚫어야 한다.

**구현 완료**
- 보내는 쪽 `scripts/oracle_export.py` — 내부망 실행. JSONL + manifest(sha256) 생성.
  `sqlplus` 대신 `python-oracledb` 를 쓴다: 12.1 에 `JSON_OBJECT` 가 없어
  문자열 연결로 JSON 을 만들면 조직명의 큰따옴표 하나에 그 줄이 조용히 깨진다
- 받는 쪽 `src/tybot/orgsync.py` — `sudo -u tybot /opt/tybot/.venv/bin/python -m tybot.orgsync`.
  **Oracle 을 import 하지 않는다**
  (봇 서버에 Oracle 자격증명이 없는 것이 방식 B 의 전부다)
- 테스트 `tests/test_orgsync.py` 21건 — 대부분 "막혀야 하는 경우"

**남은 것**
- [ ] `V_TYSLACK_EMP` 에 `COALESCE(NICKNAME, DISPLAYNAME)` 반영 — 실제 추출에서
      이름이 빈 재직자 3명이 잡혔다(검사 장치가 걸러서 반영은 안 됐다)
- [ ] 내부망 배치 호스트 결정 + cron 등록
- [ ] DMZ `tybot_ingest` SFTP 계정·방화벽 (인프라 요청서 4·5절)
- [ ] `tybot-sync.timer` 등록
- [ ] 문자셋(`NLS_CHARACTERSET`) 확인
- [ ] 조사 끝나면 `.env` 의 `GW_PROBE_USER`/`GW_PROBE_PASSWORD` 삭제 —
      GWUSER 는 `DROP ANY TABLE` 을 가진 강한 계정이라 개발 PC 에도 오래 두지 않는다

**할 일** — [oracle-sync.md](docs/design/oracle-sync.md) 3·4·6절
- `/var/lib/tybot/inbox` 감시 → `sha256` 검증 → 스테이징 → 트랜잭션 1개로 교체
- 행 수가 기존의 90% 미만이면 중단
- 퇴직·폐지는 삭제가 아니라 `active=false`
- `sync_run` 이력 기록, 실패 시 관리 채널 경고(B-02)

**완료 조건**
- [ ] 손상된 체크섬으로 반영 시도 → 거부 + 직전 스냅샷 유지
- [ ] 90% 미만 스냅샷 → 중단
- [ ] 순환 참조 `parent_code` → 반영 전 검출
- [ ] 반영 파일이 `inbox/processed/<날짜>/` 로 이동

**선행 (우리 밖)**
- [ ] 보안: 방화벽 규칙 1건 — [요청서](docs/deploy/infra-request-snapshot-push.md)
- [ ] DBA: `TYSLACK` 스키마 + `TYSLACK_BOT` 계정 (deploy/sql/oracle_tyslack_setup.sql A절)
- [ ] 내부망: 스냅샷 추출·전송 cron ([export SQL](deploy/sql/) 제공됨)

---

## B-05
### Slack 이메일 → 사번 매핑
**우선 중 · 상태 대기 · 의존 B-04**

**할 일**
- `users.info` 의 `profile.email` ↔ `employee.email` 조인 → `user_identity`
- 답변·요약·감사 기록의 발화자 표기에 `이름(사번)` 적용
- 매핑 실패자는 Slack 표시 이름 그대로. **추정 금지**

**완료 조건**
- [ ] **원문의 발화자 표기는 바뀌지 않음**(원문 불변) — 표시 계층에서만 적용
- [ ] 이메일 없음·중복·불일치 각각의 처리 테스트
- [ ] 개인 이메일(사내 도메인 아님)은 매핑하지 않음

**주의** — 비밀번호를 받는 흐름은 만들지 않는다. 이유는
[identity-and-legacy-login.md](docs/design/identity-and-legacy-login.md) 2절.

---

## B-06
### 조직 트리 기반 권한 상속
**우선 중 · 상태 대기 · 의존 B-05**

현재 권한은 채널 멤버십 + 워크스페이스 화이트리스트 + root 플래그다.
`slack_user → org_code` 가 생기면 계층으로 판정할 수 있다.

**할 일** — [db-and-acl.md](docs/design/db-and-acl.md) 4절
- `share_level`(`org_public` / `org_internal` / `restricted`) 도입
- 하향(상위→하위) 기본 허용, 상향은 `org_public` 만, 형제는 차단

**완료 조건**
- [ ] "옆 현장 자료가 안 보인다" 회귀 테스트
- [ ] 조직 정보가 없으면 상속 없이 자기 채널만(막는 쪽 폴백)
- [ ] 기존 3층 권한([access/__init__.py](src/tybot/access/__init__.py))과 충돌 없이 결합

**결정 필요** — `kind` 별 기본값(team=`org_public`, hq=`org_internal`)으로 갈지. 오너 판단.

---

## B-07
### PII 사후 스캔 + 승인 큐
**우선 중 · 상태 대기 · 의존 B-02**

수집 시점 필터를 통과한 PII 를 사후에 찾는다. **봇이 스스로 지우지 않는다.**

**할 일**
- 정기 스캔 → 후보를 관리 채널에 승인 요청
- 승인 시 해당 라인을 `[삭제됨: PII, 승인자, 일시]` **묘비**로 대체
- 삭제 이력을 감사 로그에

**완료 조건**
- [ ] 승인 없이는 원문이 바뀌지 않음
- [ ] 묘비가 남아 "왜 이 원문이 없나"에 답할 수 있음
- [ ] 묘비 처리 후에도 스키마 검사 통과

**주의** — 원문에 손대는 **유일한 예외**다. 자동 실행 경로를 만들지 않는다.

---

## B-08
### 관리 콘솔 (React + FastAPI)
**우선 중 · 상태 진행중 (읽기 경로 완료, 2026-08-25) · 설계: [console.md](docs/design/console.md)**

**지금까지 된 것**
- 화면 6개 (`console-web/`) — 데이터 현황 · 수집 문서 열람 · API 사용량 · 봇 규칙 편집 ·
  배포 승인 · 워크스페이스 관리
- 읽기 API (`src/tybot/console/`) — **DB 없이 아카이브 MD·감사기록에서 만든다.**
  파일럿 규모에서는 그것으로 충분하고, DB 는 문서가 늘어난 뒤 같은 함수 뒤에 캐시로 넣으면 된다
- 콘솔 인증(토큰 / 인증 프록시 헤더), 봇 상태 파일(`heartbeat.py`)
- 화면 ↔ API 배선 완료. 아직 API 가 없는 구역은 화면에 `예시 데이터` 배지가 붙는다

**남은 것** → B-16 (쓰기 API), B-19 (이상 감지)

**✅ 오너 승인됨 (2026-08-25).** "인바운드 금지" 규칙의 의도는 *봇의 자가학습·편향 방지*였고,
콘솔은 사람이 관리하는 경로라 그 축에 걸리지 않는다. `AGENTS.md` 갱신 완료.

단 네트워크 노출은 별개 축입니다. 현재 배포 서비스는 `127.0.0.1` 에만 바인딩하며,
노출 경로와 접근 통제가 정해지기 전에는 바인딩을 바꾸지 않습니다. 승인권자 1인 제한과
원문 편집 경로 없음 조건도 그대로 유지합니다.

**완료 조건(최소)**
- [ ] 노출 경로와 접근 통제를 오너가 승인하기 전까지 루프백 바인딩 유지
- [ ] 승인 권한이 오너 1인으로 제한됨
- [ ] 배포는 자동 검사 통과 + 승인 + 실패 시 되돌리기
- [ ] 콘솔이 원문을 편집할 수 있는 경로가 없음

---

## B-09
### 중앙 아카이브 Git 저장소 연결
**우선 중 · 상태 준비됨**

지금 원문은 서버 로컬(`/var/lib/tybot/archive`)에만 있다. **재생성 불가 자산인데 백업이 없다.**

**할 일**
- 사내(또는 별도) **비공개** 저장소 생성, 배포키는 **쓰기 권한** 필요
- 15분 주기 commit·push (`ARCHIVE_REPO`, `ARCHIVE_PULL_INTERVAL_MIN` 이미 예약됨)
- force push 금지, 충돌 시 사람 개입

**완료 조건**
- [ ] push 실패가 조용히 넘어가지 않음(관리 채널 경고)
- [ ] 저장소가 비공개이고 접근자가 제한됨
- [ ] 개인 계정이 아니라 조직 소유 저장소 (현재 코드 저장소는 개인 계정 — 이관 계획 필요)

**주의** — 원문에는 사내 대화가 그대로 들어 있다. 코드 저장소와 **반드시 분리**한다.

---

## B-10
### 일일·주간 요약 정기 발행
**우선 낮음 · 상태 준비됨 · 의존 B-02**

- 일일 17:30, 주간 금 16:00
- 산출물은 `archive/derived/` 에. **원문에 되먹이지 않는다**
- 요약은 채널이 아니라 관리 채널 또는 파생 파일로

---

## B-11
### 스캔 PDF·구형 hwp 변환
**우선 낮음 · 상태 구현됨(서버 도구 설치·실문서 검증 필요)**

TYBot 수집 계층에서 사전 설치된 kordoc/LibreOffice를 호출한다
([convert.py](src/tybot/archive/convert.py)). 실행 중 패키지 다운로드는 하지 않는다.

- 스캔 PDF: OCR 결과에 원본 확인 안내를 붙인다. 서버의 한국어 OCR 실물 검증은 남았다.
- 구형 `.hwp`: kordoc 미설치 시 명시적으로 실패한다.
- PPT/PPTX: LibreOffice로 PDF 렌더 후 kordoc으로 읽고, 도구가 없으면 PPTX만 기본
  텍스트 파서로 내린다.
- Excel: Hermes 유래 표 렌더러를 `vendor/hermes`로 이관했다. 실제 사내 보고서 골든
  세트의 수치·병합셀·합계 대조는 배포 전 필요하다.

**착수 조건** — 변환본을 근거로 쓸 때의 표시 규칙을 먼저 정한다. 기술 문제가 아니라 신뢰 문제다.

---

## B-12
### 임베딩 검색 (pgvector)
**우선 높음 · 상태 보류 (오너 결정 2026-11-09) · 의존 B-03**

> **2026-11-09 (오너 결정) — 임베딩 활성화 보류.** 서버에서 로컬 모델(LLM·임베딩 모델
> 포함)은 돌릴 수 없고, OpenAI API 도 당분간 쓸 수 없다. 임베딩 프로바이더는 OpenAI
> 하나뿐이고(`PROVIDER_TRANSPORTS`) Anthropic 에는 임베딩 API 가 없으므로 **지금은 벡터를
> 만들 방법이 없다.** 색인·조회 경계와 콘솔·타이머는 그대로 둔다 — 켜진 워크스페이스가
> 없으면 모델 호출 0 이고, 쓸 수 있는 프로바이더가 생기면 어댑터 하나와
> `PROVIDER_TRANSPORTS` 한 줄로 이어진다.
>
> 그동안은 **키워드 검색의 재현율**을 올린다. LLM 으로 동의어를 넓히지는 않는다
> (`intent.py` 문서 동의어 주석 — 묻지 않은 문서가 근거에 섞인다).

> **2026-11-04 (오너 결정) — 우선 낮음 → 높음.** 키워드 검색이 부족하다는 근거가
> 충분히 쌓였다고 오너가 판단해 착수 조건을 충족한 것으로 본다.
>
> 같은 날 DB 실측 기준 현황 — 임베딩·청크는 **아직 없다**.
> - `vector` 타입 컬럼 0개, embed·chunk 이름 테이블·컬럼 0개 (`pgvector` 0.8.6 은 설치만 됨)
> - `raw_line` 108만 1,071행 / 문서 2,921개. **MD 한 줄 = 한 행**이며 청킹 없음
>   (본문 길이 최소 1 · 평균 219 · 최대 11,922자 — 줄바꿈 없는 긴 행이 있어 청크 설계 시 분할 필요)
> - 승인된 요약 `approved_summary_item` 44건 — 텍스트로만 저장, 검색 대상 아님

키워드 검색이 부족하다는 근거는 `qa-log` 의 `reason="no_hits"` 질문 목록이다(B-02 리포트에 포함).
착수 시 그 목록을 기준선으로 남겨 아래 완료 조건의 비교 대상으로 쓴다.

**완료 조건** — 키워드 검색 대비 개선을 수치로 제시. 안 되면 도입하지 않는다.

- [x] 모델·청커·원문 revision을 분리한 pgvector 원장과 현재 완료 revision 불변식
      (`search_embedding_schema.sql`). 배포만으로 모델 호출이나 검색 전환은 일어나지 않는다.
- [x] workspace와 명시적 channel ID 없이는 조회하지 않는 fail-closed 후보 경계.
      결과는 본문이 아니라 원문 경로·revision·offset·hash만 반환한다.
- [x] 청커 결과의 원문 좌표·본문 hash·벡터를 검증하고, 완성 revision만 원자적으로
      현재 상태로 발행하는 writer. 동일 revision은 저장 좌표까지 같을 때만 멱등 성공한다.
- [ ] writer 실제 PostgreSQL 격리 시험 — CHECK·trigger·동시 발행·rollback 기본
      31건은 PostgreSQL 18.6·pgvector 0.8.6에서 통과(2026-11-04). CAS 경쟁 조건
      추가 2건은 해당 커밋 배포 뒤 실제 DB 재검증 대기.
- [x] 현재 ACL·revision을 통과한 source opener만 입력으로 받는 후보 resolver.
      workspace/channel/path·source revision·offset·본문 hash가 모두 같을 때만 본문을 돌려준다.
- [x] channel·attachment 정본 창구와 현재 ACL opener. KST 오늘 자 raw는 제외하고,
      DM 색인은 `kind` 분리 스키마 전까지 거절한다. 정본 판과 청커 판은
      `source-v1:chunk-v1:max=1200:ov=120`처럼 한 revision으로 묶는다.
- [x] 정본 SHA·종류·정규화와 청크의 좌표·본문·덮임을 다시 검증한 뒤에만
      모델 입력과 writer 발행값을 만드는 색인 계획 경계. 본문은 객체 표현에 노출하지 않는다.
- [x] 문서별 모델·정책 revision과 로컬/외부 전송 승인을 호출 직전에 확인하고,
      문서·글자·청크·호출 상한 안에서 one-shot 임베딩과 원자적 writer를 잇는 배치
      조정 경계. provider 선택·운영 스케줄러·자동 재시도는 아직 연결하지 않는다.
- [ ] 진짜 Slack channel ID가 뒤늦게 붙거나 v1 채널명이 바뀐 문서의 옛 좌표를
      감지·retire하고 새 좌표로 재색인. 1:1 좌표 이동 탐지와 새 좌표 발행 후 retire
      경계 및 DB `ready/current`를 재개 지점으로 쓰는 재실행 runner는 구현했다.
      운영 source inventory·DB·provider adapter와 스케줄러 연결은 남아 있다.
- [ ] 검증된 벡터 후보를 기존 키워드 검색 점수와 결합. 원점수를 섞지 않는 shadow RRF
      코어와 같은 snapshot의 복수 가중치 집계 비교는 구현했으며, 자동으로 승자를
      고르지 않는다. 실제 답변 연결과 운영 표본 기준선 대조·가중치 결정은 남아 있다.
- [ ] `answer_issues` 전수 구조 감사에서 `no_evidence`를 기준선으로 고정하되,
      수집 없음·권한 확인 실패·검색 실패를 분리한다. **`no_evidence` 전체를 벡터 검색이
      해결할 건수로 간주하지 않는다.** 본문·좌표를 내보내지 않는 분류/집계 코어와
      CLI는 구현했으며, 운영 QA 로그 전수 실행과 원인 미확인 건의 진단은 남아 있다.
- [ ] 같은 질문·같은 권한·같은 원문 revision에서 키워드 단독과 키워드+벡터 후보를
      대조한다. 재현율·무근거 감소뿐 아니라 지연·비용·잘못 늘어난 후보도 함께 잰다.
      동일 조건이 아니면 거절하고 질문·본문·좌표를 결과에 남기지 않는 shadow 재생/측정
      경계와 복수 가중치 비교, 명시적 임계값 기반 `review_ready` 판정은 구현했다.
      판정은 검색을 활성화하지 않는다. 운영 표본 재생과 가중치 최종 결정은 남아 있다.
- [ ] 청크는 원문 좌표(`workspace/channel/message/file/revision`)를 보존하고, 답변 직전에
      현재 ACL로 원문을 다시 연다. 임베딩 결과나 승인 요약을 사실 근거로 직접 인용하지 않는다.
      벡터 청크→원문 `SearchHit`·`EvidenceRef` 변환과 재검증 경계는 구현했으며,
      답변 파이프라인 연결은 shadow 평가 뒤로 남겨 둔다.
- [ ] 11,922자 같은 긴 행은 고정 길이로 조용히 자르지 않는다. 표·제목·메시지 경계를
      우선하고, 겹침과 원문 offset을 기록해 어느 조각을 읽었는지 역추적 가능하게 한다.
- [ ] 임베딩 모델·차원·정규화·청크 판을 저장한다. 모델 변경은 기존 벡터와 섞지 않고
      별도 revision으로 재색인하며, 미완료 재색인을 검색 완료로 표시하지 않는다.
- [ ] 원문·질문·임베딩을 외부 provider로 보낼 경우 workspace별 명시적 승인과 감사가
      선행한다. 승인 전 기본 경로는 로컬/비활성이고, 실패 시 키워드 검색으로 닫힌다.

- [x] 운영 연결 — 실행 잡(`tybot.embedding_index_cli`, 기본 계획 모드) · 실행 이력 표 ·
      30분 타이머 · 콘솔 「운영 > 임베딩 색인」(모델 등록·활성·외부 승인, 워크스페이스
      승인·미리 보기, 색인 현황, 실행 이력). 켜진 워크스페이스가 없으면 모델 호출 0
      (Claude/2026-11-09). [운영 연결](docs/verification/2026-11-09-embedding-index-operations.md)
- [x] **판정의 transport 대조.** 정책 행의 `transport` 는 사람이 적는 값이라 OpenAI 모델을
      `local` 로 적으면 외부 승인 없이 나갈 수 있었다. `PROVIDER_TRANSPORTS` 로 프로바이더의
      실제 경계를 대조한다(Codex/2026-11-09). 콘솔 저장과 실행 잡도 같은 표로 거절한다
- [ ] 운영 활성화 — 프로바이더 스모크 1회, 모델 외부 전송 승인(**오너 결정**), 첫
      워크스페이스 승인, 배치 관리에서 타이머 사용 시작. **2026-11-09 보류** (위 오너 결정)
- [x] **키워드 검색이 띄어쓰기를 무시한다** (`search_index.COMPACT_BODY` +
      `raw_line_bigm_compact`). 운영 실측(2026-11-09, 110만 줄): 「주간업무보고」 334→498줄
      (「주간 업무보고」 143), 「PF대출」 2,261→2,616(「PF 대출」 347), 「안전점검」 964→1,021.
      회의록·품의서 등 붙여 쓰는 말은 변화 없음. 잡음은 「착공 계획」 19줄 수준(Claude/2026-11-09)
- [ ] 다음 배포에서 `raw_line_bigm`(body 그대로) 인덱스를 지운다. 새 검색은 쓰지 않고
      쓰기 비용만 든다 — 스키마가 코드보다 먼저 나갈 때를 대비해 한 배포만 남겼다
- [ ] `specialist_tools` 의 「n/m 낱말」 표시는 아직 띄어쓰기를 무시하지 않는다.
      후보는 맞게 오고 표시 숫자만 어긋난다

구현·미활성 경계: [2026-11-04 pgvector 기반 작업](docs/verification/2026-11-04-search-embedding-foundation.md).

---

## B-13
### 단일 인스턴스 락
**우선 낮음 · 상태 완료 (2026-08-25)**

`src/tybot/lock.py`. 콘솔이 재기동 권한을 쥐기 전에 필요해서 앞당겨 처리했다.

작업하며 알게 된 것: **이중 기동이 아니어도 파일 경쟁이 이미 가능했다.**
정기 백필(`tybot-collect.timer`)은 봇과 별도 프로세스인데 같은 MD 에 append 한다.
그래서 락을 셋으로 나눴다 — `instance-bot`, `instance-collect`, `archive-write`(ingest 안에서).

`DATABASE_URL` 이 있으면 Postgres advisory 락, 없으면 파일 락으로 동작한다.

**완료 조건**
- [x] 두 번째 프로세스가 즉시 종료되고 이유를 로그에 남김(보유자 pid·호스트·시각 포함)
- [x] 비정상 종료 후 재기동이 막히지 않음 — OS 가 회수하므로 stale lock 자체가 없다
- [x] 봇과 백필이 서로를 막지 않음

**참고** — `instance_lock("bot").acquire()` 처럼 참조를 남기지 않으면 락 객체가 GC 되면서
파일 핸들이 닫혀 락이 조용히 풀린다. 확보한 락을 모듈 레벨에 붙잡아 두는 것으로 막았다.
테스트(`tests/test_lock.py`)가 이걸 잡아냈다.

---

## B-14
### 분류 프롬프트 비용 절감
**우선 낮음 · 완료 (Codex/2026-11-10)**

의도 종류를 늘리면서 분류 프롬프트가 ~900토큰이 됐다. 질문당 약 $0.001.
하루 200질문이면 $0.2 — 아직 무의미한 규모지만 커지면 손본다.

**할 일** — 프롬프트 압축, 또는 규칙 기반으로 먼저 걸러 LLM 호출을 줄이기
(현재 `수집`/`전체수집` 만 LLM 미경유).

**주의** — Haiku 프롬프트 캐싱 최소 길이에 못 미쳐 캐싱은 적용되지 않는다.

완료:

- 단일 `status`·일반 `help`·명시적 `ingest/ingest_all`은 규칙으로 확정해 LLM
  planner 호출을 생략한다.
- 복합 질문과 검색·요약·조언·피드백·memory는 기존 planner를 유지한다. Canvas·첨부·
  폴더 등 읽기 범위 질문도 대화 맥락이 필요하므로 생략 대상이 아니다.
- 관련 회귀시험 196건 통과.

---

## B-15
### Slack 표시 이름 일괄 변경 도구
**우선 낮음 · 상태 보류**

**보류 이유**: 봇 토큰으로는 타인 프로필 변경이 불가능하고, 관리자 사용자 토큰(`xoxp-`)은
워크스페이스 전체 관리 권한을 가진다. 그 토큰을 상시 온라인 프로세스에 두지 않는다.

필요하면 **봇과 분리된 일회성 스크립트**로 한다(관리자 PC에서 실행, 토큰 미저장).
상세: [identity-and-legacy-login.md](docs/design/identity-and-legacy-login.md) 5절.

B-05(이름 표기)로 요구의 실질은 충족되므로, 이 항목은 정책적으로 꼭 필요할 때만 꺼낸다.

---

## B-16
### 콘솔 쓰기 API + 배포·규칙 반영 러너
**우선 높음 · 부분 구현·운영 중 (배포·워크스페이스 관리 완료) · 설계: [console.md](docs/design/console.md)**

읽기 API 는 DB 없이 됐지만(파일이 진실이므로), **쓰기는 둘 곳이 필요하다.**
워크스페이스 등록·승인 요청·이력은 파일이 원본인 자료가 아니라서 파일에 쌓으면
동시 수정·복구·감사 추적이 전부 수작업이 된다. 스키마는 이미 준비돼 있다
(`deploy/sql/console_schema.sql`, **서버에서 문법 검증 아직 안 함**).

**할 일**
- 서버에 PostgreSQL 16 설치 → 스키마 적용 → `DATABASE_URL` 설정
- [x] **콘솔 계정을 `console_user` 테이블로 이관** — 회사 이메일 로그인, 화면에서 계정·권한 관리
- [x] 쓰기 엔드포인트: 워크스페이스 등록/토큰 교체, 배포 승인·반려
- 규칙 승인·반려와 배포 되돌리기
- 배포 러너: 검사 실행 → fast-forward 검증 → pull → 재기동 → 90초 헬스체크 → 실패 시 되돌리기
- 규칙 반영 러너: 파일 교체 + 이전 버전 보관(`harness_version`)

**쓰기 엔드포인트를 붙일 때 — CSRF 방어가 필요하다**
지금은 읽기뿐이라 쿠키 인증만으로 충분하다(`SameSite=strict` 로 다른 사이트에서 요청을 보낼 수 없다).
상태를 바꾸는 POST 를 열면 그것만으로는 부족하다. CSRF 토큰이나 `Origin` 검사를 함께 넣는다.

**먼저 정해야 할 것 — 시크릿 암호화 키를 어디에 두나**
봇/앱 토큰을 DB 에 암호화해 넣기로 했는데(제한 B), 키 보관처가 미정이다.
후보: systemd `LoadCredential`, 서버 파일(0400) + 백업 정책, KMS.
**키가 DB 옆에 평문으로 있으면 암호화한 의미가 없다.**

**완료 조건**
- [x] 임시 기본 계정이 더 이상 쓰이지 않는다
- [ ] 콘솔에서 워크스페이스를 등록하면 봇이 재기동 없이 그 워크스페이스를 잡는다
- [ ] 등록 오류가 그 워크스페이스만 멈추고 다른 봇은 계속 뜬다
- [ ] 저장된 토큰을 다시 읽는 경로가 서버에도 없다
- [ ] `deploy_event`·`archive_read_audit` 에 UPDATE/DELETE 권한이 없다
- [ ] 배포 실패 시 자동으로 직전 상태로 돌아간다

---

## B-17
### 규칙 편집 QA — 수정 전후 답변 비교
**우선 높음 · 상태 구현 완료·서버 검증 대기 (Codex/2026-09-17) · 의존 B-16**

지금은 규칙 MD 를 고쳐도 **봇 답변이 어떻게 달라지는지 반영 전에는 알 수 없다.**
승인하는 사람도, 요청한 사람도 결과를 못 보고 판단한다.

API 문서에서 요청을 보내 응답을 확인하듯, 콘솔에서 규칙을 바꾸고 질문을 한 번 던져
**바뀐 규칙으로 나온 답변**을 바로 볼 수 있게 한다.

**화면 구상**
- 봇 규칙 편집 화면에 `시험 질문` 칸 추가
- 질문을 넣으면 두 답변을 나란히 보여 준다
  - 왼쪽: **현재 규칙**으로 답한 결과
  - 오른쪽: **편집 중인 규칙**으로 답한 결과
- 사용한 근거(출처)와 비용도 함께 — 규칙 변경이 검색 결과까지 바꿨는지 보이게

**설계에서 주의할 것**
- 이 시험 호출은 **실제 LLM 비용을 쓴다.** 사용량에 별도 항목으로 집계하고,
  워크스페이스 상한을 그대로 적용한다. 무제한으로 눌러 볼 수 있으면 안 된다
- 시험 답변을 **아카이브에 저장하지 않는다**(원칙 1 — 요약 재귀 금지).
  감사기록에는 `reason=rule_test` 로 남긴다
- 답변 근거는 **요청자의 권한 범위**로 좁힌다. 시험이라는 이유로 권한이 넓어지면 안 된다
- 편집 중인 규칙은 아직 승인 전이므로 **디스크에 쓰지 않고 메모리로만** 넘긴다

**완료 조건**
- [x] 규칙을 바꾸고 질문 하나로 전후 답변을 비교할 수 있다
- [x] 시험 호출 비용이 사용량에 잡히고 상한에 걸린다
- [x] 시험 답변이 아카이브에 저장되지 않는다
- [x] 승인 화면에서도 요청자가 돌려 본 시험 결과를 볼 수 있다

---

## B-18
### 워크스페이스 안내 절차화 + 화면 캡처
**우선 중 · 상태 준비됨**

`워크스페이스 관리` 화면의 Slack 앱 만들기 안내가 **문장형이라 따라 하기 어렵다.**
줄글 대신 번호가 매겨진 짧은 절차로 바꾼다.

```
전) api.slack.com/apps 에 접속해 Create New App → From an app manifest 를 고릅니다.
    봇을 붙일 워크스페이스를 선택하고, 형식은 YAML 을 선택한 뒤 아래 내용을 붙여넣습니다.

후) (1) api.slack.com/apps 접속
    (2) Create New App → From an app manifest
    (3) 본인이 생성한 워크스페이스 선택
    (4) YAML 선택 후 아래 매니페스트 복사·붙여넣기
```

**할 일**
- 모든 단계를 번호 붙인 짧은 문장으로 분해
- 매니페스트는 **접지 않고 펼친 상태**로 (접혀 있으면 못 찾는다)
- 수정 가능한 값과 **절대 수정 금지** 항목을 분명히 표시
- 2단계에 "Basic Information 에서 **한참 아래로 스크롤**해야 App-Level Tokens 가 보인다" 명시
  — 실제로 여기서 막히는 사람이 많다
- 각 단계에 Slack 화면 캡처 이미지 첨부

**캡처는 사람이 찍어야 한다.** Slack 앱 관리 화면은 로그인해야 보이므로 에이전트가 캡처할 수
없다. 찍어서 `console-web/public/guide/` 에 넣으면 화면에 붙인다.
필요한 컷: ① Create New App 선택 ② 매니페스트 붙여넣기 ③ App-Level Tokens 위치
④ Install to Workspace / Bot User OAuth Token 위치

**완료 조건**
- [ ] 각 단계가 한 문장 이하로 끊어져 있다
- [ ] 매니페스트가 펼친 상태로 보인다
- [ ] 수정 금지 항목이 눈에 띈다
- [ ] 캡처 이미지가 붙어 있거나, 없으면 위치를 글로 정확히 지시한다

---

## B-19
### 이상 사용량 감지 API
**우선 중 · 상태 준비됨**

화면(`API 사용량`, `데이터 현황`)에 이상 감지 영역이 있지만 **아직 예시 데이터다.**
지금은 배지로 그 사실을 표시하고 있다.

**할 일**
- 감지 규칙: 기준선(최근 14일 같은 시각 중위값) 대비 배수, 상한 근접,
  같은 사용자·같은 질문 반복, 수집 중단
- 상태 저장(`anomaly` 테이블) — 확인함/차단됨이 남아야 같은 건이 다시 뜨지 않는다
- 차단(서킷브레이커): 해당 워크스페이스 호출만 멈춘다. 해제는 콘솔에서만

**완료 조건**
- [ ] 감지만 하지 않고 차단까지 한 화면에서 된다
- [ ] 확인 표시한 건이 다시 올라오지 않는다
- [ ] 한 워크스페이스를 막아도 다른 봇은 계속 답한다

---

## B-20
### 임시 기본 관리자 계정 제거
**우선 높음 · 상태 구현 완료·서버 검증 대기 (Codex/2026-09-02) · 코드: `src/tybot/console/auth.py`**

콘솔 계정은 PostgreSQL `console_user`에서 관리한다. 로그인 ID는 회사 이메일이고 비밀번호는
scrypt 해시로만 저장한다. 최초 관리자는 서버 CLI로 만들고, 이후 계정은 관리자 전용 화면에서
게스트·개발자·관리자 역할로 관리한다. 활성 계정이 없거나 DB를 읽지 못하면 콘솔은 기동을 막는다.

**완료 조건**
- [x] 코드에 임시 기본 비밀번호와 폴백 계정이 없다
- [x] 계정 설정이 비면 콘솔이 기동을 멈추고 사유를 로그에 남긴다
- [x] 비밀번호 변경·계정 추가·3단계 권한 관리를 화면에서 할 수 있다

---

## B-34
### 팀 일정 공지 + `/일정` 명령
**우선 높음 · 상태 추출기 완료 · 수신기·명령 미착수**

인계 문서: [schedule-command.md](docs/design/schedule-command.md) — **먼저 읽을 것.**

**끝난 것**
- Oracle 뷰 `V_TYSLACK_SCHEDULE`, `V_TYSLACK_SCHEDULE_FOLDER` (실제 생성됨)
- `scripts/schedule_export.py` + 테스트 28건. live 7건 / reconcile 28건 실제 추출 확인
- `deploy/sql/schedule_schema.sql` 테이블 5개 (실제 DB 적용됨)

**남은 것**
- [ ] 스냅샷 → `schedule_occurrence` 수신기 (`src/tybot/orgsync.py` 를 본뜬다)
- [ ] 발송 잡 — `schedule_delivery` 큐에서 30분/10분 전 공지
- [ ] `/일정` 슬래시 명령
- [ ] 시각이 KST 로 맞는지 사람이 그룹웨어 화면과 대조

**폴더는 하드코딩하지 않는다.** Oracle 폴더 ACL(`SYS_OBJECT_ACL`)의 부서 권한에서
나온다. 그래서 개인 달력(타입이 `Schedule` 인데 실제로는 개인 것)이 저절로 빠지고,
어느 팀에 알릴지가 `org_code` 로 데이터에서 결정된다.

**주의**
- `schedule_occurrence` 를 직접 훑지 말고 항상 `schedule_channel` 과 조인한다.
  빼면 다른 팀 일정이 보인다
- 일정 제목·장소를 MD 아카이브와 로그에 쓰지 않는다
- 제목·장소는 종료 7일 후 NULL 이 된다. 비어 있음을 정상으로 처리한다
- 수신기는 `horizon_start`~`horizon_end` **범위 안에서만** 누락을 삭제로 판정한다

---

## B-33
### 그룹웨어 알림 → Slack DM 중계
**우선 높음 · 상태 설계 완료(착수 전) · 의존 B-05(사번↔Slack 매핑)**

설계·실측: [notify-relay.md](docs/design/notify-relay.md) — **먼저 읽을 것.**
그룹웨어가 사내 메신저로 보내던 결재·업무 알림(`COVI_SMART4J.MSG_SND`)을
봇이 Slack DM 으로도 전달한다.

**절대 하지 말 것 — `MSG_SND.SND_Y_N` 을 'Y' 로 바꾸지 않는다.**
그건 기존 메신저의 소비 표시다. 두 소비자가 같은 플래그를 쓰면 각 알림이 둘 중
하나에게만 가고, "가끔 메신저 알림이 안 온다" 로 나타나 추적이 매우 어렵다.
읽기만 하고 진도는 우리 DB(`notify_watermark`)에 따로 기록한다.

**착수 전 검증(여기가 갈림길)** — `MSG_ID` 가 고정폭 0 패딩이고 시간순 증가인지.
맞으면 PK 인덱스로 훑을 수 있어 COVI 에 인덱스를 추가할 필요가 없다.
아니면 `WRITE_DATE` 기준으로 바꿔야 하고, 그러면 인덱스 추가(DBA 작업)가 필요하다.
`MSG_SND` 인덱스는 PK 하나뿐이고 행이 200만이다.

**전달 경로** — 이미 신청한 SFTP 규칙을 그대로 쓰고 주기만 30초로 줄인다.
inbox 하위 `notify/` 폴더. **신규 방화벽 규칙 0건.**

**할 일**
- `scripts/notify_export.py` (내부망) · `src/tybot/notify.py` (봇 서버)
- `notify_watermark` · `notification` 테이블 (설계 문서 4절 DDL)
- 밀린 알림 폭탄 방지: 6시간 초과분은 요약 1건, 1인당 개별 10건 상한
- `RCV_USER` 는 쉼표로 여러 명이 들어온다(13,987건). 분리해서 1행 1명

**완료 조건**
- [ ] 같은 `MSG_ID`+수신자를 두 번 보내지 않음 (PK 제약 + 테스트)
- [ ] 매핑 없는 사번은 보내지 않고 `no_account` 로 남김 (추측 금지)
- [ ] 알림 내용이 MD 아카이브에 저장되지 않음
- [ ] 로그에 제목·URL 평문이 남지 않음
- [ ] 봇 6시간 정지 후 재기동 시 개별 발송 폭탄이 없음

---

## B-35
### 콘솔 TLS — nginx 앞단으로 옮기기
**우선 높음 · 구성 완료·서버 적용 대기 (Claude/2026-09-22) · 의존 없음**

2026-09-01 에 콘솔을 사내망 전체에 열었다(`--host 0.0.0.0`, 오너 승인).
**평문 HTTP 다. 임시 상태로 두기로 한 것이며, 이 항목이 그 약속이다.**

**지금 무엇이 노출되나**
- 로그인 비밀번호가 요청 본문에 평문으로 흐른다
- 세션 쿠키가 매 요청마다 평문으로 흐른다. 주워 담으면 로그인 없이 그 사람 행세가 된다
  (`HttpOnly`·`SameSite=strict` 는 브라우저 안의 공격을 막는 장치이지 네트워크 도청을 막지 못한다)
- 이 화면은 **아카이브 원문 열람**·환경설정 변경·배포 승인을 쥐고 있다

사내망은 '아무나 못 들어오는 곳'이지 '아무도 못 보는 곳'이 아니다.
스위치 미러링·감염된 PC 한 대·ARP 스푸핑이면 같은 구간의 트래픽을 볼 수 있다.

**할 일**
- nginx 를 앞에 두고 443 에서 TLS 종료 → `127.0.0.1:8787` 로 프록시
- `tybot-console.service` 를 `--host 127.0.0.1` 로 되돌린다
- `CONSOLE_COOKIE_SECURE=1` 을 켠다. **TLS 를 붙인 뒤에 켠다** — 그 전에 켜면
  쿠키가 전송되지 않아 로그인이 안 된다
- 인증서: 사내 CA 발급이 1순위. 없으면 자체 서명으로 시작해도 평문보다 낫다

**구성 (2026-09-22 완료)**
- [x] nginx 설정 — [`deploy/nginx/tybot-console.conf`](deploy/nginx/tybot-console.conf).
      443 TLS 종료 → `127.0.0.1:8787`(TYBot) · `127.0.0.1:8788`(PF). 80 은 308 로 넘긴다
- [x] `tybot-console.service` 를 `--host 127.0.0.1` 로 되돌림
- [x] 적용 순서를 unit 주석과 [`docs/design/pf-console.md`](docs/design/pf-console.md) §8 에 박음
      — **`CONSOLE_COOKIE_SECURE=1` 은 TLS 뒤에.** 먼저 켜면 쿠키가 안 가서
      「비밀번호가 틀렸다」 처럼 보인다
- [x] 회귀 시험 — `tests/test_pf_isolation.py`
- [x] **배포가 콘솔을 잠그지 않게** — `install.sh` 의 `console_bind_guard`.
      nginx 가 콘솔을 받고 있지 않으면 예전 바인딩을 유지하고 크게 알린다.
      2026-09-22 에 배포 버튼 한 번으로 콘솔 접속이 끊겼다(문을 닫는 쪽만 적용됨)

**완료 조건 (서버에서 확인)**
- [ ] `curl -sI http://<서버>:8787/` 가 접속되지 않음(콘솔이 밖에 안 열려 있음)
- [ ] `curl -sI http://<서버>:8788/` 가 접속되지 않음(PF 콘솔도 마찬가지)
- [ ] HTTPS 로 로그인되고 쿠키에 `Secure` 가 붙음
- [ ] 평문 80 접속이 443 으로 넘어감

**그때까지 함께 지킬 것**
- **B-20(임시 기본 계정 제거)이 선행이다.** 열린 채로 공용 계정이 남아 있으면 사내 누구나 들어온다
- 방화벽에서 8787 출발지를 필요한 대역으로 좁힌다

---
## B-36
### 봇 체계 확정 — 마스터 TYBot + 전문 봇
**우선 높음 · 상태 설계 완료(2026-09-02, 오너 결정) · 의존 없음**

설계: [`docs/design/bot-hierarchy.md`](docs/design/bot-hierarchy.md)

TYBot 이 마스터다. 저가 모델(Haiku 급)이 **어느 전문가에게 물을지만** 정하고,
권한 판정(`can_access`)과 근거 추출은 **코드가 소유**한다. 전문가는 우리가 권한 필터한
텍스트만 받고 문장만 돌려준다 — 출처는 우리가 붙인다.

이것이 B-28 의 「A 는 하지 않는다」 와 어긋나 보이지만, 판단이 뒤집힌 것이 아니라
**경계가 옮겨졌다.** 인젝션으로 라우팅을 흔들 수는 있어도 권한을 넘을 수는 없다.
최악은 「엉뚱한 전문가에게 물어 답이 부실한 것」 이고 그것은 되돌릴 수 있다.

**만들 것**
- [ ] 마스터 판정 — 질문 + 스레드 맥락 + 전문가 목록 → 독립형 질문 + 전문 능력 + 전문가 키
- [ ] 전문가 목록은 **코드가** 만든다. 질문 본문에서 이름을 읽지 않는다
- [x] 의도 분해와 전문 능력 판정을 한 번의 구조화된 마스터 판정으로 합친다(B-44, 2026-09-14)
- [x] 신뢰도 문턱 아래나 라우터 장애에서도 마스터가 업무 답변을 대신하지 않는다(B-44, 2026-09-14)
- [ ] `gateway/providers/` 옆에 전문가 어댑터. **출처·저장·권한을 만질 수 없게** 인터페이스를 좁힌다
- [ ] `qa_log` 에 라우팅 판정과 어느 전문가가 만든 문장인지 기록
- [ ] 계약 위반을 **테스트로** 막는다(어댑터가 출처를 붙이거나 아카이브에 쓰면 실패)

**선행** — B-27(골든셋). 라우팅을 넣기 전에 지금 답변 품질을 고정해야 회귀를 잡는다.

---
## B-37
### 요약 검토 승인 흐름 — Hermes 흡수
**우선 높음 · 후보·승인·Canvas 구현 완료 · 운영 Slack 검증 대기 · 의존 B-36**

**운영 미발송 조사 진행중 (Codex/2026-10-15).** 오너가 TYBot 요약 검토 DM을
받지 못한다고 보고했다. 공유 PF Hermes RPC의 Q&A 성공과 예약 검토 발송은
별도 경로다. `tybot-review-dm.timer` → `daily_review` → 활성 `channel_reviewer`
→ 후보 생성/Canvas → 워크스페이스 TYBot 토큰 DM 순서로 서버 증거를 확인한다.
Master 없는 워크스페이스는 현행 발송 코드의 `load_workspaces()` 기반 client가
없을 수 있으므로 지원 여부를 따로 판정한다. 아직 서버 원인·수정 완료로 보지 않는다.

2026-10-15 운영 증거: 타이머는 정상 실행. TYIT slack_ai프로젝트는 13시부터
대상이며 10월 14일 15:03 Haiku 호출(출력 13토큰) 후 `no-accepted-candidate`,
이후 같은 날은 `no-candidates`였다. 현재 경로는 공유 PF Hermes RPC가 아니다.

**오너 추가 결정: 정상 0건도 검토자에게 상태 DM을 보낸다.** 기존의 "보낼 것이
없으면 보내지 않는다" 규칙을 예약 요약 검토에는 적용하지 않는다.

- [x] 모델 빈 결과·원문 없음·검증 탈락·기처리·실패 백오프를 구분하는 진단 코드 보강
      (Codex/2026-10-15, 배포 전). 제안/통과 건수와 탈락 사유 코드만 로그에 남긴다.
- [x] 동일 원문 중복 호출을 막되 같은 날의 새 원문은 예산·간격·동시 실행 제한 아래 재검토
      (Codex/2026-10-15, 코드 구현·배포 전: 15분 간격, CLI 단일 실행 잠금)
- [x] 정상 0건·오류 상태 DM, 채널/검토자/날짜별 영속 중복 방지, 후보 발송과 승인 권한
      이력 분리. 0건 알림 뒤 새 후보 발송을 막지 않는다 (Codex/2026-10-15, 코드 구현·운영 검증 전)
- [x] PF Hermes 검토 후보 RPC worker 구현·공유 격리·취소·계약 시험 (Claude `50b4afd`, Codex 독립 재검증)
- [x] Python RPC client·예약/소급 검토 배선·원문 독립 검증·콘솔 진단 인계 (`145b3be`, Claude 서버 적용 확인)
- [x] Linux credential/capability 왕복과 6개 workspace health 확인 (Claude 서버 인계)
- [ ] 실제 모델 정상 후보·정상 0건/오류 DM·중복 방지 운영 검증
- [ ] 검토 모델 예산을 Q&A와 분리한 수정 배포·단일 채널 재검증 (Codex/2026-10-15, 로컬 구현)

분담/입출력 계약: [Claude 인계](docs/verification/2026-10-15-hermes-review-rpc-claude-handoff.md).
후보가 0건이어도 읽기/생성 장애이면 정상 "요약할 내용 없음"으로 알리지 않는다.
상태 DM에는 별도 `summary_review_status_delivery` 테이블 적용이 필요하다.
검증 탈락 구간은 커서를 넘기지 않으며, 소급 검토도 그 상태를 전체 읽기 완료로
오인하지 않는다. 발송 미확정은 자동 재발송하지 않고 확인 대상으로 남긴다.
검증(2026-10-15): 전체 pytest 4522 passed / 71 skipped / 7 warnings
(Windows guard subprocess 디코딩 경고), 이후 최신 검토 관련 시험 179 passed,
`ruff check src tests scripts` 통과. Linux DB 신규 테이블/권한과 실제 DM은 미검증.
연결 후 독립 검증: Node review 43건, Python worker 계약 17건, 검토 client/생성/상태 DM/
gateway 관련 최신 185건 통과. 직전 전체 회귀는 4587 passed / 72 skipped / 7 warnings
(Windows guard 인코딩 경고)이며 이후 rollout 기본 OFF 검사도 관련 시험으로 확인했다.
worker가 보고한 모델이 gateway
단가표에 없거나 응답 유실로 사용량이 미확정이면 보수적인 비용 추정치를 기록한다.
이는 실제 청구액이 아니다. 운영 전 모델 단가 등록/추정 차단 가능성을 확인해야 한다.

설계: [`docs/design/summary-review.md`](docs/design/summary-review.md)
구현 점검: [`docs/verification/2026-09-07-hermes-summary-review.md`](docs/verification/2026-09-07-hermes-summary-review.md)

지금은 원문을 쌓고 **자동 compaction** 한다. 사람이 보는 자리가 없다.
바꾼다 — 봇은 **후보만** 올리고 검토자가 확정한다.

자동 요약의 위험은 틀리는 것이 아니라 **틀린 채로 조용한 것**이다. 그 숫자는 다음
질문의 근거가 되고, 한 번 굳으면 원문과 구별되지 않는다. Hermes 는 요약표 금액이
어긋난 것을 두 달 뒤에야 손으로 발견했다 — 에러는 나지 않았다.

**흐름**
1. 채널 개설자가 **검토자와 보낼 시각**을 정한다(기본 08:00)
2. 검토자 DM 에 건별로 — 요약 / 후보 / **근거 원문**. 요약하지 말고 그대로 보낸다
3. `맞다` → 반영 · `틀렸다` → **정정 사항 필수**, 반영 안 함 · `나중에` → 만기 필수

**만들 것**
- [x] `channel_reviewer` — 채널별 검토자·시각(`/채널` 에 붙인다)
- [x] 채널 생성 시 개설자를 기본 검토자로 등록하고 기본 시각을 명시한다 —
      검토자 칸은 **필수**다(선택으로 두면 안 정한 채널이 쌓인다). 저장 실패는
      DM 으로 말한다 — 채널은 만들어졌는데 검토가 안 물린 상태다
- [x] 후보 생성 — Hermes 계약으로 숫자·일정 / 새 쟁점 / 끝난 쟁점을 생성한다
- [x] 후보 DB — 채널·원문 watermark·근거 스냅샷·상태·버전·발송 이력을 저장한다
- [x] **근거 대조** — 핵심 주장과 수치를 원문에서 찾지 못하면 후보에서 뺀다
- [x] 정규화 함수는 **한 곳에만.** 후보 생성과 화면이 같은 함수를 부른다
- [x] KST 발송 실행기와 systemd service/timer — `tybot-review-dm`. 하루에 한 번은
      **타이머 주기가 아니라 발송 이력**(`review_digest_sent`)이 보장한다.
      첨부 검수가 먼저 이 경로를 탄다(`kind='attachment'`). 요약 후보는 같은 시각·
      같은 이력 테이블에 `kind='summary'` 로 얹는다 — 각자 타이머를 기르면 검토자가
      하루에 DM 을 두 번 받는다
- [x] 검토 DM(Block Kit)과 Canvas 링크, 맞다·틀렸다·나중에 버튼을 제공한다
- [x] 검토 결과를 피드백·감사 기록에 append-only로 남긴다
- [x] 정정은 직접 반영하지 않고 피드백으로만 보존한다. 다음 회차 후보가 다시 근거 대조를 거친다
- [x] 여러 검토자의 동시 응답은 조건부 UPDATE로 첫 확정만 반영한다
- [x] 승인 요약은 별도 파생 저장소에 두고 `raw/`와 답변 검색 근거에서 제외한다
- [x] 콘솔의 요약 검토 현황 capability와 API를 실제 스키마 준비 상태에 맞춰 켠다
- [x] **검토자 없는 채널을 헬스 체크에 올린다** — `/채널 상태` 가 이름·봇 참여·수집·
      검토자·첨부·관리 권한을 한 화면에서 본다(`src/tybot/channel_health.py`).
      콘솔 헬스 체크(`channels_without_reviewer`)는 워크스페이스 전체를 본다
- [ ] 채널 목록 전체를 훑는 `/채널 상태 전체`(운영자용) — 지금은 실행한 채널만 본다
- [x] DB 조회 실패를 “누락 0건”이 아니라 검토 시스템 장애로 진단한다
- [x] Canvas 생성·권한·DM 실패와 `ambiguous` 회차를 콘솔에서 구분한다
- [x] TYBot 생성 Canvas가 아카이브·백필에 재수집되지 않는 회귀 테스트를 둔다
- [x] 검토 관련 스키마를 `apply-schema.sh` 배포 절차에 포함한다
- [ ] 실제 Slack 액션·타이머·재시작·중복 실행을 포함한 통합 테스트

**지켜야 할 선**
- 대화형 요약은 즉시 답변할 수 있지만 저장하지 않는다. 채널 자동 요약만 사람 승인을 거친다
- 승인 요약은 **별도 파생 문서**다. 원문 메시지 블록과 `raw/`는 건드리지 않는다
- 승인 요약도 사실 답변의 검색 근거로 쓰지 않는다. 승인과 원문 여부는 다른 속성이다
- 정정 사항은 피드백 로그에만. **답변 근거로 쓰지 않는다**(원칙 7)
- 「틀렸다」 는 그 후보를 버리는 것이고 **그 자리를 영구히 덮는 것이 아니다.**
  다음 회차에 또 어긋나면 다시 올라온다
- 검토자가 없으면 **반영하지 않는다.** 자동 반영으로 물러서지 않는다

**정규화 함정** — Hermes 가 다섯 번 걸렸다: 백틱·별표·따옴표(실측 440·141·25건),
여러 줄 인용, 모델이 `...` 로 건너뛴 인용, 글머리표(2,053건 중 120건),
이스케이프된 따옴표(**양쪽이 함께 틀려** 갈림 검사가 못 잡음).
`·`(U+00B7)와 `-` 는 **지우지 않는다** — 문장 구분자라 지우면 엉뚱한 원문을 보여준다.

---
## B-38
### 팀 개발자가 전문 봇 배포 — 저장소가 다를 때
**우선 중 · HTTP v2 기반 1~7단계 구현 완료 · 실행 배선/운영 검증 대기 · 의존 B-36**

설계: [`docs/design/specialist-deployment.md`](docs/design/specialist-deployment.md)
2단계 구현 명세: [`docs/design/specialist-runtime-v2.md`](docs/design/specialist-runtime-v2.md)

전문 봇은 팀마다 개발자가 다르고 **저장소도 다를 수 있다.** 지금 전문가는 마스터
프로세스 안의 파이썬 코드라, 팀 코드를 우리 저장소에 넣고 우리 릴리스를 기다려야 한다.

### 무너지는 자리 셋
| | 무슨 일이 나는가 |
|---|---|
| 릴리스 결합 | 프롬프트 한 줄 고치려고 마스터 전체 테스트를 통과하고 봇을 재시작 |
| 의존성 충돌 | 팀 A 라이브러리가 팀 B 와 안 맞으면 `pip install` 한 번에 봇이 안 뜬다 |
| 자격 노출 | 같은 프로세스라 남의 코드가 DATABASE_URL·Slack 토큰·아카이브를 읽는다 |

셋째가 결정적이다. 계약(`execute`)은 **출력만** 검사한다 — 같은 프로세스에서
무엇을 읽었는지는 막을 방법이 없다.

### 결론
**pip 패키지로 저장소만 가르는 안(B)은 하지 않는다.** 위 세 문제 중 둘이 그대로
남는다. 겉으로 깔끔해 보여 가장 고르기 쉬운 오답이다.

**저장소가 다른 것은 정해진 조건이다.** 정할 것은 무엇을 주고받는가뿐이고, 그것은
그 능력의 값이 어디 있는지에 달렸다.

1. **프롬프트 계약** — 값이 프롬프트·판정 규칙에 있으면 **파일을 버전으로 받아**
   우리 모델로 우리 근거에 대고 돌린다. 런타임 의존이 없고 **근거가 밖으로 나가지
   않는다.** 그 팀이 계속 개발하는 것이 이득이 된다 — 버전을 올려 가져오면 된다
2. **HTTP 서비스** — 값이 그쪽 코드·모델·색인에 있을 때. 그 팀이 엔드포인트를
   만들어야 하고, 그건 설정이 아니라 **그쪽 개발 항목**이다
3. **MCP 도구** — 조회만 필요할 때. 훨씬 싸다. 먼저 이걸로 되는지 묻는다

### Hermes 는 1번으로 시작한다 (2026-09-07 정정)
처음에 「첫 전문가 Hermes 는 우리가 만든다」 로 적었는데 **틀렸다.** Hermes 는 다른
팀이 만들었고 지금도 그 팀이 개발 중이며, **Node.js** 라 파이썬 프로세스 안의
어댑터가 될 수 없다. 같은 저장소 단계가 애초에 없었다.

소스를 보면 값이 모델이 아니라 **판정 규칙**에 있다 — `src/prompts/*.md` 4개,
`ingest/summary.js`(후보 뽑는 규칙), `ingest/verify.js`(근거 대조 fold).
모델 가중치가 아니라 글과 규칙이라, 우리 모델로 돌려도 같은 판정이 나온다.

`fold.md` 를 계약에 따로 넣는다. Hermes 는 그 정규화가 관문과 화면에서 갈려 멀쩡한
근거가 「원문에서 못 찾음」 으로 버려지는 사고를 **다섯 번** 겪었다. 우리가 다시
구현하면 여섯 번째가 된다.

HTTP 로 넘길 때 **반드시 받아야 하는 보장** — Hermes 가 자기 아카이브를 참조하지
않는다. 없으면 그쪽 원문 지식이 섞이고 거기에 **우리 출처가 붙는다**(권한 유출인데
출처가 위장돼 추적조차 안 된다). 프롬프트 계약에서는 우리가 돌리므로 이 조건이
아예 성립하지 않는다.

### 2단계에 필요한 것
- [x] 격리 실행·배포 상세 설계 — Podman, Unix socket, 불변 image digest, 무시크릿
  builder, 승인·활성화·자동 차단·롤백과 HTTP v2 계약
- [x] `specialist_source` · `specialist_build` · `specialist_deployment` · 암호화된
      runtime secret 스키마. 임의 `endpoint_url` 은 받지 않고 socket 경로는 key에서 계산
- [x] Unix socket `http` 전송 어댑터 + HMAC + HTTP v2 와이어 계약 검사
      (지금 `_validated_text` 와 같은 출력 불변식 유지)
- [x] Git/ZIP 검역, 무시크릿 Node.js builder, OCI digest와 SBOM 생성
- [x] 고정 Podman/systemd 템플릿과 root deploy helper. 콘솔에는 Podman·shell 권한 금지
- [ ] **켜기 전 실물 찔러 보기** — 정해진 요청 하나를 보내고 계약을 지키는지 본다.
      `health`·`error_code`·`last_checked_at` 자리가 이미 있다. 문서로 알리고 사람이
      리뷰로 잡는 방식은 팀이 늘어나는 만큼 놓친다
- [ ] **응답 버전을 승인된 image manifest와 대조한다.** 응답값으로 DB 버전을 갱신하지
      않고, 불일치는 계약 위반으로 폴백한다
- [ ] 되돌리기는 **배포를 타지 않는다** — `state='disabled'` 로 즉시.
      남의 코드가 이상하게 답할 때 기다릴 수 있는 시간은 몇 초다
- [ ] Rocky staging에서 파일·자격·네트워크 격리와 장애 폴백 통합 검사

### 지키는 선
- 관리형 전문 봇은 **외부 포트 없이 Unix socket만** 쓴다. 향후 팀 서버를 직접 호출하는
  원격형을 추가한다면 그때는 HTTPS와 별도 인프라 승인이 필수다
- 방향은 **마스터 → 전문가 한쪽뿐.** 그쪽이 우리에게 인바운드를 열면 아카이브를
  직접 가져가는 통로가 생긴다
- 전문가가 보고한 비용은 **우리 상한의 근거로 쓰지 않는다.** 우리 상한은 우리가
  쓴 것에만 걸린다(라우팅 모델 호출은 우리 비용이라 그대로 잡힌다)
- 근거 유출은 기술로 못 막는다. `specialist_workspace` 로 범위를 좁히고,
  `authorization_id` 를 남겨 「무엇이 그쪽에 갔나」 를 되짚을 수 있게 한다

- [x] 전문 봇 등록 화면 — 공개 GitHub 릴리스의 계약 가져오기, 키 · 담당
  워크스페이스 · 코드 등록 어댑터 · 라우팅 설명. 외부 코드는 실행하지 않고 승인 시
  동일 태그를 다시 검증한다
  (설명은 라우터 프롬프트에 실린다)
- [x] 계약 ZIP 직접 업로드 — 2MB 상한, 경로·파일 종류·압축률·선언 목록 검사,
  bundle/artifact SHA-256과 30분 서버 서명으로 승인 요청 변조 차단
- [x] 새 독립 저장소 시작 템플릿 — `templates/specialist-bot/`. 현재 지원되는
      프롬프트 계약 v1만 제공하며 로컬·CI 계약 검사를 포함한다
- [ ] 배포는 **자기 워크스페이스 것만**
- [ ] 계약 검사를 CI 에 — 어댑터가 출처를 붙이거나 아카이브에 쓰면 테스트 실패.
  사람 리뷰로만 잡으면 팀이 늘어나는 만큼 놓친다
- [ ] 전문가별 사용량·비용을 `api 사용량` 화면에 분리

---
## B-39
### 공식 법령 조회 도구 — 외부 MCP 연동
**우선 중 · 상태 조사 완료·B-55 선행 도구로 확정 · 의존 B-36**

Messages API 에 MCP 커넥터가 있다(서버측 MCP). API 호출로 가능하다.

```python
betas=["mcp-client-2025-11-20"],
mcp_servers=[{"type": "url", "url": "https://...", "name": "law"}],
tools=[{"type": "mcp_toolset", "mcp_server_name": "law"}],
```

- **두 쪽을 다 줘야 한다.** `mcp_servers` 만 주면 검증 오류다
- MCP 도구는 programmatic tool calling 과 함께 못 쓴다
- 플랫폼별 가용성 확인 필요(Bedrock/Vertex/Foundry)

**선** — MCP 는 **외부 법령을 읽는 데만** 쓴다. 사내 자료를 MCP 로 내보내지 않는다.
외부 서버에 우리 원문을 보내면 원칙 5(PII)와 권한 경계가 그 서버 운영자에게 넘어간다.
법령은 외부, 사실 관계는 우리 아카이브다. 이 항목은 조회 도구까지만 소유하며,
적용 후보·준수 체크리스트를 작성하는 전문 봇은 B-55가 소유한다. 두 근거 집합은
마스터의 승인된 pipeline에서만 결합한다.

확장 설계: [전문 봇 확장: Clio·공식정보 조사·법령 준수 분석](docs/design/specialist-expansion-clio-research-legal.md)

---
## B-40
### 검색을 DB 인덱스로 — `raw_line` 이 만들어져 있고 비어 있다
**우선 높음 · 상태 색인·검색 완료 · 측정 대기 · 의존 없음**

> 사내 기술자 제안(2026-09-02): "채팅을 md 가 아니라 DB 로 저장하면 인덱싱이
> 빠르지 않겠나". **확인해 보니 절반이 이미 만들어져 있고, 쓰이지 않는다.**

### 지금 실제 상태

| | 있는가 | 쓰이는가 |
|---|---|---|
| `raw_line` 테이블 (workspace·channel·doc_path·line_no·speaker·body) | O | **X** |
| pg_bigm 인덱스 (2글자 한국어 부분일치, 실측 0.2~0.3ms) | O | **X** |
| 색인기 (`INSERT INTO raw_line`) | **X** | — |
| 검색 | `ArchiveStore.search()` 가 **모든 MD 를 파이썬으로 훑는다** | O |

`src/tybot/archive/store.py` 의 지금 검색:

    for doc in self.visible_docs(ctx):      # 파일 전부 파싱
        for line in doc.raw_lines:          # 줄 전부 순회
            score = sum(1 for t in tokens if t in hay)   # 토큰 포함 개수

문서가 늘면 선형으로 느려지고, **점수가 토큰 포함 개수뿐**이다 — 최근성·구절·
바이그램이 없다. 헬스 체크의 「근거를 찾은 답변 35%」 에 이쪽 몫이 있을 것이다.

### 그래서 답은 「DB 로 옮긴다」 가 아니다

**원문(MD)과 색인(DB)은 다른 것이고, 둘 다 필요하다.**

| | 원문을 MD 로 두는 값 | 색인을 DB 로 두는 값 |
|---|---|---|
| 감사 | git 이력이 곧 「누가 언제 무엇을 바꿨나」 | — |
| 권한 | 디렉터리·저장소 단위 ACL(원칙 3) | — |
| 복구 | DB 를 잃어도 원문이 남는다. **역방향은 성립하지 않는다** | 언제든 재빌드 |
| 검토 | 사람이 읽고 PR 로 본다(원칙 1·B-37) | — |
| 검색 | 선형 스캔 | 2글자 0.2~0.3ms |
| 조인 | 불가 | 조직·사번·일정과 함께 질의 |

원문을 DB 로 옮기면 **인덱싱이 빨라지지 않는다**(색인은 이미 DB 로 갈 수 있다).
대신 위 왼쪽 칸을 전부 잃는다. `raw_line` 주석에 이미 적혀 있다 —
「MD 에서 재빌드 가능」. 그 방향을 지키는 것이 설계다.

### 한 것 (2026-09-04)
- [x] 색인기 `src/tybot/search_index.py` — 멱등(`content_sha`), 10분 타이머
- [x] `ArchiveStore.search()` 가 색인을 먼저 보고, **못 보면 파일 스캔으로 폴백**
- [x] 점수: 구절 일치 가점 + **최근순 정렬**. 예전에는 점수 다음이 파일명이라,
      같은 점수면 옛 줄이 근거로 붙었다(1억 → 3억 정정 채널이 그 경우)
- [x] 권한은 코드가 — 색인에는 **이미 통과한 채널 목록만** 넘긴다(원칙 3)
- [x] 색인 지연을 헬스 체크에. DB 를 안 쓰는 설치는 경고하지 않는다
      (고칠 수 없는 경고가 늘 켜져 있으면 아무도 안 본다)
- [x] 경로는 **아카이브 뿌리 기준 상대 경로** — 절대 경로면 개발 PC 와 서버가 달라
      매칭이 전부 실패하고, 오류 없이 파일 스캔으로 조용히 되돌아간다

### 2026-11-09 — 후보 선택 결함 수정 (Claude)
「원본 MD 를 잘 못 찾는다」 는 오너 보고의 원인. 낱말 중 **하나라도** 든 줄을 최근 순으로
500줄 자르던 탓에, 흔한 낱말이 끼면 낱말을 모두 가진 옛 줄이 점수를 받기 전에 버려졌다.
실측(110만 줄): 「자금 보고」 모두 맞는 2,635줄 중 0줄, 「기성 현장」 3,219줄 중 2줄이
후보에 남았다. 또 `ILIKE` 와 인덱스 없는 `speaker` 때문에 모든 검색이 전체 스캔(5~7초)이었다.
- [x] 후보를 두 단계로 — 모두 맞는 줄(최근 순) → 남은 자리만 일치 수 순 (`_ranked_candidates`)
- [x] `LIKE` + 영문 대소문자 세 표기로 pg_bigm 인덱스 사용, `raw_line_speaker_bigm` 인덱스 추가
- [x] 검색어 끝 조사 떼기(「기성률은」→「기성률」, 남는 말 2자 이상일 때만)
- [ ] 배포 후 같은 질문으로 전후 비교(아래 「측정」)

### 남은 것
- [ ] **측정** — 전환 전후를 같은 질문으로 재고 「근거를 찾은 답변」 비율을 본다
- [ ] 재색인 명령(콘솔). 스키마 변경 뒤 되돌릴 길
- [ ] 문서가 다시 쓰인 뒤 남는 옛 행 정리(`content_sha` 가 달라 새 행이 들어온다)
- [ ] 채널 가중치 — 질문한 사람의 소속 채널을 앞세울지

### 측정 먼저
`scripts/check_search_index.py --compare` 가 이미 있다. **전환 전후를 같은 질문으로**
재고, 「근거를 찾은 답변」 비율이 실제로 오르는지 본다. 안 오르면 원인은 검색이 아니라
아카이브에 자료가 없는 것이고, 그때는 수집을 봐야 한다.

---
## B-41
### 첨부 문서를 답변이 실제로 읽는가
**우선 높음 · 상태 변환 개선 완료(2026-09-07) · 승인 운영 대기 · 의존 없음**

진단: `scripts/diagnose_attachments.py`

「봇이 첨부파일을 못 읽는다」 는 피드백에 **원인 넷**이 섞여 있었다. 넷 다 오류를
내지 않는다 — 답변은 정상적으로 나가고 숫자만 없다.

| 원인 | 상태 |
|---|---|
| 수식 칸이 비었다 | **고침.** `data_only=True` 는 캐시된 값만 준다. 계산 없이 저장된 파일은 합계 행이 이름만 남았다 → 값이 없으면 수식을 보인다 |
| 표의 합계가 잘렸다 | **고침.** 400줄에서 앞부터 자르던 것을 20,000줄 + 가운데 접기로. 꼬리가 합계다 |
| csv 도 같은 문제 | **고침.** 텍스트 경로(200줄)도 같은 값·같은 방식으로 |
| 원본이 검수 대기다 | **고침(2026-09-11).** 첨부는 수집 시 자동 변환한다. OCR·PII 검사를 통과한 이미지는 같은 채널의 권한 있는 질문에서만 시각 입력으로 사용하고, 실패·미지원 항목은 담당자 DM과 콘솔 진단에 표시한다 |

상한을 올려도 **답변 프롬프트는 커지지 않는다.** 근거로 들어가는 것은 검색이 고른
줄뿐이다(`AnswerEngine._max_hits`). 올리는 값은 「검색이 그 행을 찾을 수 있게」 이고,
비용은 아카이브 크기와 색인이다. 3,000행 파일 실측: 176KB · 1.2초.

**매크로 코드는 넣지 않는다.** 코드는 사실이 아니고, 근거로 쓰이면 「그렇게 계산하기로
되어 있다」 를 「그렇게 계산됐다」 로 읽게 된다. 있다는 사실만 남긴다.

### 첨부 명령을 없앤 이유 (2026-09-11, 오너)

> "사용자는 이 첨부 파일이 승인이 필요한지도 모를거고 실패한지도 모를거야.
> 사용자가 능동적으로 `/첨부` 명령어를 입력해서 승인을 하는것도 좋지 않은 구조고."

당겨 가는 방식은 게이트가 아니라 정체였다. 지원 문서는 수집 시 로컬에서 자동
변환하고 검사 완료된 텍스트만 아카이브에 넣는다. 원본은 아카이브 밖 격리 저장소에
보존한다. 2026-09-11 추가 결정에 따라 PNG/JPEG/WebP는 로컬 OCR과 PII 검사를 먼저
통과시킨 뒤, 사용자가 해당 파일을 질문했고 동일 워크스페이스·채널 권한 검사를 통과한
경우에만 시각 입력으로 보낸다. 변환 실패·PII 거절·동명이 파일은 자동 전송하지 않는다.

변환 결과와 실패는 **밀어 준다** — 채널 검토자와 담당자에게 정해진 시각에 그날
몫을 DM으로 보내고(`tybot-review-dm.timer`, `src/tybot/daily_review.py`), 실패·미지원
항목은 콘솔의 수집 > 아카이브 진단에도 표시한다. 둘 다 없으면 보내지 않고 그 사실을
로그에 남긴다.

### 남은 것
- [x] 자동 변환 운영 — 지원 문서는 즉시 변환하고 검사 완료 텍스트를 근거로 사용
- [x] 제한적 이미지 시각 질의 — OCR·PII 검사와 채널 ACL을 통과한 원본만 전송
- [ ] 배포 후 실측 — 변환 결과·실패 DM이 검토자와 채널 담당자에게 실제로 도착하는지
- [ ] 콘솔에 검토 현황(오늘 보낸 건수·미검토 건수)을 올린다
- [ ] 재색인 — 상한을 올리기 전에 수집된 문서는 여전히 옛 상한에서 잘려 있다(6건)
- [ ] 배포 실측 — kordoc 4.12.0·LibreOffice 설치 후 기존 실패 문서를 일괄 재변환

---
## B-42
### TYBot·Hermes 공통 기능의 단일 책임화
**우선 높음 · 상태 준비됨 · Hermes 변경 가능 시 착수 · 의존 B-37, B-38**

최신 Hermes 소스는 `subbots/hermes/`에 있다. 수집 제거와 PF/TY 공용 모드 전환은
[B-72](#b-72)를 최우선으로 진행한다. 먼저 양쪽 기능을 목록화하고 계약 테스트를 고정한 다음, 같은 책임을 두 구현에
남기지 않는다. 단순히 파일을 지우는 작업으로 시작하면 요약 검토나 재귀 차단이 조용히
사라질 수 있다.

### 소유권 기준

| 기능 | 최종 소유자 |
|---|---|
| Slack 채널 원문 수집·소급, 첨부 원본/변환 정본, revision | Archiver |
| TY 사용자·워크스페이스 ACL, 근거 도구, 전문가 선택·발송 | TYBot |
| PF 직접 호출의 사용자 권한·출처 재검증 | PF Hermes 진입점 + 권한 있는 Archiver reader |
| TYBot-사람 DM 원문 인계·보존 | TYBot 생산자 + Archiver 소비자 |
| 검토 발송·승인·감사 | 워크스페이스별 진입점 한 곳; TY는 TYBot, PF는 Hermes (B-72에서 계약 확정) |
| 요약 후보 생성, 요약 전용 정규화·주장/수치 대조 | Hermes 계약 |
| 요약 문장 작성과 정정 지시 반영 | Hermes 계약 |
| 승인 요약의 파생 저장소와 원문 검색 분리 | TYBot |

TY 전문 봇 모드에 Hermes의 Slack 수집·자체 아카이브·사용자 권한 코드를 가져오지
않는다. PF 직접 호출 모드의 권한 판정은 TYBot 없이도 유지하되 Archiver 근거의
권한·출처 계약과 맞춘다. 반대로 TYBot의 기존 자동 compaction이나 요약 후보 생성 코드는 Hermes 계약이
동일한 회귀 검사를 통과하고 운영 전환된 뒤 제거한다. 전환 전에는 구 경로를 끄는 기능
플래그를 두고 한 채널에서 두 요약기가 동시에 실행되지 않게 한다.

### 할 일

- [ ] TYBot과 Hermes의 수집·요약·검증·저장·발송 기능 대응표를 함수 단위로 작성
- [ ] Hermes의 정규화, 잘림 감지, 인용 대조 사례를 언어 독립 계약 픽스처로 고정
- [ ] TYBot 공통 기능과 Hermes 요약 기능 사이의 요청·응답 계약 버전 확정
- [ ] 양쪽 구현 중 어느 쪽을 제거할지 함수별 결정하고 제거 사유 기록
- [ ] 기존 TYBot 자동 요약 경로에 기능 플래그와 사용 중단 로그 추가
- [ ] 같은 원문 watermark에 후보가 한 번만 생성되는 통합 테스트
- [ ] Hermes 실패 시 다음 승인 전문 봇을 시도하고, 없으면 명시적으로 실패하며 요약 후보를 확정하지 않는 테스트
- [ ] 승인 요약과 Hermes 출력이 원문 아카이브·검색 색인으로 재유입되지 않는 테스트
- [ ] 운영 전환 뒤 사용되지 않는 TYBot 요약 코드와 Hermes 자체 수집 경로 제거 (B-72)

### 완료 조건

- 공통 기능마다 운영 구현이 하나이고 소유자가 문서와 코드에서 일치한다
- Hermes 없이도 Archiver 원문 수집과 TYBot ACL·상태 응답·출처 처리·검토 감사가 동작하며, 근거 기반 업무 답변은 전문 봇 unavailable로 닫힌다
- TY 전문 봇 Hermes는 TYBot의 권한 도구 없이 Slack 원문에 접근할 수 없다; PF 직접 호출 Hermes는 별도 권한 있는 reader만 사용한다
- Hermes 버전을 되돌려도 원문과 검토 이력은 변하지 않는다

---
## B-43
### 채널 권한 DB 통합과 콘솔 전체 채널 관리
**우선 높음 · 상태 설계됨 · 착수 대기 · 의존 B-08, B-23, B-37**

현재 요약 검토자는 PostgreSQL `channel_reviewer`에 있지만, TYBot으로 만든 채널의 개설자와
위임된 수정 담당자는 `STATE_DIR/channel-owners.json`에 있다. Workspace Admin/Owner 여부는
Slack `users.info`에서 실시간으로 확인한다. 이 상태로는 콘솔과 봇이 같은 권한 정보를 일관되게
조회할 수 없고, 여러 프로세스나 서버에서 JSON 갱신이 갈릴 수 있다.

### 권한 기준

| 역할 | 채널 수정 | 수정 담당자 지정 |
|---|---:|---:|
| Slack Workspace Admin/Owner | 워크스페이스 전체 | 가능 |
| 채널 개설자(Slack creator 또는 TYBot 기록) | 해당 채널 | 가능 |
| 위임된 TYBot 수정 담당자 | 해당 채널 | 불가 |
| 요약 검토자 | 검토·첨부 승인만 | 불가 |
| `CHANNEL_ADMIN_USERS` 전역 운영자 | 전체 | 가능 |

Slack의 채널별 Channel Manager는 공개 bot Web API에서 목록을 조회할 수 없으므로 자동 동기화
대상으로 간주하지 않는다. Slack 역할과 TYBot 수정 담당자는 화면에서 명확히 구분한다.

### 구현 계획

- [ ] `channel_manager` DB 테이블에 workspace, channel ID, 사용자, 역할(owner/manager),
      enabled, 지정자, 지정·해제 시각을 저장하고 삭제 대신 사용 중지
- [ ] 기존 `channel-owners.json`을 드라이런 후 멱등 이전하며 원본 파일은 운영 검증 전 보존
- [ ] 봇의 개설자·담당자 조회를 DB 저장소로 전환하고 DB 장애 시 권한을 넓히지 않음
- [ ] `channel_reviewer`와 새 권한 테이블을 채널 ID 기준으로 함께 조회하는 관리자 API 제공
- [ ] 콘솔 `채널 관리`에서 워크스페이스, 수집 상태, Slack 채널명, 개설자, 수정 담당자,
      검토자, 발송 시각을 검색·필터링
- [ ] 관리자는 수정 담당자·검토자·발송 시각을 변경하고 비활성화할 수 있게 하되,
      채널 이름 변경은 기존 표준 이름 검증을 그대로 통과
- [ ] Slack에서 사라졌거나 봇이 접근할 수 없는 채널은 삭제하지 않고 상태로 구분
- [ ] 모든 지정·해제·이름 변경을 `console_audit_event`에 남기고 사용자 ID 외 업무 본문은 기록 금지
- [ ] 콘솔 역할과 Slack Workspace Admin 역할을 혼동하지 않도록 API와 화면에 각각 표시
- [ ] 동시 수정, 다른 워크스페이스 접근 차단, DB 장애, JSON 이전 롤백을 테스트

### 완료 조건

- 봇과 콘솔이 같은 DB 권한 기록을 사용하고 JSON 파일 신규 쓰기가 없다
- Workspace Admin/Owner는 워크스페이스 전체 채널을 수정할 수 있다
- 위임 담당자는 채널을 수정할 수 있지만 다른 담당자를 만들 수 없다
- 검토자와 수정 담당자의 역할이 화면·API·감사 기록에서 분리된다

---
## B-44
### 마스터 판단·전문 봇 전용 답변 오케스트레이션
**우선 긴급 · 상태 보완 완료·Linux/운영 검증 대기 (Codex/2026-09-14) · 의존 B-36, B-27a**

보완 설계: [`Hermes 연동 동작 복구와 품질 비교`](docs/design/hermes-integration-fidelity.md)

구현 순서: 도구 연결 복구 → 후속 질문 전달 → 권한 내 검색·읽기 → 업무별 출력 조정 →
라우팅 통합. 분류 신뢰도 미달은 추가 설명 요청으로, 실행 장애는 제한된 후보 체인으로
처리한다. 다른 부서 Hermes와의 품질 동등성은 아직 검증되지 않았다.

설계: [`docs/design/master-specialist-orchestration.md`](docs/design/master-specialist-orchestration.md)
선행 검증: [`docs/verification/2026-09-13-master-specialist-routing-review.md`](docs/verification/2026-09-13-master-specialist-routing-review.md)

오너 결정에 따라 마스터 TYBot은 같은 스레드의 맥락을 해석하고 전문 능력과 봇을
판단하지만, 근거 기반 업무 답변은 작성하지 않는다. 현재의 intent planner와 전문 봇
LLM router를 하나의 구조화된 판정으로 합치고, 전문 봇 실패 시 마스터 직접 답변으로
접히는 경로를 제거한다.

### 할 일

- [ ] DB의 `execution_mode`를 런타임 전문 봇 객체에 보존하고 행 매핑 테스트 추가
- [ ] 실제 어댑터·ToolBox 연결을 검증하고 tools에서 prompt로의 묵시적 강등 제거
- [ ] 초기 검색 0건에서도 권한 내 탐색을 허용하고 단일 첨부 후속 질문 범위는 유지
- [ ] 세 문장 고정과 재검색 금지 규칙을 작업별 출력·검색 예산으로 교체
- [ ] DB rules와 파일 규칙의 실제 적용 출처·버전 확인
- [ ] 직접 어댑터와 마스터 포함 경로의 동일 자료 비교 및 다른 부서 비교 가능 여부 기록
- [ ] `MasterDecision`/`MasterTask` 구조와 JSON 계약 구현
- [ ] 이전 사용자 질문과 주제를 풀어 쓴 `standalone_question`을 전문 봇에 전달
- [ ] 의도 분해와 전문 능력 판정을 한 번의 LLM 호출로 통합
- [ ] capability와 승인 레지스트리에 따른 결정적 전문 봇 선택
- [ ] 전문 봇 실패 시 같은 capability 후보 체인과 명시적 unavailable 구현
- [ ] 요약·검색·분석·권고의 마스터 LLM 직접 답변 제거
- [ ] 시각 근거를 전문 봇 계약에 포함하고 마스터 우회 경로 제거
- [ ] 성공과 모든 실패 판정을 QA record/decision ID로 연결
- [ ] 기존 마스터 폴백 테스트를 새 비답변 불변식으로 교체
- [x] Codex 검증 보완: 신뢰도 0 fail-closed, 검색 지침 통일, task별 추적 및 실패 상태 분리

보완 결과와 운영 확인 항목: [2026-09-14 검증 보고서](docs/verification/2026-09-14-master-specialist-orchestration-codex-review.md).

### 완료 조건

- 후속 미수금 질문이 독립형 질문으로 Hermes에 전달된다
- 같은 주간 보고 질문은 같은 레지스트리에서 일관되게 Hermes로 간다
- 전문 봇 없음·오류·낮은 신뢰도·timeout·계약 위반에서 마스터 업무 답변 호출이 0이다
- 채널 질문은 현재 채널 밖으로 넓어지지 않고 DM만 허용 채널을 통합한다
- 텍스트와 시각 근거 모두 전문 봇만 답변하며 TYBot은 검증과 출처 부착만 수행한다
- 전체 pytest, Ruff와 콘솔 빌드가 지원 환경에서 통과한다

---
## B-30
### 투표 마감 자동 반영 · 명령 늘리기
**우선 중 · 상태 준비됨 · 코드: `src/tybot/polls.py`, `src/tybot/poll_view.py`**

`/투표` 를 만들었다(2026-08-27, 미커밋). 남은 것과 다음 명령들.

**투표에서 남은 것**
- **마감 시각이 지나도 메시지가 그대로 남는다.** 누가 버튼을 누르는 순간에만 다시 그려진다.
  지금은 마감 후 누르면 "이미 마감된 투표입니다" 안내와 함께 메시지가 갱신되므로 기능은
  맞지만, 아무도 누르지 않으면 채널에는 열린 것처럼 보인다.
  → 정기 잡(`tybot-collect.timer` 옆)에서 만료된 투표를 훑어 `chat_update` 하는 쪽이 맞다.
  `polls.list_polls()` 가 이미 목록을 준다
- 투표 목록·삭제 명령(`/투표 목록`) — 오래된 투표 파일 정리
- 결과를 스레드에 정리해 남기기(원문 아카이브가 아니라 채널 메시지로)

**다음 명령 후보** (`/채널`, `/투표` 와 같은 패턴으로 만든다)
- `/일정` — 회의 시간 잡기. 투표와 겹치므로 투표를 재사용할지 검토
- `/할일` — 채널 단위 체크리스트
- `/찾기` — 아카이브 검색을 명령으로(지금은 멘션으로만 가능)

**명령을 늘릴 때 지킬 것**
1. 도메인 로직은 `src/tybot/<기능>.py` 에 두고 **Slack SDK 를 import 하지 않는다.**
   그래야 Slack 없이 테스트된다(`polls.py` / `poll_view.py` 가 그 예)
2. Slack 배선(`@app.command`, `@app.view`, `@app.action`)만 `slack/pilot.py` 에 둔다
3. 상태는 `<STATE_DIR>` 아래에 둔다. **아카이브에 쓰지 않는다**(원칙 1)
4. 매니페스트를 **두 곳** 고친다 — `docs/pilot/slack-app-manifest.yaml` 과
   `console-web/src/components/SetupGuide.tsx`. `tests/test_manifest_sync.py` 가 대조한다
5. 한글 명령과 영문 예비 명령(`/ty-*`)을 같이 등록한다 — 한글 입력이 막힌 환경 대비

---

## B-31
### 콘솔 선택 의존성 설치를 배포에 포함
**우선 중 · 상태 대기(콘솔을 그 서버에서 돌릴지 결정 필요)**

콘솔 백엔드는 선택 의존성이다(`pyproject.toml` 의 `console` extra: fastapi·uvicorn·psycopg).
**`deploy/install.sh` 는 이 extra 를 설치하지 않는다.** 그래서 지금 서버에서는
`tybot-console.service` 가 뜨지 않는다(2026-08-27 확인. 봇만 운영하기로 함).

손으로 설치하면 **다음 배포 때 되돌아갈 수 있다** — `install.sh` 가 매번 `pip install -e` 를
다시 실행하므로, extra 를 넣지 않은 명령이 덮어쓴다. 그게 이 항목의 요지다.

**할 일** — 콘솔을 그 서버에서 돌리기로 정하면
- `deploy/install.sh` 의 설치 명령을 `.[console]` 로 바꾼다.
  또는 `TYBOT_WITH_CONSOLE=1` 같은 스위치를 두어 콘솔 서버에서만 켠다
- `requirements.txt`(운영 고정 버전)에 fastapi·uvicorn 버전을 박는다.
  지금은 extra 에 하한만 있어서 서버마다 다른 버전이 깔릴 수 있다
- 오프라인 설치용 `deploy/wheelhouse.sh` 에도 콘솔 의존성을 포함시킨다

**관련 사실** — `tests/test_console_api.py` 는 fastapi 가 없으면 건너뛴다(`importorskip`).
그래서 의존성이 없어도 배포 게이트는 통과한다. 다만 **콘솔을 운영하는 서버에서 의존성이 빠지면
콘솔 테스트 42개가 조용히 skip 된다** — 배포 로그의 `skipped` 개수를 봐야 알 수 있다.
콘솔을 정식 운영하기로 하면 그 skip 이 실패로 잡히게 조여야 한다.

**완료 조건**
- [ ] 배포 후에도 콘솔 의존성이 유지된다(재배포로 사라지지 않는다)
- [ ] 콘솔 운영 서버에서 콘솔 테스트가 skip 되지 않는다
- [ ] 인터넷 없는 서버에서도 설치된다(wheelhouse 포함)

---

## 완료된 것 (참고용 이력)

| 항목 | 커밋 |
|---|---|
| 파일럿 봇 · 아카이브 파이프라인 · 의도 분류 | `11a8932` |
| LLM 의도 분류 + 규칙 폴백 | `2e745e2` 이전 |
| 판단·권고(advice) 경로 | `ced47c6` |
| 감사 기록 + 자동 배포 타이머 | `898799c` |
| 멀티 워크스페이스 + 크로스 열람 화이트리스트 | `2e745e2` |
| 권한 3층 (채널멤버십 / share_with / root) | `d78d64d` |
| 첨부 문서 변환 + 스레드 답글 백필 | `aefe4cc` |
| Oracle 연동 설계 + 인프라 요청서 | `df0c5d4`, `2ce94c8` |
| 백로그·인계 체계 + 도구무관 커밋 가드 + 린트 규칙 고정 | (이번 커밋) |
| `memory` 의도 — "이전 답변 기억나?" 오분류 수정 | `221fb2d` |
| B-01 정리 잡 (스키마·밀림 점검, 읽기 전용) | `4d98f61` |
| 채널 규칙 기반 자동 수집(초대 없이 참여) + 조직코드 기록 | `5a06501` |
| 캔버스 수집(방어적) — **실환경 검증 필요 → B-21** | (이번 커밋) |

---

## B-21
### 캔버스 수집 실환경 검증
**우선 높음 · 상태 준비됨 · 담당 제안: Codex**

구현은 됐지만 **실제 Slack 캔버스로 돌려보지 못했다.** 공식 문서에서 "캔버스 본문을 돌려주는
전용 메서드"를 찾지 못해 파일 다운로드 경로로 구현했고, 응답 형식(마크다운/HTML)과
`canvases:read` 스코프 필요 여부가 미확인이다.

**코드 QA 보강 (2026-08-27, Codex)** — 비지원 MIME·바이너리·API 실패는 미변환으로 막고,
내용 해시 기반 수집 키로 동일 스냅샷 멱등성을 보장했다. 실시간·수동·정기 수집의 채널 규칙도
같은 경계로 통일했다. 가짜 클라이언트 테스트는 통과했지만 아래 실환경 확인은 여전히 필요하다.

검증 절차와 실패 시 수정 지점: [검증 문서 E절](docs/verification/2026-08-25-collection-rules.md)

**완료 조건**
- [ ] 테스트 채널 캔버스로 `@tybot 수집` → `[캔버스본문:...]` 줄이 원본과 일치
- [ ] `canvases:read` 스코프를 빼고도 되는지 / 반드시 필요한지 확정
- [ ] 응답이 마크다운인지 HTML 인지 기록하고 `canvas.py` 주석의 가정 수정
- [ ] 실패 시 `[캔버스:미변환]` 로만 남고 원문이 오염되지 않음을 확인

**설계 의도** — 확인 못 한 형식은 **추측해서 파싱하지 않는다.** 잘못 뽑은 텍스트가 원문에
들어가면 되돌릴 수 없으므로, 미변환으로 남기는 쪽이 항상 안전하다.

---

## B-22
### 캔버스 편집 실시간 반영
**우선 낮음 · 상태 대기 · 의존 B-21**

지금은 `수집` 명령·정기 백필 시점의 **스냅샷**만 남는다. 캔버스가 수시로 편집되면
최신 내용이 아카이브에 늦게 반영된다.

- `file_change` 이벤트 구독 검토(캔버스도 파일이므로 올 가능성)
- 편집이 잦으면 스냅샷이 계속 쌓인다 → 같은 내용은 멱등 처리로 걸러지지만,
  **변경분만 남기는 방식이 필요한지** 판단 필요

**주의** — 원문은 append only 다. 이전 스냅샷을 지우고 갱신하는 방식은 쓰지 않는다.

---

## B-23
### 표준 업무 채널 생성 바로가기·명령
**우선 높음 · 상태 진행중 (코드 완료·Slack 반영 대기, Codex/2026-08-27) · 의존 없음**

비공개 채널은 봇이 사후 발견하거나 자가 참여할 수 없으므로, 수집 대상 채널은 TYBot이
표준 이름으로 직접 생성한다. 공개 채널과 비공개 채널 모두 같은 두문자 규칙을 적용한다.

**할 일**
- 전역 바로가기 `업무 채널 만들기`와 `/채널 생성`이 같은 한국어 모달을 연다
- `본부·실·팀·현장·프로젝트` 선택과 조직명·조직코드·업무명으로 표준 이름을 조립한다
- 생성 요청자와 선택한 참여자를 초대하고 요청자를 논리적 채널 관리자로 기록한다
- `/채널 이름변경`은 최초 생성 요청자 또는 승인된 관리 사용자만 실행한다
- 앱 매니페스트·Pro 플랜 운영 절차와 재설치 필요 사항을 문서화한다

**완료 조건**
- [ ] 공개·비공개 채널 생성 모두 TYBot이 처음부터 멤버다
- [x] 규칙 밖 이름은 API 호출 전에 거부한다
- [x] 이름 변경 권한이 없는 사용자는 봇 권한을 대신 쓸 수 없다
- [x] Socket Mode를 유지하며 새 인바운드 포트를 열지 않는다
- [x] 모달·명령·소유권 저장 단위 테스트

**코드 QA (2026-08-27)** — 전체 `303 passed`, `ruff check` 통과. 첫 항목은 각 워크스페이스
앱에 갱신 매니페스트를 적용·재설치한 뒤 실제 공개/비공개 채널을 하나씩 만들어 확인한다.

---

## B-24
### 관리자 환경변수 설정 화면
**우선 높음 · 상태 완료 (Codex/2026-08-27) · 의존 B-08**

서버 환경파일 전체를 자유 편집하지 않고, 워크스페이스 관계와 봇 동작에 필요한 허용 항목만
관리 콘솔에서 설정한다. 시크릿 원문은 이 API가 읽거나 반환하지 않는다.

**할 일**
- admin 전용 `환경변수 설정` 메뉴와 API
- `ROOT_WORKSPACES`·`CROSS_WS_READ`·워크스페이스 라벨 편집
- `REALTIME_INGEST`·`AUTOJOIN_CHANNELS`·`REPLY_IN_THREAD` 편집
- 관리 오버레이 파일 원자 저장, 변경 감사 로그, 봇 재시작 요청
- Origin/CSRF 검사

**완료 조건**
- [x] guest/developer와 미인증 요청은 설정 조회·수정 모두 차단
- [x] API 응답·감사 로그에 토큰/API 키가 포함되지 않음
- [x] 모르는 워크스페이스나 자기 자신 크로스 열람은 저장 전에 거부
- [x] 기존 `/etc/tybot/tybot.env`와 원문 아카이브를 수정하지 않음
- [x] 저장 후 봇이 관리 오버레이를 읽고 재시작

---

## B-26b
### 복합 기억 질문의 하위 워크스페이스 조회 누락
**우선 높음 · 상태 완료 (Codex/2026-08-27) · 의존 B-07**

`이전 답변 기억나? 그리고 전산팀은 무슨 일이 있어?`처럼 기억 여부와 업무 조회가 한 메시지에
들어오면 memory 응답만 반환하던 문제를 수정했다. 기억 질문과 별도 질문을 분리하고, 명시된
워크스페이스의 원문만 요약 근거로 전달한다.

**완료 조건**
- [x] 순수 기억 질문은 기존 memory 응답 유지
- [x] 복합 질문의 별도 업무 질문을 버리지 않음
- [x] 명시된 워크스페이스 외의 원문을 요약 근거에 섞지 않음
- [x] root·화이트리스트 권한 필터는 답변 생성 전에 그대로 적용

---

## B-25
### 콘솔 '배포' 버튼 — 서버 터미널 없이 최신 코드 반영
**우선 높음 · 상태 완료·운영 사용 중 (2026-09-16) · 의존 B-08**

매번 서버에 SSH 로 들어가 `git pull` + `install.sh` 를 치는 것이 번거롭다는 요청.

**절대 하지 말 것 — 콘솔이 직접 명령을 실행하게 만들기.**
배포는 `git pull` + `/opt` 쓰기 + `systemctl restart` 로 전부 root 다. 콘솔은
`User=tybot` 으로 돌고 웹에 노출된 표면이다. 거기에 root 실행 권한(sudo·polkit·setuid)을
주면 콘솔 취약점 하나가 서버 장악이 된다. **파일 기반 요청으로만 연결한다.**

### 이미 만들어진 것 (봇측, 이 항목의 절반)
| 파일 | 역할 |
|---|---|
| `src/tybot/deploy_request.py` | 요청 생성·소비, 상태 읽기/쓰기, 쿨다운·중복 차단 |
| `deploy/deploy-runner.sh` | root 러너. flock 직렬화 → `update.sh` 호출 → 상태 기록 |
| `deploy/tybot-deploy.path` | `deploy-request.json` 생성 감지 |
| `deploy/tybot-deploy.service` | 러너 실행(root). 브랜치·경로가 **유닛에 고정** |
| `tests/test_deploy_request.py` | 12건 |

`update.sh` 가 테스트 게이트를 이미 갖고 있다 — **테스트 불통 커밋은 배포되지 않고
운영 프로세스는 그대로 유지된다.** 자동 배포의 유일한 안전장치이므로 우회하지 말 것.

### 구현 내용
1. `PUT /api/deployment/request` — `role=admin` 만. CSRF 검증 후 고정된 배포 요청 파일을 생성한다.
   ```python
   from ..deploy_request import request_deploy
   result = request_deploy(actor=session.user, note=body.note or "")
   # result["ok"] 가 False 면 result["reason"] 을 그대로 화면에 띄운다
   ```
2. `GET /api/deployment` — 요청과 실행 상태를 합쳐 시크릿 없는 콘솔용 상태만 반환한다.
   `state` 는 `idle | queued | running | ok | failed | skipped`.
3. UI: 버튼 + 진행 표시. `running` 이면 폴링(3~5초). `failed` 면 `message` 와
   `journalctl -u tybot-deploy -n 50` 안내를 함께 보여준다.
4. **브랜치·저장소·경로를 파라미터로 받지 않는다.** 받으면 임의 코드 실행이 된다.
5. 감사기록: 누가 눌렀는지 남긴다(요청 파일의 `actor` 가 러너 로그에 찍힌다).

### 서버 활성화
```bash
sudo systemctl enable --now tybot-deploy.path
```
현재 `WITH_CONSOLE=1` 설치에서는 자동 활성화한다.

### 검증 체크리스트
- [x] developer/guest 계정은 배포 API가 403
- [x] 연속 클릭 시 두 번째는 쿨다운 사유가 화면에 뜬다
- [x] 테스트 실패 커밋 배포는 `failed` 로 끝나고 운영 봇은 이전 버전으로 계속 동작
- [x] 새 커밋이 없을 때 → `skipped` 상태 계약
- [x] 배포 상태 JSON 에 토큰·키가 없다
- [x] 요청 API가 브랜치·저장소·경로를 받지 않는다

### 대안 (콘솔 작업 없이 지금 되는 것)
`sudo systemctl enable --now tybot-update.timer` — 업무시간 10분마다 자동 배포.
버튼이 필요한 이유는 "지금 즉시" 반영뿐이다.

---

## B-26
### 답변 파이프라인 2단계 — 도구 호출 + 난이도 기반 모델 승급
**우선 높음 · 상태 준비됨 · 의존 B-27(골든셋 먼저)**

1단계(완료)에서 라벨 1개 -> 하위질문 N개로 바꿨다. 2단계는 **어떤 능력을 쓸지 LLM 이
정하게** 한다. 지금은 하위질문마다 코드가 경로를 고정한다.

```
질문 -> [저가 모델] 도구 선택 + 난이도 판정
     -> 도구 실행(코드가 실행, 권한도 코드가 적용)
     -> [난이도에 따라 저가/고급 모델] 근거로 답변 1개
```

도구(전부 **읽기 전용**): 아카이브 검색 / 기간 스캔 / 봇 상태 / 정책 설명 / 워크스페이스 목록

### 지켜야 하는 선 — 어기면 '하지 않기로 한 것' 에 걸린다
| 선 | 이유 |
|---|---|
| 도구는 읽기 전용. 수집·채널 생성·설정 변경은 LLM 재량 밖 | 아카이브 원문은 사람이 쓴 텍스트다. 그것을 읽는 모델에 쓰기 도구를 주면 프롬프트 인젝션이 곧 권한이 된다 |
| ACL 은 LLM 이 내용을 보기 **전에** 코드가 적용 | 권한을 모델 판단에 맡기면 원칙 3(막는 쪽이 기본값)이 무너진다. 권한 범위가 도구 인자로 넓혀질 수 없어야 한다 |
| 출처 검증은 생성 **후** 코드가 | 원칙 2. 출처 없는 문장은 내보내지 않는다 |
| 정규식 폴백 유지 | 모델 장애(예: 401) 때 `상태`·`도움말` 은 답해야 한다 |

### 비용
현재 질문당 2회 호출(분해 + 답변). 도구 루프로 1~3회 늘어난다. 저가 모델 계획 +
고급 모델 최종 조합으로 질문당 약 $0.01 추정. 난이도 판정으로 단순 질문은 저가 모델에서 종료.

---

## B-27
### 답변 검증 — 두 갈래로 나눴다

> **2026-09-02 갱신.** 원래 한 항목이었다. 그런데 「실제 질문 30건」 은 **실사용이
> 쌓여야** 만들 수 있고, 질문을 우리가 지어내면 우리 상상을 측정하는 골든셋이 된다.
> 개발 단계에서 막히는 자리라 갈랐다.

### B-27a — 불변식 회귀 하네스 · **완료**
**코드: `tests/test_answer_invariants.py` (11건)**

자료가 0건이어도 검사할 수 있는 것만 본다. 답이 좋았는지가 아니라 **봇이 규칙을
지켰는지**다 — 그것들은 배관이라 지어낸 질문으로도 잡힌다.

| 보는 것 | 안 보는 것 |
|---|---|
| 출처가 붙었는가(원칙 2) | 답이 정확한가 |
| 권한 밖 자료가 새지 않았는가(원칙 3) — 채널명·현장코드·금액 | 요약이 잘 됐는가 |
| 근거 0건에 답을 지어내지 않는가 | 어느 표현이 더 나은가 |
| 모델 장애 때 폴백이 도는가 · 폴백이 민감도를 느슨하게 하지 않는가 | |

**만들면서 찾은 결함 두 개**
1. `Router` 에 **폴백이 없었다.** 프로바이더 하나가 죽으면 답변이 통째로 실패했다 —
   헬스 체크의 「오류로 끝난 질문 22%」 의 유력한 몫. `LLM_FALLBACK_MODELS` 로 고쳤다
2. 헬스 체크가 **오류율만** 말하고 무슨 예외인지 안 말했다. 볼 때마다 같은 조사를
   처음부터 다시 하게 만든다. `topErrors` 를 추가했다(예외 클래스명뿐이라 안전)

하네스에 **변이 검사**를 하나 넣었다 — 출처 줄이 근거와 무관하게 항상 붙는다면 위의
검사는 아무것도 지키지 않는다. 근거를 뺐을 때 출처도 사라지는지 함께 본다.

### B-27b — 골든셋 (실제 질문 30건)
**우선 높음 · 상태 진행중 (전수 구조 감사 보강/2026-11-04) · 의존 없음**

2026-11-04 오너 결정: B-12 착수 기준선을 만들기 위해 실제 질문·답변 전수 구조 감사를
먼저 돌린다. `answer_issues`는 실패·타임아웃·빈 답변·출처 없음·장시간·대량 검색·
부분 범위 누락을 전수 집계하고, 근거 있는 성공 답변은 최신 표본을 사람이 원문 좌표와
대조한다. 상세 원문은 보호된 운영 패킷에만 두고 저장소·시험·문서에는 옮기지 않는다.

OOM처럼 QA 행을 쓰기 전에 프로세스가 죽는 장애는 이 패킷만으로 잡히지 않는다.
systemd 재시작·커널 OOM 기록을 같은 시간축으로 결합하는 운영 진단은 별도로 남긴다.

측정 도구: `scripts/measure_specialist.py` (2026-09-07)

`qa-log` 의 **실제 질문**을 마스터·전문가 양쪽으로 다시 돌려 대조한다.
「어느 답이 더 좋은가」 는 재지 않는다 — 기계가 판정할 수 없고, 판정한 척하면
그 숫자를 보고 잘못된 결정을 하게 된다.

| 재는 것 | 왜 |
|---|---|
| **근거에 없는 값** | 지어낸 금액·날짜가 답변에 들어가고 거기에 우리 출처가 붙는다 |
| 출처가 붙었는가 | 원칙 2 |
| 근거 건수 차이 | 재생 범위가 좁았는지 |
| 어느 전문가 · 신뢰도 | 라우팅이 실제 질문에서 맞는지 |
| 시간 · 비용 | 싼 모델로 충분한지 |

**권한을 넓히지 않는다.** `qa-log` 의 `scope` 는 요약이라 원래 권한을 복원할 수
없어서, 그때 인용된 채널로만 범위를 만든다(원래 범위의 부분집합). 근거가 그때보다
줄 수 있고 그 차이를 함께 보고한다.

**운영 통계를 오염시키지 않는다.** 재생한 질문은 `specialist_call` 에 남기지 않는다
(`record_call_row=False`). 남기면 「전문가가 실제로 몇 번 답했나」 가 부푼다.

**결과 파일에 답변 본문을 담지 않는다.** 건수·값·시간만이다.

사각 하나를 알고 남긴다 — 값의 **존재만** 보므로 「3억 2천만원」 을 「약 3억」 으로
줄여 적으면 잡히지 않는다. 문맥 판정을 넣으면 오탐이 늘고, 오탐이 잦으면 사람이
보고서를 안 본다.

### 남은 것
- [ ] 실사용 축적 — 근거를 찾아 답한 질문이 20건쯤 쌓이면 돌린다

파이프라인이 LLM 판단에 더 의존할수록 회귀를 눈으로 잡을 수 없다. **문장을 검증하지 않고
행동을 검증한다.**

`qa-log` 에서 실제 질문 30건을 골라 각 건에 대해 고정한다:
- 어떤 하위질문으로 분해됐는지(kind 목록)
- 아카이브 답변에 `출처:` 가 붙었는지
- 권한 밖 문서가 인용되지 않았는지
- 모델 장애를 주입했을 때도 답이 나가는지

문장 내용은 단정하지 않는다 — 모델이 바뀌면 문장은 달라지고, 그걸 고정하면 테스트가
바뀔 때마다 깨지는 소음이 된다.

### 함께 넣을 것 — 규칙 대 LLM 불일치 로깅
규칙 분해(`plan_by_rule`)는 비용이 0이다. 매 요청에서 둘 다 계산하고 **다를 때만** 기록한다.
이것이 라벨된 데이터가 되어 폴백 규칙 개선과 프롬프트 수정의 재료가 된다.

**자동 반영은 하지 않는다.** LLM 출력을 규칙으로 자동 반영하는 것은 봇이 자기 출력을
되먹여 학습하는 것이고, 인바운드 포트 금지 규칙과 같은 축에서 금지된다(CLAUDE.md).
사람이 주 1회 보고 결정한다: 규칙 보강 / 프롬프트 수정 / 골든셋 추가.


---

## B-28
### Hermes 를 요약 프로바이더로 검토 — 마스터 봇 논의 재검토 결과
**우선 중 · 상태 대기(측정 선행) · 의존 B-27**

배경 — 기존 단일 워크스페이스 봇 Hermes(`tec-wmo6240`)가 의도 파악·요약 품질이 더
좋다는 관찰. 봇 개발자가 여럿이라 TYBot 을 상위에 두고 Hermes 를 호출하자는 제안.

> **2026-08-27 갱신 — 우선순위 낮춤.** Hermes 는 TYBot 의 **합병 대상**이고 아카이브를
> 중앙으로 옮긴다(B-29). 데이터가 우리 쪽에 오면 남는 문제는 "왜 Hermes 요약이 더
> 좋은가" 뿐이고 그건 프롬프트·구조를 가져오는 문제다. 상시 크로스 봇 의존을 만들 이유가
> 사라진다. 이 항목은 **병합 전 과도기에만** 의미가 있다.

> **2026-09-02 종결 — 오너 결정으로 대체됨.** 마스터 봇 체계를 확정했고, 아래 「A 는
> 하지 않는다」 판단이 **뒤집힌 것은 아니라 경계가 옮겨졌다.** LLM 은 어느 전문가에게
> 물을지만 정하고, 권한 판정과 근거 추출은 코드가 소유한다. 그래서 인젝션으로
> 라우팅을 흔들 수는 있어도 권한을 넘을 수는 없다.
> 후속: [B-36](#b-36) 체계 · [B-37](#b-37) 요약 검토.
> 설계: [`docs/design/bot-hierarchy.md`](docs/design/bot-hierarchy.md)

### 결론: 형태를 구분해야 한다
| | 형태 | 판단 |
|---|---|---|
| A | LLM 이 "어떤 봇을 부를까" 를 자유 판단 | **하지 않는다.** 비결정성·인젝션 → 권한 |
| B | TYBot 이 권한·아카이브를 소유하고 Hermes 를 **정해진 계약의 서비스**로 호출 | 검토 대상 |

B 는 오케스트레이션이 아니라 프로바이더다 — `gateway/providers/` 의 Claude·GPT 자리와
같은 구조다. 개발자가 여럿인 문제의 답은 마스터 봇이 아니라 **인터페이스**다.
봇이 봇을 지휘하면 라우팅 변경마다 팀 간 조율이 필요해져 결합이 더 세진다.

### 모드 1 — Hermes = 요약기 (먼저 검토할 것)
```
TYBot: can_access 로 권한 필터 -> 원문 라인 추출 -> Hermes 에 "이 텍스트를 요약해"
TYBot: 문장만 받고, 출처는 우리가 붙인다
```
**필수 조건: Hermes 가 자기 아카이브를 참조하지 않는다는 보장.**
없으면 Hermes 가 `tec-wmo6240` 원문 지식을 섞고 거기에 **우리 출처가 붙는다.**
권한 유출인데 출처가 위장돼 추적조차 안 되는 가장 위험한 실패 모드다.

### 모드 2 — Hermes = 조회 대상 (나중)
질문을 넘기고 **Hermes 자신의 출처와 함께** 답변을 표시한다. 근거 혼합이 없어 깔끔하지만
선행 조건이 둘이다: 원칙 4(크로스 화이트리스트), **신원 전파**(워크스페이스가 다르면
Slack user ID 가 달라 이메일 매핑이 필요 → B-05).

### 지켜야 할 선
| 선 | 이유 |
|---|---|
| 우리가 먼저 권한 필터한 텍스트만 보낸다 | Hermes 가 스스로 데이터를 가져오면 ACL 이 두 곳으로 갈라진다 |
| 출처는 우리가 붙인다(모드 1) | 원칙 2 |
| Hermes 출력은 아카이브 저장 금지 | 원칙 1(요약 재귀) |
| 호출은 우리 -> Hermes 아웃바운드만 | Hermes 가 우리를 호출하면 인바운드 포트 금지 위반 |
| 장애 시 자체 요약기로 자동 폴백 | 하드 의존이면 남의 배포에 우리 봇이 죽는다 |
| qa-log 에 어느 프로바이더가 만든 문장인지 기록 | 두 팀에 걸친 장애 추적 |

### 착수 전 반드시 할 것 — 측정
골든셋 30건(B-27)을 양쪽에 돌려 비교한다.
- 원인이 **프롬프트·모델 선택** 이면 그것만 가져온다. 크로스 봇 의존 불필요.
  (현재 우리 요약 지시는 "최근 N일 진행 상황을 정리해 주세요" 한 줄이다 — 개선 여지가 크다)
- 원인이 **구조**(채널별 2단 요약, 자체 인덱스 등)면 통합 가치가 있다.

측정 없이 붙이면 "성능이 좋다고 들었다" 로 팀 간 의존을 만들게 된다.

---

## B-29
### Hermes 아카이브 병합 — 합병 대상 데이터 이관
**우선 높음 · 보류 (2026-10-02: B-72 우선) · 의존 B-72**

이 항목은 옛 Git 자료를 새 원문 루트에 직접 병합하던 안이다. 지금은 Archiver의
소급 수집과 권한 있는 Hermes reader 전환이 우선이다. PF 수작업 문서 등 소급으로
복원되지 않는 자료를 inventory하기 전에는 이 항목을 실행하지 않는다.

설계: [`docs/design/hermes-merge.md`](docs/design/hermes-merge.md)

되돌리기가 가장 어려운 작업이다. 병합 게이트 5개를 통과하지 못하면 쓰지 않는다.

| 게이트 | 요지 |
|---|---|
| G1 | **봇이 만든 문장은 원문으로 들여오지 않는다.** 들어오면 요약 재귀가 데이터에 굳고 사후 구별이 불가능하다 |
| G2 | 전부 `visibility: private` 로 들어온다. `[공개]`·`share_with` 자동 부여 금지 |
| G3 | PII 스캔은 **병합 전에**. 기존 수집 경로와 **같은 코드**로 |
| G4 | 원문 불변 + `imported_from`·`source_path` 로 출신 기록 |
| G5 | 드라이런 기본, 멱등, 리포트는 `archive/` 밖 |

### 착수 전 필요한 것
Hermes 담당자에게서 **샘플 MD 1건(마스킹)** + 아래 답:
- 아카이브에 봇 답변·요약이 저장돼 있나 (G1 판별 규칙이 여기서 결정된다)
- 프론트매터 필드, 채널·멤버십 정보 유무
- 첨부 원본 보관 여부, 기존 PII 제외 규칙, 전체 규모, 봇 종료 시점

### 전환 시 절대 금지
두 봇이 같은 채널에서 동시 가동 — 중복 답변 · LLM 비용 2배.
Hermes 정지 후 TYBot 설치 순서를 지킨다.

---

## B-32
### 아카이브 v2 전환 — 워크스페이스/채널ID/일자별 원문·첨부 분리
**우선 높음 · 상태 완료 (Codex/2026-08-31) · 의존 없음**

운영 전 전환한다. 새 원문 경로는
`archive/workspaces/<workspace>/channels/<channel-id>__<name>/raw/YYYY-MM-DD.md` 이다.

- [x] 신규 수집은 채널 ID 기준 일자별 원문 파일에 기록
- [x] 기존 `archive/channels/<workspace>/<channel>.md` 읽기 호환 유지
- [x] 첨부 원본·추출본은 메시지 원문과 분리하고 승인 전 검색 제외
- [x] 기존 원문을 삭제하지 않는 드라이런 기본 마이그레이션 제공
- [x] 콘솔·설계·배포 문서와 테스트 갱신

---

## 하지 않기로 한 것 (다시 제안되는 것을 막기 위해)

| 항목 | 이유 |
|---|---|
| 정리 봇이 원문(raw MD) 편집 | 감사 추적 소실·요약 재귀·복구 불가. 다듬기와 왜곡을 코드로 구별할 수 없다 |
| **LLM 이 자유 판단으로** 다른 봇을 지휘하는 오케스트레이션 | 비결정성·디버깅 불가. 외부 텍스트를 읽는 LLM 에 쓰기 권한을 주면 프롬프트 인젝션이 곧 권한이 된다. **다만 정해진 계약의 서비스 호출(프로바이더)은 다르다 → B-28 참조**(2026-08-27 재검토) |
| 봇이 그룹웨어 ID/PW 를 채팅으로 받기 | 비밀번호가 Slack·아카이브에 평문으로 남는다. 이메일 매핑·OTP·SSO 로 대체 |
| 봇 프로세스가 Slack 관리자 토큰 보관 | 워크스페이스 전체 관리 권한이 상시 온라인 프로세스에 놓인다 |
| 워크스페이스별 봇 프로세스 분리 | 원문 파일 경쟁·비용 상한 무력화·중복 답변 |
| 봇이 스스로 `visibility`/`share_with` 변경 | 자료를 워크스페이스 밖으로 내보내는 결정은 사람이 한다 |
| OCR 결과를 표시 없이 원문에 넣기 | OCR 오류가 사실처럼 굳는다 |

각 항목의 상세 근거는 [agent-architecture.md](docs/design/agent-architecture.md),
[identity-and-legacy-login.md](docs/design/identity-and-legacy-login.md) 에 있다.

---

## B-98
### 그림자 수집 폐기 뒤 격리한 레거시 아카이브를 현재 단일 루트로 무손실 병합

**최우선 · 진행중 (Codex/2026-11-18 → Claude/2026-11-24 적용) · 의존 B-65**

2026-11-18 운영 전환에서 모든 `shadow` 채널을 `active/archiver`로 바꾸고 그림자
수집본을 운영 루트에 복사했다. 기동 안전장치가 옛
`archive/workspaces/<workspace>`와 새 채널별 레이아웃의 공존을 막아, 옛 자료
182MB는 삭제하지 않고
`/var/lib/tybot/archive-legacy-quarantine-20261118/workspaces`로 격리했다.

- [x] 기본 dry-run, 명시적 `--apply`만 쓰는 전용 병합 CLI
- [x] 원문은 `(workspace, channel_id, message_ts)` 좌표로 중복 제거하고 좌표 없는
      줄은 동일 문장일 때만 중복 제거
- [x] 현재 문서의 frontmatter·ACL을 덮어쓰지 않고, 새 문서는 옛 ACL보다 넓히지 않음
- [x] 첨부 추출문은 민감물 차단·비가역 마스킹을 다시 거치며, 같은 revision 내용이
      같을 때만 멱등 처리하고 충돌은 차단
- [x] DM은 `<workspace>/dm/<user>/archive`로만 병합
- [x] 원본 격리 폴더는 수정·삭제하지 않으며 운영자가 만든 폐기 가능 `workspaces_`는 범위 밖
- [ ] 적용 뒤 전체 원문·첨부 수, 충돌 0, 검색 재색인과 문제 채널 질의 검증

**적용 전 dry-run(2026-11-24) 과 오너 결정.** 격리분 3개(11-18·11-20·11-24)를 dry-run
하니 79건이 막혔고, 11-18 분 반영 대상이 24.9만 줄이었다.

- **24.9만 줄은 사람 대화가 아니었다.** 옛 코드가 첨부 엑셀을 `[첨부추출:…]` 원문 줄로
  펼친 것이다(archi 본부-건축 cs 채널 24만 줄 = 메시지 32개, tyit 봇테스트 11.6만 줄).
  → **결정: 첨부 줄은 원문 병합에서 뺀다.** 첨부 본문은 정본(`attachments/`)으로만
  들어간다. 원문에 이름만 있고 정본이 원본·운영 어디에도 없는 첨부는 리포트
  `attachment_names_without_document` 에 남겨 변환을 다시 돌릴 수 있게 한다.
- **「정책 불일치」 는 권한이 넓어지는 쪽이 아니었다.** 전부 옛 `private` ↔ 운영 `public`
  이고, 운영은 Archiver 가 Slack `is_private` 로 정한다. 옛 코드가 막는 쪽 기본값으로
  비공개라 적은 것이다. → **결정: 운영 채널의 최신 문서가 공개면 그 정책을 따른다**
  (원문·첨부 정본 모두). 공개 채널 이력은 이미 워크스페이스 누구나 Slack 에서 본다.
  위 「새 문서는 옛 ACL 보다 넓히지 않음」 의 유일한 예외이며, **비공개끼리 다르면
  여전히 막는다.** 리포트 `live_policy_adopted` 에 채널이 남는다.
- 운영자가 검토한 항목(Slackbot DM `civil/dm/USLACK`, 리비전이 다른 첨부 1건)은
  `--exclude <상대경로>` 로 격리에 남기고 나머지를 진행한다. 리포트 `excluded`.
- `imported_from` 은 출처 격리 폴더 이름(예: `archive-legacy-quarantine-20261124`)을 적는다.
- 11-20 분의 invest 6개 채널은 반영 대상 0(이미 운영에 있음)이었다.
- **같은 file ID·revision 의 운영 첨부 정본이 이미 있으면 운영 쪽을 둔다**(차단하지 않음).
  revision 은 원본 해시라 원본은 같고, 11-18 분 33건의 차이는 다시 처리하며 붙은 값
  (permalink·처리 시각·`source_path`·변환 상태·공개 여부·채널명)이었다. 덮어쓰지 않으며,
  옛 쪽에만 본문이 있는 것은 `attachment_text_only_in_legacy` 로 남겨 재변환 대상으로 삼는다.
  운영 정본을 읽지 못하면 전처럼 막는다.
- 대괄호가 든 첨부 이름(`[190801]정산서.xlsx`)이 첫 `]` 에서 끊기던 것을 고쳤다.
- **적용 1차(2026-11-24):** 11-24 분 원문 4·첨부 1, 11-20 분 원문 19 반영(차단 0,
  `civil/dm/USLACK`·리비전 충돌 첨부 1건 제외).
