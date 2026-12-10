-- 자동 digest (B-107) — 채널×일 digest 를 사람 승인 없이 근거로 쓰는 단계
--
-- 설계: docs/design/shared-runtime-auto-digest.md §C~F
-- 결정: CLAUDE.md 원칙 1 「2026-12-08 오너 결정」 — 봇 출력도 근거로 쓴다. 단 다섯 조건:
--   1. 원문 좌표 상속 — 항목마다 원문 `EvidenceRef` 를 문다(`sections` 안). 좌표 없는 항목은 근거 아님
--   2. 원문 우선 — 숫자·날짜는 그 항목이 가리키는 원문 줄에 있는 것만(배치가 검사)
--   3. stale — 원문이 바뀌면 새 행이 생기고 옛 행은 `stale_at`(B-93 규칙 그대로)
--   4. 세대 상한 2·단일 채널 — 한 행은 한 채널·하루. 주간은 원문 좌표를 입력으로 받는다
--   5. 재수집 금지 — 이 표는 원문 아카이브가 아니다. 수집기는 읽지 않는다
--
-- B-93 `channel_day_digest` 를 **확장**한다(추가만 — 기존 행·열 유지). 이 파일은
-- `channel_day_digest_schema.sql` 과 `archiving_schema.sql` 뒤에 적용한다.
--
-- 멱등. 적용: sudo /opt/tybot/deploy/apply-schema.sh

-- 섹션(중요사항·성과·현안·문제점·위험요인·일정·금액수치). 모양:
--   {"important": [{"text": "...", "refs": [EvidenceRef JSON, ...]}], ...}
-- 옛 행(B-93 색인 문장만)은 '{}' 다 — 검색 길잡이로만 쓰이고 근거가 되지 않는다.
ALTER TABLE channel_day_digest
    ADD COLUMN IF NOT EXISTS sections jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE channel_day_digest
    ADD COLUMN IF NOT EXISTS input_tokens integer NOT NULL DEFAULT 0;
ALTER TABLE channel_day_digest
    ADD COLUMN IF NOT EXISTS output_tokens integer NOT NULL DEFAULT 0;
ALTER TABLE channel_day_digest
    ADD COLUMN IF NOT EXISTS cost_usd numeric(12, 6) NOT NULL DEFAULT 0;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'channel_day_digest_sections_object'
    ) THEN
        ALTER TABLE channel_day_digest ADD CONSTRAINT channel_day_digest_sections_object
            CHECK (jsonb_typeof(sections) = 'object');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'channel_day_digest_usage_nonneg'
    ) THEN
        ALTER TABLE channel_day_digest ADD CONSTRAINT channel_day_digest_usage_nonneg
            CHECK (input_tokens >= 0 AND output_tokens >= 0 AND cost_usd >= 0);
    END IF;
END $$;

COMMENT ON COLUMN channel_day_digest.sections IS
    'B-107 섹션 요약. 항목마다 원문 좌표(refs). 좌표 없는 항목은 근거가 아니다(원칙 1).';

-- 대상 채널: 수집 중(active)인 전 채널. 필요한 열만 읽는다.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tybot_digest') THEN
        EXECUTE 'GRANT SELECT (workspace, channel_id, mode) ON archive_channel_mode TO tybot_digest';
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 실행 원장 · 예산 원장 · 소급 큐 (B-107 2단계)
-- ---------------------------------------------------------------------------

-- 실행 한 번 = 한 행. 무엇을 몇 개 만들고 얼마를 썼나. 본문은 담지 않는다.
CREATE TABLE IF NOT EXISTS digest_run (
    id               bigserial PRIMARY KEY,
    kind             text NOT NULL
                     CHECK (kind IN ('nightly', 'backfill', 'manual', 'report_day')),
    actor            text NOT NULL CHECK (actor <> ''),
    since_day        date,
    until_day        date,
    channels         integer NOT NULL DEFAULT 0 CHECK (channels >= 0),
    planned_calls    integer NOT NULL DEFAULT 0 CHECK (planned_calls >= 0),
    made             integer NOT NULL DEFAULT 0 CHECK (made >= 0),
    unchanged        integer NOT NULL DEFAULT 0 CHECK (unchanged >= 0),
    rejected         jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(rejected) = 'object'),
    dropped_items    jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(dropped_items) = 'object'),
    skipped_over_cap integer NOT NULL DEFAULT 0 CHECK (skipped_over_cap >= 0),
    deferred_budget  integer NOT NULL DEFAULT 0 CHECK (deferred_budget >= 0),
    input_tokens     bigint NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens    bigint NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_usd         numeric(12, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    state            text NOT NULL DEFAULT 'running'
                     CHECK (state IN ('running', 'done', 'failed', 'deferred_budget')),
    error_code       text NOT NULL DEFAULT '' CHECK (error_code ~ '^[a-z0-9_-]{0,64}$'),
    started_at       timestamptz NOT NULL DEFAULT now(),
    finished_at      timestamptz
);
CREATE INDEX IF NOT EXISTS digest_run_started ON digest_run (started_at DESC);
-- 'report_day'(B-109 P1-1): 17시 일일 보고 직전에 그날 digest 를 확정한 실행. 하루 한 행이
-- 「이미 확정했다」 표지다(같은 날 다시 돌아도 모델을 부르지 않는다). 이미 깔린 표는 CHECK 를
-- 바꿔 단다 — 기존 값은 모두 새 목록 안이라 재적용해도 안전하다.
ALTER TABLE digest_run DROP CONSTRAINT IF EXISTS digest_run_kind_check;
ALTER TABLE digest_run ADD CONSTRAINT digest_run_kind_check
    CHECK (kind IN ('nightly', 'backfill', 'manual', 'report_day'));
CREATE INDEX IF NOT EXISTS digest_run_kind_day ON digest_run (kind, since_day);

-- 모델 비용 원장 — 날짜·풀·워크스페이스별 누적. 배치가 대화형 몫을 쓰지 못하게 하는 근거.
--   interactive: 질문 답변 · batch: digest·소급 · report: 조직장 보고(B-109)
CREATE TABLE IF NOT EXISTS model_budget_ledger (
    day        date NOT NULL,
    pool       text NOT NULL CHECK (pool IN ('interactive', 'batch', 'report')),
    workspace  text NOT NULL,
    calls      integer NOT NULL DEFAULT 0 CHECK (calls >= 0),
    cost_usd   numeric(12, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (day, pool, workspace)
);

-- 풀별 일일 상한. **행이 없으면 코드 기본값**(`digest_jobs.DEFAULT_CAPS`)을 쓴다.
CREATE TABLE IF NOT EXISTS model_budget_policy (
    pool          text PRIMARY KEY CHECK (pool IN ('interactive', 'batch', 'report')),
    daily_cap_usd numeric(10, 2) NOT NULL CHECK (daily_cap_usd >= 0),
    updated_by    text NOT NULL CHECK (updated_by <> ''),
    reason        text NOT NULL CHECK (reason <> ''),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- 소급 큐 — 채널×날짜 하나 = 한 행. 최신 날짜부터 처리한다.
-- `deferred_budget` 은 상한에 닿아 다음 회차로 넘긴 것(실패 아님).
CREATE TABLE IF NOT EXISTS digest_backfill_job (
    id          bigserial PRIMARY KEY,
    workspace   text NOT NULL,
    channel_id  text NOT NULL,
    day         date NOT NULL,
    state       text NOT NULL DEFAULT 'queued'
                CHECK (state IN ('queued', 'done', 'unchanged', 'empty', 'rejected',
                                 'deferred_budget', 'cancelled')),
    attempts    integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    error_code  text NOT NULL DEFAULT '' CHECK (error_code ~ '^[a-z0-9_-]{0,64}$'),
    requested_by text NOT NULL CHECK (requested_by <> ''),
    run_id      bigint REFERENCES digest_run (id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT digest_backfill_job_once UNIQUE (workspace, channel_id, day)
);
CREATE INDEX IF NOT EXISTS digest_backfill_job_pending
    ON digest_backfill_job (day DESC)
    WHERE state IN ('queued', 'deferred_budget');

REVOKE ALL ON digest_run, model_budget_ledger, model_budget_policy, digest_backfill_job FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tybot_digest') THEN
        -- 배치: 원장을 쓰고 큐를 소비한다. 정책은 읽기만.
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON digest_run TO tybot_digest';
        EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE digest_run_id_seq TO tybot_digest';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON model_budget_ledger TO tybot_digest';
        EXECUTE 'GRANT SELECT ON model_budget_policy TO tybot_digest';
        EXECUTE 'GRANT SELECT, UPDATE (state, attempts, error_code, run_id, updated_at) ON digest_backfill_job TO tybot_digest';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        -- 콘솔·봇(같은 역할): 현황을 읽고, 소급을 큐에 넣고, 정책을 바꾼다. 원장은 대화형 몫을 더하기만.
        EXECUTE 'GRANT SELECT ON digest_run, model_budget_ledger TO tyslackai';
        -- 봇(같은 역할)이 대화형 풀(interactive) 지출을 더한다(B-107, budget_ledger). 행을 지우거나
        -- 날짜·풀을 바꿀 수 없게 더하는 칸만 연다.
        EXECUTE 'GRANT INSERT ON model_budget_ledger TO tyslackai';
        EXECUTE 'GRANT UPDATE (calls, cost_usd, updated_at) ON model_budget_ledger TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON model_budget_policy TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT ON digest_backfill_job TO tyslackai';
        -- 콘솔은 취소·재대기만 한다(state). 결과 칸은 배치 몫이다.
        EXECUTE 'GRANT UPDATE (state, updated_at) ON digest_backfill_job TO tyslackai';
        EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE digest_backfill_job_id_seq TO tyslackai';
    END IF;
END $$;

COMMENT ON TABLE digest_run IS 'B-107 digest 실행 원장. 수량·토큰·비용·거절 코드만(본문 없음).';
COMMENT ON TABLE model_budget_ledger IS 'B-107 모델 비용 원장(날짜·풀·워크스페이스). 배치는 대화형 몫을 못 쓴다.';
COMMENT ON TABLE model_budget_policy IS 'B-107 풀별 일일 상한. 행 없음 = 코드 기본값.';
COMMENT ON TABLE digest_backfill_job IS 'B-107 소급 큐(채널×날짜). 최신 날짜부터, 상한 초과는 deferred_budget.';

-- ---------------------------------------------------------------------------
-- B-107 주간 digest. 입력은 일일 digest 가 아니라 **그 주의 원문 좌표**다(세대 상한 2,
-- CLAUDE.md 원칙 1 조건 4). 한 행은 한 채널×한 주(월요일 시작, KST)만 묶는다.
-- 저장은 덮어쓰지 않는다 — 지문이 바뀌면 새 행을 넣고 이전 행에 stale_at 을 찍는다.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS channel_week_digest (
    id                 text PRIMARY KEY,
    workspace          text NOT NULL,
    channel_id         text NOT NULL,
    week_start         date NOT NULL,                 -- 월요일(KST)
    revision           text NOT NULL,                 -- 입력 지문(그 주 원문 파일·첨부 해시)
    body               text NOT NULL,
    terms              text[] NOT NULL DEFAULT '{}',
    sections           jsonb NOT NULL DEFAULT '{}',   -- 항목마다 원문 좌표(refs)
    source_files       jsonb NOT NULL,
    source_attachments jsonb NOT NULL DEFAULT '[]',
    model              text NOT NULL,
    provider           text NOT NULL,
    prompt_revision    text NOT NULL,
    input_tokens       integer NOT NULL DEFAULT 0,
    output_tokens      integer NOT NULL DEFAULT 0,
    cost_usd           numeric(12, 6) NOT NULL DEFAULT 0,
    stale_at           timestamptz,
    stale_reason       text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT channel_week_digest_once UNIQUE (workspace, channel_id, week_start, revision),
    CONSTRAINT channel_week_digest_monday CHECK (extract(isodow FROM week_start) = 1),
    CONSTRAINT channel_week_digest_body_len CHECK (char_length(body) BETWEEN 1 AND 2000),
    CONSTRAINT channel_week_digest_terms_len CHECK (cardinality(terms) <= 40),
    CONSTRAINT channel_week_digest_sections_shape CHECK (jsonb_typeof(sections) = 'object')
);
CREATE INDEX IF NOT EXISTS channel_week_digest_current
    ON channel_week_digest (workspace, channel_id, week_start)
    WHERE stale_at IS NULL;

REVOKE ALL ON channel_week_digest FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tybot_digest') THEN
        EXECUTE 'GRANT SELECT, INSERT ON channel_week_digest TO tybot_digest';
        EXECUTE 'GRANT UPDATE (stale_at, stale_reason) ON channel_week_digest TO tybot_digest';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        EXECUTE 'GRANT SELECT ON channel_week_digest TO tyslackai';
    END IF;
END $$;
