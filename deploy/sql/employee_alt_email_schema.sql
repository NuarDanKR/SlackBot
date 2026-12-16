-- 직원 보조 이메일 — 회사 메일이 아닌 주소(개인 Gmail 등)로 가입한 Slack 계정을 사번에 잇는다
--
-- 콘솔 > 사용자 화면에서 관리자가 등록·삭제한다. 봇은 Slack 프로필 이메일이 회사 메일
-- **또는 여기 등록된 보조 메일**과 같으면 사번 매핑을 만든다(`identity.ensure`·`backfill`).
--
-- ## 왜 필요한가 (2026-12-16)
-- 프로젝트금융(tec) 워크스페이스의 임원 계정이 개인 Gmail 로 가입돼 있었다. 회사 메일과
-- 달라 VIPBot 이 사번을 찾지 못했고(`no_identity`), 권한을 줘도 쓸 수 없었다.
--
-- ## 규칙
-- - **관리자가 등록한 주소만** 잇는다. 이름·표시 이름으로 추정해 잇지 않는다 — 누구나
--   Gmail 로 Slack 에 가입할 수 있어서, 추정은 남의 사번(=권한)을 가져가는 길이 된다.
-- - **평문을 저장하지 않는다.** `identity.py` 의 원칙(이메일은 검증에만 쓰고 복제하지
--   않는다)을 지킨다. 대조용 해시(`email_hash` = sha256(소문자·앞뒤 공백 제거))와 화면용
--   가린 주소(`email_hint`, 예: `wk***@gmail.com`)만 둔다.
-- - 한 주소는 한 사람에게만 열린다(`employee_alt_email_one_open`). 회사 메일과 같은 주소는
--   콘솔이 거절한다(이미 회사 메일로 이어진다).
-- - **지우지 않고 해제한다.** 누가 언제 왜 등록·해제했는지 남는다. 해제하면 그 사람의
--   `verified_by = 'alt_email'` 매핑도 같은 트랜잭션에서 지운다 — 남겨 두면 해제해도
--   계속 이어진 채로 권한 판정을 통과한다.
--
-- 적용:
--   sudo /opt/tybot/deploy/apply-schema.sh

BEGIN;

CREATE TABLE IF NOT EXISTS employee_alt_email (
    id             bigserial PRIMARY KEY,
    emp_no         text NOT NULL REFERENCES employee(emp_no) ON DELETE RESTRICT,
    email_hash     text NOT NULL CHECK (email_hash ~ '^[0-9a-f]{64}$'),
    email_hint     text NOT NULL CHECK (btrim(email_hint) <> '' AND length(email_hint) <= 200),
    reason         text NOT NULL CHECK (btrim(reason) <> '' AND length(reason) <= 500),
    added_by       text NOT NULL CHECK (btrim(added_by) <> ''),
    added_at       timestamptz NOT NULL DEFAULT now(),
    removed_at     timestamptz,
    removed_by     text,
    remove_reason  text CHECK (remove_reason IS NULL OR length(remove_reason) <= 500),
    CONSTRAINT employee_alt_email_remove_complete CHECK (
        (removed_at IS NULL AND removed_by IS NULL AND remove_reason IS NULL)
        OR (removed_at IS NOT NULL AND btrim(coalesce(removed_by, '')) <> ''
            AND btrim(coalesce(remove_reason, '')) <> '')
    )
);

COMMENT ON TABLE employee_alt_email IS
    '직원 보조 이메일(해시·가린 주소만). 관리자 등록분만 Slack 사번 매핑에 쓴다. 지우지 않고 removed_* 로 해제.';

-- 열린 주소는 한 사람에게만.
CREATE UNIQUE INDEX IF NOT EXISTS employee_alt_email_one_open
    ON employee_alt_email (email_hash) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS employee_alt_email_emp ON employee_alt_email (emp_no);

-- user_identity.verified_by 에 'alt_email' 을 더한다. index_schema.sql 의
-- CREATE TABLE IF NOT EXISTS 는 이미 있는 표의 CHECK 를 바꾸지 않으므로 여기서 바꾼다.
ALTER TABLE user_identity DROP CONSTRAINT IF EXISTS user_identity_verified_by_check;
ALTER TABLE user_identity ADD CONSTRAINT user_identity_verified_by_check
    CHECK (verified_by IN ('email_match', 'alt_email', 'otp', 'sso', 'manual'));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE employee_alt_email TO tyslackai';
        EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE employee_alt_email_id_seq TO tyslackai';
        -- 해제 때 alt_email 매핑을 지운다.
        EXECUTE 'GRANT DELETE ON TABLE user_identity TO tyslackai';
    END IF;
END
$$;

COMMIT;
