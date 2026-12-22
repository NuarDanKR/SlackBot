# 서버 재기동 절차 (증설·재부팅)

서버 증설·OS 재부팅처럼 **TYBot 서비스를 전부 내렸다 올려야 할 때** 쓰는 절차다.
코드 배포는 이 문서가 아니라 콘솔 배포(`deploy/update.sh`)로 한다.

> 기준: 저장소의 `deploy/` 단위 파일. 운영 서버에 실제로 켜져 있는 단위는 다를 수 있으므로
> **1단계 스냅숏이 정본**이다 — 다시 올린 뒤 그 목록과 같아야 한다.
>
> PF 콘솔(`pf-hermes-console`)은 현재 쓰지 않으므로 이 절차에서 다루지 않는다.

## 알아 둘 것

- **Archiver(`tybot-archiver@<워크스페이스>`)는 재부팅해도 자동으로 뜨지 않는다.**
  단위 파일에 `[Install]` 이 없다(토큰 검토 뒤 워크스페이스별로 사람이 켠다는 설계).
  그래서 내리기 전에 떠 있던 인스턴스를 저장해 두고, 올릴 때 그 목록으로 한 번에 켠다.
- 나머지 서비스·타이머는 `enable` 되어 있으면 재부팅 뒤 자동으로 뜬다. 그래도 아래 순서로
  확인한다.
- **`tybot.service` 는 한 서버에서만** 띄운다. 두 곳에서 돌면 답변이 두 번 가고 비용이 두 배다.
- 올릴 때 **`enable` 하지 않는다.** 꺼져 있던 단위는 일부러 꺼 둔 것이다.
  - `tybot-convert-nightly.timer` — 비용 정책 확인 후 사람이 켠다
  - `tybot-bot-executor.timer`, `tybot-review-dm.timer` — 퇴역
  - `hermes-rpc-shared`, `hermes-rpc@*`, `hermes`, `hermes-archive-pull` — 폐지(B-106)

## 1. 내리기 전 — 현재 상태 저장

```bash
sudo mkdir -p /var/tmp/tybot-restart-snapshot
systemctl list-units --type=service --state=running --no-legend --plain 'tybot*' 'hermes*' | awk '{print $1}' | sudo tee /var/tmp/tybot-restart-snapshot/running.txt
systemctl list-units --type=service --state=running --no-legend --plain 'tybot-archiver@*' | awk '{print $1}' | sudo tee /var/tmp/tybot-restart-snapshot/archivers.txt
systemctl list-unit-files --state=enabled --no-legend --plain 'tybot*' 'hermes*' | awk '{print $1}' | sudo tee /var/tmp/tybot-restart-snapshot/enabled.txt
systemctl list-timers --all --no-legend 'tybot*' 'hermes*' | sudo tee /var/tmp/tybot-restart-snapshot/timers.txt
```

`archivers.txt` 가 올릴 때 켤 Archiver 목록이다. 비어 있으면 아래 「스냅숏이 없을 때」 를 본다.

## 2. 내리기 (자동 배포 → 봇 → 수집 → 나머지)

```bash
sudo systemctl stop tybot-deploy.path tybot-update.timer
sudo systemctl stop tybot.service
sudo systemctl stop 'tybot-archiver@*.service'
sudo systemctl stop tybot-console.service
sudo systemctl stop tybot-convert.service 'tybot-image-description@*.service' 'hermes-archiver@*.service'
sudo systemctl stop 'tybot-*.timer' 'hermes-privacy-manifest@*.timer'
```

DB 까지 내려야 할 때만(서비스를 다 내린 뒤):

```bash
sudo systemctl stop postgresql-16
```

## 3. 증설·재부팅

## 4. 올리기 (DB → 봇 → 수집 → 콘솔 → 보조 작업 → 자동 배포·타이머)

**4-1. DB**

```bash
sudo systemctl start postgresql-16
sudo systemctl is-active postgresql-16
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python -c "from tybot.envfile import load_env_file; load_env_file(); import os, psycopg; psycopg.connect(os.environ['DATABASE_URL'], connect_timeout=5).execute('SELECT 1'); print('db ok')"
```

`db ok` 가 나와야 다음으로 간다(접속 실패면 오류가 출력된다).

**4-2. 봇**

```bash
sudo systemctl start tybot.service
```

**4-3. Archiver — 저장해 둔 워크스페이스 전부를 한 번에**

```bash
sudo xargs -r systemctl start < /var/tmp/tybot-restart-snapshot/archivers.txt
```

**4-4. 콘솔·보조 작업**

```bash
sudo systemctl start tybot-console.service
sudo systemctl start $(grep -E '^(tybot-convert\.service|tybot-image-description@.+\.service|hermes-archiver@.+\.service)$' /var/tmp/tybot-restart-snapshot/running.txt)
```

**4-5. 자동 배포·타이머 — 원래 켜져 있던 것만**

```bash
sudo systemctl start tybot-deploy.path
sudo systemctl start $(grep '\.timer$' /var/tmp/tybot-restart-snapshot/enabled.txt)
```

## 5. 확인

```bash
systemctl list-units --type=service --state=running --no-legend --plain 'tybot*' 'hermes*' | awk '{print $1}' | diff /var/tmp/tybot-restart-snapshot/running.txt -
systemctl list-unit-files --state=enabled --no-legend --plain 'tybot*' 'hermes*' | awk '{print $1}' | diff /var/tmp/tybot-restart-snapshot/enabled.txt -
systemctl --failed
journalctl -u tybot -n 50 --no-pager
journalctl -u 'tybot-archiver@*' -n 50 --no-pager
```

- 두 `diff` 가 아무것도 출력하지 않으면 증설 전과 같은 상태다.
- `tybot` 로그에 `profile key=tybot … summary_engine=internal` 이 보이고 오류가 없으면 정상.
- Slack 에서 봇에게 질문 하나와 `상태` 를 보내 응답을 확인한다.

## 스냅숏이 없을 때 — 콘솔에 「수집 켬」 인 워크스페이스로 Archiver 켜기

콘솔의 수집 설정(`archiver_workspace_runtime.desired_mode`)에서 `live`·`shadow` 인 워크스페이스를
읽어 한 번에 켠다(읽기만 한다).

```bash
sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python -c "from tybot.envfile import load_env_file; load_env_file(); import os, psycopg; c=psycopg.connect(os.environ['DATABASE_URL']); print('\n'.join(r[0] for r in c.execute(\"SELECT workspace FROM archiver_workspace_runtime WHERE desired_mode IN ('live','shadow') ORDER BY 1\")))" | sed 's/.*/tybot-archiver@&.service/' | sudo tee /var/tmp/tybot-restart-snapshot/archivers.txt
sudo xargs -r systemctl start < /var/tmp/tybot-restart-snapshot/archivers.txt
```

## 증설로 IP·호스트명이 바뀌었다면

- 봇·Archiver 는 Slack 으로 나가는 연결만 써서 영향이 없다.
- 콘솔 접속 주소와 DB 접속 문자열(`/etc/tybot/tybot.env` 의 `DATABASE_URL`,
  디지스트용 `/etc/tybot/tybot-digest-database-url`)을 확인한다.
