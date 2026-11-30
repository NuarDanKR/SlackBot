-- B-102 Vision 이미지 재처리 요청 (2026-11-30 오너 요청)
--
-- 코드: src/tybot/archive/image_description_retry.py
--
-- 한 번 호출이 끝난 이미지는 같은 조건으로 다시 보내지 않는다(`duplicate_job` —
-- 중복 호출·중복 과금 방지). 그런데 모델 응답은 매번 다르다: 같은 사진이 한 번은
-- 「설명에 숫자」 로 가드에 걸리고(`digits_present`) 다음엔 통과한다. 사람이 「다시」 를
-- 요청한 이미지만, 정해진 횟수 안에서, **회차를 작업 식별값에 넣어** 한 번 더 보낸다.
--
-- ## 누가 쓰나
--   Archiver(tybot_archiver · tyslackai) — Slack 스레드 답글 「재처리」. **함수로만.**
--     Archiver 는 Vision 표를 열지 못한다(check_schema_drift). 표 권한은 주지 않는다.
--   콘솔(tybot_vision) — 상태 댓글 표의 「재처리」 단추. 같은 함수.
--   worker(tybot_vision) — 예약할 때 대기 요청을 읽고, 같은 트랜잭션에서 job_id 로 닫는다.
--
-- ## 규칙(함수가 강제한다)
--   - 상태 댓글이 `failed` 인 이미지만. 성공·처리 중·보류는 받지 않는다
--   - 이미지 하나에 대기 요청은 하나(부분 유일 색인)
--   - 회차 상한 2 — 같은 이미지를 원 호출 포함 최대 3번 보낸다
--   - 받으면 상태 댓글을 「재처리 대기」(deferred, reason=retry)로 바꾸고 판을 올린다.
--     Archiver 가 같은 댓글을 고친다. 실제 재호출 결과는 더 나중 job 이라 그대로 덮는다
--   - 권한·비용·무료 한도·정본 검사는 그대로 다시 거친다(예약이 전부 다시 본다)
--
-- image_status_notice_schema.sql 뒤에 적용한다(그 표를 읽고 고친다).

BEGIN;

CREATE TABLE IF NOT EXISTS image_description_retry (
    workspace text NOT NULL CHECK (workspace ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    channel_id text NOT NULL CHECK (channel_id ~ '^[CG][A-Z0-9]{8,31}$'),
    file_id text NOT NULL CHECK (file_id ~ '^F[A-Z0-9]{8,31}$'),
    generation integer NOT NULL CHECK (generation BETWEEN 1 AND 2),
    message_ts text NOT NULL CHECK (message_ts ~ '^[0-9]{1,20}\.[0-9]{1,9}$'),
    source text NOT NULL CHECK (source IN ('slack', 'console')),
    requested_by text NOT NULL CHECK (requested_by ~ '^[A-Za-z0-9._%+@-]{1,254}$'),
    requested_at timestamptz NOT NULL DEFAULT now(),
    job_id text NOT NULL DEFAULT '' CHECK (job_id = '' OR job_id ~ '^[a-f0-9]{32}$'),
    consumed_at timestamptz,
    PRIMARY KEY (workspace, channel_id, file_id, generation),
    CHECK ((job_id = '') = (consumed_at IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS image_description_retry_one_pending
    ON image_description_retry(workspace, channel_id, file_id) WHERE job_id = '';

-- 결과 코드: requested · not_failed · already_pending · limit_reached · not_found.
-- p_file_id 가 '' 이면 그 메시지의 이미지 전부를 본다(Slack 스레드 답글).
CREATE OR REPLACE FUNCTION image_description_request_retry(
    p_workspace text, p_channel_id text, p_message_ts text, p_file_id text,
    p_source text, p_requested_by text
)
RETURNS TABLE(retry_file_id text, retry_code text, retry_generation integer)
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_max constant integer := 2;
    v_next integer;
    v_seen integer := 0;
    r record;
BEGIN
    IF p_source NOT IN ('slack', 'console') THEN
        RAISE EXCEPTION 'retry_source_invalid';
    END IF;
    FOR r IN
        SELECT n.file_id AS fid, n.phase AS phase
          FROM image_status_notice n
         WHERE n.workspace = p_workspace AND n.channel_id = p_channel_id
           AND n.message_ts = p_message_ts
           AND (p_file_id = '' OR n.file_id = p_file_id)
         ORDER BY n.file_id
           FOR UPDATE
    LOOP
        v_seen := v_seen + 1;
        retry_file_id := r.fid;
        retry_generation := 0;
        IF r.phase <> 'failed' THEN
            retry_code := 'not_failed';
            RETURN NEXT;
            CONTINUE;
        END IF;
        IF EXISTS (
            SELECT 1 FROM image_description_retry t
             WHERE t.workspace = p_workspace AND t.channel_id = p_channel_id
               AND t.file_id = r.fid AND t.job_id = ''
        ) THEN
            retry_code := 'already_pending';
            RETURN NEXT;
            CONTINUE;
        END IF;
        SELECT COALESCE(max(t.generation), 0) + 1 INTO v_next
          FROM image_description_retry t
         WHERE t.workspace = p_workspace AND t.channel_id = p_channel_id
           AND t.file_id = r.fid;
        IF v_next > v_max THEN
            retry_code := 'limit_reached';
            retry_generation := v_max;
            RETURN NEXT;
            CONTINUE;
        END IF;
        INSERT INTO image_description_retry
            (workspace, channel_id, file_id, generation, message_ts, source, requested_by)
        VALUES (p_workspace, p_channel_id, r.fid, v_next, p_message_ts, p_source, p_requested_by);
        UPDATE image_status_notice n
           SET phase = 'deferred',
               payload = n.payload || jsonb_build_object(
                   'reason', 'retry', 'retry_generation', v_next, 'retry_max', v_max),
               version = n.version + 1,
               updated_at = now()
         WHERE n.workspace = p_workspace AND n.channel_id = p_channel_id
           AND n.message_ts = p_message_ts AND n.file_id = r.fid;
        retry_code := 'requested';
        retry_generation := v_next;
        RETURN NEXT;
    END LOOP;
    IF v_seen = 0 THEN
        retry_file_id := p_file_id;
        retry_code := 'not_found';
        retry_generation := 0;
        RETURN NEXT;
    END IF;
END
$$;

REVOKE ALL ON TABLE image_description_retry FROM PUBLIC;
REVOKE ALL ON FUNCTION image_description_request_retry(text, text, text, text, text, text)
    FROM PUBLIC;

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tybot_vision') THEN
        GRANT SELECT, INSERT, UPDATE ON TABLE image_description_retry TO tybot_vision;
        GRANT EXECUTE ON FUNCTION
            image_description_request_retry(text, text, text, text, text, text) TO tybot_vision;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tybot_archiver') THEN
        GRANT EXECUTE ON FUNCTION
            image_description_request_retry(text, text, text, text, text, text) TO tybot_archiver;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        GRANT EXECUTE ON FUNCTION
            image_description_request_retry(text, text, text, text, text, text) TO tyslackai;
    END IF;
END $$;

COMMIT;
