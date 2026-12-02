"""Master 가 부르는 HTTP 서버(Unix socket). 표준 라이브러리만 씁니다.

- `GET  /v1/health`   — 모델을 부르지 않고 바로 답합니다(2초 안)
- `POST /v1/complete` — 서명 확인 → 요청 검사 → `answer()` → 응답 서명

**포트를 열지 않습니다.** Unix socket 만 씁니다. 바깥에서 닿는 길이 없어야 합니다.
이 파일은 고칠 일이 거의 없습니다. 봇의 일은 `answer.py` 에 씁니다.
"""
from __future__ import annotations

import logging
import os
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, wire
from .answer import answer

log = logging.getLogger("tybot_bot")


def make_handler(secret: bytes, version: str, nonces: wire.NonceCache):
    class Handler(BaseHTTPRequestHandler):
        server_version = "tybot-bot"

        def log_message(self, fmt: str, *args) -> None:  # noqa: D401
            # 기본 로그는 요청 줄을 남긴다. 질문·근거는 남기지 않는다.
            log.info("%s %s", self.command, self.path)

        def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path != wire.HEALTH_PATH:
                self._send(404, wire.error_body("bad_request"))
                return
            self._send(200, wire.health_body(version))

        def do_POST(self) -> None:  # noqa: N802
            if self.path == wire.HEALTH_PATH:
                # Master 의 상태 확인은 서명된 POST 로 온다. 모델을 부르지 않고 바로 답한다.
                length = int(self.headers.get("Content-Length") or 0)
                if length > 1024:
                    self._send(413, wire.error_body("bad_request"))
                    return
                self.rfile.read(length)
                self._send(200, wire.health_body(version))
                return
            if self.path != wire.COMPLETE_PATH:
                self._send(404, wire.error_body("bad_request"))
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > wire.MAX_REQUEST_BYTES:
                self._send(413, wire.error_body("bad_request"))
                return
            raw = self.rfile.read(length)
            try:
                wire.verify_request(
                    secret, method="POST", path=self.path,
                    headers=dict(self.headers.items()), body=raw, nonces=nonces,
                )
                request = wire.parse_request(raw)
                text, used = answer(request.question, request.evidence)
                body = wire.build_response(
                    request, text=text, evidence_ids=used, version=version,
                )
            except wire.WireError as exc:
                status = 401 if exc.code == "unauthorized" else 400
                if exc.code == "internal_error":
                    status = 500
                    log.warning("답변을 만들지 못했습니다: %s", exc)
                self._send(status, wire.error_body(exc.code))
                return
            except Exception:  # 내부 오류 내용은 응답에 싣지 않는다
                log.exception("처리 중 오류")
                self._send(500, wire.error_body("internal_error"))
                return
            signature = wire.response_signature(secret, request_id=request.request_id, body=body)
            self._send(200, body, {"X-TYBot-Signature": signature})

    return Handler


def _unix_server_class():
    """Unix socket 서버. Windows 에는 없으므로 있을 때만 만든다."""
    if not hasattr(socketserver, "UnixStreamServer"):
        return None

    class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

        def get_request(self):  # 주소가 빈 문자열이라 http.server 가 헷갈린다
            request, _ = super().get_request()
            return request, ("unix", 0)

    return _Server


def dev_server(port: int, handler) -> ThreadingHTTPServer:
    """**개발 PC 전용.** 127.0.0.1 에만 묶는다. 운영 서버에서는 쓰지 않는다."""
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    handler = make_handler(config.secret("hmac"), config.version(), wire.NonceCache())
    dev_port = os.environ.get("TYBOT_BOT_DEV_PORT", "")
    if dev_port:
        with dev_server(int(dev_port), handler) as server:
            log.warning("개발 모드: 127.0.0.1:%s (운영에서는 쓰지 않습니다)", dev_port)
            server.serve_forever()
        return
    server_class = _unix_server_class()
    if server_class is None:
        raise SystemExit("이 OS 에는 Unix socket 이 없습니다. 개발 PC 에서는 TYBOT_BOT_DEV_PORT 를 쓰세요.")
    path = config.socket_path()
    if os.path.exists(path):
        os.unlink(path)
    with server_class(path, handler) as server:
        # 접근은 **소켓 디렉터리**(0750, 봇 전용 그룹 + Master)가 막는다. 컨테이너 안의
        # 사용자 번호가 바깥과 달라, 파일 자체를 그룹 권한으로 묶으면 Master 가 못 연다.
        # 그래도 요청마다 HMAC 서명을 확인한다.
        os.chmod(path, 0o666)
        log.info("listening on %s (version %s)", path, config.version())
        server.serve_forever()


if __name__ == "__main__":
    main()
