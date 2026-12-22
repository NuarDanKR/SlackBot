# B-114 업무 코드 운영 준비와 확인

개발자는 콘솔에서 템플릿을 내려받아 `business/handler.py`를 개발하고, GitHub 저장소와
태그를 제출한다. 서버가 제출 시점의 불변 소스를 검사·빌드하고, 제출자와 다른 관리자가
승인한 판만 배포한다. 관리자가 콘솔에서 워크스페이스를 지정해 「TYBot 연결」하면 기존
TYBot이 그 코드를 호출한다. 업무 코드 때문에 별도 Slack 앱을 만들 필요는 없다.

## 첫 배포 전 준비

콘솔 화면과 SlackBot API·공유 런타임을 함께 배포해야 한다. 콘솔만 배포하면 새 API와
업무 코드 실행기가 없어 동작하지 않는다. 아래 명령은 운영자가 서버에서 실행한다.

1. 서버에 Podman과 Python 기반 이미지를 준비한다. 오프라인 환경은 승인된 이미지의
   반입 절차를 따른다. 빌드·실행 중 개발자 코드에는 네트워크를 주지 않는다.

   ```bash
   sudo dnf install -y podman
   sudo podman pull docker.io/library/python:3.12-slim
   ```

2. 기존 SlackBot 설치·업데이트 절차로 API·DB 스키마·공유 런타임·고정 helper와 unit을
   함께 설치한다. `deploy/install.sh`는 서비스를 자동 시작하지 않으므로 실행기 타이머를
   별도로 켠다. 같은 Slack 토큰을 사용하는 두 번째 봇 프로세스를 띄우지 않는다.

   ```bash
   sudo systemctl enable --now tybot-business-executor.timer
   sudo systemctl start tybot-business-executor.service
   sudo systemctl status tybot-business-executor.timer --no-pager
   ```

3. 봇별 user namespace에 쓰는 host UID/GID 범위가 다른 서버 사용자·컨테이너의 범위와
   겹치지 않는지 확인한다. slot은 1~4095, 시작값은 `1879048192 + slot * 65536`,
   길이는 65536이다. 적용 전에 운영 환경의 user namespace·cgroup·SELinux 지원을 확인한다.

## 운영 인수 시험

실제 사람의 질문·사번 대신 템플릿의 가짜 자료를 사용한다.

- 개발자로 태그 제출 → 빌드 대기 → 빌드 완료를 확인한다.
- 같은 제출자의 승인은 거절되고, 다른 콘솔 관리자의 승인은 통과하는지 확인한다.
- 적용 후 실행 상태와 health가 정상인지 확인하고, 시험 워크스페이스에 TYBot을 연결한다.
- 시험 질문을 TYBot에 보내 코드 결과가 답변에 반영되고 호출 기록에 판·결말·소요 시간이
  남는지 확인한다. 결과 본문·사번·키가 컨테이너 로그에 남아서는 안 된다.
- 연결 해제·끄기는 최대 10초의 호출 상태 갱신 후 반영된다. 컨테이너 정지는 실행기의
  다음 주기에 반영된다. 이전에 빌드된 판으로 되돌린 뒤 health와 호출 판을 확인한다.
- SELinux enforcing 상태에서 사례 시험·이미지 빌드·소켓 호출·재시작을 확인한다.
  문제를 우회하려고 SELinux를 전역으로 끄지 않는다.

## 현재 지원 범위

Python 3.12 표준 라이브러리 기반 업무 코드와 JSON 요청·결과 계약을 지원한다. 사용자
코드는 고정 실행기로만 격리 실행한다. 외부 패키지, 외부 네트워크, 업무 코드의 직접 LLM
호출·시크릿·쓰기 기능은 이번 범위에 포함되지 않는다. 최종 답변은 TYBot의 기존 공통
LLM 게이트웨이를 사용한다. RPA·MCP·ERP별 연동은 구현하지 않았다.

개발 환경의 계약·명령 계획·실제 PostgreSQL 시험은 Linux 운영 서버의 Podman·systemd
인수 시험을 대신하지 않는다. 해당 서버 시험이 끝나기 전에는 운영 실행 검증 완료로
표시하지 않는다.
