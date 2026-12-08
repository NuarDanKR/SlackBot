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
