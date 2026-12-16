#!/usr/bin/env bash
# PostgreSQL 스키마를 **전부** 적용한다. 여러 번 실행해도 안전하다.
#
# ## 왜 스크립트인가
# 예전에는 배포 문서에 적용할 파일을 나열했다. 그 목록이 드리프트했다 — 스키마 파일은
# 18개인데 문서에는 7개만 있었고, 새로 만든 `console_schema.sql`·
# `specialist_runtime_schema.sql` 이 **한 번도 적용되지 않았다.**
#
# 그래서 콘솔 「봇 분류 상태」 가 `column "qa_record_id" does not exist` 로 죽었다
# (2026-09-14). 대조해 보니 빠진 것이 컬럼 9개와 표 4개였다 — 나머지는 그 화면을
# 아직 안 열어서 안 터졌을 뿐이었다.
#
# 사람이 목록을 옮겨 적는 단계는 한 번은 빠진다. 그래서 목록을 여기 둔다.
#
# ## 순서가 있다
# 뒤 파일이 앞 파일의 표를 참조한다(외래키). 알파벳 순으로 돌리면 깨진다.
#
# ## Oracle 쪽은 여기서 안 돌린다
# `oracle_*.sql`·`export_*.sql` 은 그룹웨어 DB 에서 DBA 가 실행한다. 섞으면 psql 이
# 문법 오류로 죽는다.
#
#   sudo /opt/tybot/deploy/apply-schema.sh
#   sudo /opt/tybot/deploy/apply-schema.sh --dry-run    # 무엇을 돌릴지만 본다
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQL_DIR="$HERE/sql"
PORT="${TYBOT_DB_PORT:-55432}"
DB="${TYBOT_DB_NAME:-tyslackai}"
HOST="${TYBOT_DB_HOST:-/run/postgresql}"
DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1

# 구조 → 기능 → 데이터 보정 순서. 새 스키마 파일을 만들면 **여기에 추가한다.**
# 추가를 잊으면 `scripts/check_schema_drift.py` 가 다음 배포에서 잡는다.
FILES=(
  # 구조. 뒤 파일들이 이 표들을 참조한다.
  index_schema.sql            # org_unit · employee · user_identity · raw_line
  search_embedding_schema.sql # B-12 revisioned pgvector candidate cache, default unused
  search_embedding_query_schema.sql # B-12 질의 임베딩 승인. 색인 승인과 별개, 기본 OFF
  search_embedding_run_schema.sql # B-12 색인 실행 이력. 숫자·고정 코드만
  console_schema.sql          # console_user · workspace · usage_* · specialist_*
  # 기능별
  schedule_schema.sql
  schedule_dm_schema.sql
  schedule_personal_acl_schema.sql
  reviewer_schema.sql
  review_digest_schema.sql
  summary_review_schema.sql
  summary_review_canvas_schema.sql   # B-50. summary_review_candidate 를 참조한다
  summary_index_schema.sql    # B-89 승인 요약 키워드 색인·vector_state(parked)
  llm_secret_schema.sql
  specialist_routing_schema.sql
  specialist_rules_schema.sql
  specialist_runtime_schema.sql
  conversion_queue_schema.sql
  conversion_policy_schema.sql  # B-89 후속 rhwp 앱 ID·야간 숫자 정본. 행은 넣지 않는다
  archiver_vision_schema.sql  # B-80 dormant policy/approval/budget ledger, default OFF
  archiver_image_description_schema.sql  # B-81 dormant catalog/policy/derived index, default OFF
  archiver_image_transcript_schema.sql  # B-81 후속 OCR 전사 원장·사진 검색 투영(Master 읽기 전용)
  image_status_notice_schema.sql  # B-100 이미지 처리 상태 댓글(이미지당 하나, chat.update)
  image_description_retry_schema.sql  # B-102 Vision 재처리 요청(Slack 「재처리」·콘솔). 상태 댓글 뒤
  conversion_alert_schema.sql
  archiving_schema.sql        # Archiving Bot. 채널 모드·수집 상태·revision·감사
  workspace_service_schema.sql  # workspace 하나에 서비스 여럿. workspace 를 참조한다
  bot_connection_schema.sql   # 봇 하나에 연결 여럿. workspace_service 를 복사한다
  bot_registration_schema.sql # 봇 등록(개발자·저장소·실행 형태). bot_catalog 를 참조한다
  bot_profile_schema.sql      # B-105 봇 profile 판·적용·런타임 로드 상태. 행은 넣지 않는다
  vipbot_budget_policy_schema.sql # VIPBot 전체 일일 상한. 첫 콘솔 저장 전에는 env 사용
  archiver_supervisor_schema.sql  # Archiver 운영 상태·cursor·소급 작업
  pf_console_schema.sql       # /pf/ 콘솔. console_user 를 참조한다
  slack_license_schema.sql    # [라이선스 현황 추가] 할당 수. 목록에 있어야 서버에 표가 생긴다
  license_member_schema.sql   # 라이선스 보유자 명단(직접 입력). employee · slack_license_manual 을 참조한다
  bot_access_schema.sql       # 봇 사용 권한(사번 단위). employee 를 참조한다
  employee_alt_email_schema.sql  # 직원 보조 이메일(해시만). user_identity.verified_by 에 alt_email 을 더한다
  bot_source_schema.sql       # 봇 근거 채널(채널 ID 단위)
  channel_day_digest_schema.sql  # B-93 채널×일 검색 길잡이. 근거 아님, Master 읽기 전용. bot_source 뒤
  auto_digest_schema.sql      # B-107 자동 digest. channel_day_digest·archive_channel_mode 뒤
  org_report_schema.sql       # B-109 조직장 보고. auto_digest 뒤(digest 항목을 묶는다)
  perspective_report_schema.sql  # B-110 VIPBot 관점 보고. org_report 뒤(그 표를 같이 쓴다)
  user_memory_schema.sql      # B-91 사용자별 구조화 피드백 기억
  fact_correction_schema.sql  # 사람이 남긴 사실 정정. 원문 권한자에게 정정자와 함께 표시
  vipbot_access_schema.sql    # VIPBot 전용 권한·근거 읽기 창구
  console_account_sync_schema.sql  # 콘솔 계정 자동 관리. console_user 에 열을 더한다
  console_password_schema.sql  # 임시 비밀번호(TYBot DM 발급). console_user 에 열을 더한다
  # 데이터 보정(멱등). 구조가 다 선 뒤에 돌린다.
  schedule_folder_acl_default.sql
  schedule_dm_fixed_ten.sql
)

missing=()
for name in "${FILES[@]}"; do
  [[ -f "$SQL_DIR/$name" ]] || missing+=("$name")
done
if ((${#missing[@]})); then
  echo "스키마 파일이 없다: ${missing[*]}" >&2
  echo "코드를 먼저 배포했는지 확인한다(update.sh)." >&2
  exit 2
fi

# 목록에 없는 Postgres 스키마 파일을 알린다. 새로 만들고 목록에 안 넣은 경우다 —
# 그게 이번 사고의 원인이므로 조용히 넘기지 않는다.
for path in "$SQL_DIR"/*.sql; do
  name="$(basename "$path")"
  case "$name" in
    oracle_*|export_*) continue ;;   # 그룹웨어 Oracle 쪽. 여기서 안 돌린다
  esac
  listed=0
  for known in "${FILES[@]}"; do
    [[ "$known" == "$name" ]] && listed=1 && break
  done
  ((listed)) || echo "! 목록에 없는 스키마 파일: $name — apply-schema.sh 에 추가한다" >&2
done

echo "== PostgreSQL 스키마 적용 (port=$PORT db=$DB, ${#FILES[@]}개)"
if ((!DRY_RUN)); then
  sudo -u tybot env TYBOT_ENV_FILE="${TYBOT_ENV_FILE:-/etc/tybot/tybot.env}" \
    /opt/tybot/.venv/bin/python /opt/tybot/scripts/check_schema_drift.py \
    --target-only --expected-db "$DB" --expected-port "$PORT"
fi

# B-80/B-81의 표는 Master·수집기와 분리된 권한 그룹만 읽는다. 이 역할이 없으면
# 두 스키마의 조건부 GRANT가 조용히 건너뛰어져 표는 생기지만 아무도 쓸 수 없다.
# NOLOGIN 그룹에는 시크릿이 없다. 실제 worker LOGIN 역할과 멤버십은 별도 승인
# 절차에서 만든다.
if ((DRY_RUN)); then
  echo "   [dry-run] ensure PostgreSQL roles tybot_vision, tybot_vipbot, tybot_vipbot_definer NOLOGIN"
else
  sudo -u postgres psql -v ON_ERROR_STOP=1 -h "$HOST" -p "$PORT" -d "$DB" -c \
    "DO \$runtime_roles\$ BEGIN
       IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='tybot_vision') THEN
         EXECUTE 'CREATE ROLE tybot_vision NOLOGIN';
       END IF;
       IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='tybot_vipbot') THEN
         EXECUTE 'CREATE ROLE tybot_vipbot NOLOGIN';
       END IF;
       IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='tybot_vipbot_definer') THEN
         EXECUTE 'CREATE ROLE tybot_vipbot_definer NOLOGIN';
       END IF;
       IF EXISTS (
         SELECT 1 FROM pg_roles
          WHERE rolname='tybot_vipbot'
            AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                 OR rolreplication OR rolbypassrls)
       ) THEN
         RAISE EXCEPTION 'tybot_vipbot has unsafe role attributes';
       END IF;
       IF EXISTS (
         SELECT 1 FROM pg_roles
          WHERE rolname='tybot_vipbot_definer'
            AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                 OR rolreplication OR rolbypassrls)
       ) THEN
         RAISE EXCEPTION 'tybot_vipbot_definer has unsafe role attributes';
       END IF;
       IF EXISTS (
         SELECT 1
           FROM pg_auth_members a
           JOIN pg_roles parent_role ON parent_role.oid=a.roleid
           JOIN pg_roles child_role ON child_role.oid=a.member
          WHERE child_role.rolname='tybot_vipbot'
       ) THEN
         RAISE EXCEPTION 'tybot_vipbot inherits an unexpected role';
       END IF;
       IF EXISTS (
         SELECT 1
           FROM pg_auth_members a
           JOIN pg_roles parent_role ON parent_role.oid=a.roleid
           JOIN pg_roles child_role ON child_role.oid=a.member
          WHERE child_role.rolname='tybot_vipbot_definer'
             OR parent_role.rolname='tybot_vipbot_definer'
       ) THEN
         RAISE EXCEPTION 'tybot_vipbot_definer must have no role memberships';
       END IF;
       IF EXISTS (
         SELECT 1
           FROM pg_auth_members a
           JOIN pg_roles g ON g.oid=a.roleid
           JOIN pg_roles m ON m.oid=a.member
          WHERE g.rolname='tybot_vipbot'
            AND (m.rolname <> 'tybot_vipbot_runtime' OR a.admin_option)
       ) THEN
         RAISE EXCEPTION 'tybot_vipbot has an unexpected member';
       END IF;
     END \$runtime_roles\$;"
fi

for name in "${FILES[@]}"; do
  if ((DRY_RUN)); then
    echo "   [dry-run] $name"
    continue
  fi
  echo "-- $name"
  # ON_ERROR_STOP: 한 파일이 실패하면 거기서 멈춘다. 계속 돌리면 뒤 파일이 앞 파일의
  # 표를 못 찾아 오류가 줄줄이 나고, 진짜 원인이 스크롤 위로 사라진다.
  sudo -u postgres psql -v ON_ERROR_STOP=1 -h "$HOST" -p "$PORT" -d "$DB" < "$SQL_DIR/$name"
done

if ((DRY_RUN)); then
  echo "dry-run 이었다. 실제 적용은 --dry-run 없이 다시 실행한다."
  exit 0
fi

echo
echo "== 대조: 선언과 실제가 같은가"
if [[ -x /opt/tybot/.venv/bin/python ]]; then
  sudo -u tybot env TYBOT_ENV_FILE="${TYBOT_ENV_FILE:-/etc/tybot/tybot.env}" \
    /opt/tybot/.venv/bin/python /opt/tybot/scripts/check_schema_drift.py
else
  echo "(check_schema_drift.py 를 돌릴 파이썬을 찾지 못했다 — 직접 확인한다)"
  exit 2
fi
