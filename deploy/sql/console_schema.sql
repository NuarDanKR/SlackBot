-- TYBot 관리 콘솔 스키마 (PostgreSQL 16)
--
-- 적용:  psql -U <사용자> -d tyslackai -f deploy/sql/console_schema.sql
-- 이 파일은 여러 번 실행해도 안전하다(IF NOT EXISTS).
--
-- DB 이름은 `tyslackai` 다. 아래 GRANT 예시의 역할 이름(tybot_console·tybot_bot)은
-- DB 이름과 다른 개념이니 그대로 두어도 된다.
--
-- ## 대전제 — DB 는 진실이 아니다
-- 원문의 진실은 `/var/lib/tybot/archive` 의 MD 파일이다. DB 는 매 질문마다 수천 개 MD 를
-- 읽지 않으려고 두는 파생물이다(`docs/design/db-and-acl.md`).
--
-- | 성격 | 테이블 | DROP 되면 |
-- |---|---|---|
-- | 재빌드 가능 | archive_doc, archive_course, usage_daily | MD·감사기록에서 다시 만든다 |
-- | 백업 필수 | workspace, workspace_secret, harness_*, deploy_*, archive_read_audit, anomaly | 복구 불가 |
--
-- 재빌드 가능한 테이블에는 사람이 만든 정보를 넣지 않는다. 넣는 순간 이 성질이 깨진다.

BEGIN;

-- ===========================================================================
-- 1. 워크스페이스 등록 (`.env` 편집을 대체한다)
-- ===========================================================================

-- 키는 아카이브 디렉터리 이름과 문서 프론트매터에 함께 쓰인다. 그래서 바꿀 수 없다.
-- 정규식은 콘솔 화면의 검사와 같은 규칙이다.
CREATE TABLE IF NOT EXISTS workspace (
    key           text PRIMARY KEY CHECK (key ~ '^[a-z][a-z0-9-]{1,23}$'),
    label         text NOT NULL CHECK (label <> ''),
    -- root: 산하 워크스페이스 자료를 공유 표시와 무관하게 열람하고,
    --       자기 워크스페이스 안에서 채널 멤버십 필터를 받지 않는다.
    role          text NOT NULL DEFAULT 'member' CHECK (role IN ('root', 'member')),
    -- 등록 오류는 이 워크스페이스만 멈춘다. 다른 봇은 계속 뜬다.
    state         text NOT NULL DEFAULT 'enabled'
                  CHECK (state IN ('enabled', 'disabled', 'error')),
    error         text,
    -- 워크스페이스별 일 사용 상한. 전체 합산 상한과 별도로 이 값이 먼저 걸린다.
    limit_usd     numeric(10, 2) NOT NULL DEFAULT 2 CHECK (limit_usd >= 0),
    archive_path  text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    created_by    text NOT NULL,
    CONSTRAINT error_only_when_error CHECK (state = 'error' OR error IS NULL)
);

-- 크로스 워크스페이스 열람 화이트리스트(단방향). 이건 '넘어갈 수 있는 후보'만 정한다.
-- 실제로 무엇이 넘어가는지는 읽는 쪽이 root 인지, 문서에 share_with 가 있는지로 갈린다.
CREATE TABLE IF NOT EXISTS workspace_readable (
    reader  text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    target  text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    PRIMARY KEY (reader, target),
    CONSTRAINT no_self_read CHECK (reader <> target)
);

-- 시크릿은 암호화해서만 담는다. **복호화 조회 API 는 만들지 않는다.**
-- 봇 프로세스가 기동 시 한 번 복호화해 메모리에 들고, 콘솔은 mask 만 읽는다.
CREATE TABLE IF NOT EXISTS workspace_secret (
    workspace   text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    kind        text NOT NULL CHECK (kind IN ('bot', 'app')),
    ciphertext  bytea NOT NULL,
    -- 화면에 보여 줄 가린 값. 예: xoxb-4821…9f0c
    mask        text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    updated_by  text NOT NULL,
    PRIMARY KEY (workspace, kind)
);

COMMENT ON TABLE workspace_secret IS
    '봇/앱 토큰. 평문 저장 금지, 복호화 조회 API 금지. 콘솔은 mask 만 읽는다.';

-- ===========================================================================
-- 2. 콘솔 사용자와 권한
-- ===========================================================================

-- 접속 경로와 무관하게 사용자 식별은 필요하다 — 누가 승인했는지 남겨야 하기 때문이다.
CREATE TABLE IF NOT EXISTS console_user (
    email       text PRIMARY KEY,
    name        text NOT NULL,
    password_hash text NOT NULL,
    -- admin만 승인한다. developer는 변경 요청, guest는 데이터 조회만 한다.
    role        text NOT NULL DEFAULT 'guest'
                CHECK (role IN ('guest', 'developer', 'admin')),
    active      boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now(),
    last_seen   timestamptz
);

-- 초기 스키마로 이미 만든 운영 DB도 이 파일을 다시 적용하면 업그레이드된다.
-- 기존 행은 비밀번호를 설정하기 전까지 로그인 대상에서 제외한다.
ALTER TABLE console_user ADD COLUMN IF NOT EXISTS password_hash text;
ALTER TABLE console_user ADD COLUMN IF NOT EXISTS active boolean NOT NULL DEFAULT true;

-- owner/member로 운영한 초기 버전을 3단계 역할로 올린다.
ALTER TABLE console_user DROP CONSTRAINT IF EXISTS console_user_role_check;
UPDATE console_user SET role = 'admin' WHERE role = 'owner';
UPDATE console_user SET role = 'developer' WHERE role = 'member';
ALTER TABLE console_user ALTER COLUMN role SET DEFAULT 'guest';
ALTER TABLE console_user ADD CONSTRAINT console_user_role_check
    CHECK (role IN ('guest', 'developer', 'admin'));

COMMENT ON COLUMN console_user.password_hash IS
    'scrypt$salt$digest 형식. 평문 비밀번호 저장 금지.';

-- guest/developer가 접근할 수 있는 워크스페이스. admin은 이 표와 무관하게 전체를 본다.
CREATE TABLE IF NOT EXISTS console_user_workspace (
    email      text NOT NULL REFERENCES console_user(email) ON DELETE CASCADE,
    workspace  text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    PRIMARY KEY (email, workspace)
);

-- ===========================================================================
-- 3. 봇 하네싱 (규칙 MD)
-- ===========================================================================

CREATE TABLE IF NOT EXISTS harness_file (
    id          bigserial PRIMARY KEY,
    workspace   text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    path        text NOT NULL,
    title       text NOT NULL,
    kind        text NOT NULL CHECK (kind IN ('rules', 'workflow', 'glossary', 'prompt')),
    content     text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    updated_by  text NOT NULL,
    UNIQUE (workspace, path)
);

-- 반영 전 이전 내용을 남긴다. 되돌리기가 '이력에서 골라 다시 반영'으로 끝나게 하려고.
CREATE TABLE IF NOT EXISTS harness_version (
    id           bigserial PRIMARY KEY,
    file_id      bigint NOT NULL REFERENCES harness_file(id) ON DELETE CASCADE,
    content      text NOT NULL,
    replaced_at  timestamptz NOT NULL DEFAULT now(),
    replaced_by  text NOT NULL
);

CREATE TABLE IF NOT EXISTS harness_request (
    id             bigserial PRIMARY KEY,
    workspace      text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    path           text NOT NULL,
    requester      text NOT NULL,
    requested_at   timestamptz NOT NULL DEFAULT now(),
    -- 요청자가 직접 쓴 변경 이유. 승인자가 판단할 근거이므로 빈 값을 막는다.
    reason         text NOT NULL CHECK (length(btrim(reason)) >= 5),
    before_content text NOT NULL,
    after_content  text NOT NULL,
    added          integer NOT NULL DEFAULT 0,
    removed        integer NOT NULL DEFAULT 0,
    -- [{"id":"schema","label":"문서 형식","state":"pass","detail":"..."}, ...]
    checks         jsonb NOT NULL DEFAULT '[]'::jsonb,
    state          text NOT NULL DEFAULT 'awaiting_checks'
                   CHECK (state IN ('awaiting_checks', 'awaiting_approval', 'blocked',
                                    'approved', 'rejected')),
    approver       text,
    decided_at     timestamptz,
    CONSTRAINT approver_only_when_decided
        CHECK ((state IN ('approved', 'rejected')) = (approver IS NOT NULL))
);

-- 한 파일에 대기 중인 편집은 하나만. 두 사람이 같은 파일을 고치면 나중 것이 앞선 것을 덮는다.
CREATE UNIQUE INDEX IF NOT EXISTS harness_request_one_pending
    ON harness_request (workspace, path)
    WHERE state IN ('awaiting_checks', 'awaiting_approval', 'blocked');

-- ===========================================================================
-- 4. 배포 승인
-- ===========================================================================

CREATE TABLE IF NOT EXISTS deploy_request (
    id                  bigserial PRIMARY KEY,
    workspace           text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    requester           text NOT NULL,
    requested_at        timestamptz NOT NULL DEFAULT now(),
    repo                text NOT NULL,
    branch              text NOT NULL,
    commit_sha          text NOT NULL,
    commit_title        text NOT NULL,
    author              text NOT NULL,
    -- fast-forward 가 아니면 반영하지 않는다(force·rebase 금지).
    fast_forward        boolean NOT NULL,
    -- [{"path":"src/...","added":34,"removed":6}, ...]
    files               jsonb NOT NULL DEFAULT '[]'::jsonb,
    checks              jsonb NOT NULL DEFAULT '[]'::jsonb,
    state               text NOT NULL DEFAULT 'awaiting_checks'
                        CHECK (state IN ('awaiting_checks', 'awaiting_approval', 'blocked',
                                         'approved', 'applying', 'live', 'rejected',
                                         'rolled_back')),
    -- 승인은 10분간 유효하다. 지나면 재승인이 필요하다.
    approval_expires_at timestamptz,
    approver            text,
    decided_at          timestamptz
);

CREATE INDEX IF NOT EXISTS deploy_request_open
    ON deploy_request (workspace, requested_at DESC)
    WHERE state IN ('awaiting_checks', 'awaiting_approval', 'blocked', 'approved', 'applying');

-- 추가만 되는 이력. 콘솔에서 지울 수 없어야 하므로 UPDATE·DELETE 권한을 주지 않는다(6절).
CREATE TABLE IF NOT EXISTS deploy_event (
    id          bigserial PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    workspace   text NOT NULL,
    commit_sha  text,
    actor       text NOT NULL,
    action      text NOT NULL CHECK (action IN ('요청', '승인', '반려', '적용', '롤백')),
    note        text NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS deploy_event_recent ON deploy_event (at DESC);

-- ===========================================================================
-- 5. 수집 현황 · 사용량 (재빌드 가능한 파생물)
-- ===========================================================================

-- MD 파일 1개에 대응. `ArchiveStore` 가 읽은 결과를 캐시한다.
-- 원문 본문은 담지 않는다 — 진실은 MD 이고, 열람은 파일에서 직접 읽는다.
CREATE TABLE IF NOT EXISTS archive_doc (
    workspace         text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    channel           text NOT NULL,
    path              text NOT NULL,
    lines             integer NOT NULL DEFAULT 0,
    bytes             bigint NOT NULL DEFAULT 0,
    attachment_lines  integer NOT NULL DEFAULT 0,
    last_ingested_at  timestamptz,
    visibility        text NOT NULL DEFAULT 'private'
                      CHECK (visibility IN ('public', 'private')),
    acl               text[] NOT NULL DEFAULT '{}',
    share_with        text[] NOT NULL DEFAULT '{}',
    -- 형식 검사 실패 사유. NULL 이 아니면 답변 근거로 쓰이지 않는다.
    schema_error      text,
    scanned_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace, path)
);

-- 수집 추이 그래프의 한 칸(하루). 없는 날은 행이 없다 = 화면의 '수집 없음'.
CREATE TABLE IF NOT EXISTS archive_course (
    workspace  text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    day        date NOT NULL,
    lines      integer NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace, day)
);

-- 질의응답 1건. 감사기록(JSONL)에서 옮겨 담는다. **질문·답변 본문은 담지 않는다.**
CREATE TABLE IF NOT EXISTS usage_call (
    id          bigserial PRIMARY KEY,
    at          timestamptz NOT NULL,
    workspace   text NOT NULL,
    intent      text NOT NULL,
    source      text NOT NULL CHECK (source IN ('llm', 'regex', 'cmd')),
    reason      text NOT NULL,
    hits        integer NOT NULL DEFAULT 0,
    model       text,
    cost_usd    numeric(12, 6) NOT NULL DEFAULT 0,
    elapsed_ms  integer NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS usage_call_recent ON usage_call (at DESC);
CREATE INDEX IF NOT EXISTS usage_call_by_workspace ON usage_call (workspace, at DESC);

COMMENT ON TABLE usage_call IS
    '질문 문장과 답변 본문은 담지 않는다. 의도·근거건수·모델·비용만.';

-- 사용자별 TYBot/VIPBot 성공 답변 제한. 질문·답변 본문은 저장하지 않는다.
-- 시작 전에 reserved를 잡고 Slack 전달 성공 뒤 counted로 확정한다. 실패는 행을 지운다.
CREATE TABLE IF NOT EXISTS answer_quota_reservation (
    reservation_id text PRIMARY KEY,
    day            date NOT NULL,
    workspace      text NOT NULL,
    bot_name       text NOT NULL CHECK (bot_name ~ '^[a-z][a-z0-9-]{1,31}$'),
    slack_user     text NOT NULL,
    event_key      text NOT NULL,
    state          text NOT NULL CHECK (state IN ('reserved', 'counted')),
    reserved_at    timestamptz NOT NULL DEFAULT now(),
    finalized_at   timestamptz,
    UNIQUE (day, workspace, bot_name, event_key)
);

CREATE INDEX IF NOT EXISTS answer_quota_by_user
    ON answer_quota_reservation (day, workspace, bot_name, slack_user, state);

-- B-105 P0-2(2026-12-10): 공유 런타임 profile 봇도 같은 원장에 센다. 봇 이름은 profile key
-- 규칙(`bot_profile.KEY_RE`)이다. 예전 설치의 tybot·vipbot 고정 CHECK 를 바꾼다(멱등).
ALTER TABLE answer_quota_reservation
    DROP CONSTRAINT IF EXISTS answer_quota_reservation_bot_name_check;
ALTER TABLE answer_quota_reservation
    ADD CONSTRAINT answer_quota_reservation_bot_name_check
    CHECK (bot_name ~ '^[a-z][a-z0-9-]{1,31}$');

COMMENT ON TABLE answer_quota_reservation IS
    '질문·답변 없이 사용자별 일일 성공 전달 횟수와 진행 중 예약만 저장한다.';

-- 일별 집계. 기준선(최근 14일 같은 시각 중위값) 계산과 화면 표시에 쓴다.
CREATE TABLE IF NOT EXISTS usage_daily (
    day        date NOT NULL,
    workspace  text NOT NULL,
    calls      integer NOT NULL DEFAULT 0,
    cost_usd   numeric(12, 6) NOT NULL DEFAULT 0,
    PRIMARY KEY (day, workspace)
);

CREATE TABLE IF NOT EXISTS anomaly (
    id           bigserial PRIMARY KEY,
    workspace    text NOT NULL,
    kind         text NOT NULL CHECK (kind IN ('spike', 'limit', 'loop', 'stalled')),
    detected_at  timestamptz NOT NULL DEFAULT now(),
    -- 기준선 대비 배수. 3.0 이면 평소의 세 배.
    factor       numeric(6, 2) NOT NULL DEFAULT 0,
    headline     text NOT NULL,
    detail       text NOT NULL DEFAULT '',
    state        text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'ack', 'breaker')),
    decided_by   text,
    decided_at   timestamptz
);

CREATE INDEX IF NOT EXISTS anomaly_open ON anomaly (detected_at DESC) WHERE state = 'open';

-- ===========================================================================
-- 6. 원문 열람 기록 (지울 수 없어야 한다)
-- ===========================================================================

-- 수집 문서 원문을 열 때마다 한 줄. 콘솔에서 삭제할 수 없다.
CREATE TABLE IF NOT EXISTS archive_read_audit (
    id         bigserial PRIMARY KEY,
    at         timestamptz NOT NULL DEFAULT now(),
    actor      text NOT NULL,
    workspace  text NOT NULL,
    path       text NOT NULL
);

CREATE INDEX IF NOT EXISTS archive_read_audit_recent ON archive_read_audit (at DESC);

COMMENT ON TABLE archive_read_audit IS
    '원문 열람 기록. 콘솔 DB 역할에 UPDATE/DELETE 를 주지 않는다.';

-- ===========================================================================
-- 7. 전문 봇 레지스트리와 콘솔 통합 감사
-- ===========================================================================

CREATE TABLE IF NOT EXISTS specialist_bot (
    key              text PRIMARY KEY CHECK (key ~ '^[a-z][a-z0-9-]{1,31}$'),
    name             text NOT NULL CHECK (btrim(name) <> ''),
    domain           text NOT NULL CHECK (btrim(domain) <> ''),
    adapter          text NOT NULL,
    state            text NOT NULL DEFAULT 'draft'
                     CHECK (state IN ('draft', 'enabled', 'disabled', 'error')),
    version          text NOT NULL DEFAULT '',
    contract_version text NOT NULL DEFAULT 'v1',
    repository_url   text NOT NULL DEFAULT '',
    release_ref      text NOT NULL DEFAULT '',
    source_commit    text NOT NULL DEFAULT '',
    artifact_hashes  jsonb NOT NULL DEFAULT '{}'::jsonb,
    source_type      text NOT NULL DEFAULT 'manual'
                     CHECK (source_type IN ('manual', 'git', 'zip')),
    source_name      text NOT NULL DEFAULT '',
    bundle_sha256    text NOT NULL DEFAULT '',
    health           text NOT NULL DEFAULT 'unknown'
                     CHECK (health IN ('unknown', 'ok', 'error')),
    error_code       text,
    last_checked_at  timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    created_by       text NOT NULL,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    updated_by       text NOT NULL
);

-- 기존 설치에도 Git 릴리스 출처 필드를 추가한다.
ALTER TABLE specialist_bot ADD COLUMN IF NOT EXISTS repository_url text NOT NULL DEFAULT '';
ALTER TABLE specialist_bot ADD COLUMN IF NOT EXISTS release_ref text NOT NULL DEFAULT '';
ALTER TABLE specialist_bot ADD COLUMN IF NOT EXISTS source_commit text NOT NULL DEFAULT '';
ALTER TABLE specialist_bot ADD COLUMN IF NOT EXISTS artifact_hashes jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE specialist_bot ADD COLUMN IF NOT EXISTS source_type text NOT NULL DEFAULT 'manual';
ALTER TABLE specialist_bot ADD COLUMN IF NOT EXISTS source_name text NOT NULL DEFAULT '';
ALTER TABLE specialist_bot ADD COLUMN IF NOT EXISTS bundle_sha256 text NOT NULL DEFAULT '';
UPDATE specialist_bot SET source_type = 'git'
 WHERE source_type = 'manual' AND repository_url <> '';

CREATE TABLE IF NOT EXISTS specialist_workspace (
    specialist text NOT NULL REFERENCES specialist_bot(key) ON DELETE CASCADE,
    workspace  text NOT NULL REFERENCES workspace(key) ON DELETE CASCADE,
    PRIMARY KEY (specialist, workspace)
);

CREATE TABLE IF NOT EXISTS specialist_change_request (
    id          bigserial PRIMARY KEY,
    specialist  text NOT NULL,
    proposal    jsonb NOT NULL,
    checks      jsonb NOT NULL DEFAULT '[]'::jsonb,
    requester   text NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT now(),
    state       text NOT NULL DEFAULT 'awaiting_approval'
                CHECK (state IN ('awaiting_approval', 'approved', 'rejected')),
    approver    text,
    decided_at  timestamptz,
    note        text NOT NULL DEFAULT '',
    CONSTRAINT specialist_request_decision
        CHECK ((state = 'awaiting_approval') = (approver IS NULL))
);

CREATE INDEX IF NOT EXISTS specialist_change_request_recent
    ON specialist_change_request (requested_at DESC);

CREATE TABLE IF NOT EXISTS specialist_call (
    id              bigserial PRIMARY KEY,
    at              timestamptz NOT NULL DEFAULT now(),
    workspace       text NOT NULL,
    specialist      text NOT NULL,
    routing_reason  text NOT NULL DEFAULT '',
    confidence      numeric(5, 4),
    result          text NOT NULL
                    CHECK (result IN ('success', 'fallback', 'error', 'contract_violation',
                                     'evidence_insufficient')),
    elapsed_ms      integer NOT NULL DEFAULT 0 CHECK (elapsed_ms >= 0),
    cost_usd        numeric(12, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    error_code      text NOT NULL DEFAULT '',
    qa_record_id    text NOT NULL DEFAULT '',
    decision_id     text NOT NULL DEFAULT '',
    task_index      integer NOT NULL DEFAULT 0 CHECK (task_index >= 0),
    task_kind       text NOT NULL DEFAULT '',
    required_capability text NOT NULL DEFAULT ''
);

-- 기존 설치에도 질문·답변 감사기록과의 연결 열을 추가한다. 본문은 중복 저장하지 않는다.
ALTER TABLE specialist_call ADD COLUMN IF NOT EXISTS qa_record_id text NOT NULL DEFAULT '';
ALTER TABLE specialist_call ADD COLUMN IF NOT EXISTS decision_id text NOT NULL DEFAULT '';
ALTER TABLE specialist_call ADD COLUMN IF NOT EXISTS task_index integer NOT NULL DEFAULT 0;
ALTER TABLE specialist_call ADD COLUMN IF NOT EXISTS task_kind text NOT NULL DEFAULT '';
ALTER TABLE specialist_call ADD COLUMN IF NOT EXISTS required_capability text NOT NULL DEFAULT '';
-- 어느 Slack 봇이 받은 질문인지(tybot·vipbot). 두 봇이 같은 워크스페이스·전문 봇을 쓴다.
-- 빈 값은 이 열이 생기기 전 기록이다.
ALTER TABLE specialist_call ADD COLUMN IF NOT EXISTS bot text NOT NULL DEFAULT '';
-- 열이 생기기 전 기록을 모델 이름(Opus)으로 VIPBot 에 채우던 보정은 뺐다(2026-11-18).
-- TYBot 도 `--model=claude-opus-…` 로 물으면 Opus 를 써서 TYBot 질문이 VIPBot 으로 잘못
-- 표시됐다. 이미 채운 기록은 scripts/fix_specialist_call_bot.py 가 감사기록으로 바로잡는다.
CREATE INDEX IF NOT EXISTS specialist_call_bot_at ON specialist_call (bot, at DESC);
ALTER TABLE specialist_call DROP CONSTRAINT IF EXISTS specialist_call_task_index_check;
ALTER TABLE specialist_call ADD CONSTRAINT specialist_call_task_index_check
    CHECK (task_index >= 0);
ALTER TABLE specialist_call DROP CONSTRAINT IF EXISTS specialist_call_result_check;
ALTER TABLE specialist_call ADD CONSTRAINT specialist_call_result_check
    CHECK (result IN ('success', 'fallback', 'error', 'contract_violation',
                     'evidence_insufficient'));

CREATE INDEX IF NOT EXISTS specialist_call_recent ON specialist_call (at DESC);
CREATE INDEX IF NOT EXISTS specialist_call_scope
    ON specialist_call (workspace, specialist, at DESC);
CREATE INDEX IF NOT EXISTS specialist_call_decision
    ON specialist_call (decision_id, task_index);

CREATE TABLE IF NOT EXISTS console_audit_event (
    id          bigserial PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    actor       text NOT NULL,
    category    text NOT NULL,
    action      text NOT NULL,
    target_type text NOT NULL,
    target_id   text NOT NULL,
    workspace   text,
    outcome     text NOT NULL CHECK (outcome IN ('requested', 'succeeded', 'failed')),
    metadata    jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS console_audit_event_recent ON console_audit_event (at DESC);
CREATE INDEX IF NOT EXISTS console_audit_event_filter
    ON console_audit_event (category, workspace, at DESC);

COMMIT;

-- ===========================================================================
-- 권한 — 콘솔은 이력을 지울 수 없어야 한다
-- ===========================================================================
-- 아래는 역할을 만든 뒤 한 번 실행한다(역할 이름은 운영 환경에 맞춰 바꾼다).
--
--   CREATE ROLE tybot_console LOGIN PASSWORD '...';
--   GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO tybot_console;
--   -- 추가만 되는 표에서 수정·삭제를 회수한다
--   REVOKE UPDATE, DELETE ON deploy_event, archive_read_audit,
--       specialist_call, console_audit_event FROM tybot_console;
--   GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO tybot_console;
--
-- 봇 프로세스는 별도 역할로 돌린다. 시크릿을 읽어야 하지만 승인 관련 표는 건드릴 필요가 없다.
--
--   CREATE ROLE tybot_bot LOGIN PASSWORD '...';
--   GRANT SELECT ON workspace, workspace_readable, workspace_secret, harness_file TO tybot_bot;
--   GRANT INSERT ON usage_call TO tybot_bot;
--   GRANT SELECT, INSERT, UPDATE, DELETE ON archive_doc, archive_course TO tybot_bot;

-- 권한. 소유자가 다르면 GRANT 는 **자동으로 따라오지 않는다.**
--
-- 표를 `postgres` 로 만들면 소유자도 postgres 가 되고, 봇 역할은 그 표를 못 읽는다.
-- 그런데 `information_schema` 는 권한 필터가 걸린 뷰라서 **표가 아예 안 보이고**,
-- 화면에는 「표가 없다」 는 오류가 나간다. 스키마를 다시 적용해도 달라지지 않는다.
-- `review_digest_sent`(2026-09-11)·`specialist_source`(2026-09-14) 에서 두 번 겪었다.
--
-- 역할이 없는 개발 DB 에서도 적용이 통째로 실패하지 않도록 존재를 확인하고 준다.
DO $$
DECLARE
    seq_name text;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE workspace, workspace_readable, workspace_secret, console_user, console_user_workspace, harness_file, harness_version, harness_request,'
                ' deploy_request, deploy_event, archive_doc, archive_course, usage_call, answer_quota_reservation, usage_daily, anomaly, archive_read_audit,'
                ' specialist_bot, specialist_workspace, specialist_change_request, specialist_call, console_audit_event TO tyslackai';
        -- bigserial 시퀀스도 함께. 없으면 INSERT 만 권한 오류로 죽는다.
        --
        -- `ALL SEQUENCES IN SCHEMA public` 은 쓰지 않는다 — 다른 파일이 만든 남의
        -- 시퀀스까지 건드려서, 적용하는 역할이 그것들의 소유자가 아니면 **파일 전체가
        -- 실패한다.** 이 파일이 만든 표에 딸린 것만 정확히 준다.
        FOR seq_name IN
            SELECT quote_ident(n.nspname) || '.' || quote_ident(s.relname)
              FROM pg_class s
              JOIN pg_namespace n ON n.oid = s.relnamespace
              JOIN pg_depend d ON d.objid = s.oid AND d.deptype = 'a'
              JOIN pg_class t ON t.oid = d.refobjid
             WHERE s.relkind = 'S' AND t.relname = ANY(ARRAY['workspace', 'workspace_readable', 'workspace_secret', 'console_user', 'console_user_workspace', 'harness_file', 'harness_version', 'harness_request',
                 'deploy_request', 'deploy_event', 'archive_doc', 'archive_course', 'usage_call', 'answer_quota_reservation', 'usage_daily', 'anomaly', 'archive_read_audit',
                 'specialist_bot', 'specialist_workspace', 'specialist_change_request', 'specialist_call', 'console_audit_event'])
        LOOP
            EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE ' || seq_name || ' TO tyslackai';
        END LOOP;
    END IF;
END
$$;
