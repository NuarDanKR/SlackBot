# VIPBot 팀별 요약을 못 받았을 때 대응 매뉴얼

*발송 일정*
• 주간 요약: 매주 월요일 07:30 · 지난주(월~일) 내용
• 일일 요약: 화~금 07:30 · 전날 내용
• 받는 사람: 콘솔에 등록된 VIPBot 사용자 전원 (Slack 계정이 연결된 사람만)

*자동으로 막는 것*
• 매일 새벽 요약 작업은 VIPBot 근거 채널을 먼저 만듭니다.
• 07:30 발송 직전에 빠진 채널이 있으면 그 채널만 다시 만듭니다.
• 발송 시각 + 3시간 30분(일일 11:00, 주간 월 11:00)까지 보고가 안 만들어졌거나 안 나갔으면 콘솔 관리자에게 TYBot DM 알림이 갑니다. 알림에는 사유 코드와 진단 명령만 들어 있습니다.
• 단, *보고 타이머가 꺼졌거나 서버가 내려가 있으면 알림도 오지 않습니다.* 아래 1단계부터 확인하세요.

---

## 0. 먼저 구분하기

• 받는 분 *한두 명만* 못 받았다 → 6단계 (개인 문제: 권한·Slack 연결)
• *아무도* 못 받았다 → 1단계부터 순서대로
• 관리자 알림 DM이 왔다 → 알림에 적힌 코드를 3단계 표에서 찾기

모든 명령은 서버에서 root로 실행합니다. `날짜`는 아래처럼 넣습니다.
• 일일 요약: 보고에 담긴 날 (화요일 보고라면 월요일 날짜)
• 주간 요약: 그 주의 아무 날 (예: 지난주 월요일)

---

## 1. 타이머가 켜져 있는가

```
systemctl is-enabled tybot-org-report.timer tybot-channel-digest.timer
systemctl list-timers tybot-org-report.timer tybot-channel-digest.timer --no-pager
```
• 둘 다 `enabled` 여야 합니다.
• `disabled` 이면 켭니다: `systemctl enable --now tybot-org-report.timer` (또는 `tybot-channel-digest.timer`)

## 2. 진단 한 번에 보기

```
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python /opt/tybot/scripts/diag_exec_teams.py --kind daily --date 날짜
```
• 주간이면 `--kind weekly`
• 정책 → 요약 준비 → 보고 생성 → 발송 상태를 단계별 숫자로 보여 줍니다.
• 끝 상태: 0 = 이상 없음, 3 = 문제 코드 있음, 2 = 설정 오류

최근 로그:
```
journalctl -u tybot-org-report --since today --no-pager | grep -E "보고 감시|VIP digest 보충|보고 회차"
```

## 3. 사유 코드별 조치

*① 요약(보고)이 만들어지지 않음 — 더 급함*
• `digest_pending` / `digest_incomplete` / `digest_missing_some` — 새벽 요약이 없거나 일부 채널이 빠짐 → 4단계(요약 다시 만들기) 후 5단계
• `no_items` — 근거 채널 전체에 그 기간 항목이 하나도 없음 → 4단계. 실제로 대화가 없던 날(휴일 등)이면 정상
• `no_source_channels` — VIPBot 근거 채널 목록을 못 읽음 → 콘솔 「봇 관리 › VIPBot 근거 채널」 확인, DB 연결 확인
• `vip_no_client` — VIPBot이 연결된 워크스페이스가 없음 → 콘솔 「봇 관리 › 워크스페이스 연결」에서 VIPBot 토큰 확인
• `no_recipient` — 받는 사람 0명 → 콘솔 VIPBot 사용자 등록·Slack 연결 확인
• `run_error` — 보고 작업이 오류로 멈춤 → `journalctl -u tybot-org-report --since today --no-pager | tail -50` 을 개발 담당에게 전달

*② 만들어졌지만 발송이 안 됨*
• `delivery_pending` — 아직 재시도 중 → 30분 뒤 다시 2단계
• `delivery_failed` / `delivery_empty` / `no_delivery` — 재시도 끝에 실패 → 5단계의 「콘솔 재전송」

## 4. 요약 다시 만들기 (비용 발생)

먼저 미리보기로 분량만 셉니다:
```
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python /opt/tybot/scripts/build_channel_digests.py --bot vipbot --since 날짜 --until 날짜
```
분량이 괜찮으면 실제로 만듭니다:
```
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python /opt/tybot/scripts/build_channel_digests.py --bot vipbot --since 날짜 --until 날짜 --apply --kind manual --actor 내이름
```
• 주간이면 `--weekly` 를 붙입니다. 주간은 *끝난 최근 주* 만 만들 수 있습니다.
• 하루 예산($5)을 다 썼으면 다음 날로 미뤄집니다. 급하면 개발 담당에게 연락하세요.

## 5. 보고 다시 만들고 보내기

```
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python -m tybot.org_report --kind daily --date 날짜 --bot vipbot
```
• 주간이면 `--kind weekly`
• ⚠️ *`--bot vipbot` 을 꼭 붙이세요.* 빼면 TYBot 조직장 보고가 전 조직장에게 나갑니다.
• 이미 받은 사람에게는 다시 가지 않습니다.

발송만 실패한 경우(콘솔 재전송):
• 콘솔 보고 목록에서 `view:exec_teams` 보고를 찾아 *재전송* → 5분 안에 다시 나갑니다.
  (화면이 없으면 관리자 API: `GET /api/org-reports` 로 id 확인 → `POST /api/org-reports/{id}/resend` 에 `{"reason": "…"}`)

## 6. 특정 한두 명만 못 받음

• 콘솔에서 그 사람의 VIPBot 사용 권한이 살아 있는지(만료·회수 아님)
• 그 사람의 Slack 계정이 VIPBot이 연결된 워크스페이스에 매핑돼 있는지
• 둘 다 정상인데 안 왔으면 시험 발송으로 확인:
```
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python -m tybot.org_report --test-to SlackID --test-workspace 워크스페이스 --bot vipbot --view exec_teams --kind daily --date 날짜
```
(`--dry-run` 을 붙이면 보내지 않고 대상만 확인)

## 7. 그래도 안 되면

2단계 진단 출력과 로그를 개발 담당에게 전달하세요. 진단 출력에는 숫자와 코드만 있어 그대로 공유해도 됩니다.
