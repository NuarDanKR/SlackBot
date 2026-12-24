-- B-109 조직장 일일·주간 자동 보고.
--
-- 설계: docs/design/shared-runtime-auto-digest.md §I
--
-- 보고는 **새로 요약하지 않는다.** 조직 채널들의 자동 digest 섹션 항목(이미 숫자·좌표·PII
-- 검사를 통과했고 원문 좌표를 물고 있다)을 채널 블록으로 묶을 뿐이다. 그래서
--   - 세대가 늘지 않는다(CLAUDE.md 원칙 1 조건 4)
--   - 받는 사람마다 **볼 수 있는 채널 블록만** 남겨 보낼 수 있다(원칙 3, 조건 4)
--   - 재전송에 모델 호출이 없다
--
-- 생성 1회 · 전달 N회. 같은 (조직, 종류, 기간, 입력 지문)이면 보고는 한 행이다.
-- 전달은 받는 사람마다 독립 상태를 가진다.

BEGIN;

-- 일정 정책. **기본은 꺼짐** — 운영자가 콘솔에서 켠다. systemd 타이머는 정책을 읽기만 한다.
CREATE TABLE IF NOT EXISTS report_policy (
    kind        text PRIMARY KEY CHECK (kind IN ('daily', 'weekly')),
    enabled     boolean NOT NULL DEFAULT false,
    local_time  time NOT NULL,                       -- KST
    weekday     smallint CHECK (weekday BETWEEN 1 AND 7),  -- ISO, 주간만(1=월)
    updated_by  text NOT NULL DEFAULT 'install',
    reason      text NOT NULL DEFAULT '',
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT report_policy_weekday CHECK (
        (kind = 'daily' AND weekday IS NULL) OR (kind = 'weekly' AND weekday IS NOT NULL)
    )
);
-- 2026-12-16 오너 결정: 월 07:30 = 주간(직전 완료 주), 화~금 07:30 = 일간(전날 하루분). 토·일 없음.
-- 일일 요일은 `weekdays`(ISO, 1=월). 주간은 `weekday` 하나. 새 설치의 기본값만 바꾸고 이미 있는
-- 행의 운영자 값(시각·켜짐)은 덮지 않는다 — 바꾸는 것은 콘솔에서 사유와 함께.
ALTER TABLE report_policy ADD COLUMN IF NOT EXISTS weekdays smallint[];
ALTER TABLE report_policy DROP CONSTRAINT IF EXISTS report_policy_weekdays;
ALTER TABLE report_policy ADD CONSTRAINT report_policy_weekdays CHECK (
    weekdays IS NULL
    OR (kind = 'daily' AND cardinality(weekdays) >= 1
        AND weekdays <@ ARRAY[1, 2, 3, 4, 5, 6, 7]::smallint[])
);
INSERT INTO report_policy (kind, enabled, local_time, weekday, weekdays)
VALUES ('daily', false, '07:30', NULL, '{2,3,4,5}'), ('weekly', false, '07:30', 1, NULL)
ON CONFLICT (kind) DO NOTHING;
-- 열이 없던 시절의 일일 행: 요일 목록이 비어 있으면 오너 결정 기본값(화~금)을 채운다.
-- 그 밖의 값(켜짐·시각)은 건드리지 않는다.
UPDATE report_policy SET weekdays = '{2,3,4,5}' WHERE kind = 'daily' AND weekdays IS NULL;

CREATE TABLE IF NOT EXISTS org_report (
    id               text PRIMARY KEY,
    org_code         text NOT NULL,
    kind             text NOT NULL CHECK (kind IN ('daily', 'weekly')),
    period_start     date NOT NULL,                  -- 일일 = 그날, 주간 = 월요일
    report_revision  text NOT NULL,                  -- 넣은 digest 행 id 들의 지문
    blocks           jsonb NOT NULL,                 -- 채널 블록(항목·원문 좌표·출처 이름)
    channel_count    integer NOT NULL DEFAULT 0,
    item_count       integer NOT NULL DEFAULT 0,
    created_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT org_report_once UNIQUE (org_code, kind, period_start, report_revision),
    CONSTRAINT org_report_blocks_shape CHECK (jsonb_typeof(blocks) = 'array')
);
CREATE INDEX IF NOT EXISTS org_report_period ON org_report (kind, period_start DESC);

CREATE TABLE IF NOT EXISTS org_report_delivery (
    id                bigserial PRIMARY KEY,
    report_id         text NOT NULL REFERENCES org_report(id),
    channel           text NOT NULL DEFAULT 'slack' CHECK (channel IN ('slack', 'email')),
    recipient_emp_no  text NOT NULL,
    workspace         text NOT NULL,
    slack_user        text NOT NULL,
    -- queued → sent | empty(볼 수 있는 블록 0) | failed(영구) ; 일시 오류는 queued 로 다시
    status            text NOT NULL DEFAULT 'queued'
                      CHECK (status IN ('queued', 'sent', 'empty', 'failed', 'cancelled')),
    attempts          integer NOT NULL DEFAULT 0,
    next_attempt_at   timestamptz NOT NULL DEFAULT now(),
    -- 오류 코드만. 본문·이름 금지.
    error_code        text NOT NULL DEFAULT '',
    shown_channels    integer NOT NULL DEFAULT 0,
    sent_at           timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT org_report_delivery_once UNIQUE (report_id, channel, recipient_emp_no, workspace)
);
-- 2026-12-24 오너 결정: 팀별 중요사항(VIPBot)은 한 사람이 계정 있는 VIPBot 워크스페이스마다 한 통씩
-- 받는다. 같은 판·경로·사번이라도 워크스페이스가 다르면 다른 전달이다. 다른 보고는 코드가 받는 사람을
-- 사번마다 하나로 줄인 뒤 넣으므로 동작이 같다. 기존 행은 새 제약을 늘 만족한다(넓히기만 한다).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'org_report_delivery_once'
                 AND conrelid = 'org_report_delivery'::regclass
                 AND array_length(conkey, 1) = 3) THEN
        ALTER TABLE org_report_delivery DROP CONSTRAINT org_report_delivery_once;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'org_report_delivery_once'
                     AND conrelid = 'org_report_delivery'::regclass) THEN
        ALTER TABLE org_report_delivery ADD CONSTRAINT org_report_delivery_once
            UNIQUE (report_id, channel, recipient_emp_no, workspace);
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS org_report_delivery_due
    ON org_report_delivery (next_attempt_at) WHERE status = 'queued';

COMMENT ON TABLE org_report IS
    'B-109 조직장 보고. digest 항목을 채널 블록으로 묶은 것 — 새 요약이 아니다.';
COMMENT ON COLUMN org_report_delivery.error_code IS
    'Slack 오류 코드 등 고정 낱말만. 보고 본문·사람 이름 금지.';

REVOKE ALL ON report_policy, org_report, org_report_delivery FROM PUBLIC;

-- 소유자가 다르면 GRANT 는 자동으로 따라오지 않는다(schedule_dm_schema.sql 참고).
DO $$
DECLARE
    seq_name text;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON report_policy TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT ON org_report TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON org_report_delivery TO tyslackai';
        FOR seq_name IN
            SELECT quote_ident(n.nspname) || '.' || quote_ident(s.relname)
              FROM pg_class s
              JOIN pg_namespace n ON n.oid = s.relnamespace
              JOIN pg_depend d ON d.objid = s.oid AND d.deptype = 'a'
              JOIN pg_class t ON t.oid = d.refobjid
             WHERE s.relkind = 'S' AND t.relname = 'org_report_delivery'
        LOOP
            EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE ' || seq_name || ' TO tyslackai';
        END LOOP;
    END IF;
END
$$;

COMMIT;
