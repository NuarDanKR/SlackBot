"""실행 설정. **비밀값은 환경변수가 아니라 파일로 받습니다.**

서버의 격리 런타임(`tybot-specialist-run`)이 아래 값을 넣어 줍니다. 코드에 적지 마세요.

| 이름 | 뜻 |
|---|---|
| `TYBOT_SOCKET` | Master 가 부르는 Unix socket 경로 |
| `TYBOT_HMAC_FILE` | Master 와 공유하는 서명 키 **파일** 경로 |
| `TYBOT_BOT_VERSION` | 승인된 버전(서버가 빌드할 때 이미지에 넣음) |

개발 PC 에서는 `CREDENTIALS_DIRECTORY/hmac` 파일과 `TYBOT_BOT_DEV_PORT` 를 씁니다
(README 「개발 순서」).
"""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_SOCKET = "/run/specialist/http.sock"


def socket_path() -> str:
    return os.environ.get("TYBOT_SOCKET") or os.environ.get("TYBOT_BOT_SOCKET") or DEFAULT_SOCKET


def version() -> str:
    return os.environ.get("TYBOT_BOT_VERSION", "0.0.0-dev")


def secret(name: str) -> bytes:
    """비밀값 하나. 없으면 시작하지 않는다 — 빈 키로 도는 것보다 낫다."""
    if name == "hmac" and os.environ.get("TYBOT_HMAC_FILE"):
        path = Path(os.environ["TYBOT_HMAC_FILE"])
    else:
        directory = os.environ.get("CREDENTIALS_DIRECTORY", "")
        if not directory:
            raise RuntimeError("비밀값 파일 위치가 없습니다. 비밀값은 파일로만 받습니다.")
        path = Path(directory) / name
    value = path.read_bytes().strip()
    if not value:
        raise RuntimeError(f"비밀값 {name} 이 비어 있습니다.")
    return value
