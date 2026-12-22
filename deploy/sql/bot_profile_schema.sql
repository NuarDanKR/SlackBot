-- 봇 profile 정본 — 공유 런타임 위의 봇은 profile 로만 다르다 (B-105 2단계)
--
-- 코드: src/tybot/bot_profile_store.py · 검증기: src/tybot/bot_profile.py
--
-- **행을 미리 넣지 않는다.** 행이 없으면 런타임은 코드에 박힌 기본 profile
-- (`bot_profile.BUILTIN`, revision 0)을 쓴다. 첫 판은 콘솔에서 사람이 저장한다.
--
-- 시크릿은 없다. profile 은 토큰·키·env 를 담을 수 없다 — 검증기가
-- `independent-runtime-denied` 로 거절한다.
--
-- 적용: sudo /opt/tybot/deploy/apply-schema.sh

BEGIN;

CREATE TABLE IF NOT EXISTS bot_profile_repository (
    bot_key text PRIMARY KEY CHECK (bot_key ~ '^[a-z][a-z0-9-]{1,31}$'),
    owner_email text NOT NULL,
    repository_url text NOT NULL,
    repository_private boolean NOT NULL DEFAULT false,
    deploy_key_ciphertext bytea,
    deploy_public_key text,
    created_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON bot_profile_repository FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        GRANT SELECT, INSERT ON TABLE bot_profile_repository TO tyslackai;
        GRANT UPDATE (deploy_key_ciphertext, deploy_public_key) ON TABLE bot_profile_repository TO tyslackai;
    END IF;
END
$$;

-- 판 원장. append-only — 저장할 때마다 한 행이고 고치지 않는다.
CREATE TABLE IF NOT EXISTS bot_profile_revision (
    bot_key     text NOT NULL CHECK (bot_key ~ '^[a-z][a-z0-9-]{1,31}$'),
    revision    integer NOT NULL CHECK (revision > 0),
    body        jsonb NOT NULL CHECK (jsonb_typeof(body) = 'object'),
    created_by  text NOT NULL CHECK (created_by <> ''),
    reason      text NOT NULL CHECK (reason <> ''),
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (bot_key, revision),
    -- 본문의 key 가 행의 key 와 다르면 다른 봇의 판이 섞인다.
    CHECK (body->>'key' = bot_key)
);

-- 지금 런타임이 읽을 판. 봇마다 한 행. 0 = 기본 profile(코드).
CREATE TABLE IF NOT EXISTS bot_profile_rollout (
    bot_key         text PRIMARY KEY CHECK (bot_key ~ '^[a-z][a-z0-9-]{1,31}$'),
    active_revision integer NOT NULL CHECK (active_revision >= 0),
    -- 낙관적 잠금. 화면이 읽은 값과 다르면 다른 사람이 먼저 바꾼 것이다.
    version         bigint NOT NULL CHECK (version > 0),
    updated_by      text NOT NULL CHECK (updated_by <> ''),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- 적용·되돌리기 감사. append-only.
CREATE TABLE IF NOT EXISTS bot_profile_rollout_audit (
    id            bigserial PRIMARY KEY,
    bot_key       text NOT NULL,
    action        text NOT NULL CHECK (action IN ('rollout', 'rollback')),
    from_revision integer NOT NULL CHECK (from_revision >= 0),
    to_revision   integer NOT NULL CHECK (to_revision >= 0),
    actor         text NOT NULL CHECK (actor <> ''),
    reason        text NOT NULL CHECK (reason <> ''),
    recorded_at   timestamptz NOT NULL DEFAULT now()
);

-- 런타임이 기동 때 실제로 무엇을 읽었나. 봇 프로세스가 쓰고 콘솔이 읽는다.
-- 「적용했다」 와 「반영됐다」 는 다르다 — 재시작 전에는 다른 판이 돈다.
CREATE TABLE IF NOT EXISTS bot_profile_runtime (
    bot_key         text PRIMARY KEY,
    loaded_revision integer NOT NULL CHECK (loaded_revision >= 0),
    load_ok         boolean NOT NULL,
    -- 고정 낱말만(`table_missing`, `db_unavailable`, 검증 거절 코드 …). 본문·예외 문장 금지.
    load_error      text NOT NULL DEFAULT '' CHECK (load_error ~ '^[a-z0-9_-]{0,64}$'),
    loaded_at       timestamptz NOT NULL DEFAULT now()
);

REVOKE ALL ON bot_profile_revision, bot_profile_rollout, bot_profile_rollout_audit,
    bot_profile_runtime FROM PUBLIC;

-- 권한. **표만 만들고 GRANT 를 안 주면 봇에게는 그 표가 없는 것과 같다**
-- (2026-09-14 실측). 원장·감사는 INSERT 만 — UPDATE·DELETE 가 있으면 원장이 아니다.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        EXECUTE 'GRANT SELECT, INSERT ON TABLE bot_profile_revision TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE bot_profile_rollout TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT ON TABLE bot_profile_rollout_audit TO tyslackai';
        EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE bot_profile_rollout_audit_id_seq TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE bot_profile_runtime TO tyslackai';
    END IF;
END
$$;

COMMENT ON TABLE bot_profile_revision IS
    '봇 profile 판 원장(B-105, append-only). 본문은 tybot-bot-profile/v1, 시크릿 없음.';
COMMENT ON TABLE bot_profile_rollout IS
    '봇별 적용 판. 0 = 코드의 기본 profile. 행 없음도 0 과 같다. 반영은 재시작 뒤.';
COMMENT ON TABLE bot_profile_rollout_audit IS
    'profile 적용·되돌리기 감사(append-only). 판 번호·실행자·사유만.';
COMMENT ON TABLE bot_profile_runtime IS
    '봇 프로세스가 기동 때 실제로 읽은 판과 실패 코드. 콘솔은 이것으로 반영 여부를 보인다.';

COMMIT;
