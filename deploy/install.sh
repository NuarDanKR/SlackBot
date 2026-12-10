#!/usr/bin/env bash
# TYBot 서버 설치 (Rocky Linux 8) — 멱등. 여러 번 실행해도 안전하다.
#
#   sudo bash deploy/install.sh            # 온라인(PyPI 접근 가능)
#   sudo OFFLINE=1 bash deploy/install.sh  # 오프라인(./wheels 디렉터리 사용)
#
# 하지 않는 것: .env 값 입력(사람이 직접), 서비스 자동 시작(설치와 기동 분리).
set -euo pipefail

APP_DIR=/opt/tybot
DATA_DIR=/var/lib/tybot
CONF_DIR=/etc/tybot
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY=python3.11
INSTALL_DOCUMENT_CONVERTERS=${INSTALL_DOCUMENT_CONVERTERS:-1}
KORDOC_VERSION=4.12.0

# 배포를 끊지 않고 **끝에서** 알릴 실패들. 부가 기능이 없다고 서비스 재시작까지
# 막으면, 고치려고 누른 배포가 오히려 서비스를 세운다.
DEFERRED_FAILURES=()

[[ $EUID -eq 0 ]] || { echo "root 로 실행하세요 (sudo)"; exit 1; }

echo "== 1/6 시스템 패키지 =="
command -v $PY >/dev/null || dnf install -y python3.11 python3.11-pip
command -v git   >/dev/null || dnf install -y git

# 콘솔 화면을 서버에서 빌드하므로 Node 가 필요하다.
# Rocky 8 기본 스트림은 Node 10 이고, 그 npm(6)은 lockfileVersion 3 을 읽지 못해
# `Cannot read property 'react' of undefined` 로 죽는다.
#
# **있는지만 보면 안 된다.** Node 10 이 이미 깔려 있으면 그대로 통과해 버리고,
# 빌드 단계에 가서야 저 오류를 만난다. 버전을 재서 낮으면 올린다.
node_too_old() {
  command -v node >/dev/null || return 0
  local major minor
  major=$(node -p "process.versions.node.split('.')[0]" 2>/dev/null) || return 0
  minor=$(node -p "process.versions.node.split('.')[1]" 2>/dev/null) || return 0
  # Vite 7 이 요구하는 최소값이다. `set -e` 아래에서 && 사슬은 읽기 어렵고
  # 마지막 항이 실패하면 스크립트가 통째로 죽을 수 있어 if 로 쓴다.
  if (( major > 20 )); then
    return 1
  fi
  if (( major == 20 )) && (( minor >= 19 )); then
    return 1
  fi
  return 0
}

if [[ "${OFFLINE:-0}" != "1" \
      && ( "${WITH_CONSOLE:-0}" == "1" || "$INSTALL_DOCUMENT_CONVERTERS" == "1" ) \
      ]] && node_too_old; then
  echo "  Node 올리기(nodejs:20) — 현재 $(command -v node >/dev/null && node -v || echo 없음)"
  dnf module reset -y nodejs >/dev/null 2>&1 || true
  dnf module enable -y nodejs:20 >/dev/null 2>&1 || true
  # 이미 낡은 Node 가 깔려 있으면 `install` 은 '이미 설치됨' 으로 끝난다.
  # distro-sync 가 설치된 패키지를 새 스트림 버전으로 옮긴다.
  dnf distro-sync -y nodejs npm >/dev/null 2>&1 || dnf install -y nodejs >/dev/null 2>&1 || true
  if node_too_old; then
    echo "  ! Node 를 올리지 못했습니다($(node -v 2>/dev/null || echo 없음)) — 화면 빌드는 건너뜁니다"
  else
    echo "  Node $(node -v) 준비됨"
  fi
fi

# HWP/HWPX와 스캔 PDF·이미지는 Python 폴백만으로 복구할 수 없다. 실행 중에
# npx가 패키지를 내려받게 두지 않고 설치 시 검증한 고정 버전을 전역 설치한다.
if [[ "$INSTALL_DOCUMENT_CONVERTERS" == "1" ]]; then
  if [[ "${OFFLINE:-0}" == "1" ]]; then
    echo "  ! 오프라인 설치: kordoc·LibreOffice 설치를 건너뜁니다. 사전 설치가 필요합니다."
  else
    if ! command -v soffice >/dev/null && ! command -v libreoffice >/dev/null; then
      echo "  LibreOffice 문서 변환기 설치"
      dnf install -y libreoffice-core libreoffice-writer libreoffice-impress
    fi
    if ! npm list -g --depth=0 "kordoc@$KORDOC_VERSION" >/dev/null 2>&1; then
      echo "  kordoc $KORDOC_VERSION + 내장 OCR 설치"
      npm install -g --no-audit --no-fund "kordoc@$KORDOC_VERSION" || true
    fi
    # npm 전역 prefix 가 root PATH 에 없으면 설치는 됐는데 못 찾는다. 흔한 경우라
    # 실제 경로를 한 번 더 본다.
    if ! command -v kordoc >/dev/null; then
      NPM_BIN="$(npm prefix -g 2>/dev/null)/bin"
      [[ -x "$NPM_BIN/kordoc" ]] && export PATH="$NPM_BIN:$PATH"
    fi
    if ! command -v kordoc >/dev/null; then
      # **여기서 죽지 않는다.** 2026-09-22 에 이 exit 1 이 1/6 단계에서 배포를
      # 끊었고, 코드 배치도 서비스 재시작도 안 돌았다. 문서 변환기 하나 때문에
      # 콘솔이 못 살아났다 — 「실패한 배포가 현재 서비스를 중지해서는 안 된다」.
      #
      # 대신 끝까지 가고 **끝에서 실패로 끝낸다**(exit 4). 배포는 완료되고,
      # 실패 사실은 종료 코드와 마지막 안내에 남는다. 조용히 넘어가지 않는 이유는
      # HWP/HWPX·스캔 PDF 가 변환되지 않는 것이 오류 없이 「첨부가 비어 있음」 으로만
      # 보이기 때문이다.
      DEFERRED_FAILURES+=("kordoc 실행 파일을 찾지 못했습니다 — HWP/HWPX·스캔 PDF 변환이 멈춥니다")
    fi
  fi
fi

# 요약 기간 계산이 서버 로컬 날짜를 쓴다 - 시간대가 KST 여야 "오늘/이번주"가 맞는다.
if [[ "$(timedatectl show -p Timezone --value 2>/dev/null)" != "Asia/Seoul" ]]; then
  echo "  ! 시간대가 Asia/Seoul 이 아닙니다: sudo timedatectl set-timezone Asia/Seoul"
fi

echo "== 2/6 계정·디렉터리 =="
id tybot &>/dev/null || useradd -r -d "$DATA_DIR" -s /sbin/nologin tybot
getent group tybot-specialist-rpc >/dev/null || groupadd -r tybot-specialist-rpc
usermod -a -G tybot-specialist-rpc tybot
mkdir -p "$APP_DIR" "$CONF_DIR" "$DATA_DIR"/{archive,cache,qa-log,reports}
# 소스 체크아웃(`$DATA_DIR/src`)은 건드리지 않는다.
#
# 여기를 통째로 tybot 소유로 바꾸면 **다음 배포가 막힌다** — git 은 root 가 남의 소유
# 저장소에서 도는 것을 `dubious ownership` 으로 거부한다. 그 방어에는 이유가 있어서
# (저장소의 hook 이 root 로 실행된다) 예외를 두는 대신 소유를 나눈다.
find "$DATA_DIR" -mindepth 1 -maxdepth 1 ! -name src -exec chown -R tybot:tybot {} +
chown tybot:tybot "$DATA_DIR"
chmod 750 "$DATA_DIR"

if [[ "$INSTALL_DOCUMENT_CONVERTERS" == "1" \
      && "${OFFLINE:-0}" != "1" \
      && -x "$(command -v kordoc)" ]]; then
  # OCR 모델은 tybot 계정의 캐시에 둔다. kordoc이 SHA-256을 검증하며,
  # 이미 받은 모델은 다시 내려받지 않는다.
  runuser -u tybot -- env HOME="$DATA_DIR" kordoc check-ocr-models
fi

echo "== 3/6 코드 배치 =="

# 코드를 옮기는 데 **rsync 를 쓰지 않는다.**
#
# SELinux 가 `/usr/bin/rsync` 를 `rsync_exec_t` 로 라벨해 두어서, systemd 서비스
# (`init_t`)가 실행하면 갇힌 도메인 `rsync_t` 로 전이된다. 그 도메인은 `var_lib_t`
# 를 읽지 못한다 — 소스 체크아웃이 거기 있다. root 인데도 EACCES 가 난다:
#
#   avc: denied { getattr } comm="rsync" path="/var/lib/tybot/src/tests/..."
#   scontext=system_r:rsync_t:s0 tcontext=object_r:var_lib_t:s0 uid=0 euid=0
#
# 사람이 SSH 로 돌리면 전이가 없어 잘 된다. **콘솔 배포에서만** 실패했다.
# 정책으로 뚫으면 rsync_t 가 다른 모든 서비스의 var_lib_t 까지 읽게 되므로,
# 갇히지 않는 도구(tar)로 옮긴다.
#
# 제외 패턴의 `./` 는 전송 루트 최상위만 가리킨다. `archive` 로만 쓰면 하위의
# src/tybot/archive/ 까지 빠져 봇이 ModuleNotFoundError 로 죽는다.
TREE_EXCLUDES=(
  --exclude=./.git --exclude=./.venv --exclude=./.env --exclude=./archive
  --exclude=./wheels
  --exclude=./console-web/node_modules --exclude=./console-web/dist
  --exclude=./subbots/hermes/node_modules
  --exclude=__pycache__ --exclude=.pytest_cache --exclude='*.egg-info'
)
# 목적지에만 있고 지우면 안 되는 것. 소스에 없다고 지우면 배포가 자기 발을 밟는다.
# (.venv 는 파이썬 환경, console-web/dist 는 서버에서 빌드한 화면,
#  .deployed-commit 은 무엇이 배포됐는지 남긴 기록)
KEEP_IN_DEST=("${TREE_EXCLUDES[@]}" --exclude=./.deployed-commit)

if [[ "$SRC_DIR" != "$APP_DIR" ]]; then
  # 소유·권한은 가져오지 않는다 — 5단계에서 직접 설정한다.
  tar -cf - -C "$SRC_DIR" "${TREE_EXCLUDES[@]}" . \
    | tar -xf - -C "$APP_DIR" --no-same-owner --no-same-permissions

  # tar 에는 --delete 가 없다. 지워진 파일이 /opt 에 남으면 파이썬이 그걸 계속
  # import 한다 — 삭제한 모듈이 살아 있는, 가장 헷갈리는 고장이다.
  # 목적지에만 있는 **파일**을 지운다. 디렉터리는 두어도 무해하므로 건드리지 않는다.
  src_list=$(mktemp)
  dst_list=$(mktemp)
  tar -cf /dev/null -v -C "$SRC_DIR" "${TREE_EXCLUDES[@]}" . 2>/dev/null \
    | sed 's:/$::' | sort > "$src_list"
  tar -cf /dev/null -v -C "$APP_DIR" "${KEEP_IN_DEST[@]}" . 2>/dev/null \
    | sed 's:/$::' | sort > "$dst_list"
  stale=0
  while IFS= read -r rel; do
    [[ -f "$APP_DIR/$rel" ]] || continue
    rm -f "$APP_DIR/$rel"
    stale=$((stale + 1))
  done < <(comm -13 "$src_list" "$dst_list")
  rm -f "$src_list" "$dst_list"
  if [[ $stale -gt 0 ]]; then echo "  소스에서 사라진 파일 ${stale}건 정리"; fi

  # 전문 봇 계약도 확인한다. 빠지면 `available_keys()` 가 그 전문가를 빼고,
  # 콘솔은 「미배포」 로, 라우터는 「후보 없음」 으로 보인다 — 어디에도 오류가
  # 없어서 원인을 찾는 데 가장 오래 걸리는 모양이다.
  for c in "$SRC_DIR"/subbots/*/contract/prompt.md; do
    [[ -e "$c" ]] || continue
    rel=${c#"$SRC_DIR"/}
    [[ -f "$APP_DIR/$rel" ]] || { echo "배치 누락: $rel"; exit 1; }
  done

  # 배치 결과를 검증한다 — 조용히 빠진 모듈이 가장 잡기 어렵다.
  for m in answer.py intent.py archive/store.py archive/writer.py slack/pilot.py; do
    [[ -f "$APP_DIR/src/tybot/$m" ]] || { echo "배치 누락: src/tybot/$m"; exit 1; }
  done
  [[ -f "$APP_DIR/vendor/hermes/xlsx_to_blocks.py" ]] || {
    echo "배치 누락: vendor/hermes/xlsx_to_blocks.py"
    exit 1
  }
fi

echo "== 4/6 가상환경 =="
[[ -x "$APP_DIR/.venv/bin/python" ]] || $PY -m venv "$APP_DIR/.venv"
# 콘솔을 함께 깔 때는 **한 번의 pip 호출로** 넘긴다.
# 따로 부르면 pip 이 앞서 깐 것을 고려하지 못해, 겉으로는 성공하고
# 실제로는 버전이 어긋난 상태가 남는다(typing-inspection 이 그랬다).
REQ_FILES=(-r "$APP_DIR/requirements.txt")
# ---------------------------------------------------------------------------
# 콘솔 바인딩 안전장치 (B-35)
# ---------------------------------------------------------------------------
#
# ## 왜 있나
# `tybot-console.service` 는 루프백에만 바인딩한다. 밖으로 나가는 문은 nginx 다.
# 그런데 nginx 설정 배치는 **수동 단계**이고, 배포는 자동이다.
#
# 2026-09-22 에 그래서 사고가 났다. 배포 버튼 한 번에 unit 이 갱신·재시작되면서
# **문을 닫는 쪽만 적용되고 새 문을 여는 쪽은 적용되지 않았다.** 콘솔에 아무도
# 접속할 수 없게 됐고, 화면에는 「API 서버가 응답하지 않습니다」 만 남았다.
# 복구하려면 SSH 가 필요한데, 콘솔을 쓰는 사람이 항상 SSH 를 쓸 수 있는 것은 아니다.
#
# 「실패한 배포가 현재 서비스를 중지해서는 안 된다」(오너 계획 §9).
#
# ## 무엇을 하나
# nginx 가 콘솔을 실제로 받고 있는지 본다.
#   - 받고 있으면  → drop-in 을 지운다. unit 그대로 루프백. 이게 목표 상태다
#   - 아니면      → drop-in 으로 예전 바인딩을 유지하고 **크게 알린다**
#
# 조용히 평문으로 되돌리지 않는다. 조용하면 임시 상태가 영구 상태가 된다 —
# B-35 가 3주 걸린 이유가 그것이다.
# nginx 가 **이 포트로** 넘기고 있나. 파일 이름이 아니라 내용으로 본다.
#
# 전에는 `/etc/nginx/conf.d/tybot-console.conf` 하나만 봤다. 실제 파일이
# `tybot-console-next.conf` 였고, 그래서 nginx 가 콘솔을 받고 있는데도
# 「안 받는다」 로 판정해 평문 바인딩을 계속 유지했다(2026-10-12).
#
# 이름은 사람이 정하고 또 바뀐다. 판정은 **그 포트로 넘기는 설정이 있는가** 다.
nginx_proxies_port() {
  local port="$1"
  command -v nginx >/dev/null 2>&1 || return 1
  systemctl is-active --quiet nginx 2>/dev/null || return 1
  nginx -t >/dev/null 2>&1 || return 1
  grep -rlE "proxy_pass[[:space:]]+https?://(127\.0\.0\.1|localhost):${port}\b" \
    /etc/nginx/conf.d /etc/nginx/nginx.conf 2>/dev/null | grep -q .
}

# 한 서비스의 바인딩 안전장치.
#   $1 unit 이름   $2 uvicorn 앱 경로   $3 포트   $4 사람이 부르는 이름
console_bind_guard_for() {
  local unit="$1" app="$2" port="$3" label="$4"
  local dropin_dir="/etc/systemd/system/$unit.service.d"
  local dropin="$dropin_dir/bind-until-tls.conf"

  # 설치되지 않은 unit 은 건드리지 않는다. PF 콘솔은 나중에 붙는다.
  [[ -f "/etc/systemd/system/$unit.service" ]] || return 0

  if nginx_proxies_port "$port"; then
    if [[ -f "$dropin" ]]; then
      rm -f "$dropin"
      rmdir "$dropin_dir" 2>/dev/null || true
      systemctl daemon-reload
      systemctl is-active --quiet "$unit" && systemctl restart "$unit" || true
      echo "  → nginx 가 127.0.0.1:$port 로 넘깁니다. $label 을 루프백 바인딩으로 전환했습니다 (B-35)"
    fi
    return 0
  fi

  install -d -m 0755 "$dropin_dir"
  cat > "$dropin" <<DROPIN
# 자동 생성 — deploy/install.sh 의 console_bind_guard
#
# nginx 가 아직 127.0.0.1:$port 로 넘기지 않아 **예전 바인딩을 유지**합니다.
# 이 파일이 없어야 정상(루프백)입니다.
#
# 이 상태는 평문 HTTP 입니다. 로그인 비밀번호와 세션 쿠키가 사내망을 그대로
# 지나갑니다(BACKLOG B-35). 방화벽에서 출발지를 좁혀 두세요.
#
# 아래를 끝내면 다음 배포에서 이 파일이 자동으로 사라집니다.
#   sudo /opt/tybot/deploy/setup-nginx-tls.sh
[Service]
ExecStart=
ExecStart=/opt/tybot/.venv/bin/uvicorn $app \\
    --host 0.0.0.0 --port $port --app-dir /opt/tybot/src \\
    --proxy-headers --forwarded-allow-ips=127.0.0.1
DROPIN
  systemctl daemon-reload
  systemctl is-active --quiet "$unit" && systemctl restart "$unit" || true
  echo "  ⚠ nginx 가 127.0.0.1:$port 로 넘기지 않아 평문 바인딩(0.0.0.0:$port)을 유지합니다." >&2
  echo "    nginx 설정에서 proxy_pass 가 그 포트를 가리키는지 확인하세요." >&2
  echo "    B-35 가 끝나지 않은 상태입니다 — 비밀번호와 세션 쿠키가 평문으로 흐릅니다." >&2
  echo "    방화벽에서 $port 출발지를 필요한 대역으로 좁히세요. 끝내는 방법: $dropin" >&2
}

# systemd 밖에서 도는 콘솔을 **센다.**
#
# `systemctl restart` 는 자기가 만든 프로세스만 내린다. 손으로 띄운 것은 남고,
# nginx 가 그쪽을 가리키고 있으면 **배포가 영원히 안 닿는다.**
#
# 2026-10-12 에 그랬다. 10월 7일에 손으로 띄운 uvicorn 이 8789 에 떠 있었고
# nginx 가 그쪽으로 넘겼다. 배포는 매번 성공으로 끝났고 파일도 새것이었는데,
# 사람이 보는 화면은 5일 된 코드였다. **아무 오류도 안 났다.**
warn_about_consoles_outside_systemd() {
  command -v pgrep >/dev/null 2>&1 || return 0
  local main stray pid
  main=$(systemctl show tybot-console -p MainPID --value 2>/dev/null || echo 0)
  stray=""
  for pid in $(pgrep -f "uvicorn .*tybot\.console\.app" 2>/dev/null); do
    [[ "$pid" == "$main" ]] && continue
    stray+=" $pid"
  done
  [[ -n "$stray" ]] || return 0
  echo "  ⚠ systemd 밖에서 도는 콘솔이 있습니다:$stray" >&2
  echo "    배포는 systemd 가 만든 프로세스만 내립니다. nginx 가 저쪽을 가리키면" >&2
  echo "    이 배포는 화면에 **닿지 않습니다** — 그리고 오류가 나지 않습니다." >&2
  for pid in $stray; do
    ps -o pid,lstart,cmd -p "$pid" --no-headers 2>/dev/null | sed 's/^/      /' >&2
  done
}

# 이미 다른 프로세스가 그 포트를 쥐고 있나. 쥐고 있으면 유닛이 못 뜬다.
port_is_taken_by_another() {
  local port="$1" unit="$2" main owner
  command -v ss >/dev/null 2>&1 || return 1
  main=$(systemctl show "$unit" -p MainPID --value 2>/dev/null || echo 0)
  owner=$(ss -lptnH "sport = :$port" 2>/dev/null | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2)
  [[ -n "$owner" && "$owner" != "$main" ]]
}

console_bind_guard() {
  warn_about_consoles_outside_systemd
  console_bind_guard_for tybot-console tybot.console.app:app 8787 "TYBot 콘솔"
  # PF 콘솔은 설치돼 있을 때만. 없으면 조용히 넘어간다.
  #
  # **2026-10-12 기준 PF 콘솔은 운영하지 않는다**(오너 확인). 유닛이 없으므로
  # 아래는 돌지 않는다. 지우지 않고 두는 이유는 포트 때문이다 —
  # 8788 은 그날 nginx 가 가져갔다(TYBot 콘솔 프록시). 나중에 누가 PF 콘솔을
  # 되살리면 **둘 중 하나가 조용히 못 뜬다.** 그때 알리려고 남긴다.
  if [[ -f /etc/systemd/system/pf-hermes-console.service ]] \
     && port_is_taken_by_another 8788 pf-hermes-console; then
    echo "  ⚠ PF 콘솔 포트 8788 을 이미 쓰고 있는 프로세스가 있습니다." >&2
    echo "    PF 콘솔 포트를 바꾸거나 그 프로세스를 먼저 정리하세요." >&2
  else
    console_bind_guard_for pf-hermes-console tybot_pf.app:app 8788 "PF 콘솔"
  fi
}

if [[ "${WITH_CONSOLE:-0}" == "1" ]]; then
  REQ_FILES+=(-r "$APP_DIR/deploy/requirements-console.txt")
fi

if [[ "${OFFLINE:-0}" == "1" ]]; then
  "$APP_DIR/.venv/bin/pip" install --no-index --find-links "$APP_DIR/wheels" \
    "${REQ_FILES[@]}"
else
  "$APP_DIR/.venv/bin/pip" install --upgrade pip -q
  "$APP_DIR/.venv/bin/pip" install "${REQ_FILES[@]}" -q
fi
"$APP_DIR/.venv/bin/pip" install -e "$APP_DIR" --no-deps -q

# 관리 콘솔은 선택 설치다. `-e . --no-deps` 는 extras 를 건너뛰므로 따로 깐다.
# 이걸 빼먹으면 콘솔이 ModuleNotFoundError 로 기동하지 않고, 배포 테스트도 실패한다.
if [[ "${WITH_CONSOLE:-0}" == "1" ]]; then

  # --- 콘솔 화면 빌드 ---
  # 콘솔이 설치된 서버에서 빌드 실패를 무시하면 이전 dist 가 그대로 남는데도
  # `.deployed-commit` 은 최신으로 기록된다. 그러면 배포 화면은 성공이라고 말하면서
  # 실제 화면은 과거 버전인 상태가 지속된다. 실패를 배포 실패로 올려 다음 실행이
  # 다시 시도하게 하고, deploy-last.log 에 npm/Node 오류를 남긴다.
  build_console() {
    # Vite 7 은 Node 20.19+ 를 요구한다. 낮으면 알 수 없는 오류로 죽는다.
    if node_too_old; then
      echo "  ! Node $(node -v 2>/dev/null || echo 없음) 로는 빌드할 수 없습니다(20.19+ 필요)"
      return 1
    fi
    # **둘을 같이 빌드한다**(`build:all`). TYBot 콘솔(`dist/`)과 PF 콘솔(`dist-pf/`)은
    # 같은 소스에서 나오지만 산출물이 따로다. `build` 만 돌리면 `/pf/` 가 화면 없이
    # API 만 뜨고, 브라우저에는 빈 404 가 보인다 — 「PF 콘솔이 고장났나」 로 읽힌다.
    ( cd "$APP_DIR/console-web" && npm ci --no-audit --no-fund && npm run build:all ) || return 1
    [[ -f "$APP_DIR/console-web/dist/index.html" ]] || return 1
    [[ -f "$APP_DIR/console-web/dist-pf/index.html" ]] || return 1
  }

  # 화면 소스(console-web)는 별도 저장소(choisy5570-bot/console-web)로 분리됐다.
  # 화면 배포는 그 저장소의 deploy/deploy-console.sh 가 따로 한다(봇 배포와 분리).
  # 이 저장소에 console-web 이 없으면 빌드하지 않는다 — 없다고 봇 배포를 실패시키면
  # 화면 사정 때문에 봇이 못 나간다. 콘솔이 어느 화면을 서빙할지는 tybot.env 의
  # CONSOLE_DIST 가 정한다.
  if [[ ! -f "$SRC_DIR/console-web/package.json" ]]; then
    echo "  화면 빌드 건너뜀 — 화면은 console-web 저장소에서 따로 배포합니다"
    echo "    현재 CONSOLE_DIST: $(grep -E '^CONSOLE_DIST=' "$CONF_DIR/tybot.env" 2>/dev/null | cut -d= -f2- || echo '(없음)')"
  elif [[ "${OFFLINE:-0}" == "1" ]]; then
    echo "  화면 빌드 건너뜀(OFFLINE=1) — dist 를 직접 올려 두세요"
  else
    echo "  콘솔 화면 빌드"
    if build_console; then
      echo "  화면 빌드 완료: $APP_DIR/console-web/dist · dist-pf"
    else
      echo "  ! 콘솔 화면 빌드 실패 — 이전 화면으로 성공 처리하지 않습니다."
      exit 1
    fi
  fi
fi

echo "== 5/6 권한 (코드는 봇이 수정 불가) =="
# 여기서부터 소유권·권한을 직접 설정한다. 그럴 수 없는 환경이면(읽기전용 마운트,
# NFS root_squash, SELinux) 아래 find 가 수천 줄 오류를 쏟고서야 멈춘다.
# 한 번 재보고 무엇이 막는지 말한다.
if ! chmod u+rwx "$APP_DIR" 2>/dev/null; then
  echo "  ! $APP_DIR 의 권한을 바꿀 수 없습니다 (실행자: $(id -un))"
  echo "    확인:  mount | grep ' /opt '   # 읽기전용·NFS 인지"
  echo "           getenforce                 # SELinux 가 막는지"
  echo "           lsattr -d $APP_DIR         # 불변 속성(i)이 붙었는지"
  exit 1
fi
# node_modules 는 건너뛴다 — 파일이 수만 개라 매 배포마다 수십 초가 든다. Hermes 것은
# 서버에서 `npm ci` 로 설치한 런타임 의존성이라 소스 체크아웃에 없다고 지우면 안 된다.
# `.bin` 에는 심볼릭 링크도 있으므로 chown 은 링크 대상을 역참조하지 않는다.
find "$APP_DIR" \
  \( -path "$APP_DIR/console-web/node_modules" \
     -o -path "$APP_DIR/subbots/hermes/node_modules" \) -prune \
  -o -print0 | xargs -0 -r chown -h root:tybot
# `g+rX` 로 **읽기를 명시적으로 준다.** 예전에는 `g-w,o-rwx` 만 있었는데 그건 비트를
# 빼기만 한다. 배포가 umask 077 로 돌면 파일이 600 으로 만들어지고, 그 뒤 이 줄을
# 지나도 그대로 600 이라 봇이 자기 코드를 못 읽는다. 오류는 기동할 때야 난다.
find "$APP_DIR" \
  \( -path "$APP_DIR/console-web/node_modules" \
     -o -path "$APP_DIR/subbots/hermes/node_modules" \) -prune \
  -o -print0 | xargs -0 -r chmod g+rX,g-w,o-rwx
# RPC worker는 tybot 그룹에 들어가지 않는다. 그 그룹을 주면 코드뿐 아니라 TYBot의
# 운영 자료 권한까지 따라오기 때문이다. Hermes 코드만 공유 RPC 그룹으로 다시 묶는다.
# 상위 두 디렉터리는 목록 읽기 없이 알려진 Hermes 경로만 통과하도록 `--x`만 준다.
if ! command -v setfacl >/dev/null 2>&1; then
  echo "  ! Hermes RPC 경로 격리에 필요한 setfacl 명령이 없습니다." >&2
  exit 1
fi
setfacl -m g:tybot-specialist-rpc:--x "$APP_DIR" "$APP_DIR/subbots"
find "$APP_DIR/subbots/hermes" \
  \( -path "$APP_DIR/subbots/hermes/node_modules" \) -prune \
  -o -print0 | xargs -0 -r chgrp -h tybot-specialist-rpc
find "$APP_DIR/subbots/hermes" \
  \( -path "$APP_DIR/subbots/hermes/node_modules" \) -prune \
  -o \( -type d -o -type f \) -print0 | xargs -0 -r chmod g+rX,g-w,o-rwx
chmod -R u+w "$APP_DIR/.venv"

# 봇 계정이 실제로 읽을 수 있는지 확인한다. 여기서 막히면 서비스가 기동에 실패하는데,
# 그때는 원인이 권한인지 코드인지 로그만 보고는 알기 어렵다.
if ! sudo -u tybot test -r "$APP_DIR/src/tybot/slack/pilot.py"; then
  echo "  ! 봇 계정이 코드를 읽지 못합니다: $APP_DIR/src/tybot/slack/pilot.py"
  echo "    권한을 확인하세요:  ls -l $APP_DIR/src/tybot/slack/pilot.py"
  exit 1
fi

echo "== 6/6 설정 파일·서비스 =="
if [[ ! -f "$CONF_DIR/tybot.env" ]]; then
  install -m 0640 -o root -g tybot "$APP_DIR/.env.example" "$CONF_DIR/tybot.env"
  sed -i 's|^ARCHIVE_DIR=.*|ARCHIVE_DIR=/var/lib/tybot/archive|' "$CONF_DIR/tybot.env"
  sed -i 's|^QA_LOG_DIR=.*|QA_LOG_DIR=/var/lib/tybot/qa-log|' "$CONF_DIR/tybot.env"
  sed -i 's|^REPORTS_DIR=.*|REPORTS_DIR=/var/lib/tybot/reports|' "$CONF_DIR/tybot.env"
  echo "  → $CONF_DIR/tybot.env 생성됨. 토큰·키를 직접 입력하세요(REPLACE_ME)."
else
  echo "  → $CONF_DIR/tybot.env 이미 존재 — 시크릿은 건드리지 않음."
  # 경로 키만 보강한다. 값이 이미 있으면 절대 덮지 않고, 없거나 비었을 때만 추가한다.
  # 이 키가 빠지면 봇이 코드 경로(읽기 전용)에 쓰려 해서 기동 자체가 막힌다.
  for kv in ARCHIVE_DIR=/var/lib/tybot/archive QA_LOG_DIR=/var/lib/tybot/qa-log REPORTS_DIR=/var/lib/tybot/reports STATE_DIR=/var/lib/tybot; do
    k="${kv%%=*}"
    if grep -qE "^${k}=.+" "$CONF_DIR/tybot.env"; then
      continue
    fi
    sed -i -E "/^${k}=\s*$/d" "$CONF_DIR/tybot.env"   # 빈 값 줄 제거 후 추가
    echo "$kv" >> "$CONF_DIR/tybot.env"
    echo "  → 누락된 $k 를 추가했습니다: $kv"
  done
fi
# 콘솔이 화면 파일을 어디서 읽는지. 없으면 API 만 열리고 브라우저에는 404 가 뜬다.
if [[ "${WITH_CONSOLE:-0}" == "1" ]] && ! grep -qE "^CONSOLE_DIST=.+" "$CONF_DIR/tybot.env"; then
  sed -i -E "/^CONSOLE_DIST=[[:space:]]*$/d" "$CONF_DIR/tybot.env"
  echo "CONSOLE_DIST=$APP_DIR/console-web/dist" >> "$CONF_DIR/tybot.env"
  echo "  → CONSOLE_DIST 를 추가했습니다: $APP_DIR/console-web/dist"
fi

# 콘솔 세션 서명 키. 없으면 콘솔이 뜰 때마다 임시 키를 새로 만들어, **재시작할 때마다
# 모두 로그아웃된다**(배포 한 번 = 전원 재로그인). 콘솔 배포를 따로 하게 되면서 재시작이
# 잦아져 고정한다. 값은 서버에서 만들고 저장소에는 두지 않는다(원칙 6).
#
# **이미 있으면 절대 덮지 않는다.** 바꾸면 그 순간 전원이 한 번 로그아웃된다.
if [[ "${WITH_CONSOLE:-0}" == "1" ]] && ! grep -qE "^CONSOLE_SECRET=.{32,}" "$CONF_DIR/tybot.env"; then
  if grep -qE "^CONSOLE_SECRET=.+" "$CONF_DIR/tybot.env"; then
    echo "  ⚠ CONSOLE_SECRET 이 32자보다 짧습니다. 그대로 둡니다 — 바꾸려면 직접 고치세요." >&2
  else
    sed -i -E "/^CONSOLE_SECRET=[[:space:]]*$/d" "$CONF_DIR/tybot.env"
    printf 'CONSOLE_SECRET=%s\n' "$("$APP_DIR/.venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(48))')" \
      >> "$CONF_DIR/tybot.env"
    echo "  → CONSOLE_SECRET 을 만들었습니다. 이번 재시작 뒤로는 콘솔을 재시작해도 로그인이 유지됩니다."
  fi
fi

# 워크스페이스 Slack 토큰 암호화 키. 콘솔의 워크스페이스 관리가 이것 없이는
# 아무것도 저장하지 못한다("WORKSPACE_SECRET_KEY 또는 ...가 필요합니다").
# 문서에만 있던 수동 절차라 실제로 빠져 있었다.
#
# **이미 있으면 절대 덮지 않는다.** 키가 바뀌면 저장된 토큰을 영영 못 푼다.
WS_KEY_FILE="$CONF_DIR/workspace-secret.key"
if [[ "${WITH_CONSOLE:-0}" == "1" && ! -f "$WS_KEY_FILE" ]]; then
  "$APP_DIR/.venv/bin/python" \
    -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" \
    | install -o tybot -g tybot -m 0400 /dev/stdin "$WS_KEY_FILE"
  echo "  → 워크스페이스 암호화 키 생성: $WS_KEY_FILE (백업 대상입니다)"
fi
# B-81 Vision provider 자격 **전용** 키. 워크스페이스 키와 나눈다 — Vision worker 가 Slack
# 토큰 암호문을 풀 수 있는 키를 들고 돌지 않게(2026-11-12 보안 리뷰). 역시 덮지 않는다.
VISION_KEY_FILE="$CONF_DIR/vision-provider-secret.key"
if [[ ! -f "$VISION_KEY_FILE" ]]; then
  "$APP_DIR/.venv/bin/python" \
    -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" \
    | install -o tybot -g tybot -m 0400 /dev/stdin "$VISION_KEY_FILE"
  echo "  → Vision provider 자격 키 생성: $VISION_KEY_FILE (백업 대상입니다)"
fi
if [[ "${WITH_CONSOLE:-0}" == "1" ]] \
   && ! grep -qE "^WORKSPACE_SECRET_KEY(_FILE)?=.+" "$CONF_DIR/tybot.env"; then
  sed -i -E "/^WORKSPACE_SECRET_KEY_FILE=[[:space:]]*$/d" "$CONF_DIR/tybot.env"
  echo "WORKSPACE_SECRET_KEY_FILE=$WS_KEY_FILE" >> "$CONF_DIR/tybot.env"
  echo "  → WORKSPACE_SECRET_KEY_FILE 을 추가했습니다: $WS_KEY_FILE"
fi

install -m 0644 "$APP_DIR/deploy/tybot.service" /etc/systemd/system/tybot.service
# 타이머는 파일만 배치한다. enable은 운영자가 직접 하거나 관리자 콘솔의 배치 관리에서 결정한다.
#
# 다만 **꺼져 있다는 사실을 아무도 모르는 것**이 실제 문제였다. 타이머가 안 켜져 있으면
# 일정 동기화·DM 알림·백필이 통째로 돌지 않는데, 오류가 나지 않으니 몇 주가 지나도
# 모른다. 그래서 설치 끝에 어떤 것이 꺼져 있는지 이름을 대고 알린다.
install -d -o tybot -g tybot -m 0700 "$DATA_DIR/file-audit"
TIMERS=(tybot-update tybot-collect tybot-tidy tybot-index tybot-schedule-sync tybot-schedule-reconcile tybot-schedule-dm tybot-convert-retry tybot-convert-nightly tybot-convert-alert tybot-account-sync tybot-file-audit tybot-embedding-index tybot-channel-digest tybot-org-report tybot-org-sync tybot-required-apps)
# 퇴역한 타이머(B-105 독립 런타임). 파일은 깔되 켜지 않고, 켜져 있으면 아래에서 끈다.
RETIRED_TIMERS=(tybot-bot-executor tybot-review-dm)
for u in "${TIMERS[@]}"; do
  install -m 0644 "$APP_DIR/deploy/$u.service" "/etc/systemd/system/$u.service"
  install -m 0644 "$APP_DIR/deploy/$u.timer"   "/etc/systemd/system/$u.timer"
done
# Hermes instances are deliberately not enabled here. Each instance needs its
# own OS account, workspace ACL, domain profile, state and secrets first.
install -m 0644 "$APP_DIR/deploy/hermes-archiver@.service" /etc/systemd/system/hermes-archiver@.service
install -m 0644 "$APP_DIR/deploy/hermes-privacy-manifest@.service" /etc/systemd/system/hermes-privacy-manifest@.service
install -m 0644 "$APP_DIR/deploy/hermes-privacy-manifest@.timer" /etc/systemd/system/hermes-privacy-manifest@.timer
# B-81 is installed disabled. Enabling an instance requires a dedicated DB
# credential, an approved workspace policy, catalog verification and approvals.
install -d -o tybot -g tybot -m 0700 "$DATA_DIR/image-description"
# B-94: the worker writes completion notices here and the Archiver drains them.
# Both units list it in ReadWritePaths; systemd refuses to start (226/NAMESPACE)
# when a listed directory is missing.
install -d -o tybot -g tybot -m 0700 "$DATA_DIR/image-description-notify"
install -m 0644 "$APP_DIR/deploy/tybot-image-description@.service" /etc/systemd/system/tybot-image-description@.service
install -m 0644 "$APP_DIR/deploy/tybot-image-description@.timer" /etc/systemd/system/tybot-image-description@.timer
# B-99: the Archiver unit was never refreshed by this installer, so a code update
# ran under an old unit whose ReadWritePaths lacked the notice outbox (2026-11-20).
# Installed, not enabled: running instances pick it up on their next restart.
# B-99 stage 2: the unit is now tybot-archiver@ (Conflicts= with the old name).
# The old tybot-archiving-shadow@ file is left in place for the operator to stop and
# remove after switching each workspace; check_unit_drift.py reports it as retired.
install -d -o tybot -g tybot -m 0700 "$DATA_DIR/archiver"
install -m 0644 "$APP_DIR/deploy/tybot-archiver@.service" /etc/systemd/system/tybot-archiver@.service
install -d -m 0755 /usr/local/libexec
install -o root -g root -m 0755 "$APP_DIR/deploy/hermes-archiver-run" /usr/local/libexec/hermes-archiver-run
install -o root -g root -m 0644 "$APP_DIR/deploy/hermes-bot-locks.conf" /etc/tmpfiles.d/hermes-bot-locks.conf
# B-106 P0-1(2026-12-10): Hermes 요약 런타임 폐지. 공통 설치는 Hermes RPC unit
# (hermes-rpc@·hermes-rpc-shared)을 더 깔지 않는다 — 요약은 TYBot 이 직접 한다.
# 돌고 있으면 아래 retire_hermes_summary_runtime 이 멈추고 끈다. 파일·helper
# (subbots/hermes/deploy/install-rpc*.sh)는 롤백용으로 저장소에 남는다 — 다시 켜려면
# 오너 결정과 BACKLOG 번호가 필요하다(tests/test_shared_runtime_contract.py).
if [[ "${WITH_CONSOLE:-0}" == "1" ]]; then
  visudo -cf "$APP_DIR/deploy/tybot-console-logs.sudoers" >/dev/null
  visudo -cf "$APP_DIR/deploy/tybot-console-timers.sudoers" >/dev/null
  install -m 0644 "$APP_DIR/deploy/tybot-console.service" /etc/systemd/system/tybot-console.service
  console_bind_guard
  install -d -m 0755 /usr/local/libexec
  install -m 0755 "$APP_DIR/deploy/tybot-console-logs" /usr/local/libexec/tybot-console-logs
  install -m 0755 "$APP_DIR/deploy/tybot-console-timers" /usr/local/libexec/tybot-console-timers
  install -m 0440 "$APP_DIR/deploy/tybot-console-logs.sudoers" /etc/sudoers.d/tybot-console-logs
  install -m 0440 "$APP_DIR/deploy/tybot-console-timers.sudoers" /etc/sudoers.d/tybot-console-timers
fi
install -m 0644 "$APP_DIR/deploy/tybot-deploy.service" /etc/systemd/system/tybot-deploy.service
install -m 0644 "$APP_DIR/deploy/tybot-deploy.path"    /etc/systemd/system/tybot-deploy.path

# 전문 봇 격리 런타임(2단계). **템플릿과 helper 는 root 소유로 배치한다** —
# 콘솔이 쓸 수 있는 곳에 있으면 helper 자체를 바꿔치기할 수 있고, 그러면
# 「허용 목록에 있는 동작만」 이라는 전제가 사라진다.
#
# unit 을 깔아 두는 것과 전문 봇을 켜는 것은 다른 일이다. 여기서는 파일만
# 놓고, 활성화는 콘솔 승인 → 배포 helper 가 한다.
install -m 0644 "$APP_DIR/deploy/tybot-specialist@.service"     /etc/systemd/system/tybot-specialist@.service
install -m 0644 "$APP_DIR/deploy/tybot-specialists.target"     /etc/systemd/system/tybot-specialists.target
install -o root -g root -m 0755 "$APP_DIR/deploy/tybot-specialist-run"     /usr/local/libexec/tybot-specialist-run
install -o root -g root -m 0755 "$APP_DIR/deploy/tybot-specialist-build"     /usr/local/libexec/tybot-specialist-build
install -o root -g root -m 0755 "$APP_DIR/deploy/tybot-specialist-deploy"     /usr/local/libexec/tybot-specialist-deploy
# 봇 등록 3단계 실행기. 타이머(tybot-bot-executor)는 위 TIMERS 목록으로 깔리고, 켜는 것은
# 사람이 한다(꺼져 있으면 아래 안내에 나온다). spool 은 tybot 만 쓴다 — root 쪽은 그 내용을
# 신뢰하지 않는 입력으로 다시 검사한다.
for u in "${RETIRED_TIMERS[@]}"; do
  install -m 0644 "$APP_DIR/deploy/$u.service" "/etc/systemd/system/$u.service"
  install -m 0644 "$APP_DIR/deploy/$u.timer"   "/etc/systemd/system/$u.timer"
done
install -o root -g root -m 0755 "$APP_DIR/deploy/tybot-bot-executor"     /usr/local/libexec/tybot-bot-executor
install -o tybot -g tybot -d -m 0700 "$DATA_DIR/bot-executor"
install -o root -g root -d -m 0700 /var/lib/tybot-subbots/build
# 시크릿과 컨테이너 상태. 소유자만 읽는다.
install -o root -g root -d -m 0700 /var/lib/tybot/specialist-secrets
install -o root -g root -d -m 0750 /var/lib/tybot-subbots
# 검역은 **실행 금지**로 마운트하는 것이 전제다. 마운트 옵션은 운영이 정하고,
# 여기서는 최소한 실행 비트가 붙지 않도록 권한만 잠근다.
install -o tybot -g tybot -d -m 0700 "$DATA_DIR/subbot-quarantine"

systemctl daemon-reload

# B-105(2026-12-08 오너 결정): 봇별 독립 런타임은 쓰지 않고, 운영 중인 것도 종료한다.
# 실행기 타이머와 격리 컨테이너 인스턴스를 멈추고 끈다. 파일은 롤백용으로 남긴다 —
# 다시 켜려면 오너 결정과 BACKLOG 번호가 필요하다(tests/test_shared_runtime_contract.py).
# 라우팅은 코드가 먼저 닫았다(specialist_router 가 execution_mode=http 를 고르지 않는다).
retire_independent_runtime() {
  local unit u
  for u in "${RETIRED_TIMERS[@]}"; do
    if systemctl is-enabled --quiet "$u.timer" 2>/dev/null        || systemctl is-active --quiet "$u.timer" 2>/dev/null; then
      systemctl disable --now "$u.timer" || true
      echo "퇴역: $u.timer 를 껐습니다(B-105 독립 런타임 · B-107 사람 요약 검토)."
    fi
  done
  while read -r unit _; do
    [[ "$unit" == tybot-specialist@*.service ]] || continue
    systemctl disable --now "$unit" || true
    echo "B-105: $unit 를 멈췄습니다(독립 런타임 퇴역)."
  done < <(systemctl list-units --all --plain --no-legend 'tybot-specialist@*.service' 2>/dev/null)
  if systemctl is-enabled --quiet tybot-specialists.target 2>/dev/null      || systemctl is-active --quiet tybot-specialists.target 2>/dev/null; then
    systemctl disable --now tybot-specialists.target || true
  fi
}
retire_independent_runtime

# B-106 P0-1(2026-12-10): Hermes 요약 런타임 폐지. 요약은 TYBot 이 직접 한다
# (bot profile summary_engine=internal). 돌고 있는 Hermes RPC worker·독립 Hermes 봇·
# Hermes 자료 동기화 타이머를 멈추고 끈다. 멱등이고, unit 이 없거나 이미 꺼져 있으면
# 아무것도 하지 않는다. PF 직접 Hermes(hermes-archiver@·hermes-privacy-manifest@·
# pf-hermes-console)는 범위 밖이라 건드리지 않는다.
RETIRED_HERMES_UNITS=(hermes-rpc-shared.service hermes.service hermes-archive-pull.timer hermes-archive-pull.service)
retire_hermes_summary_runtime() {
  local unit link
  local -a instances=()
  for unit in "${RETIRED_HERMES_UNITS[@]}"; do
    if systemctl is-enabled --quiet "$unit" 2>/dev/null        || systemctl is-active --quiet "$unit" 2>/dev/null; then
      systemctl disable --now "$unit" || true
      echo "B-106: $unit 를 멈추고 껐습니다(Hermes 요약 런타임 폐지)."
    fi
  done
  # 템플릿 인스턴스는 이름을 모른다. 떠 있는 것과 enable 링크가 걸린 것을 모두 모은다.
  while read -r unit _; do
    [[ "$unit" == hermes-rpc@?*.service ]] && instances+=("$unit")
  done < <(systemctl list-units --all --plain --no-legend 'hermes-rpc@*.service' 2>/dev/null || true)
  for link in "${SYSTEMD_UNIT_DIR:-/etc/systemd/system}"/*.wants/hermes-rpc@?*.service; do
    [[ -e "$link" || -L "$link" ]] || continue
    instances+=("$(basename "$link")")
  done
  if ((${#instances[@]})); then
    while read -r unit; do
      [[ -n "$unit" ]] || continue
      systemctl disable --now "$unit" || true
      echo "B-106: $unit 를 멈추고 껐습니다(Hermes 요약 런타임 폐지)."
    done < <(printf '%s
' "${instances[@]}" | sort -u)
  fi
}
retire_hermes_summary_runtime

# 콘솔의 배포 버튼은 root 권한을 받지 않고 요청 파일만 만든다. 이 path 유닛은 파일
# 존재만 감시하며, 실제 배포는 고정된 deploy-runner.sh -> update.sh 경로로 실행한다.
if [[ "${WITH_CONSOLE:-0}" == "1" ]]; then
  systemctl enable --now tybot-deploy.path
fi

if [[ "${TYBOT_INSTALL_HINTS:-1}" != "1" ]]; then
  echo "설치 파일 갱신 완료"
  exit 0
fi

# 꺼진 타이머를 이름과 함께 알린다. 목록만 보여주면 사람이 대조해야 하고, 대조는 안 한다.
OFF=()
for u in "${TIMERS[@]}"; do
  systemctl is-enabled --quiet "$u.timer" 2>/dev/null || OFF+=("$u.timer")
done
if ((${#OFF[@]})); then
cat <<EOF

! 꺼져 있는 타이머 ${#OFF[@]}개 — 이 작업들은 지금 전혀 돌지 않습니다:
$(printf '    %s
' "${OFF[@]}")
  켜기:  sudo systemctl enable --now ${OFF[*]}
EOF
fi

cat <<EOF

설치 완료. 다음 순서로 진행하세요:
  1) sudo vi $CONF_DIR/tybot.env          # SLACK_BOT_TOKEN / SLACK_APP_TOKEN / ANTHROPIC_API_KEY
  2) sudo -u tybot $APP_DIR/.venv/bin/python $APP_DIR/scripts/check_env.py
  3) 로컬 PC 봇을 먼저 끄고:  sudo systemctl enable --now tybot
  4) journalctl -u tybot -f
EOF

if [[ "${WITH_CONSOLE:-0}" == "1" ]]; then
cat <<EOF
관리 콘솔:
  5) PostgreSQL 스키마를 적용하고 DB 계정을 만드세요:
       $APP_DIR/.venv/bin/python -m tybot.console.auth init-schema
       $APP_DIR/.venv/bin/python -m tybot.console.auth set-password <회사이메일> --role admin
  6) sudo systemctl enable --now tybot-console
  7) 8787 포트는 사내망/VPN 출발지에만 허용하세요.
EOF
fi

# 미뤄 둔 실패. **배포는 끝났고 서비스는 돌지만, 이 스크립트는 실패로 끝난다.**
# 0 으로 끝내면 호출한 쪽(update.sh·콘솔 배포)이 성공으로 보고하고, 그러면 아무도
# 안 고친다.
if ((${#DEFERRED_FAILURES[@]})); then
  echo
  echo "⚠ 배포는 끝났지만 아래가 준비되지 않았습니다 — 그 기능만 멈춥니다." >&2
  for item in "${DEFERRED_FAILURES[@]}"; do
    echo "   ✗ $item" >&2
  done
  echo >&2
  echo "   kordoc 이라면:" >&2
  echo "     npm prefix -g            # 전역 prefix 확인" >&2
  echo "     npm install -g kordoc@$KORDOC_VERSION" >&2
  echo "     ls -l \"\$(npm prefix -g)/bin/kordoc\"" >&2
  echo "   설치 없이 넘어가려면 INSTALL_DOCUMENT_CONVERTERS=0 으로 다시 실행하세요." >&2
  exit 4
fi
