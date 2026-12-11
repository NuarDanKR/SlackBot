#!/usr/bin/env bash
# TYBot 자동 업데이트: 변경 확인 → 테스트 → 배포 → 서비스 재시작.
#
#   sudo bash /opt/tybot/deploy/update.sh          # 수동
#   systemd timer 로 주기 실행 (tybot-update.timer)
set -euo pipefail

# 소스 클론 위치. /tmp 는 쓰지 않는다 — tmpfiles 청소와 SELinux 라벨 때문에
# 배포가 조용히 깨진다(deploy-runner.sh 주석 참고).
SRC=${TYBOT_SRC:-/var/lib/tybot/src}
APP=/opt/tybot
BRANCH=${TYBOT_BRANCH:-master}

# 배포 범위. 배포 관리 화면의 버튼 둘에 맞춘다(scripts/deploy_scope.py 설명 참고).
#   all     — 「봇 배포」. 봇을 재시작한다. 콘솔은 콘솔이 쓰는 코드가 바뀌었을 때만 재시작
#   console — 「콘솔 배포」. 바뀐 파일이 전부 콘솔 전용일 때만 진행하고 **콘솔만** 재시작한다.
#             봇 코드가 섞여 있으면 아무것도 바꾸지 않고 3 으로 끝낸다.
# 값은 러너가 고정 목록에서만 고른다. 그 밖의 값은 all 로 본다.
SCOPE=${TYBOT_DEPLOY_SCOPE:-all}
[[ "$SCOPE" == "console" ]] || SCOPE=all

# 콘솔이 이미 설치돼 있으면 함께 갱신한다.
if [[ -z ${WITH_CONSOLE:-} ]]; then
  if [[ -f /etc/systemd/system/tybot-console.service ]]; then
    WITH_CONSOLE=1
  else
    WITH_CONSOLE=0
  fi
fi
export WITH_CONSOLE

log() { echo "[$(date '+%F %T')] $*"; }

[[ $EUID -eq 0 ]] || { echo "root 로 실행하세요 (sudo)"; exit 1; }
[[ -d "$SRC/.git" ]] || { log "소스 클론이 없습니다: $SRC"; exit 1; }

# 체크아웃은 root 소유여야 한다.
#
# git 은 root 가 남의 소유 저장소에서 도는 것을 거부한다(`dubious ownership`).
# 그 방어에는 이유가 있다 — 저장소의 hook·config 가 root 권한으로 실행될 수 있어,
# 그 디렉터리에 쓸 수 있는 사람이 서버를 가져갈 수 있다.
# `safe.directory` 로 예외를 두는 대신 소유권을 맞춘다. 예외를 두면 방어가 사라진다.
OWNER=$(stat -c '%u' "$SRC/.git" 2>/dev/null || echo "?")
if [[ "$OWNER" != "0" ]]; then
  log "소스 소유자가 root 가 아닙니다 ($SRC, uid=$OWNER)"
  log "  고치기:  sudo chown -R root:root $SRC"
  exit 1
fi

cd "$SRC"
git fetch --quiet origin "$BRANCH"
LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse "origin/$BRANCH")

# 배포된 커밋. 소스와 다르면 새 커밋이 없어도 배포해야 한다.
#
# **여기서 걸려 넘어지기 쉽다.** 손으로 `git pull` 을 먼저 하면 소스와 원격이 같아져
# "변경 없음" 으로 끝나는데, 정작 /opt 에는 아직 아무것도 안 들어가 있다. 운영자는
# 배포됐다고 믿고 넘어간다. 실제로 그렇게 한 번 지나갔다(2026-09-02).
DEPLOYED=$(cat "$APP/.deployed-commit" 2>/dev/null || echo "")

if [[ "$LOCAL" == "$REMOTE" && "$DEPLOYED" == "$LOCAL" && "${TYBOT_FORCE:-0}" != "1" ]]; then
  log "변경 없음 ($(git rev-parse --short HEAD))"
  exit 0
fi

if [[ "$LOCAL" == "$REMOTE" ]]; then
  if [[ "${TYBOT_FORCE:-0}" == "1" ]]; then
    log "강제 재배포 ($(git rev-parse --short HEAD))"
  else
    log "새 커밋은 없지만 배포본이 다릅니다 (배포됨=${DEPLOYED:0:7} 소스=$(git rev-parse --short HEAD)) — 배포합니다"
  fi
fi

if [[ "$LOCAL" != "$REMOTE" ]]; then
  log "새 커밋 발견: $(git rev-parse --short "$LOCAL") -> $(git rev-parse --short "$REMOTE")"
  git log --oneline "$LOCAL..$REMOTE" | sed 's/^/  /'
fi
git reset --hard --quiet "origin/$BRANCH"

# 콘솔 배포는 바뀐 파일이 전부 콘솔 전용일 때만 한다. 기준은 **배포된 커밋**이다 —
# 소스 클론이 아니라 /opt 에 실제로 들어가 있는 것과 비교해야 한다.
if [[ "$SCOPE" == "console" ]]; then
  if [[ -z "$DEPLOYED" ]] || ! git cat-file -e "${DEPLOYED}^{commit}" 2>/dev/null; then
    log "배포된 커밋을 알 수 없어 콘솔만 배포할 수 없습니다 — 「봇 배포」 로 진행하세요."
    exit 3
  fi
  SCOPE_JSON=$(git diff --name-only "$DEPLOYED" HEAD \
    | "$APP/.venv/bin/python" -I "$SRC/scripts/deploy_scope.py" --root "$SRC" -) || {
    log "바뀐 파일을 판정하지 못했습니다 — 「봇 배포」 로 진행하세요."
    exit 3
  }
  BOT_FILES=$("$APP/.venv/bin/python" -I -c 'import json,sys; print("\n".join(json.load(sys.stdin)["bot"]))' <<<"$SCOPE_JSON")
  if [[ -n "$BOT_FILES" ]]; then
    log "봇 코드가 바뀌어 있어 콘솔만 배포할 수 없습니다 — 「봇 배포」 로 진행하세요."
    log "봇 쪽 변경 ($(wc -l <<<"$BOT_FILES")개):"
    head -n 20 <<<"$BOT_FILES" | sed 's/^/  /'
    exit 3
  fi
  log "콘솔 전용 변경만 있습니다 — 콘솔만 배포합니다 (봇은 재시작하지 않음)"
fi

log "테스트 실행"
"$APP/.venv/bin/python" -m pytest --version >/dev/null 2>&1 \
  || "$APP/.venv/bin/pip" install -q pytest
# editable 설치는 아직 /opt 를 가리키므로 새 소스를 명시한다.
if ! PYTHONPATH="$SRC/src" "$APP/.venv/bin/python" -m pytest -q "$SRC/tests" \
      -p no:cacheprovider --rootdir "$SRC" 2>&1 | tail -20; then
  log "테스트 실패 — 배포 중단. 운영 프로세스는 그대로 유지됩니다."
  log "커밋 $(git rev-parse --short HEAD) 를 확인하세요."
  exit 1
fi

log "배포"
# install.sh 는 부가 구성 요소가 빠졌을 때 **끝까지 돌고 4 로 끝난다.**
# 여기서 `set -e` 로 멈추면 코드는 배치됐는데 서비스는 옛 프로세스 그대로가 되고,
# 그게 2026-09-22 에 콘솔이 안 살아난 이유다 — 문서 변환기 하나가 1/6 단계에서
# 배포를 끊었다. 그래서 종료 코드를 받아 두고 **끝까지 간 뒤** 알린다.
INSTALL_RC=0
TYBOT_INSTALL_HINTS=0 bash "$SRC/deploy/install.sh" || INSTALL_RC=$?
if ((INSTALL_RC == 4)); then
  log "설치 중 일부 구성 요소가 준비되지 않았습니다(위 ⚠ 참조). 배포는 계속합니다."
elif ((INSTALL_RC != 0)); then
  log "설치 실패(코드 $INSTALL_RC) — 배포 중단. 운영 프로세스는 그대로 유지됩니다."
  exit "$INSTALL_RC"
fi

log "스키마 적용 및 앱 계정 검사"
bash "$APP/deploy/apply-schema.sh"

# 무엇이 배포됐는지 남긴다. 다음 회차가 이 값으로 "소스는 최신인데 /opt 는 옛것"
# 상태를 알아채고, 새 커밋이 없어도 배포한다.
git rev-parse HEAD > "$APP/.deployed-commit"
chmod 644 "$APP/.deployed-commit"

if [[ "$SCOPE" == "console" ]]; then
  # 봇과 봇 타이머는 건드리지 않는다. 콘솔만 다시 띄운다.
  if ! systemctl restart tybot-console; then
    log "콘솔 재시작 실패 — journalctl -u tybot-console -n 50 확인"
    exit 1
  fi
  sleep 3
  if systemctl is-active --quiet tybot-console; then
    log "완료: $(git rev-parse --short HEAD) 콘솔 기동 정상 (봇은 그대로)"
  else
    log "콘솔 기동 실패 — journalctl -u tybot-console -n 50 확인"
    exit 1
  fi
  if ((INSTALL_RC == 4)); then
    log "다만 일부 구성 요소가 빠졌습니다 — 위 ⚠ 를 보고 고친 뒤 다시 배포하세요."
    exit 4
  fi
  exit 0
fi

# VIPBot is a DB-discovered branch of the TYBot runtime. Remove the retired
# standalone unit so nobody can accidentally start a second Socket consumer.
# Its configuration and state remain untouched for audit/recovery.
if systemctl is-active --quiet tybot-vipbot.service 2>/dev/null; then
  log "기존 단독 VIPBot을 중지하고 TYBot 공통 런타임으로 전환합니다"
  systemctl stop tybot-vipbot.service
fi
if [[ -e /etc/systemd/system/tybot-vipbot.service ]]; then
  rm -f /etc/systemd/system/tybot-vipbot.service
  systemctl daemon-reload
  log "폐기된 단독 VIPBot systemd 유닛을 제거했습니다"
fi

# B-106 Hermes 요약 런타임 절체 — **순서가 계약이다**(tests/test_deploy_hermes_cutover.py).
#   설치 → 스키마(위) → profile 내부 요약 이전 → TYBot 재시작 → 기동 검증 → 그 뒤에만 RPC 종료
# 이전·검증이 하나라도 실패하면 Hermes RPC 는 살려 둔다(옛 specialist 판으로도 요약이 된다)
# 그리고 배포를 실패(6)로 끝낸다. 나머지 단계(Archiver·타이머)는 그대로 진행한다.
# hermes-archiver@ 는 PF 직접 Hermes 라 여기서 다루지 않는다.
PROFILE_CLI=(sudo -u tybot env TYBOT_ENV_FILE="${TYBOT_ENV_FILE:-/etc/tybot/tybot.env}"
  "$APP/.venv/bin/python" -m tybot.bot_profile_store)
HERMES_CUTOVER_FAILED=""
log "봇 profile 을 내부 요약으로 옮깁니다(B-106)"
if MIGRATION_JSON=$("${PROFILE_CLI[@]}" --migrate-internal --apply --require-internal); then
  log "  이전 결과: $MIGRATION_JSON"
else
  HERMES_CUTOVER_FAILED="profile 이전 실패"
  log "  이전 실패 — Hermes RPC 를 끄지 않습니다: ${MIGRATION_JSON:-(출력 없음)}"
fi
RESTART_SINCE=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
systemctl restart tybot
if [[ -z "$HERMES_CUTOVER_FAILED" ]]; then
  HERMES_VERIFIED=0
  VERIFY_JSON=""
  for _ in $(seq 1 12); do
    sleep 5
    if VERIFY_JSON=$("${PROFILE_CLI[@]}" --verify-runtime --since "$RESTART_SINCE"); then
      HERMES_VERIFIED=1
      break
    fi
  done
  if ((HERMES_VERIFIED)); then
    log "  기동 검증 통과: $VERIFY_JSON — Hermes 요약 런타임을 끕니다"
    TYBOT_HERMES_CUTOVER_VERIFIED=1 bash "$APP/deploy/retire-hermes-summary.sh"
  else
    HERMES_CUTOVER_FAILED="기동 검증 실패"
    log "  기동 검증 실패 — Hermes RPC 를 끄지 않습니다: ${VERIFY_JSON:-(출력 없음)}"
  fi
fi

# B-99 2단계: Archiver 유닛을 `tybot-archiving-shadow@` 에서 `tybot-archiver@` 로 옮긴다.
# 서버에 들어가 명령을 치지 않아도 콘솔 배포 한 번으로 끝나게 한다(운영 기능은 콘솔에).
#
# - 돌고 있는 옛 인스턴스만 옮긴다. 새 유닛에는 `Conflicts=` 가 있어 시작하면 옛 것이 멈춘다.
# - 새 유닛이 안 뜨면 그 워크스페이스는 **옛 유닛으로 되돌려** 수집을 이어 가고, 배포는
#   실패로 끝낸다(아래). 새 코드는 섀도 루트가 없어도 돌므로 옛 유닛으로도 수집한다.
# - 전부 옮겨진 뒤에만 옛 유닛 파일을 지운다. 다음 배포부터 이 단계는 할 일이 없다.
# - 답변 봇(tybot)과 무관하다. Archiver 는 수집만 한다.
ARCHIVER_SWITCH_FAILED=()
# 전환 **전에** 이미 새 유닛으로 돌던 인스턴스. 아래에서 다시 띄운다(B-100 후속).
RUNNING_ARCHIVERS=$(systemctl list-units --type=service --state=active --no-legend --plain \
  'tybot-archiver@*.service' | awk '{print $1}')
OLD_ARCHIVERS=$(systemctl list-units --type=service --state=active --no-legend --plain \
  'tybot-archiving-shadow@*.service' | awk '{print $1}')
for unit in $OLD_ARCHIVERS; do
  ws=${unit#tybot-archiving-shadow@}
  ws=${ws%.service}
  log "Archiver 전환: $ws (tybot-archiving-shadow@ → tybot-archiver@)"
  if systemctl start "tybot-archiver@$ws.service"; then
    # Type=simple 이라 start 는 바로 돌아온다. 기동 검사(토큰·루트)가 끝날 시간을 준다.
    sleep 15
    if systemctl is-active --quiet "tybot-archiver@$ws.service"; then
      log "  $ws 정상 — 새 유닛으로 수집합니다"
      continue
    fi
  fi
  ARCHIVER_SWITCH_FAILED+=("$ws")
  log "  $ws 새 유닛 기동 실패 — 옛 유닛으로 되돌립니다. journalctl -u tybot-archiver@$ws -n 50 확인"
  systemctl stop "tybot-archiver@$ws.service" || true
  systemctl start "tybot-archiving-shadow@$ws.service" \
    || log "  $ws 옛 유닛도 기동 실패 — 이 워크스페이스는 지금 수집하지 않습니다"
done
# `| grep -q` 는 쓰지 않는다 — pipefail 아래에서 grep 이 먼저 끝나면 SIGPIPE 로 파이프가
# 실패해 「남은 옛 인스턴스 없음」 으로 뒤집혀 읽힌다. 값으로 받아서 본다.
OLD_LEFT=$(systemctl list-units --type=service --state=active,activating --no-legend --plain \
  'tybot-archiving-shadow@*.service' | awk '{print $1}')
if ((${#ARCHIVER_SWITCH_FAILED[@]} == 0)) && [[ -z "$OLD_LEFT" ]] \
    && [[ -e /etc/systemd/system/tybot-archiving-shadow@.service ]]; then
  rm -f /etc/systemd/system/tybot-archiving-shadow@.service
  systemctl daemon-reload
  log "폐기된 tybot-archiving-shadow@ 유닛 파일을 제거했습니다"
fi

# 이미 tybot-archiver@ 로 돌던 Archiver 는 위 전환 대상이 아니고, 유닛이 tybot 에 묶여
# 있지도 않다. 그대로 두면 봇 배포 뒤에도 **옛 코드로 계속 돈다** — 2026-11-26 B-100 배포
# 뒤 새 이미지에 접수 댓글이 안 달린 이유다(새 worker 는 상태를 DB 로 적는데 옛 Archiver 는
# 옛 JSONL 만 읽었다). 봇 배포마다 새 코드로 다시 띄운다. 방금 전환한 인스턴스는 이미 새
# 코드로 떴으므로 목록(전환 전 수집)에 없다. Socket Mode 재접속 사이 이벤트는 Slack 이 다시
# 보내고, 수집은 같은 메시지를 중복으로 쓰지 않는다.
ARCHIVER_RESTART_FAILED=()
for unit in $RUNNING_ARCHIVERS; do
  if systemctl restart "$unit"; then
    sleep 15
    if systemctl is-active --quiet "$unit"; then
      log "Archiver 재시작: $unit — 새 코드로 수집합니다"
      continue
    fi
  fi
  ARCHIVER_RESTART_FAILED+=("$unit")
  log "  $unit 재시작 후 기동 실패 — journalctl -u $unit -n 50 확인"
done

# 사람 요약 검토(tybot-review-dm)는 B-107 에서 퇴역했다. 켜지 않는다 — install.sh 의
# RETIRED_TIMERS 가 끈다. 요약은 tybot-channel-digest 가 매일 만든다.
#
# 자동 요약 타이머는 **기본으로 켠다**(B-107 P0-4). 사람 승인이 없어진 뒤 요약을 만드는 것은
# 이 타이머뿐이라, 꺼져 있으면 오류 없이 요약이 멈춘다. 조건:
#   - 위에서 스키마를 적용한 뒤다(digest 표·원장이 있어야 실행이 실패하지 않는다)
#   - 전용 DSN 파일이 있다(없으면 매일 밤 DSN 오류로 끝난다 — 켜지 않고 알린다)
#   - **처음 한 번만** 켠다. 표지를 남기고, 그 뒤 운영자가 콘솔에서 끈 것은 되살리지 않는다
# 재배포해도 중복 실행은 없다: 이미 켜진 타이머의 enable 은 아무것도 안 하고, oneshot 서비스는
# 도는 동안 다시 뜨지 않으며, 스크립트는 advisory lock 으로 한 번에 하나만 돈다. 같은 지문의
# 날은 모델을 다시 부르지 않는다(channel_digest_batch.plan).
DIGEST_TIMER=tybot-channel-digest.timer
DIGEST_DSN_FILE=/etc/tybot/tybot-digest-database-url
DIGEST_DEFAULT_MARK=/var/lib/tybot/deploy-defaults/$DIGEST_TIMER
if [[ -e "$DIGEST_DEFAULT_MARK" ]]; then
  :
elif [[ ! -f "$DIGEST_DSN_FILE" ]]; then
  log "자동 요약 타이머를 켜지 않았습니다 — 전용 DSN 이 없습니다: $DIGEST_DSN_FILE"
else
  if systemctl enable --now "$DIGEST_TIMER"; then
    install -d -m 0755 "$(dirname "$DIGEST_DEFAULT_MARK")"
    date '+%F %T' > "$DIGEST_DEFAULT_MARK"
    log "자동 요약 타이머를 기본으로 켰습니다: $DIGEST_TIMER (이후 켜고 끄기는 콘솔 배치 관리)"
  else
    log "자동 요약 타이머 켜기 실패 — systemctl status $DIGEST_TIMER 확인"
  fi
fi

# 실시간 재처리 큐는 배포가 켠다.
#
# **새벽 재점검(tybot-convert-nightly.timer)은 배포가 켜지 않는다**(B-89 후속).
# 그 회차는 변환 정책(DB 정본: rhwp 위임·소급 상한)으로 소급 재변환을 하는 쓰기다.
# 멈춰 둔 타이머를 배포가 되살리면, 사람이 DB 값과 rhwp 위임 상태를 확인하기 전에
# 돈다. readiness(`scripts/check_conversion_policy.py`)를 본 사람이 직접 켠다:
#   sudo systemctl enable --now tybot-convert-nightly.timer
# 정책이 DB 정본이 아니면 회차 자체도 `--apply` 를 거절한다(종료 코드 3).
systemctl enable --now tybot-convert-retry.timer

# 콘솔은 별도 프로세스다. 봇 배포는 **콘솔이 쓰는 코드가 바뀌었을 때만** 콘솔도 재시작한다
# (scripts/deploy_scope.py --console-restart). 배포본을 모르거나 판정이 실패하면 재시작한다.
CONSOLE_RESTART=1
if [[ -n "$DEPLOYED" ]] && git cat-file -e "${DEPLOYED}^{commit}" 2>/dev/null; then
  if RESTART_JSON=$(git diff --name-only "$DEPLOYED" HEAD \
      | "$APP/.venv/bin/python" -I "$SRC/scripts/deploy_scope.py" --root "$SRC" --console-restart -); then
    RESTART_FILES=$("$APP/.venv/bin/python" -I -c 'import json,sys; print("\n".join(json.load(sys.stdin)["files"]))' <<<"$RESTART_JSON") || RESTART_FILES="(판정 실패)"
    [[ -n "$RESTART_FILES" ]] || CONSOLE_RESTART=0
  fi
fi
if [[ "$WITH_CONSOLE" == "1" ]] && systemctl is-enabled --quiet tybot-console 2>/dev/null; then
  if ((CONSOLE_RESTART)); then
    log "콘솔도 재시작합니다 — 콘솔이 쓰는 코드가 바뀌었습니다:"
    head -n 10 <<<"${RESTART_FILES:-(배포본 비교 불가)}" | sed 's/^/  /'
    systemctl restart tybot-console || log '콘솔 재시작 실패 — journalctl -u tybot-console 확인'
  else
    log "콘솔은 재시작하지 않습니다 — 바뀐 코드를 콘솔이 쓰지 않습니다"
  fi
fi

sleep 5

if systemctl is-active --quiet tybot; then
  log "완료: $(git rev-parse --short HEAD) 기동 정상"
else
  log "기동 실패 — journalctl -u tybot -n 50 확인"
  exit 1
fi

# 서비스가 다 뜬 뒤에 미뤄 둔 실패를 알린다. **여기서 실패로 끝내는 이유**는
# 0 으로 끝내면 콘솔 배포 화면이 성공으로 표시하고, 그러면 아무도 안 고치기 때문이다.
if [[ -n "$HERMES_CUTOVER_FAILED" ]]; then
  log "Hermes 요약 절체 보류: $HERMES_CUTOVER_FAILED — Hermes RPC 는 그대로 돕니다."
  log "python -m tybot.bot_profile_store --migrate-internal(dry-run)·journalctl -u tybot 로 원인을 고친 뒤 다시 배포하세요."
  exit 6
fi
if ((${#ARCHIVER_SWITCH_FAILED[@]})); then
  log "Archiver 전환 실패: ${ARCHIVER_SWITCH_FAILED[*]} — 옛 유닛으로 수집은 계속합니다."
  log "journalctl -u tybot-archiver@<워크스페이스> 로 원인을 고친 뒤 다시 배포하세요."
  exit 5
fi
if ((${#ARCHIVER_RESTART_FAILED[@]})); then
  log "Archiver 재시작 실패: ${ARCHIVER_RESTART_FAILED[*]} — 이 워크스페이스는 지금 수집하지 않을 수 있습니다."
  log "journalctl 로 원인을 고친 뒤 다시 배포하세요."
  exit 5
fi
if ((INSTALL_RC == 4)); then
  log "다만 일부 구성 요소가 빠졌습니다 — 위 ⚠ 를 보고 고친 뒤 다시 배포하세요."
  exit 4
fi
