-- 봇 등록 — 「누가 어느 저장소에서 만드는 봇인가」
--
-- 설계: docs/design/bot-registration.md (2026-12-02 오너 결정)
--
-- ## 왜 따로 두나
--
-- `bot_catalog` 는 **논리 봇이 무엇인가**(정체성)다. 개발자·저장소·실행 형태는
-- 그 봇을 **누가 어디서 만드는가**이고, 성격이 다른 값이다. 한 표에 섞으면
-- 초기 봇(master·archiver…)처럼 등록 정보가 없는 행과 「등록하다 만 행」 을
-- 구분할 수 없다. 그래서 1:1 로 붙는 별도 표에 둔다.
--
-- 런타임 상태(켜짐·health)는 여기 없다. 정본은 계속 `specialist_bot` ·
-- `specialist_deployment` 다(bot_connection_schema.sql §4.2 와 같은 이유).
--
-- ## 실행 형태
--
--   master_dependent  Master 가 내부로 부른다. 별도 런타임 없음(prompt-contract).
--                     Slack 에 직접 붙지 않는다.
--   independent       격리 런타임에서 따로 돈다. Slack 앱으로 직접 붙을 수 있다.
--                     **아카이브·DB 를 직접 읽지 않는다** — 사내 자료가 필요하면
--                     Master 에 묻는다(절대 원칙 3).
--
-- ## 저장소 URL
--
-- github.com HTTPS 만 받는다. 자격증명·쿼리·fragment 가 붙은 URL 은 CHECK 가
-- 막는다 — 비공개 저장소 주소에 토큰을 붙여 넣는 실수가 가장 흔하다.
-- 비공개 저장소를 읽는 서버 열쇠(deploy key)는 이 표에 없다(빌드 단계의 일).
--
-- 지우지 않는다. 그만 쓰는 봇은 `bot_catalog.state = 'retired'` 다.
--
-- 적용:
--   sudo /opt/tybot/deploy/apply-schema.sh

BEGIN;

CREATE TABLE IF NOT EXISTS bot_registration (
    bot_key            text PRIMARY KEY REFERENCES bot_catalog(key),
    runtime_kind       text NOT NULL
                       CHECK (runtime_kind IN ('master_dependent', 'independent')),
    developer_email    text NOT NULL
                       CHECK (developer_email ~ '^[^@[:space:]]+@[^@[:space:]]+$'),
    repository_url     text NOT NULL
                       CHECK (repository_url ~ '^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'),
    repository_private boolean NOT NULL DEFAULT false,
    description        text NOT NULL DEFAULT '' CHECK (length(description) <= 500),
    -- 이 봇이 쓰일 워크스페이스(요청 범위). **연결이 아니다** — 실제 연결은
    -- bot_connection · specialist_route 가 정본이고, 여기서는 배포·연결 요청을
    -- 이 범위 안으로만 받는 데 쓴다.
    target_workspaces  text[] NOT NULL DEFAULT '{}',
    registered_by      text NOT NULL CHECK (btrim(registered_by) <> ''),
    registered_at      timestamptz NOT NULL DEFAULT now(),
    updated_by         text NOT NULL CHECK (btrim(updated_by) <> ''),
    updated_at         timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE bot_registration IS
    '봇 등록(개발자·저장소·실행 형태). 정체성은 bot_catalog, 런타임은 specialist_* 가 정본.';

-- ---------------------------------------------------------------------------
-- 비공개 저장소 읽기 열쇠 (2단계, 2026-12-02)
-- ---------------------------------------------------------------------------
-- 서버가 키 쌍을 **직접 만든다.** 사람이 개인 토큰이나 키를 붙여 넣게 하면 그 값이
-- 화면·클립보드·메신저를 거친다. 공개 키만 화면에 나가고, 개발자는 그것을 GitHub
-- 저장소의 Deploy key(읽기 전용)로 등록한다.
--
-- 개인 키는 Fernet 암호문으로만 둔다. **복호화 API 를 만들지 않는다** — 읽는 쪽은
-- 3단계의 빌드 실행기(root helper)뿐이다. 교체하면 행을 덮는다(이전 공개 키는
-- GitHub 에서 지우라고 화면이 말한다). 감사 기록에는 지문만 남는다.
CREATE TABLE IF NOT EXISTS bot_repository_key (
    bot_key            text PRIMARY KEY REFERENCES bot_registration(bot_key),
    public_key         text NOT NULL CHECK (public_key ~ '^ssh-ed25519 [A-Za-z0-9+/=]+( .*)?$'),
    fingerprint        text NOT NULL CHECK (fingerprint ~ '^SHA256:[A-Za-z0-9+/]+$'),
    private_ciphertext bytea NOT NULL,
    created_by         text NOT NULL CHECK (btrim(created_by) <> ''),
    created_at         timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE bot_repository_key IS
    '비공개 저장소 읽기 열쇠. 개인 키는 암호문만. 콘솔에는 공개 키와 지문만 나간다.';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE bot_registration, bot_repository_key'
                ' TO tyslackai';
        EXECUTE 'REVOKE DELETE ON TABLE bot_registration, bot_repository_key FROM tyslackai';
    END IF;
END
$$;

COMMIT;
