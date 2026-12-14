# AGENTS.md — TYBot (Codex / 에이전트 공통 규칙)

> 이 파일은 Codex 및 CLAUDE.md를 읽지 않는 도구가 참조하는 규칙이다.
> Claude Code용 상세는 `CLAUDE.md`, 도메인 표준은 `.claude/skills/`, `.claude/agents/` 참조.

## 시작하기 (에이전트·신규 참여자 공통)

```bash
# 1) 커밋 가드 활성화 — 도구와 무관하게 걸린다. 처음에 반드시 한 번
git config core.hooksPath .githooks

# 2) 환경
python3.11 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# 3) 통과해야 시작할 수 있다
pytest                              # 154 tests
ruff check src tests scripts        # 0 errors
```

**작업 대상은 [`BACKLOG.md`](BACKLOG.md) 에서 고른다.** 착수 시 그 항목 상태를
`진행중 (담당/날짜)` 로 바꿔 커밋해 중복 작업을 막는다.

- 시크릿 없이도 테스트는 전부 돌아간다. `.env` 는 봇을 실제로 띄울 때만 필요하다.
- `.claude/hooks/guard.py` 는 **Claude Code 전용**이다. 다른 도구는 그 훅을 거치지 않으므로
  `.githooks/pre-commit`(도구 무관)이 실제 방어선이다. 1번을 건너뛰면 보호가 없다.

## 프로젝트
태영건설 Slack AI TFT. 본부/팀별 **멀티 워크스페이스 Slack 봇**이 대화·첨부를
수집→요약해 **중앙 MD 아카이브**에 쌓고, 모든 봇은 권한이 허용된 **중앙 아카이브의 원문**
(과 아직 수집 전인 실시간 Slack 대화)을 근거로 답한다. 멀티 LLM(Claude·GPT 등)을 게이트웨이로 라우팅하며 모델 선택을 지원한다.

## 절대 원칙 (위반 시 데이터 자산 오염 — 리뷰에서 반려)
1. **원문 보존 · 봇 출력은 원문 좌표를 물고 있을 때만 근거가 된다** — 원문 아카이브에는
   원문만 쌓는다. 봇이 만든 요약(digest)은 **별도 derived 저장소**(`channel_day_digest` 등)에만
   두고 원문 아카이브에 쓰지 않는다. 실시간 조회로 읽은 대화에도 같다 — **봇 발언은 싣지 않는다.**
   후속 질문도 같다 — 이어 가는 것은 이전 답변 문장이 아니라 그 답변이 읽은 **원문
   좌표**(`EvidenceRef`)이고, 매번 현재 권한으로 다시 연다(현재 ACL 재검사).
   설계: [`docs/design/thread-follow-up-evidence.md`](docs/design/thread-follow-up-evidence.md)

   > **2026-12-08 (오너 결정) — 사람 요약 승인 폐지, 자동 digest 도 근거로 쓴다(사람 승인 없음).**
   >
   > 요약은 봇이 매일 자동으로 만든다. 사람 검토·승인 단계는 없다(B-107). 대신 아래를 **전부**
   > 지킨다 — 막으려던 것(봇이 자기 출력을 되먹여 편향되는 것)은 그대로다.
   >
   > 1. **원문 좌표 상속** — digest 문장은 자기가 읽은 원문의 `EvidenceRef` 집합을 물고,
   >    출처는 끝까지 원문 링크다. 좌표를 잃은 digest 는 근거로 쓰지 않는다. 쓸 때마다
   >    그 좌표를 **요청자의 현재 권한(ACL)으로 다시 연다**
   > 2. **원문 우선** — digest 와 원문의 숫자·날짜가 엇갈리면 원문을 따른다.
   >    digest 의 숫자·날짜는 원문에 있는 것만 쓴다
   > 3. **stale** — 원문이 수정·삭제되면 그 digest 는 근거에서 빠지고 다시 만든다
   > 4. **세대 상한 2 · 단일 채널** — 원문 → 일일 → 주간에서 멈추고, 주간의 입력은 원문
   >    좌표다(일일 digest 를 다시 요약하지 않는다). 한 digest 는 한 채널만 묶는다
   > 5. **재수집 금지** — 봇 답변·digest 를 원문 아카이브로 다시 거두지 않는다.
   >    봇 출력이 봇 출력의 원문이 되는 순환을 막는 마지막 자리다
   >
   > 설계: [`docs/design/shared-runtime-auto-digest.md`](docs/design/shared-runtime-auto-digest.md)
2. **출처 강제** — 모든 답변 끝에 `출처: [조직명]업무명, 📄문서(날짜)`. 출처 없으면 근거 없는 답.
   채널명이 아니라 사람이 부르는 조직 이름이다(`channels.source_label`, 예: `[전산팀]공지`).
   아직 아카이브에 없는 실시간 대화는 **Slack 메시지 링크**를 출처로 붙인다.
   아카이브 문서로 붙이면 그 문서에 없는 내용이 되어 사람이 확인하러 갔다가 못 찾는다.
3. **권한은 막는 쪽이 기본값** — `visibility: public` 명시 없으면 비공개. 답변 생성 **이전에** 권한 필터.
4. **크로스 워크스페이스 조회는 화이트리스트만.**
5. **PII 는 가린 뒤 보관, 못 가리면 격리** (2026-11-10 오너 결정, B-86) —
   대화·추출문 **안의 값**은 `sensitive_mask.mask_sensitive()` 로 가리고 보관한다.
   되돌릴 수 없고(열쇠를 만들지 않는다), 문서 안에서만 번호로 구분한다.
   **문서 자체가 민감물**인 것(등기부등본·계약자 명단)과 추출문이 없는
   이미지·스캔본은 전과 같이 격리한다 — 값을 지워도 그것은 여전히 그 문서이고,
   글자 위치를 모르면 가린 척밖에 못 한다.
   전달 직전에도 같은 마스커를 거친다(`Answer.to_slack`·`근거 보기`).

   > **2026-11-20 (오너 결정) — B-81 이미지의 외부 Vision 전송은 예외.**
   >
   > Archiver가 정본으로 수집한 PNG/JPEG/WebP 이미지는 사진 속 PII를 외부 전송 전에
   > 판별·가림 처리하거나 건별 승인하지 않아도, 운영자가 켠 Vision 정책에 따라 승인된
   > Google 모델로 전송할 수 있다. 이는 **이미지 전송 전 PII 관문만 폐지**한 결정이다.
   > 현재 ACL·정본 좌표와 원본 해시·봇 출력 제외·모델/무료 quota 확인은 유지한다.
   > 모델이 돌려준 설명·OCR 텍스트는 저장·전달 전에 기존 마스커와 출력 가드를 거치고,
   > 얼굴 신원 식별과 차량번호 전사는 계속 금지한다. PDF/HWP·스캔 문서와 대화·추출문의
   > PII 규칙은 이 예외에 포함되지 않는다.
6. **시크릿은 저장소 밖** — 토큰/API키는 서버 시크릿 매니저에만. 저장소엔 `.env.example`만.
7. **사람 발언 ↔ 문서 분리**, 엇갈리면 두 시점 병기.
8. **봇 단일 인스턴스** — 같은 토큰으로 2곳 기동 금지(중복 답변·비용 2배). force push 금지.

## 봇은 공유 런타임 위의 profile 이다 (2026-12-08 오너 결정 · B-105)

- 새 봇은 **공유 `WorkspaceBot` 런타임 위의 선언형 profile**(`tybot.bot_profile`)과 등록된
  순수 hook 으로만 만든다. VIPBot 이 본보기다
- 봇마다 별도 프로세스·systemd 단위·Socket Mode 연결·RPC worker·archive writer·LLM gateway·
  비용 원장을 두지 않는다 — **독립 런타임 금지**. 독립 실행(`independent`) 봇은 새로 등록하지
  않고 운영 중인 것도 종료한다
- 봇 코드가 Slack 토큰·API 키·env 를 직접 읽지 않고, 검색·ACL 을 복제하지 않는다
- 예외는 오너 승인과 BACKLOG 결정 번호가 있어야 하며 `tests/test_shared_runtime_contract.py`
  의 허용 목록이 막는다
- 새 봇(tybot·vipbot 이 아닌 key)은 **적용된 DB profile 판**으로만 존재한다(B-105 P0-2).
  공유 런타임이 기동 때 `tybot.profile_bots` 로 같은 저장소·같은 gateway 비용 장부 위에 만든다.
  근거 정책은 기존 둘(`requester_acl`·`vip_access`) 중 하나, Slack 연결은 `bot_connection` 정본뿐.
  실패하면 그 봇만 빠지고 `bot_profile_runtime` 에 고정 낱말이 남는다

## HWP/HWPX 수집 제외 (2026-12-14 오너 결정 · B-113)

- HWP/HWPX는 다운로드·직접 변환·첨부 정본 생성 대상에서 제외한다.
- 사람이 쓴 원래 메시지와 PDF 연결용 파일 ID·이름·Slack 좌표는 보존할 수 있다.
- 문서 본문은 승인된 rhwp 앱이 올린 PDF로 수집하며 기존 PII·ACL·최신 판 검사를 적용한다.
- 기존 HWP 파일·정본을 삭제하거나 덮어쓰지 않는다. 정책이 off여도 직접 변환하지 않는다.

## Hermes 요약 런타임 폐지 (2026-12-10 · B-106 P0-1)

- TYBot·VIPBot 요약은 공통 엔진 한 경로다 — profile `summary_engine=internal` 이 기본값이다.
  요약을 위해 Hermes(전문 봇 RPC)를 부르지 않는다
- 공통 설치·업데이트는 `hermes-rpc@*`·`hermes-rpc-shared`·`hermes`·`hermes-archive-pull` 을
  설치·enable·기동하지 않고, 돌고 있으면 멈추고 끈다. unit 파일·코드는 롤백용으로만 남는다
- Hermes 는 필수 앱이 아니다 — 초대 배치가 넣지 않고 `/채널 상태` 는 `해당 없음(내부 요약)`
- DB 에 옛 `specialist` 판이 남아 있으면 `legacy_specialist_rollout` 으로 보이고,
  배포 절차의 `python -m tybot.bot_profile_store --migrate-internal --apply` 로 옮긴다

> **2026-09-11 (오너 결정) — 근거 범위를 「아카이브」 에서 「아카이브 + 실시간」 으로.**
>
> 사람이 봇과 **이어서 묻기** 때문이다. 방금 오간 이야기가 검색에 안 잡히면
> "모른다" 만 답하게 되고, 그건 대화가 아니다.
>
> 넓힌 것은 **근거의 범위뿐**이다. 나머지는 그대로다.
> - 권한은 아카이브와 같은 기준 — 요청자가 볼 수 있는 채널만
>   (`specialist_tools.ToolBox._fetch_recent`)
> - 봇 발언 제외(원칙 1), Slack 링크 출처 + `[실시간]` 표시(원칙 2)
> - 실시간으로 읽은 것을 **아카이브에 쓰지 않는다.** 수집은 마스터 몫이다

## 코드 규칙
- 언어: Python 3.11+. 포맷/린트: `ruff`. 테스트: `pytest`.
- LLM 호출은 반드시 `src/tybot/gateway/` 게이트웨이 경유. 프로바이더 SDK를 봇 로직에 직접 사용 금지.
- Slack 연동은 Socket Mode 아웃바운드 전용.
- **봇이 자기 출력을 다시 학습·근거로 삼는 경로를 만들지 않는다.** 원래 "인바운드 금지"로 적었던
  규칙의 실제 의도가 이것이다(자가학습으로 편향이 굳는 것을 막는다). 원칙 1과 같은 축이다.
- 네트워크 노출은 **별개 축**이다. 인터넷 대상 인바운드는 여전히 금지.
  사내 VPN 내부에 한정하고 **사람이 관리·승인하는** 경로는 허용한다(2026-08-25 오너 승인,
  관리 콘솔 B-08). 조건: VPN 내부만 · 승인권자 1인 · 원문 편집 경로 없음.
- 레거시 그룹웨어 연동은 읽기 전용, 결재는 알림만(write 금지).
- 금액·날짜·기관명·사람 이름은 추론/반올림 금지, 원문 그대로.

## 커밋
- 시크릿·PII 커밋 금지. `.githooks/pre-commit` 이 차단한다(활성화는 위 1번).
- `archive/` · `qa-log/` 는 사내 대화 원문·감사기록이다. **코드 저장소에 커밋 금지.**
- `.env`는 커밋하지 않고 `.env.example`만. 예시 파일에도 **인라인 주석 금지**
  (`VAR=값  # 설명` 형태는 파서에 따라 주석이 값에 섞인다).
- 커밋/PR은 사람이 검토 후 진행. force push 금지.

## 설계 문서 지도
| 주제 | 문서 |
|---|---|
| 백로그·인계 | [`BACKLOG.md`](BACKLOG.md) |
| **검증 요청**(내가 확신 못 한 것) | [`docs/verification/`](docs/verification/) |
| 구조 개요·도식 | [`README.md`](README.md) |
| 멀티 워크스페이스·권한 3층 | [`docs/multi-workspace.md`](docs/multi-workspace.md) |
| 에이전트 구조(하지 않을 것 포함) | [`docs/design/agent-architecture.md`](docs/design/agent-architecture.md) |
| DB 선택·조직 권한 | [`docs/design/db-and-acl.md`](docs/design/db-and-acl.md) |
| 그룹웨어 연동 | [`docs/design/oracle-sync.md`](docs/design/oracle-sync.md) |
| 서버 배치 | [`docs/deploy/rocky8.md`](docs/deploy/rocky8.md) |
| 공유 런타임·Hermes 폐지·자동 digest | [`docs/design/shared-runtime-auto-digest.md`](docs/design/shared-runtime-auto-digest.md) |

## 판단이 필요할 때
- **원문(`## 원문` 블록)을 수정하는 변경**은 제안하지 말 것. 예외는 PII 삭제(사람 승인 + 묘비)뿐.
- **새로 포트를 여는 설계**는 오너 승인이 필요하다. 관리 콘솔(B-08)은 승인됨 —
  단 VPN 내부 한정·승인권자 1인·원문 편집 경로 없음이 조건이다.
  다른 노출 경로를 추가하려면 다시 승인을 받는다.
- 애매하면 **막는 쪽·안 하는 쪽**을 고르고 BACKLOG 에 결정 필요 항목으로 남긴다.
