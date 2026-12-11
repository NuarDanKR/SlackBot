#!/usr/bin/env bash
# B-106 P0-1: Hermes 요약 런타임(RPC worker·독립 Hermes 봇·자료 동기화)을 멈추고 끈다.
#
# **배포의 마지막 단계다. 혼자 부르지 않는다.** update.sh 가 다음을 다 확인한 뒤에만 부른다
# (tests/test_deploy_hermes_cutover.py 가 순서를 고정한다):
#   1. 새 코드 설치(install.sh) → 2. 스키마 적용(apply-schema.sh)
#   3. python -m tybot.bot_profile_store --migrate-internal --apply --require-internal
#      (tybot·vipbot 이 none/internal/migrated, 남은 migrate·오류 없음)
#   4. TYBot 재시작 → --verify-runtime 으로 재시작 뒤 load_ok·내부 요약 확인
#   5. 여기 — 그 뒤에만 Hermes RPC 를 끈다
# 이전·검증이 실패하면 update.sh 는 이 스크립트를 부르지 않는다 — Hermes RPC 는 살아 있고
# 옛 specialist profile 로도 요약이 된다. 배포는 실패로 끝난다.
#
# 2026-12-10 까지는 install.sh 안에서 불렸다. 그러면 profile 이전보다 **먼저** RPC 가 꺼져
# 이전이 실패한 서버의 요약이 멈췄다. 그래서 떼어 냈다.
#
# 멱등이다. unit 이 없거나 이미 꺼져 있으면 아무것도 하지 않는다.
# PF 직접 Hermes(hermes-archiver@·hermes-privacy-manifest@·pf-hermes-console)는 범위 밖이라
# 건드리지 않는다. unit 파일·helper 는 롤백용으로 저장소에 남는다(subbots/hermes/deploy/).
set -euo pipefail

if [[ "${TYBOT_HERMES_CUTOVER_VERIFIED:-0}" != "1" ]]; then
  echo "retire-hermes-summary: 내부 요약 이전·기동 검증 뒤에만 실행한다(update.sh 가 부른다)." >&2
  exit 2
fi

RETIRED_HERMES_UNITS=(hermes-rpc-shared.service hermes.service hermes-archive-pull.timer hermes-archive-pull.service)
retire_hermes_summary_runtime() {
  local unit link
  local -a instances=()
  for unit in "${RETIRED_HERMES_UNITS[@]}"; do
    if systemctl is-enabled --quiet "$unit" 2>/dev/null \
       || systemctl is-active --quiet "$unit" 2>/dev/null; then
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
    done < <(printf '%s\n' "${instances[@]}" | sort -u)
  fi
}
retire_hermes_summary_runtime
