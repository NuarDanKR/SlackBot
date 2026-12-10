# 2026-12-10 답변 문제 패킷 처리 기록

패킷: 콘솔 운영 현황 「문제 패킷」(조회 2026-11-20 ~ 2026-12-10, 답변 98 · 문제 후보 85 ·
피드백 긍정 31 / 문제·정정 21). **원문은 이 문서에 옮기지 않는다** — QA ID(앞 8자리)와
판정, 고친 곳만 적는다. 패킷 파일은 저장소 밖에 둔다.

## 분포

| 분류 | 건수 | 비고 |
|---|---:|---|
| 15초 초과 | 67 | 전문 봇(Hermes) 경로 답변 중앙값 약 140~155초, 마스터 직접 답변 약 28초 |
| 출처 없음 | 28 | 대부분 상태·도움말·근거 없음 답변이라 출처가 없는 것이 정상 |
| 근거 없음/범위 | 26 | 채널 질문의 현재 채널 한정, 첨부 미변환, 후속 맥락 |
| 사용자 문제·정정 피드백 | 9 (+미연결 9) | 첨부 본문(pptx·xlsx 시트·hwp→pdf·이미지), 지운 파일, 장시간 무응답 |
| 처리 오류 | 4 | SlackApiError 1, PlanningUnavailable 1, 전문 봇 timeout 1, 범위 상한 1 |

주별(ISO 주): W47 2 · W48 33 · W49 31 · W50(12-07~09) 19. 11-20 이전 기준치는 패킷에 없어
「11-24 전후」 비교는 건수가 아니라 아래 수집 날짜로 본다.

## 묶음별 판정

| # | 묶음 | QA ID | 판정 | 조치 |
|---|---|---|---|---|
| A | `상태` 답이 첨부를 채널로 나열(같은 채널 반복, 「최근」 이 큰 첨부 시각), 17~25초 | 7d6f4cd1 · 5e085568 · 7b501c8f · a331caa5 · bc76e0a5 · 1ce367aa · 70524a71 | 고쳤다 `c529306` | `status_tree` 채널 단위 집계, 상태 1회 계산 |
| B | 지운 메시지에 붙어 있던 첨부가 계속 근거로 나옴(같은 이름 파일 교체) | b3f17c7f(피드백 2건) · 2c8a5338 | 고쳤다 `394834b` | 삭제 표시가 있고 원문 줄이 모두 빠진 좌표의 첨부 정본을 일반 근거에서 뺀다 |
| C | 후속 질문인데 이어 볼 근거가 처음부터 없을 때 「원문을 다시 확인하지 못했다」 로 답함 | f0704418 · d6291720 | 고쳤다(이 문서와 같은 커밋) | 이전 답변에 근거가 없었다는 사실과 다시 묻는 방법을 말한다 |
| D | 전문 봇 요약 경로 지연(중앙값 140초대, 최대 245초) | 다수(15초 초과 67건 중 Hermes 37건) | 브랜치에서 진행 중 | B-106(`8b4d60c`·`24329d0`) — profile `summary_engine=internal` 전환은 서버 golden eval 뒤 |
| E | archi 일부 채널 원문이 11-23 에서 멈춤(이후 답은 실시간 조회로만) | cdd6a27b · 6b1d36d2 · 73f1ff61 · 916b11e6 · b0728159 · 86b95b30 | 서버 확인 필요 | B-99 11-23 재발 직후와 날짜가 겹친다 |
| F | 첨부 본문 없음(pptx 이름만, hwp 변환보류인데 rhwp PDF 미인식, 이미지 미해석) | 87c32cfa · 1eb26669 · a201e8b1 | 서버 확인 필요 | 변환 큐·변환 앱 ID·Vision 정책 |
| G | xlsx 시트 지정 열람이 안 됐다고 답함 | 7487af7e | 서버 확인 필요 | 코드상 `sheet` 인자는 v3 계약·Hermes 도구에 있다(10-21). 해당 첨부의 `[시트]` 표지 유무 확인 |
| H | 1146초 뒤 `specialist-timeout:external-v3` | ffce1f31 | 서버 확인 필요 | 전문 봇 예산은 165초 — 나머지 시간이 어느 단계인지 QA 기록 `summary_stats`·`search_stats` 로 |
| I | 채널 최상위에 이어 물은 「표로 다시」 가 이전 답을 못 봄 | b7b69af8 | 오너 판단 필요 | 채널은 스레드 안에서만 이어 받는 것이 현 설계(`audit.context_for_dm` 은 DM 전용) |
| J | 채널 질문이 현재 채널만 봄 → 「DM 으로 물어 보세요」 | 04f60f8f · 08e23821 · 06ddb6c8 · 9b2f4a54 | 설계대로(브랜치 보완) | B-108 `1381f4c`(0건이면 범위 되물음)·`c578dc3`(실시간 후보) |
| K | 읽기 전용 대화(시스템 알림)에 답하려다 SlackApiError | 1f797dda | 코드 문제 아님(소음) | 사람 판정 관문을 통과한 시스템성 메시지. 재발하면 `_is_human_request` 에 표식 추가 |
| L | 분류기 일시 장애 | 0452bf57 | 코드 문제 아님 | 일시적. 같은 시각 다른 실패 없음 |
| M | 「전체 채널 새 글」 범위 상한(search_budget)·정기 자동 보고 요청 | 60ba14d6 · 11b0895e · c0295c9d | 브랜치에서 진행 중 | B-107 자동 digest·B-109 조직장 자동 보고 |

## 서버에서 볼 것

```bash
# E — 채널별 마지막 수집일(archi)
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python /opt/tybot/scripts/diagnose_collection.py --archive /var/lib/tybot/archive
systemctl status 'tybot-archiver@archi' 'tybot-archiving-shadow@archi' --no-pager
journalctl -u 'tybot-archiver@archi' -u 'tybot-archiving-shadow@archi' --since 2026-11-23 --no-pager | grep -E 'ArchiverConfigError|legacy|refus' | tail -20

# F·G — 첨부 파이프라인
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python /opt/tybot/scripts/trace_attachment_pipeline.py --workspace tyit --failed-only --summary
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python /opt/tybot/scripts/check_vision_runtime.py

# H — 1146초 요청의 단계별 시간
sudo -u tybot grep -h ffce1f3123b146feb676145dd6eba961 /var/lib/tybot/qa-log/qa-2026-12.jsonl | /opt/tybot/.venv/bin/python -c "import json,sys; r=json.loads(sys.stdin.readline()); print({k: r.get(k) for k in ('elapsed_ms','search_stats','summary_stats','search_path')})"
```
