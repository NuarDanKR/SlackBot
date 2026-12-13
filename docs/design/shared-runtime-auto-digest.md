# 공유 봇 런타임 · Hermes 폐지 · 자동 요약·검색 · 조직장 보고 (B-105~B-109)

_2026-12-08 · Claude · 상태: 설계 조사 끝, 구현 전 오너 확인 대기_

> **오너 결정(2026-12-08).** 기존 Hermes·사람 승인 중심 설계를 폐기한다.
> 새 봇은 독립 런타임 없이 공유 `WorkspaceBot` 위의 선언형 profile 로만 만든다.
> 요약은 사람 승인 없이 매일 자동으로 만들고, 검색·조직장 보고에 쓴다.

이 문서는 **바꾸기 전의 지도**다 — 무엇이 어디 있고, 무엇을 지우고, 무엇을 재사용하며,
어떻게 되돌리는가. 원문 요청 A~J 의 순서를 따른다.

## 0. 조사로 바뀐 전제 (요청서와 다른 것)

| 요청서 가정 | 실제 | 결과 |
|---|---|---|
| 일일 digest 를 새로 만든다 | **`channel_day_digest`(B-93)가 이미 있다.** 채널·KST 날짜·revision 키, append-only 권한, 입력 fingerprint(파일 SHA·첨부 revision·prompt·model), 수정 시 앞 revision stale, 검색 guide(`digest_guide.expand`) 연결까지 됨. 다만 VIPBot 원천 채널만·3일 창·타이머 비활성 | **새 표를 만들지 않고 확장한다** |
| 내부 요약이 Hermes 실패 시 fallback 이다 | `summarize()` 의 master 경로는 `no-specialist-*`·`evidence_insufficient` 이고 **`TYBOT_MASTER_V2_WORKSPACES` 안일 때만** 탄다(`answer.py:1506-1514`). 그 밖은 `unavailable` | Hermes 를 끄기 **전에** 이 관문을 바꿔야 요약이 멈추지 않는다 |
| 승인된 사내 메일 발송 경로를 쓴다 | **메일 발송 코드가 저장소 어디에도 없다**(SMTP·메일 모듈·그룹웨어 메일 없음) | 이메일은 인프라 정보(사내 relay·발신 계정)가 오기 전까지 막힌다 |
| `channel.org_code` | 표 이름은 `channel`, 키는 **채널 이름**(channel_id 아님). `org_unit.manager_emp_no` 는 242개 중 123개 NULL(2026-09-10). 조직 동기화 타이머 **없음**(수동) | 조직장 매핑이 반쯤 비고, 신선도를 보장 못 한다 |
| 답변 기록 DB | 답변 기록은 월별 JSONL(`qa-YYYY-MM.jsonl`). `answered_partial` reason 없음 | reason 추가는 JSONL·콘솔 집계에 같이 넣는다 |
| 대화형·배치 예산 분리 | 요약 검토 배치가 **대화형과 같은 비용 파일**을 쓴다(`daily_review.py:976` = `pilot.py:5559`). DB 비용 원장 없음, `deferred` 상태 없음 | 배치 원장을 DB 로 새로 둔다 |
| B-104 봇 등록 | 방금 배포한 등록 스택에 `runtime_kind=independent`(Podman 컨테이너·봇별 systemd·Unix socket RPC)가 있다 | A 원칙과 정면 충돌 — 신규 등록을 막는다 |

## A. 공유 런타임 원칙

**현재.** TYBot·VIPBot 은 이미 한 프로세스(`tybot.service` → `tybot.slack.pilot`)의
`WorkspaceBot` 이고, VIPBot 은 서브클래스가 아니라 `build_bots` 의 설정 분기다
(`pilot.py:5629-5676`, `vip_profile.VipProfile` 은 fail-closed). **모델로 삼을 구조가 이미 있다.**

**충돌하는 것**(신규 금지 대상):
- B-104 `independent` — `bot_admin.py:582-686`, `bot_versions.py` 의 `_independent()` 경로,
  `bot_executor.py`, `deploy/tybot-bot-executor`·`tybot-specialist-{build,deploy,run}`,
  `tybot-specialist@.service`·`tybot-specialists.target`, `specialist_runtime_adapter.py`,
  `templates/tybot-bot/service/`
- Hermes RPC(`hermes-rpc@`·`hermes-rpc-shared`), v3 Unix socket 브리지(`_start_external_v3`)
- 봇별 Socket Mode: archiver(`tybot-archiver@`)는 **수집 전용 마스터 몫**이라 예외로 남긴다

**설계.**
- `bot_profile` 표 + `bot_profile.py` validator. 필드는 요청서 A 목록 그대로이고
  **모르는 키는 거절**(`specialist_source.parse_manifest` 의 원칙 재사용). 모델 등급은
  `gateway/router.py` 레지스트리에 있는 값만. hook 은 등록된 **이름**만 고를 수 있고
  (예: `executive_sections`) 코드 문자열을 받지 않는다
- VIPBot 을 첫 profile 로 옮겨 `build_bots` 의 분기를 profile 로딩으로 바꾼다(동작 불변 시험)
- B-104 `master_dependent`(프롬프트 계약)는 profile 의 씨앗으로 흡수, `independent` 는
  등록 API·화면에서 막는다(코드·자산은 롤백용으로 남김)
- **계약 시험** — `test_vipbot_boundary.py:281` 패턴:
  `deploy/*.service`·`*.timer` 허용 목록, `SocketModeHandler(` 호출 위치 허용 목록,
  `runtime_kind="independent"` 신규 등록 거절. 허용 목록 변경은 BACKLOG 결정 번호를 주석으로 요구

**구현(2026-12-10, P0-2) — 새 봇도 공유 런타임에서.** tybot·vipbot 이 아닌 key 는 적용된 DB 판이
곧 profile 이다(코드 기본값 없음 → 판 0 = 만들지 않음). `build_bots` 가 TYBot·VIPBot 다음에
`profile_bots.build_profile_bots` 를 불러 같은 `ArchiveStore`·TYBot 라우터의 `with_default_model`
보기(같은 `CostGuard` — 일 상한·워크스페이스 상한·`on_spend` 원장)·같은 `AnswerQuota`·공통
`specialist_hook` 위에 `WorkspaceBot` 을 만든다. 런타임이 받는 칸만 고를 수 있다
(`bot_profile_store.check_generic_fit`): 고정 `slack_connection=bot_connection`·`summary_engine=internal`·
`report_perspective=none`·`cost.daily_limit_usd` 없음·`operational` 없음, 다른 런타임 key
(`master`·`archiver`·`hermes`·`rhwp`) 금지. 근거 정책은 기존 둘 중 하나 — `requester_acl`(TYBot 판정,
그 워크스페이스 TYBot 의 교차 열람·root 설정 복사) · `vip_access`(`vip_access.authorize(bot=key)`,
`bot_access.BOTS` 등록 필수). 카탈로그 행(orchestrator·slack_connectable·active, 콘솔
`POST /api/bot-profiles/{key}/catalog`)과 검증된 `bot_connection` 이 있어야 하고, TYBot·VIPBot·다른
profile 봇과 같은 토큰은 거절한다. 실패는 그 봇만 — `bot_profile_runtime.load_error` 에
`connection-missing`·`connection-duplicate`·`connection-unavailable`·`catalog-not-shared-runtime`·
`evidence-policy-unregistered`·`runtime-build-failed`(또는 검증 코드). QA 기록은 `<QA_LOG_DIR>/bots/<key>`.
콘솔 목록의 `runtime` 칸이 `created`·`no_connection`·`failed`·`pending_restart`·`not_created` 를 보인다.

## B. Hermes 호출 폐지

**영향.** `specialist_hook`(`pilot.py:5339-5426`), Hermes 등록·route 행(`specialist_bot`,
`specialist_route`, `bot_catalog` 의 hermes), RPC 단위·설치(`subbots/hermes/deploy/*`,
`install.sh:557-561, 410-436`), env(`TYBOT_MASTER_V2_WORKSPACES`, `TYBOT_HERMES_SHARED_WORKSPACES`,
`TYBOT_HERMES_REVIEW_WORKSPACES`, `TYBOT_SPECIALIST_V3_HMAC_DIR`), 콘솔(`health.py:231-330`,
`workspace_service_store.py:39`), `/채널 상태`(`channel_apps.py:46-61` 이 HERMES 를 필수 4역할로
판정, `channel_app_probe.py:75-99`). 시험 약 20~30개 파일.

**순서(되돌릴 수 있게).**
1. `summarize()` 의 master 관문을 bot profile 의 `summary_engine = internal|specialist`
   로 바꾼다. 기본 `specialist`(현행)
2. 공통 summary profile 프롬프트 — `SUMMARY_PROMPT`(금액·날짜·기관·이름 보존은 이미 있음)에
   Hermes `daily.md:25-35`(표 합계·정렬), `rpc-answer.md:14,50`(숫자·단위) 규칙을 옮긴다.
   VIPBot 은 `EXECUTIVE_APPENDIX` 유지
3. 모델: TYBot = `claude-sonnet-5-5`(현 TYBot 전문봇 모델), VIPBot = `claude-opus-5-5`
   (현 VIP 전문봇·Hermes RPC 기본) — **동등 품질**
4. golden eval 통과 → profile 을 `internal` 로. 이때 Hermes RPC 0회 시험
5. 안정화 뒤 Hermes 자산 제거. **Hermes 외 전문봇(legal·tax·construction)과 공통 hook 은 남긴다**
   — v3 브리지는 Hermes 전용이 아니다(`specialist_router.py:1050-1063`)

**구현(2026-12-10, P0-1) — Hermes 요약 런타임 폐지.** TYBot·VIPBot 기본 profile 이
`summary_engine=internal` 이다(DB 판 없음·판 0 서버 포함). DB 에 `specialist` 판이 **명시적으로**
적용돼 있으면 덮지 않고 그대로 돌되 `bot_profile_runtime.load_error=legacy_specialist_rollout`
(`load_ok` 참), 콘솔 `/api/bot-profiles` 의 `warnings`·`load.warning`, `/채널 상태` Hermes 줄에
같은 낱말을 보인다. 옮기는 것은 멱등 CLI `python -m tybot.bot_profile_store --migrate-internal`
(dry-run 기본, `--apply` 는 옛 판을 복사해 `summary_engine` 만 바꾼 새 판 append + rollout, 감사 기록).
공통 설치(`install.sh`, `update.sh` 가 부름)는 Hermes RPC unit 을 더 깔지 않고
`retire_hermes_summary_runtime` 이 `hermes-rpc@*`·`hermes-rpc-shared`·`hermes`·`hermes-archive-pull`
(service·timer)을 `disable --now` 한다(멱등, unit 이 없어도 성공). unit 파일·helper 는 롤백용으로 남는다.
필수 앱 초대 배치는 DB 적용 판을 보고(`bot_profile_store.current`) internal 이면 Hermes 를 넣지 않는다.
`/채널 상태` 는 `해당 없음(내부 요약)`. 계약 시험이 공통 경로의 enable/start 를 막는다.

**PF 직접 Hermes**(`src/tybot_pf/*`, `pf-hermes-console.service`, `hermes-archiver@`,
`hermes-privacy-manifest@`) 와 요약 검토용 `gateway/hermes_review.py` 는 범위 밖으로 inventory 만.

## C. 사람 요약 승인 폐지

**끄는 것.** `tybot-review-dm.timer`(화·금 17:00), `summary_review.register_slack_handlers`
(`pilot.py:691`), `promote_unreviewed`·DM/Canvas 발송, `summary_review_reconcile`,
`/채널 상태` 의 `last_round` 표시.

**보존.** `summary_review_*`·`approved_summary_item`·`review_digest_sent`·`channel_reviewer`
데이터는 지우지 않는다. 쓰는 코드를 `summary_review.RETIRED` 로 멈춰 읽기 전용으로 둔다.
REVOKE 는 쓰지 않았다(구현 2026-12-09) — 표 소유자가 봇 역할이고, 답변 경로의 stale 표시가
`approved_summary_item` 을 UPDATE 하기 때문이다. 콘솔 `/api/summary-review/rounds` 는 과거 조회로 남긴다.
`approved_summary_item` 을 쓰는 guide 순서(approved → digest)는 digest 가 대신하므로
approved guide 는 과거 행만 읽는다.

**CLAUDE.md.** 절대 원칙 1 의 2026-09-17 「사람 승인이 전제」 다섯 조건은 이 결정으로 바뀐다.
남기는 것: 원문 좌표 상속·digest 문장을 사실 출처로 인용 금지·단일 채널·연쇄 stale·
봇 발언 비수집. 사라지는 것: 사람 승인 전제. 구현 커밋과 함께 고친다.

## D. 일일·주간 digest 와 검색

**`channel_day_digest` 확장 migration**(추가만, 기존 행 유지):
`sections jsonb`(중요사항·성과·현안·문제점·위험요인·일정·금액수치),
`evidence_refs jsonb`(EvidenceRef 목록), `source_hash`, `input_tokens`, `output_tokens`,
`cost_usd`, `stale_cause`. 요청서의 `digest_revision` = 기존 `revision`,
`prompt_revision`·`model` 은 이미 있다. 2000자 상한은 섹션 구조에 맞게 재검토.

**수정·삭제 stale.** 현재는 일자 파일 SHA 로만 감지한다. `archive_message_revision`
(`recorded_at`, append-only)의 change/delete 를 날짜로 묶어 해당 digest 만 stale 로 —
수정이 원래 날짜 파일을 다시 쓰는지는 **서버에서 확인 필요**.

**주간.** 새 표 `channel_week_digest` — 입력은 **일일 digest 가 아니라 원문 좌표 집합**
(세대 상한·좌표 상속 원칙). 조직장 주간 compaction 만 상위 모델.

**검색(F 측정 포함).** 현재 guide 순서 approved → digest → image → pdf
(`answer.py:2859-2862`), 임베딩은 그림자 전용. 순서:
digest FTS/키워드 → 원문 날짜·채널 후보 재개봉 → 원문 세부 검색 → 답변.
0건·저확신이면 기존 `ArchiveStore.search` 로 fallback. 벡터는 그림자 측정 뒤 켠다.
지표는 `hybrid_search_eval.py` 를 확장해 recall@k·재개봉 성공률·입력 토큰·지연·
`no_hits`·`answered_partial` 을 digest 사용/미사용으로 나눠 본다.

## E. 소급 worker

`conversion_queue.py` 의 lease 큐(`FOR UPDATE SKIP LOCKED`, `reclaim_expired`, backoff,
`conversion_breaker`)를 본뜬 `digest_backfill_job` 표. 상태에 `deferred_budget` 추가.
멱등 키 `(workspace, channel_id, day, source_hash, prompt_revision, model)` —
같으면 호출 0회. 최신 날짜부터, 30일 → 90일 → 1년 → 그 이전(검색 실패 많은 채널 우선).
dry-run 은 대상 날짜·예상 입력 토큰·예상 비용. **전체 apply 는 콘솔 승인 뒤**(CLAUDE.md
「운영 기능은 콘솔에」 — 채널·기간을 고르고 먼저 센다).

## F. 예산 분리

새 표 `model_budget_ledger(day, workspace, pool interactive|batch|report, cost_usd, calls)`
와 정책 `budget_policy(pool, daily_cap_usd, reserve_usd)`. 배치는 `interactive` 의
reserve 를 넘어 쓸 수 없고, 넘으면 `deferred_budget` 으로 이월. 현재 JSON `CostGuard` 와
digest 전용 파일(`channel-digest-cost.json`)은 이행 기간 동안 함께 센다.
`daily_review.py` 가 대화형 비용 파일을 같이 쓰는 문제는 C 에서 타이머를 끄면서 사라진다.

## G·H. 부분 근거 · 채널 문맥

- `answered_partial` reason 추가(`answer.py:538`, `answer_status.py`, `answer_issues.py`,
  콘솔 집계). 포괄 문구(`answer.py:2952`, `_no_evidence` `:1731-1765`)를 「확인한 부분 먼저,
  나머지만 확인되지 않음」 으로. 0건이면 검색 확대 → 그래도 0건이면 대상·기간 확인 질문
- **재개(resume) 저장소가 없다** — `clarify` 는 맥락으로 재구성될 뿐이다. 새 표
  `pending_clarification(request_id, workspace, channel_id, user, original_question,
  evidence_refs, options, expires_at)` 로 같은 요청 흐름을 잇는다
- 채널 문맥: `WorkspaceBot.recent_messages`(`pilot.py:5017-5066`)는 **ACL 검사가 없다.**
  채널 전체 문맥으로 쓰려면 `_pick_channel`(`specialist_tools.py:554`)과 같은 기준을 붙이고,
  봇 발언 제외(`:730`)를 공통 함수로. 프롬프트 통째 삽입이 아니라 검색 후보로

**구현 후 확정(2026-12-10, P1-3).** `reason` 은 `answered` 그대로 두고 QA 기록 `outcome`
(`answered` · `answered_partial` · `clarify` · `no_hits`)으로 나눈다 — 출처·Canvas·쿼터가
`answered` 를 본다. 부분 답변은 확인한 내용부터 쓰고, 빠진 요구가 해석에 중요할 때만 맨 끝
한 줄 `미확인 항목: <항목>`, 대상·기간이 애매하면 맨 끝 한 줄 `확인 질문: …`(→
`awaiting_clarification`, 다음 답은 같은 질문의 범위 보충). 모든 부분 답변에 붙는 고정
면책 문구는 없다. 첫 줄의 포괄 「근거를 찾지 못했습니다」 는 코드가 뗀다(뒤에 내용이 있을 때).
여러 하위질문 중 일부만 0건이면 그 섹션 대신 맨 끝 `미확인 항목: 「하위질문」` 한 줄.
`pending_clarification` 표는 만들지 않았다 — 스레드·DM 문답 기록이 재개 저장소다.

> **정정(2026-12-14, 운영 사례 A).** 아래 「채널 문맥 계약」 은 **채널 질문의 근거 후보**
> (실시간 대화를 질문 낱말로 골라 붙이는 것)까지만이었다. 채널의 새 root 질문은 분해기에
> 이전 문답을 **하나도** 받지 못했고(`WorkspaceBot._thread_turns` 가 스레드·DM 밖에서 빈 문맥),
> 낱말 없는 「방금 대답 못한 것들 다시」 는 실시간 후보도 0건이었다. 「채널 맥락 구현 완료」 로
> 읽히던 기록은 틀렸다. 채널 root 문맥(같은 채널 최근 QA + 같은 1회 조회의 사람 메시지,
> 원래 질문으로 되돌린 재검색, 모호하면 되물음)은 `thread-follow-up-evidence.md`
> 「채널 root 문맥」 에 적었다.

**채널 문맥 계약(2026-12-10, P1-4).** `answer.py` 모듈 docstring 이 정본이고
`tests/test_channel_context_contract.py` 가 고정한다.

| 무엇 | 계약 |
|---|---|
| 검색 대상 | 요청자가 볼 수 있는 아카이브 채널 **이력 전체** |
| 아직 수집 안 된 대화 | 채널 질문일 때 그 채널 최근 **50건**(`LIVE_FETCH_LIMIT`), DM 은 안 읽음 |
| 모델에 넘기는 후보 | 관련도로 거른 제한 후보 — 질문 **8건**(`LIVE_CANDIDATES_MAX`) · 요약 **30건**(`LIVE_SUMMARY_MAX`) |
| 봇 발언 | 제외(`live_channel_messages`) |
| 출처 | 실시간은 Slack 메시지 링크 — 아카이브 근거와 **따로** 세어(최대 3) 답에 쓰인 것만 단다 |
| 수집 | 실시간으로 읽은 것을 아카이브에 쓰지 않는다 |
| 애매한 지칭 | 풀 근거가 없으면 추측 없이 되묻는다(`clarify`) — 2026-12-10 에는 스레드·DM 후속만, 채널 root 는 2026-12-14 부터 |
| 채널 root 분해기 문맥 | 같은 채널 최근 24시간 QA 20건(질문·결말·좌표, 봇 답변 문장 없음) + 같은 1회 조회의 사람 메시지 50건 — `channel_context` (2026-12-14) |
| 한 요청의 Slack 조회 | 분해기 문맥·근거 후보·요약이 한 번 읽은 결과를 공유(`AnswerEngine.read_live`, 2026-12-14) |

감사: QA 기록 `live_stats`(조회마다 `read`·`eligible`·`candidates`·`chars`·`est_tokens`·`ms`,
본문 없음)·`live_used`·`live_hit`. `answer_quality.weekly` 가 `live` 합계와 `rates.liveHit` 을 낸다.

### 첨부 우선 검색 lane (B-111, 2026-12-11)

운영 문제 패킷에서 반복된 모양: 수치·표·파일 질문에 같은 낱말의 채팅이 근거 자리를 먼저
채워 첨부 본문이 모델에 가지 못했다(「원문에 수치가 없다」). 원인은 다섯이었다 — 채팅과 첨부가
한 순위표, 색인에 채팅 후보가 있으면 색인에서 빠진 첨부를 안 봄, Vision 길잡이가 검색 뒤에
붙음, 문서당 4줄 상한이 표 헤더·행·합계를 가름, 시험이 「찾을 수 있음」 만 봄.

| 무엇 | 계약 |
|---|---|
| 수집 | `ArchiveStore.search_lanes` 가 채팅·첨부를 **따로** 찾고 따로 줄 세운다. 첨부 lane 은 채팅 후보가 있어도 색인 누락(보이는 채널 첨부 중 색인 0줄)을 파일에서 읽는다. 권한 밖 경로는 DB 에도 묻지 않는다 |
| 순서 | 질문 첨부 → 지목 파일 → 우선 lane → 나머지 → 실시간(`evidence_lanes.arrange`). 파일·표·금액·수치 질문은 첨부 우선, 대화·발언 질문은 채팅 우선(첨부 최소 몫 보장) |
| 줄 종류 | 업로드 안내(`[첨부:…]`)·파일명만 있는 채팅 줄은 첨부 본문이 아니다. 파일 **이름만** 질문 낱말에 맞은 첨부 줄은 문서 첫머리만 남긴다 |
| 구조 구간 | 표는 제목·헤더·구분선·일치 행(양옆)·합계, 「전체·비교·순위·표로」 는 표 전체(행 상한 80, 넘으면 일치 행 창). 조항·회의록은 가장 가까운 제목과 양옆 문단. 결정적 규칙, LLM 재정렬 없음 |
| 최신성 | 최신 판만. 최신 판이 실패·보류·부분이거나 메시지가 지워졌으면 옛 판을 되살리지 않는다(`attachment_reader.iter_evidence`) |
| 실패 표시 | 지목한 파일을 못 쓰면 확인한 내용 뒤 맨 끝 한 줄 `미확인 항목: 파일(변환 실패·변환 대기·일부만 변환·본문 없음)` |
| 공통 경로 | TYBot·VIPBot 모두 같은 엔진. 답변·조언·후속 재검색은 **한 함수**(`AnswerEngine._collect_evidence`)로 모으고 줄 세운다. 복합 질문의 하위질문도 `respond` 를 지나 같은 함수에 닿는다(2단계) |
| 다시 연 좌표 | 후속 질문의 `EvidenceRef`·주어진 근거는 `_arrange_reopened`(`arrange(reopen=True)`) — 새로 고르거나 덜지 않고 lane 순서·Vision 우선만. 이전 답 **문장**은 오지 않는다. 좌표는 `resolve_refs` 가 현재 ACL·최신 판으로 다시 연다 |
| 기간 요약 | 채널 대화는 최근 꼬리, **첨부 문서는 질문 낱말이 맞은 구조 구간 또는 첫머리+합계**(`attachment_window`). 파일 질문이면 첨부 블록이 먼저, 전문 봇 글자 예산은 lane 별 몫(채팅 우선이면 첨부 1/4, 첨부 우선이면 채팅 1/8 — `budget_blocks`) |
| 성능 | 첨부 경로는 **보이는 채널의 디렉터리만** 열거하고 목록은 디렉터리 `mtime` 으로 확인(`archive/attachment_inventory.py`, racy 2초 안은 기억 안 함). 「색인에 있다」 는 60초 기억(0줄은 매번 확인). 캐시는 권한 판정이 아니다 — 범위는 매 요청 `visible_channel_docs`, 읽은 문서는 다시 `visible_predicate` |

감사: QA 기록 `lane_stats`(후보·선택·질문 첨부·지목 파일·색인 누락 보완·구조 구간 줄·거른
이유별 수·단계별 ms·모델 입력의 첨부/채팅 수, 본문 없음). `answer_quality.weekly` 가 `lanes`
합계와 `attachmentInputRate` 를 낸다. 회귀 평가: `scripts/attachment_lane_eval.py`
(합성 사례 `tests/fixtures/attachment_lane_eval/cases.json` — 패킷의 모양만 옮겼다).

## I. 조직장 자동 보고

- 대상 해석 view: `channel(org_code)` → `org_unit(manager_emp_no)` → `employee(active,email)`
  → `user_identity`. 이름·직급 문자열 추정 금지. **「본사」 판정 기준이 필요**(`company_code`?
  `org_path` 루트?)
- 일정은 DB `report_policy(kind daily|weekly, enabled, local_time, weekday)`. systemd 는
  매분 도는 sender 하나(`schedule_dm.py` 와 같은 모양)가 정책을 읽는다 — `.env` 정본 아님
- 생성 1회 · 전달 N회: `org_report(org_code, period, kind, perspective, report_revision,
  digest_revisions, body, evidence_refs)` 와 `org_report_delivery(report_id, channel
  slack|email, recipient_emp_no, status, attempts, next_attempt_at, …, UNIQUE(org_code,
  period, report_revision, channel, recipient))` — `schedule_dm_delivery`(`schedule_dm_schema.sql:104-134`)
  상태기계 재사용. 재전송은 `org_report.body` 재사용, 모델 재호출 없음
- 관점 profile(CEO·CFO·본부장·중립)은 정렬·강조·섹션만 바꾸는 프롬프트 부록 — 시험은
  같은 입력에서 숫자·날짜 집합이 관점 간에 같아야 한다
- **일일은 당일(2026-12-10, P1-1).** 17시 보고는 그날 00:00 ~ 실행 시각을 다룬다. 보고 직전
  `report_day_digest` 가 보고 대상 조직 채널의 그날 digest 를 같은 batch 경로·batch 풀로 **하루 한 번**
  확정한다(`digest_run.kind='report_day'` 가 표지 — 같은 날 다시 돌면 호출 0, 보고·전달 멱등이라 DM 0).
  다른 digest 실행이 잠금을 쥐면 그 회차는 일일을 미룬다. 17시 이후 원문은 다음 날 밤 정규 digest 가
  그날을 다시 만들며 당일 판은 stale(`source_changed`), 보고는 다시 보내지 않는다. 주간은 끝난 주 그대로
- **이메일은 막혀 있다**(경로 없음). Slack DM 부터 하고, relay 정보가 오면 같은 delivery 표에
  `email` 채널로 붙인다. 인바운드 포트는 필요 없다(SMTP 아웃바운드)

## J. 배포·절체와 롤백

| 단계 | 켜는 것 | 롤백 |
|---|---|---|
| 1 | profile 스키마·검증, independent 신규 등록 차단, 공통 summary 프롬프트, digest 확장 migration | 코드 revert. migration 은 컬럼·표 추가만이라 남겨도 무해 |
| 2 | golden eval(서버, 실제 원문 — 결과는 수치만 저장) | — |
| 3 | digest 대상 = active 전 채널, shadow 생성 | 타이머 끄기 |
| 4 | 검색 A/B(그림자 측정) | 플래그 |
| 5 | TYBot·VIPBot `summary_engine=internal` | profile 값 `specialist` 로 되돌림(Hermes 자산 그대로 있음) |
| 6 | 일일 자동 요약 ON, 검토 타이머·DM/Canvas OFF, 검토 표 REVOKE | 타이머 다시 켜기 · GRANT |
| 7 | 30일 소급 dry-run → 소량 apply | 큐 정지(멱등이라 재실행 안전) |
| 8-10 | 조직장 일일보고 — 시험 조직 1곳 → 전체 | `report_policy.enabled=false` |
| 11 | Hermes 서비스·옛 검토 타이머·자산 제거 | 이 단계부터 되돌리려면 재설치 — **eval 통과·안정화 확인 뒤에만** |

## 예상 비용 (가정을 밝힌 추정 — 서버 dry-run 으로 바꾼다)

단가(`gateway/router.py`, USD/백만 토큰 입력·출력): Haiku 4.5 1/5 · Haiku 5.5 0.10/0.50 ·
Sonnet 5.5 2/10 · Opus 5.5 4/20.

가정: 대화 있는 채널-일 1건 = 입력 5.5k(원문 4k + 고정 프롬프트 1.5k) · 출력 0.6k.

| 모델 | 채널-일 1건 | 하루 100채널 | 1년 소급(2.5만 채널-일) |
|---|---|---|---|
| Haiku 5.5 | $0.0009 | $0.09 | $21 |
| Haiku 4.5(현 digest) | $0.0085 | $0.85 | $213 |
| Sonnet 5.5(TYBot 동등) | $0.017 | $1.7 | $425 |
| Opus 5.5(VIP 동등) | $0.034 | $3.4 | $850 |

- 원문 없는 날·source hash 같은 날은 0원. prompt cache 로 고정 1.5k 는 약 1/10
- 조직장 보고(가정: 대상 조직 60곳, 보고 1건 입력 20k·출력 1.5k): 일일 Sonnet 약
  $0.055/건 → **$3.3/일**, 주간 Opus 약 $0.11/건 → **$6.6/주**. 사용자별이 아니라 조직별 1회 생성
- 저가 모델이 golden eval 기준을 못 넘으면 낮추지 않는다(요청서 F)

## 오너 결정 (2026-12-08, 위 질문에 대한 답)

- **독립 런타임:** 더 쓰지 않는다. 신규 등록 차단(B-105 1단계 반영)에 더해 **운영 중인
  독립 봇도 종료**한다
- **이메일:** SMTP relay 가 아니라 **그룹웨어 알림**을 쓴다. 호출 방식은 받은 뒤 붙이고,
  이번 차례에서는 넘어간다(Slack DM 먼저)
- **보고 대상 조직:** `org_unit.kind IN ('team', 'hq')`(본사 팀·본부). 조직장은
  그 조직 소속 `employee.position = '공통'` 인 사람이다 — `manager_emp_no` 가 아니다.
  이름·직급 문자열로 추정하지 않는다는 원칙은 그대로다
- **나머지:** 제안한 순서대로

## 처음에 물었던 것(기록)

1. **이메일 경로** — 사내 SMTP relay 주소·발신 계정·허용 수신 도메인. 없으면 Slack 만
2. **「본사」 판정 기준** — `org_unit` 의 어떤 값으로 본사 조직을 고르나
3. **B-104 `independent`** — 신규 등록 차단은 원칙상 바로 한다. 이미 등록된 독립 봇이
   있으면 유지·전환 여부
4. **조직 동기화** — 타이머가 없어 조직장 변경이 「다음 회차」 에 반영된다는 보장이 없다.
   `tybot-sync.timer` 를 이 작업에 포함할지
5. **golden eval 표본** — 서버의 실제 채널-일 표본 수(제안: TYBot 30 · VIPBot 20)와
   통과 기준(제안: 금액·날짜·기관·이름 보존 100%, 중요사항 누락률 Hermes 이하)
