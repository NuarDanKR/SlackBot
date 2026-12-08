# 웹콘솔 개편 — 공유 런타임 봇 profile · 자동 요약 · 조직장 보고

상태: **화면 개편 진행 중 (0단계)** · 2026-12-08
범위: **console-web 화면**과 화면이 필요로 하는 콘솔 API 계약. 서버 설계·구현의 정본은
[`shared-runtime-auto-digest.md`](shared-runtime-auto-digest.md)(B-105~B-109)다 — 이 문서 §5 의 API 가
그쪽 서버 설계와 다르면 **서버 쪽을 따른다.** 오너 결정은 §7.

> 이 개편은 2026-12-02 오너 결정(`bot-registration.md` — 독립 실행 봇을 격리 컨테이너로 돌린다)을
> **뒤집는다.** 그 결정으로 만든 코드가 이미 운영에 배포돼 있다(§3.1). 저장소에는 아직 「봇별
> 독립 런타임 금지」 결정이 적혀 있지 않으므로, 착수 전에 이 문서 §7 의 결정을 BACKLOG 와
> CLAUDE.md 에 남긴다.

---

## 1. 결론 먼저

| 영역 | 서버 API | 화면 | 판단 |
|---|---|---|---|
| A·B 봇 profile 템플릿·검증 | **없음** (profile 스키마·표·검증기 없음. `build_bots()` 가 TYBot·VIP 두 갈래를 코드로 고정) | 지금 「봇 추가」 는 저장소·실행 형태를 받음 | 서버 먼저. 화면은 계약 확정 후 |
| C 봇 목록·상태 | 부분 (`/api/status`, `/api/health`, workspace.state). **공통 런타임·profile 별 상태 없음** | 봇별 런타임·배포 표시 | 서버 먼저 |
| C Hermes 정리 | Hermes 경로가 **운영 중**(요약 후보 생성, PF 콘솔, B-72 사용 중) | Hermes 라벨·PF 콘솔 | **제거 결정 필요**(§7) |
| D 자동 digest 운영 | 부분 (`channel_day_digest`, 04:10 timer, preview/run). **실행 원장·비용·pause 없음** | 「검색 다이제스트」 화면 있음 | 서버 보강 후 화면 확장 |
| E 요약 소급 | 부분 (digest preview/run, Archiver 원문 backfill dry-run) . **통합 견적·원장·예산 없음** | 일부 | 서버 먼저 |
| F 검색 품질·비용 | 부분 (`/api/usage` 는 QA 로그 파일, `searchPath`·`no_hits`). **recall·cache hit 저장·3구획 예산 없음** | 사용량 화면 | 서버 먼저 |
| G 조직장 보고 | **없음.** `org_unit.manager_emp_no` 만 있음(242 부서 중 119 만 채워짐). **이메일 발송 수단이 저장소 어디에도 없음** | 없음 | 인프라 결정 필요(§7) |
| H 권한·감사 | 기존 패턴 재사용 가능(`_require_admin`, `_audit_event`, CSRF) | — | 새 API 마다 적용 |

**지금 화면을 먼저 만들 수 있는 것은 없다.** 지시서대로 mock 으로 완료한 척하지 않는다. 화면 작업은
각 영역의 서버 API 가 생기는 순서를 따라간다(§6).

---

## 2. 현재 화면 인벤토리 (console-web)

### 2.1 봇 관리 (`운영 › 봇 관리`, developer + `specialists`)

| 탭/화면 | API | 이번 개편에서 |
|---|---|---|
| 봇 목록 | `GET /api/bots` | **바꾼다** — 프로세스·런타임 칸 → profile 상태(§4.3) |
| 봇 상세 | `GET /api/bots/{key}` + 연결 카드 | **바꾼다** — 배포·버전 영역 제거, profile 요약·rollout 으로 |
| 연결 카드(`BotConnectionCard`) | bot-connections, slack, slack/state | **유지**(Slack 앱 연결은 profile 선언 항목). 「봇별 Slack listener 설정」 은 노출하지 않음 |
| 워크스페이스 연결 | 위와 같음 | 유지 |
| 라우팅 (`RpcRouteRow`, `BotRouting`) | bot-routes | **바꾼다** — Master 내부 호출·Hermes RPC 개념 제거, profile 의 rollout 대상으로 흡수 |
| Slack 앱 Manifest | bot-manifests, attestation | 유지(Slack 앱 설치용). Hermes PF 문구 제거 |
| 변경 이력 | bot-audit | 유지 + profile 이력 추가 |
| 런타임 (`SpecialistManagement`) | `/api/specialists*` | **제거** — 계약 import·어댑터 「런타임 미배포」 개념이 없어짐. 과거 요청은 읽기 전용 이력으로 |
| 개발 가이드 | 없음 | **다시 씀** — Git·태그·저장소 대신 profile 작성 가이드 |
| 봇 추가 (`BotRegister`) | `POST /api/bots` | **다시 씀** — §4.1 선언 항목만 |
| 버전·빌드·배포·읽기 열쇠·Master 연결 (`BotVersions`) | `/api/bots/{k}/versions·deploy-key·builds·deployments·stop·master-link` | **제거** |
| 내 봇 (`MyBots`) | `/api/my-bots` | 유지 가능(담당 profile 목록) — 계약 따라 |
| 템플릿 내려받기 | `/api/bot-template.zip` | **제거**(코드 템플릿이 없어짐). profile 예시 JSON 으로 대체 가능 |

### 2.2 전문봇
| 화면 | 이번 개편에서 |
|---|---|
| `SpecialistAnalytics` (`/answer/specialists`, 봇 분류 상태) | 유지 → 「봇별 호출」 로 이름·지표를 profile 기준으로 |
| `SpecialistManagement` | 제거(위) |

### 2.3 Hermes 가 보이는 곳
`Bots.tsx`(「PF Hermes RPC」 라벨·placeholder), `BotsRouting.tsx`(라우팅 라벨, Manifest 안내), `Specialists.tsx`
(호출 현황 문구, 기본 어댑터 `hermes`), `ArchivingPanel.tsx`(`hermes_direct` 타입 — 렌더 안 함), **PF 콘솔 전체**(`src/pf/`,
`/pf/` — 프금팀 Hermes 상태 읽기 전용). `/채널 상태` 의 「Hermes 필수 앱」 은 **화면이 아니라 서버 Slack 명령**
(`channel_apps.py` B-87 required-app role)이다.

### 2.4 요약 검토·승인
`SummaryReviews`(`/collect/reviews`, 라운드 현황 읽기), 채널 관리의 「요약 검토 DM」 4가지 실행
(`POST /api/channels/review-jobs`), `/collect/summaries`(준비 중 placeholder), 미사용 `components/Approval.tsx`,
capability `summaryReview`·`approvedSummaries`. → **「과거 요약 검토 기록」 읽기 전용 탭**으로 이동, 실행 버튼 제거.

### 2.5 그 밖
- 서비스 상태: ArchiverOps(수집기 desired/observed·heartbeat — 유지), Workspaces, Diagnostics, Dashboard, Home, Deploy(본체 배포 — 유지).
- **라우트 없는 화면**: `HealthCheck.tsx`(`/api/health-report`), `AnswerQuality`(`/api/diagnostics/answers`), `Questions.tsx`. F 화면의 출발점으로 재사용 가능.
- 배치 관리(`BatchTimers`) — 유지. digest·보고 timer 도 여기서 켜고 끈다(서버 원칙: 모든 timer 는 콘솔에서 제어).
- 조직·사람: People 은 조직코드·조직명만. **조직장 개념이 화면에 없다.**

---

## 3. 서버 현황 (SlackBot `8c8cfde`)

### 3.1 되돌려야 할 최근 작업 (봇별 독립 런타임, 2026-12-02~03)
배포돼 있다. 공유 런타임으로 가면 아래가 전부 퇴역 대상이다.

| 종류 | 항목 |
|---|---|
| 표 | `bot_registration`(실행 형태·저장소·대상 워크스페이스), `bot_repository_key` |
| 코드 | `console/bot_versions.py`, `bot_executor.py`, `bot_template.py`, `specialist_runtime_adapter.py`(http 실행), `specialist_adapters.build` 의 `http` 갈래, `templates/tybot-bot/` |
| 배포 | `deploy/tybot-bot-executor`(root, 1분 timer — **현재 꺼져 있음**), `.service`, `.timer`, `install.sh`·`tybot-console-timers`·`timer_manager.py` 등록, `tybot-specialist-build` 의 python312 |
| 라우트 | `/api/bot-developers`, `/api/bot-registration-workspaces`, `POST /api/bots`, `/api/my-bots`, `/api/bots/{k}/versions·builds/{id}/deploy·deployments/{id}/approve·stop·master-link·deploy-key`, `/api/bot-template.zip` |
| 그 전(B-38) | `specialist_source/build/deployment/runtime_secret`, `tybot-specialist@.service`, `tybot-specialist-{build,deploy,run}`, `/api/specialist-runtime*` |

`bot_registration` 의 담당 개발자·대상 워크스페이스는 profile 표로 옮길 수 있다(§5).

### 3.2 영역별
| 영역 | 있는 것 | 없는 것 |
|---|---|---|
| profile | `vip_profile.VipProfile`(모델·한도만 검증), `WorkspaceBot(...)` 키워드 인자(`bot_name, realtime, autojoin, private_answers, answer_quota, prefer_canvas, request_context_resolver …`), `build_bots()` TYBot·VIP 고정, `bot_access`·`bot_source_channel`(VIP 사용자·근거 채널) | 선언형 스키마·표·검증기·미리보기·revision rollout |
| 공통 런타임 상태 | `/api/health`(콘솔 프로세스만), `/api/status`, `/api/health-report`, `workspace.state/error`(운영 owner 만 기록) | `tybot.service` heartbeat, (workspace, profile) 별 Socket Mode 세션·마지막 이벤트·오류 |
| digest | `channel_day_digest`(revision·model·prompt_revision·stale), 04:10 timer(설치만, 꺼짐), 3일·300호출·$5 한도, 같은 revision 은 건너뜀(재시도 멱등), `GET /api/channel-digest`·`POST …/preview`(호출 수·토큰)·`…/run` | 실행 원장, 행·실행별 비용/토큰, digest 전용 pause/resume, USD 견적 |
| 소급 | Archiver 원문 backfill(dry-run 강제·원장 `archive_backfill_job`), collection-jobs, digest preview/run | 통합 견적→실행→상태, USD, 소급 예산 구획, digest 소급 원장 |
| 품질·비용 | `/api/usage`(QA JSONL), `answer-records` 의 `searchPath`·`no_hits`·`elapsed_ms`, gateway 의 cache 토큰(메모리), `usage_call/daily` 표(쓰는 코드 없음), 전역·워크스페이스·VIP·digest 한도 | recall, `answered_partial`(답변 사유에 없음), cache hit 저장, 3구획 예산 |
| 조직장 보고 | `org_unit.manager_emp_no`(그룹웨어 MANAGERCODE), `employee`, `user_identity`, DM 발송 timer 2종 | 정책·수신자 결정·미리보기·원장·재전송·17:00/월 07:30 timer, **이메일 발송** |
| Hermes | 요약 후보 생성(`gateway/hermes_review.py`, `daily_review.py`), v3 RPC 브리지, `channel_apps` 필수 앱 role, `hermes_direct` 서비스, PF 콘솔(`tybot_pf`, `/pf/api/*`), `subbots/hermes/deploy/*` 유닛 | 제거 결정(저장소에 없음) |

---

## 4. 새 화면 구조

```
운영
├─ 봇 관리
│   ├─ 봇 목록 (profile 상태)          ← C
│   ├─ 새 봇 만들기 / profile 편집      ← A·B (검증·미리보기 후 저장)
│   ├─ 봇 상세: 요약 · Slack 연결(카드 재사용) · rollout · 이력
│   ├─ 워크스페이스 연결 (유지)
│   ├─ Slack 앱 Manifest (유지)
│   ├─ 변경 이력 (profile 이력 포함)
│   ├─ profile 작성 가이드
│   └─ 과거 전문봇·Hermes 기록 (읽기 전용)
├─ 자동 요약                             ← D (기존 「검색 다이제스트」 확장)
│   ├─ 현황 (workspace/channel × 날짜)
│   ├─ 소급                              ← E
│   └─ 과거 요약 검토 기록 (읽기 전용)
├─ 검색 품질·비용                         ← F (사용량 화면 흡수)
├─ 조직장 보고                            ← G
│   ├─ 정책 · 조직별 매핑 · 미리보기 · 전달 원장
└─ 배치 관리 (유지 — digest·보고 timer 포함)
```
권한: 모든 쓰기는 **콘솔 관리자**. workspace 제한 관리자(`all_workspaces=false`)는 자기 범위 조회만.

### 4.1 새 봇 만들기 (A)
입력: key·표시명, Slack 앱 연결(기존 카드), 모델 등급 3종(판단·직접 답변·요약 — **서버 허용 목록에서 고름**),
근거 범위(workspace/channel — `bot_source_channel` 방식, 공통 ACL 안에서만), capability(서버 허용 목록), 역할 프롬프트,
전달 정책(채널/DM/Canvas), 비용 정책(일 한도), 조직장 보고 관점, rollout 대상 workspace.
**없는 입력**: service·명령·포트·socket·runtime 경로·systemd·scheduler·archive root·API key·DATABASE_URL·Slack listener.
화면 고정 안내: 「이 봇은 공통 WorkspaceBot 런타임에서 실행됩니다. 별도 프로세스·Socket Mode 연결·아카이브 writer를 만들지 않습니다.」

### 4.2 검증·미리보기 (B)
저장 버튼은 `validate` 통과 후에만. 미리보기: 실행 workspace, 읽는 채널(ACL 반영 포함/제외 수), 모델·호출 수, 질문·요약·Canvas 예시,
예상 일일 비용, 공통 런타임 영향(추가 세션 수·예산 구획 점유).

### 4.3 봇 목록 칸 (C)
공통 런타임 상태 · profile 로드 성공/실패 · Slack 연결 · 활성 workspace · 마지막 요청 · 호출 수·비용·cache hit · 검색 경로 분포 · 오류율 ·
rollout revision · validation 오류. **봇별 프로세스 상태 칸 없음.**

### 4.4~4.7 D·E·F·G
지시서 항목을 그대로 화면 칸으로 옮긴다. 주의:
- D 재시도는 **기존 성공 digest 를 다시 호출하지 않는다**(서버의 revision skip 을 계약으로 고정).
- E 는 **전체 과거 일괄 버튼 없음.** 30일/90일/1년/사용자 지정 + 최대 호출·비용 상한 + latest-first. dry-run 없이는 apply 불가(Archiver backfill 과 같은 규칙).
- F 예산 3구획 표시 + **배치가 대화형 reserve 를 침범하면 서버가 거절**한 사유(blocker)를 그대로 보여 줌.
- G 관점 안내 고정: 「관점은 강조와 정렬만 바꾸며 사실·원문 범위를 바꾸지 않습니다.」 다시 보내기는 **기존 report revision 재사용, 모델 호출 없음.**
- 조직장 개인정보는 사번·이름·재직 상태·연결 상태만. 이메일 주소 전체는 표시하지 않고 마스킹.

---

## 5. API 계약 (제안)

공통: 응답은 화면에 바로 그릴 값만. 쓰기는 `X-TYBot-CSRF`, 사유(`reason`) 필수, `_audit_event` 기록. 비밀값·토큰 본문은 응답에 없음(mask 만).
거절은 `{code, blockers[]}` (기존 `ApiRefusal`). 금액은 USD 숫자, 시각은 ISO-8601(+09:00).

### 5.1 profile (A·B·C)
```
GET    /api/bot-profiles                         → {profiles:[ProfileSummary], runtime: RuntimeStatus}
GET    /api/bot-profiles/{key}                   → Profile (현재 revision + 초안)
POST   /api/bot-profiles/validate   {profile}    → {ok, errors:[{field, code, message}]}
POST   /api/bot-profiles/preview    {profile}    → Preview
PUT    /api/bot-profiles/{key}/draft {profile, reason}   (validate 통과 필수)
POST   /api/bot-profiles/{key}/rollout {revision, workspaces[], reason}
POST   /api/bot-profiles/{key}/rollback {revision, reason}
GET    /api/bot-profiles/{key}/revisions
GET    /api/bot-profiles/catalog                  → 허용 capability·모델 등급·전달 방식·관점 목록
```
> **정본은 `src/tybot/bot_profile.py`(`tybot-bot-profile/v1`, B-105 1단계)다.** 아래 예시는 제안 당시 모양이고,
> 실제 키는 snake_case 이며 모델은 등급이 아니라 레지스트리 ID(`models.judge/answer/summary`)다. 거절은
> `{code, detail}` — `unknown-key`, `missing-key`, `invalid-type`, `invalid-value`, `schema-mismatch`,
> `independent-runtime-denied`, `model-not-registered`, `unknown-capability`, `hook-not-registered`.

`Profile`(제안 당시):
```json
{ "key": "legal", "displayName": "법무 봇",
  "slackApp": {"mode": "shared|own", "connections": "→ bot-connections"},
  "models": {"route": "tier-low", "answer": "tier-mid", "summary": "tier-low"},
  "sources": [{"workspace": "mgmt", "channels": ["C…"]}],
  "capabilities": ["search_archive", "canvas"],
  "rolePrompt": "…", "delivery": {"channel": true, "dm": true, "canvas": false},
  "cost": {"dailyLimitUsd": 5},
  "citation": "required",
  "reportPerspective": "neutral|ceo|cfo|division_head",
  "rollout": {"workspaces": ["mgmt"], "state": "draft|shadow|active"} }
```
검증 거절 코드: `capability-denied`, `acl-bypass`, `runtime-declared`(service/command/port/socket/unit/scheduler/archive_root 키 존재),
`secret-declared`(api_key/env/DATABASE_URL), `writer-requested`, `model-denied`, `cost-missing`, `citation-missing`,
`self-ingest`(봇 출력이 근거 범위에 다시 들어가는 채널 지정). **모르는 키는 거절**(무시하지 않음).

`RuntimeStatus` / `ProfileSummary`: `runtime:{commit, startedAt, sessions:[{workspace, profile, connected, lastEventAt, error}]}`,
`profile:{loadOk, loadError, revision, activeWorkspaces, lastRequestAt, calls24h, cost24h, cacheHitRate, searchPaths:{…}, errorRate}`.
→ **서버 필요**: profile 표, WorkspaceBot 이 profile 을 읽어 세션을 만드는 경로, 세션 heartbeat 기록, 호출 지표 저장.

### 5.2 digest (D)
```
GET  /api/digests?workspace=&channel=&state=      → rows:[{workspace, channel, lastDay, sourceRevision, digestRevision,
                                                     model, promptRevision, lines, inTokens, outTokens, costUsd,
                                                     indexState, stale, failCode, nextRunAt, skippedUnchanged, reopenRate}]
POST /api/digests/dry-run   {scope}               → Estimate
POST /api/digests/run       {scope, expected, maxCalls, maxUsd, reason}   (dry-run 과 같은 scope·수량이어야 함)
POST /api/digests/pause | /resume {reason}
POST /api/digests/retry     {runId, reason}       (실패분만, 성공 revision 재호출 금지)
GET  /api/digests/runs[/{id}]                     → 실행 원장
GET  /api/digests/{workspace}/{channel}/{day}/diagnose → stale 사유
```
→ **서버 필요**: `channel_day_digest` 에 tokens·cost 열, `digest_run` 원장 표, pause 플래그(timer 와 별개), USD 견적.

### 5.3 소급 (E)
```
POST /api/backfill/estimate {workspaces, channels, from, to, activeOnly, missing, stale, failed, revisions, order:"latest-first"}
  → {channels, days, lines, inTokens, calls, costUsd, cacheSkips, dailyBudget, interactiveReserve, runsToFinish}
POST /api/backfill/apply    {estimateId, maxCalls, maxUsd, reason}
POST /api/backfill/{id}/pause | /resume | /cancel
GET  /api/backfill[/{id}]   → 원장 + 감사
```
기간 프리셋은 화면 몫(30/90/365/사용자 지정). **estimateId 없이 apply 불가**, 견적 이후 대상이 늘면 409.

### 5.4 품질·비용·예산 (F)
```
GET /api/metrics/search?from=&to=&workspace=&channel=&group=day
  → {questions, withDigest, withoutDigest, recallAtK, reopenRate, noHits, answeredPartial,
     linesPerQuestion, inTokensPerQuestion, latencyAvgMs, latencyP95Ms, calls, cacheHitRate,
     digestCostUsd, savedSearchTokens}
GET /api/budgets → {pots:[{key:"interactive_reserve|daily_digest|backfill", limitUsd, spentUsd, remainingUsd}], blockers:[]}
PUT /api/budgets/{pot} {limitUsd, reason}
```
→ **서버 필요**: `usage_call` 작성(또는 새 표) — cache 토큰·검색 경로·지연 저장, `answered_partial` 정의, recall 평가 세트, 예산 3구획 + 배치 거절 로직.

### 5.5 조직장 보고 (G)
```
GET/PUT /api/manager-reports/policy   {daily:{enabled, at:"17:00"}, weekly:{enabled, weekday:1, at:"07:30"},
                                        slackDm, email, workspaces:{…}, orgs:{…}, reason}
GET     /api/manager-reports/recipients?workspace=
  → [{orgCode, orgName, managerEmpNo, managerName, employed, slackLinked, emailOk, perspective,
      channels:{included, excluded}, lastDaily, lastWeekly, slackState, emailState, undeliveredReason}]
PUT     /api/manager-reports/recipients/{orgCode} {perspective, enabled, reason}
POST    /api/manager-reports/preview {orgCode, kind:"daily|weekly", style:"tybot|vipbot"}
  → {revision?, sections, sources, channelsIncluded, channelsExcluded}
GET     /api/manager-reports/deliveries?…   → [{reportRevision, recipient, slackTs, emailId, attempts, lastError,
                                               createdAt, deliveredAt, resent}]
POST    /api/manager-reports/deliveries/{id}/resend {reason}   (같은 revision 재전송 — 모델 호출 없음)
```
관점 기본값(서버 정본): 기획·노무·법무 → CEO, 회계·자금 → CFO, 토목·건축·투자사업본부 → 해당 사업본부장, 그 외 → 중립.
→ **서버 필요**: 정책·수신자·report revision·delivery 표, 생성·발송 job 과 timer 2개(17:00 일, 월 07:30), **이메일 전송 수단**,
조직장 결정 규칙(§7), `user_identity`(Slack↔사번) 매핑 완료.

---

## 6. 단계 계획

| 단계 | 서버(SlackBot) | 화면(console-web) |
|---|---|---|
| 0 | §7 결정 기록. 봇별 독립 런타임 신규 진입 차단(실행기 timer 는 지금 꺼져 있음 — 켜지 않음) | 「봇 추가」 의 실행 형태·저장소 입력, 배포·버전·템플릿 UI 숨김 |
| 1 | profile 스키마·표·validate·preview·catalog, WorkspaceBot 이 profile 을 읽음, 런타임 세션 heartbeat | 새 봇 만들기·검증·미리보기·봇 목록 칸 |
| 2 | digest 원장·비용 열·pause·retry, 소급 estimate/apply | 자동 요약 현황·소급 |
| 3 | usage 작성·지표 API·예산 3구획 | 검색 품질·비용 |
| 4 | 조직장 보고(정책·수신자·미리보기·원장·timer), 이메일 수단 | 조직장 보고 |
| 5 | Hermes·전문봇·독립 런타임 코드 퇴역, 과거 기록 읽기 전용 API | 과거 기록 탭, Hermes 라벨·런타임 탭·PF 콘솔 정리 |
| 각 단계 | 권한·감사 회귀시험 | build·화면 계약 시험 |

---

## 7. 오너 결정 (2026-12-08)

| # | 결정 |
|---|---|
| 1·2 | **독립 런타임은 쓰지 않는다. 운영 중인 것도 곧 종료한다.** 화면은 0단계에서 등록·버전·배포·템플릿을 내리고, 이미 돌고 있는 것의 「중지」 만 남긴다 |
| 3 | 이메일은 **그룹웨어 알림**으로 보낸다(SMTP relay 아님). **지금은 보류** — Slack DM 먼저 |
| 4 | 조직장 보고 대상은 `org_unit.kind IN ('team','hq')`(본사 팀·본부). 조직장은 그 조직 소속 `employee.position = '공통'` 인 사람이다 — `manager_emp_no` 는 쓰지 않는다 |
| 5 | **「검증되지 않은 봇 출력은 근거가 아니다」 원칙 폐지.** 사람 승인 없이 digest 도 근거로 쓴다. 조건 5가지는 전부 지킨다 — 원문 좌표 상속(출처는 원문 링크), 원문 우선, 원문 변경 시 stale, 세대 상한 2·한 digest 한 채널, 봇 출력 재수집 금지(CLAUDE.md 원칙 1, 2026-12-08). 출처 강제(원칙 2)·권한(원칙 3)은 그대로 |
| 6 | 나머지는 §6 순서대로 |

아래는 결정 전 원문(기록용).

## 7-0. 결정 필요 (오너) — 결정 전 원문

1. **봇별 독립 런타임 금지를 결정으로 기록**하고 2026-12-02 결정(`bot-registration.md`)을 대체할지. 운영에 이미 배포된 독립 실행 등록·실행기·http 어댑터를 **언제 지울지**(단계 0 에서 숨기고, 단계 5 에서 코드 제거 제안). 이미 등록된 봇이 있으면 profile 로 옮길지.
2. **Hermes 제거 범위.** 지금도 쓰인다 — 요약 검토 후보 생성이 Hermes RPC 에 기대고(B-88), PF 콘솔(`/pf/`)이 프금팀 Hermes 를 본다, B-72 「운영 적용·사용 중」. 「Hermes 운영 화면 제거」 가 PF 콘솔까지 포함인지, 요약 후보 생성을 무엇으로 대체하는지(자동 digest 로 대체 시 B-88 Tue/Fri 검토 DM 도 끝나는지).
3. **이메일 발송 수단.** 저장소에 SMTP·메일 API 가 전혀 없다. 사내 메일 릴레이(호스트·인증·DMZ 방화벽) 또는 그룹웨어 알림 연동 중 무엇을 쓸지 — 인프라 요청이 필요하다.
4. **조직장 결정 규칙.** `org_unit.manager_emp_no` 는 242 부서 중 119 개만 차 있고, `org_code` 원천 열이 소속 부서가 아니라 관리 부서라는 미결 사안이 있다(`org-groups-and-manager.md`). 비어 있는 부서는 상위 조직장으로 올릴지, 보고를 보내지 않을지.
5. **digest 자동화 범위.** 04:10 digest timer 는 설치만 돼 있고 꺼져 있다. 자동 digest 를 「요약 검토·승인」 의 대체로 켤 때 원칙 1(검증되지 않은 봇 출력은 근거가 아니다)과의 관계 — digest 는 **검색 길잡이(근거 아님)** 로만 쓰는 현재 B-93 규칙을 유지하는지.
6. **예산 3구획 기본값**(대화형 reserve·일일 digest·소급)과, 기존 전역 `DAILY_COST_LIMIT_USD`·워크스페이스 한도·VIP 한도와의 관계.
