-- B-110 VIPBot 관점 보고(CEO·CFO·본부장). org_report_schema.sql 다음에 적용한다.
--
-- 설계: src/tybot/perspective_report.py (2026-12-10 오너 결정)
--
-- 보고·전달은 조직장 보고(B-109) 표를 같이 쓴다. 관점 보고는
--   org_report.org_code = 'view:ceo' | 'view:cfo' | 'view:hq_head:<본부 코드>'
--   org_report_delivery.channel = 'vipbot'
-- 로 구분한다. 새로 요약하지 않는다 — digest 항목을 관점 섹션·순서로 고를 뿐이다.

BEGIN;

-- 관점마다 켜짐과 종류. **기본은 꺼짐** — 운영자가 콘솔에서 켠다. 시각·요일은 report_policy 를 따른다.
CREATE TABLE IF NOT EXISTS perspective_policy (
    perspective  text PRIMARY KEY CHECK (perspective IN ('ceo', 'cfo', 'hq_head')),
    enabled      boolean NOT NULL DEFAULT false,
    kinds        text[] NOT NULL DEFAULT ARRAY['weekly']::text[]
                 CHECK (kinds <@ ARRAY['daily', 'weekly']::text[]),
    updated_by   text NOT NULL DEFAULT 'install',
    reason       text NOT NULL DEFAULT '',
    updated_at   timestamptz NOT NULL DEFAULT now()
);
INSERT INTO perspective_policy (perspective) VALUES ('ceo'), ('cfo'), ('hq_head')
ON CONFLICT (perspective) DO NOTHING;

-- 2026-12-16 오너 결정: 조직장 관점(org_head) — VIPBot 권한이 있는 '공통' 조직장에게 자기 조직
-- (하위 포함) 범위 조직별 요약. 조직장 보고(TYBot, 채널별)와 **둘 다** 받는다. 기본은 꺼짐.
-- 제약은 이 한 자리에서 모든 관점을 허용한다(아래 exec_teams 포함) — 다시 적용할 때 앞의 좁은
-- 제약이 이미 있는 뒤 관점 행과 부딪쳐 적용이 멈추지 않게.
ALTER TABLE perspective_policy DROP CONSTRAINT IF EXISTS perspective_policy_perspective_check;
ALTER TABLE perspective_policy ADD CONSTRAINT perspective_policy_perspective_check
    CHECK (perspective IN ('ceo', 'cfo', 'hq_head', 'org_head', 'exec_teams'));
INSERT INTO perspective_policy (perspective, kinds)
VALUES ('org_head', ARRAY['daily', 'weekly']::text[])
ON CONFLICT (perspective) DO NOTHING;

-- CEO·CFO 는 사번으로 지정한다(직위 문자열로 추정하지 않는다). 본부장은 '공통' 규칙이라 행이 없다.
CREATE TABLE IF NOT EXISTS perspective_recipient (
    perspective  text NOT NULL CHECK (perspective IN ('ceo', 'cfo')),
    emp_no       text NOT NULL,
    updated_by   text NOT NULL,
    reason       text NOT NULL DEFAULT '',
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (perspective, emp_no)
);

-- 전달 경로에 VIPBot DM 을 더한다. 조직장 보고 발송기는 channel = 'slack' 만 읽는다.
ALTER TABLE org_report_delivery DROP CONSTRAINT IF EXISTS org_report_delivery_channel_check;
ALTER TABLE org_report_delivery
    ADD CONSTRAINT org_report_delivery_channel_check CHECK (channel IN ('slack', 'email', 'vipbot'));

-- B-110 2단계 관점 머리 요약(LLM). **derived 표 — 검색·답변·digest 는 읽지 않는다.**
-- CLAUDE.md 원칙 1 조건 4 의 오너 예외(2026-12-10): DM 전용, 문장마다 인용한 digest 항목 위치만
-- 남긴다(원문 좌표는 그 항목의 refs). 같은 입력(보고 지문·관점·기간·프롬프트 판)이면 한 행.
CREATE TABLE IF NOT EXISTS perspective_summary (
    id               text PRIMARY KEY,                -- perspective_summary.cache_key
    report_id        text NOT NULL REFERENCES org_report(id),
    perspective      text NOT NULL CHECK (perspective IN ('ceo', 'cfo', 'hq_head')),
    prompt_revision  text NOT NULL,
    lines            jsonb NOT NULL CHECK (jsonb_typeof(lines) = 'array'),
    code             text NOT NULL DEFAULT '',        -- 실패·가드 결말 코드(빈 값 = 성공)
    model            text NOT NULL DEFAULT '',
    cost_usd         numeric(12, 6) NOT NULL DEFAULT 0,
    dropped          integer NOT NULL DEFAULT 0,      -- 가드가 버린 문장 수
    created_at       timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE perspective_summary DROP CONSTRAINT IF EXISTS perspective_summary_perspective_check;
ALTER TABLE perspective_summary ADD CONSTRAINT perspective_summary_perspective_check
    CHECK (perspective IN ('ceo', 'cfo', 'hq_head', 'org_head'));

-- 2026-12-23 사용자 결정: 팀별 중요사항(exec_teams) — 콘솔에서 지정한 경영진 전원에게 VIP 근거
-- 채널의 전 팀을 팀별 4칸(성과·현안·문제점·위험요인)으로. LLM 없이 조립만 한다(머리 요약 없음 —
-- perspective_summary 의 관점 목록은 그대로 둔다). **기본은 꺼짐.** 시각·요일은 report_policy.
-- (perspective_policy 의 관점 제약은 위 org_head 자리에서 이미 exec_teams 를 허용한다.)
INSERT INTO perspective_policy (perspective, kinds)
VALUES ('exec_teams', ARRAY['daily', 'weekly']::text[])
ON CONFLICT (perspective) DO NOTHING;

ALTER TABLE perspective_recipient DROP CONSTRAINT IF EXISTS perspective_recipient_perspective_check;
ALTER TABLE perspective_recipient ADD CONSTRAINT perspective_recipient_perspective_check
    CHECK (perspective IN ('ceo', 'cfo', 'exec_teams'));

-- 팀별 중요사항은 길면 팀 경계에서 여러 통으로 나눈다. 통 하나를 보낼 때마다 그 통의 팀 코드를
-- 적어 두어, 중간에 실패해 다시 보낼 때 이미 보낸 팀을 다시 보내지 않는다. 조직 코드뿐(본문 없음).
ALTER TABLE org_report_delivery
    ADD COLUMN IF NOT EXISTS sent_units text[] NOT NULL DEFAULT ARRAY[]::text[];
COMMENT ON COLUMN org_report_delivery.sent_units IS
    '여러 통 보고(exec_teams)에서 이미 보낸 팀 조직 코드. 재시도 때 이 팀은 다시 보내지 않는다.';

COMMENT ON TABLE perspective_summary IS
    'B-110 관점 머리 요약. derived — 근거로 재사용 금지, 아카이브로 거두지 않는다(원칙 1 조건 5).';

COMMENT ON TABLE perspective_recipient IS
    'B-110 CEO·CFO 관점 보고 수신자(사번). VIPBot 사용 권한이 있어야 실제로 받는다.';

-- 2026-12-24: 팀별 중요사항이 조용히 빠지지 않게 — 기간마다 한 행(exec_team_watch.check).
-- 보고 마감(정한 시각 + 3시간 30분) 뒤 판정한 고정 코드·수량과, 운영자(콘솔 관리자)에게 알린 코드.
-- **본문·채널 이름·Slack ID·사람 이름 금지** — 코드·수량·시각뿐이다. 같은 코드는 기간마다 한 번만 알린다.
CREATE TABLE IF NOT EXISTS report_watch (
    perspective    text NOT NULL,
    kind           text NOT NULL CHECK (kind IN ('daily', 'weekly')),
    period_start   date NOT NULL,
    codes          text[] NOT NULL DEFAULT ARRAY[]::text[],   -- 지금 판정(빈 값 = 이상 없음)
    counts         jsonb NOT NULL DEFAULT '{}'::jsonb,         -- 수량만
    checked_at     timestamptz NOT NULL DEFAULT now(),
    alerted_codes  text[] NOT NULL DEFAULT ARRAY[]::text[],   -- 이미 알린 코드
    alerted_at     timestamptz,
    alert_result   text NOT NULL DEFAULT '',                  -- sent:N · no_operator · failed:<코드>
    PRIMARY KEY (perspective, kind, period_start),
    CONSTRAINT report_watch_counts_shape CHECK (jsonb_typeof(counts) = 'object')
);
COMMENT ON TABLE report_watch IS
    '보고 감시(팀별 중요사항). 고정 코드·수량뿐 — 보고 본문·이름·Slack ID 금지.';

REVOKE ALL ON perspective_policy, perspective_recipient, perspective_summary, report_watch FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON perspective_policy TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT, DELETE ON perspective_recipient TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT ON perspective_summary TO tyslackai';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON report_watch TO tyslackai';
    END IF;
END
$$;

COMMIT;
