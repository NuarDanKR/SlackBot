"""B-114 업무 코드 실행기 — 격리 컨테이너 안에서 개발자의 `handle(request)` 를 부른다.

이 파일은 **TYBot 패키지를 import 하지 않는다**(표준 라이브러리만). 빌드 helper
(`deploy/tybot-business-build`)가 이 파일 하나를 이미지의 `/opt/tybot-runner/runner.py` 로
넣고, 개발 템플릿에는 `scripts/tybot_runner.py` 로 같은 파일이 들어간다. 개발 PC·CI·빌드
시험·운영 컨테이너가 **같은 계약 코드**를 쓴다. TYBot 프로세스는 이 모듈의 검사 함수만
쓰고 개발자 코드를 import 하지 않는다.

    python -I runner.py --once --root <저장소> < request.json
    python -I runner.py --cases tests/business_cases.json --root <저장소>
    python -I runner.py --serve /run/business/run.sock --root /app

계약 tybot-business/v1 — 요청(64KB 이하)::

    {"schema": "tybot-business-request/v1", "request_id", "bot", "version", "question",
     "context": {"workspace", "channel", "requester": {"slack_user", "employee_id"}},
     "deadline_ms"}

`handle` 의 반환값::

    {"status": "ok" | "not_applicable" | "error", "summary": "한두 줄(ok 이면 필수)",
     "data": {...JSON 객체...}, "error_code": "소문자-코드(선택)"}

`not_applicable` 은 「이 질문은 내 일이 아니다」 — 런타임이 평소 답변 경로로 넘어간다.
예외·형식 위반은 `error` 로 바뀌고 예외 본문은 밖으로 나가지 않는다.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import importlib.util
import json
import os
import re
import sys
import threading
from pathlib import Path

CONTRACT = "tybot-business/v1"
REQUEST_SCHEMA = "tybot-business-request/v1"
RESULT_SCHEMA = "tybot-business-result/v1"
HANDLER_PATH = "business/handler.py"
STATUSES = ("ok", "not_applicable", "error")
MAX_REQUEST_BYTES = 64 * 1024
MAX_QUESTION_CHARS = 8000
MAX_SUMMARY_CHARS = 2000
#: 결과 상한의 기본·최대. profile `max_result_bytes` 는 이 안에서만 고른다.
DEFAULT_RESULT_BYTES = 16000
HARD_RESULT_BYTES = 64 * 1024
#: 컨테이너 하나가 동시에 받는 요청. 넘으면 기다리지 않고 `busy`.
CONCURRENCY = 4
CODE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
REQUEST_KEYS = frozenset(
    {"schema", "request_id", "bot", "version", "question", "context", "deadline_ms"}
)
RESULT_KEYS = frozenset({"status", "summary", "data", "error_code"})
CASE_KEYS = frozenset({"id", "question", "expect_status", "expect_summary_contains"})


class ContractError(ValueError):
    """계약 위반. `code` 만 밖으로 나간다."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def load_handler(root: Path):
    """`business/handler.py` 의 `handle` 을 읽는다. 경로는 고정이다."""
    base = Path(root).resolve()
    path = (base / HANDLER_PATH).resolve()
    if base not in path.parents or not path.is_file():
        raise ContractError("handler-missing")
    spec = importlib.util.spec_from_file_location("tybot_business_handler", path)
    if spec is None or spec.loader is None:
        raise ContractError("handler-missing")
    module = importlib.util.module_from_spec(spec)
    # 저장소 안에 __pycache__ 를 만들지 않는다(검역이 거절하는 파일이고, 운영 파일시스템은 읽기 전용).
    previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 - 개발자 코드의 import 오류도 코드 하나로만
        raise ContractError("handler-load-failed") from None
    finally:
        sys.dont_write_bytecode = previous
    handle = getattr(module, "handle", None)
    if not callable(handle):
        raise ContractError("handler-missing")
    return handle


def _text(value, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit


def check_request(request) -> dict:
    if not isinstance(request, dict) or set(request) != REQUEST_KEYS:
        raise ContractError("request-invalid")
    if request["schema"] != REQUEST_SCHEMA:
        raise ContractError("request-invalid")
    for name in ("request_id", "bot", "version"):
        if not _text(request[name], 100) or not request[name]:
            raise ContractError("request-invalid")
    if not _text(request["question"], MAX_QUESTION_CHARS):
        raise ContractError("request-invalid")
    deadline = request["deadline_ms"]
    if isinstance(deadline, bool) or not isinstance(deadline, int) or not 0 < deadline <= 60000:
        raise ContractError("request-invalid")
    context = request["context"]
    if not isinstance(context, dict) or set(context) != {"workspace", "channel", "requester"}:
        raise ContractError("request-invalid")
    requester = context["requester"]
    if not isinstance(requester, dict) or set(requester) != {"slack_user", "employee_id"}:
        raise ContractError("request-invalid")
    values = (
        context["workspace"], context["channel"], requester["slack_user"], requester["employee_id"]
    )
    if not all(_text(v, 100) for v in values):
        raise ContractError("request-invalid")
    return request


def failure(code: str) -> dict:
    return {"schema": RESULT_SCHEMA, "status": "error", "summary": "", "data": {},
            "error_code": code}


def encode(result: dict) -> bytes:
    return json.dumps(
        result, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")


def normalize_result(value, max_bytes: int = DEFAULT_RESULT_BYTES) -> dict:
    """handle 의 반환값을 계약 모양으로. 어긋나면 `ContractError`."""
    if not isinstance(value, dict) or not set(value) <= RESULT_KEYS:
        raise ContractError("result-invalid")
    status = value.get("status")
    summary = value.get("summary", "")
    data = value.get("data", {})
    code = value.get("error_code", "")
    if status not in STATUSES or not _text(summary, MAX_SUMMARY_CHARS) \
            or not isinstance(data, dict):
        raise ContractError("result-invalid")
    if not isinstance(code, str) or (code and not CODE_RE.fullmatch(code)):
        raise ContractError("result-invalid")
    if status == "ok" and not summary.strip():
        raise ContractError("result-invalid")
    out = {"schema": RESULT_SCHEMA, "status": status, "summary": summary, "data": data,
           "error_code": code}
    try:
        size = len(encode(out))
    except (TypeError, ValueError):
        raise ContractError("result-invalid") from None
    if size > min(int(max_bytes), HARD_RESULT_BYTES):
        raise ContractError("result-too-large")
    return out


def invoke(handle, request, *, max_bytes: int = DEFAULT_RESULT_BYTES) -> dict:
    """요청 하나. **예외를 밖으로 내지 않는다** — 예외 본문에 요청 내용이 섞여 나갈 수 있다."""
    try:
        check_request(request)
    except ContractError as exc:
        return failure(exc.code)
    try:
        value = handle(request)
    except Exception:  # noqa: BLE001 - 개발자 코드의 예외는 코드 하나로만 알린다
        return failure("handler-exception")
    try:
        return normalize_result(value, max_bytes)
    except ContractError as exc:
        return failure(exc.code)


def sample_request(question: str, *, bot: str = "example-bot", version: str = "0.0.0") -> dict:
    """가짜 사례용 요청. 실제 사람·사번을 쓰지 않는다."""
    return {
        "schema": REQUEST_SCHEMA,
        "request_id": "case",
        "bot": bot,
        "version": version,
        "question": question,
        "context": {
            "workspace": "test",
            "channel": "",
            "requester": {"slack_user": "UTEST", "employee_id": "T0000"},
        },
        "deadline_ms": 10000,
    }


def check_cases(cases) -> None:
    if not isinstance(cases, list) or not 1 <= len(cases) <= 50:
        raise ContractError("cases-invalid")
    for case in cases:
        if not isinstance(case, dict) or set(case) != CASE_KEYS:
            raise ContractError("cases-invalid")
        if not all(_text(case[k], 2000) and case[k].strip() for k in ("id", "question")):
            raise ContractError("cases-invalid")
        if case["expect_status"] not in STATUSES:
            raise ContractError("cases-invalid")
        parts = case["expect_summary_contains"]
        if not isinstance(parts, list) or not all(_text(p, 200) for p in parts):
            raise ContractError("cases-invalid")


def run_cases(root: Path, cases_path: Path) -> list[str]:
    """가짜 사례를 돌려 실패한 사례 id 를 돌려준다. 비면 통과."""
    try:
        cases = json.loads(Path(cases_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ContractError("cases-invalid") from None
    check_cases(cases)
    handle = load_handler(root)
    failed = []
    for case in cases:
        result = invoke(handle, sample_request(case["question"]))
        if result["status"] != case["expect_status"] or not all(
            part in result["summary"] for part in case["expect_summary_contains"]
        ):
            failed.append(case["id"])
    return failed


class BoundedInvoker:
    """요청마다 시간 상한을 지키며 `handle` 을 부른다. 자원이 쌓이지 않게 한다.

    - 슬롯은 handle 이 **실제로 끝날 때** 돌려준다. 상한을 넘긴 handle 은 슬롯을 계속 쥐고,
      그동안 새 요청은 기다리지 않고 `busy` 다(대기열이 없다)
    - 상한을 넘긴 handle 이 슬롯을 전부 쥐면 `on_stuck` — 서버에서는 프로세스를 끝내고
      systemd 가 컨테이너를 새로 띄운다. 파이썬 스레드는 밖에서 죽일 수 없기 때문이다
    """

    def __init__(self, handle, *, concurrency: int = CONCURRENCY, on_stuck=None) -> None:
        self._handle = handle
        self._slots = threading.BoundedSemaphore(concurrency)
        self._concurrency = concurrency
        self._stuck = 0
        self._lock = threading.Lock()
        self._on_stuck = on_stuck or (lambda: os._exit(70))

    @property
    def stuck(self) -> int:
        return self._stuck

    def run(self, request, *, max_bytes: int, timeout: float) -> dict:
        if not self._slots.acquire(blocking=False):
            return failure("busy")
        box: dict = {}
        late = threading.Event()

        def work() -> None:
            try:
                box["result"] = invoke(self._handle, request, max_bytes=max_bytes)
            finally:
                self._slots.release()
                if late.is_set():
                    with self._lock:
                        self._stuck -= 1

        worker = threading.Thread(target=work, name="tybot-handle", daemon=True)
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            with self._lock:
                late.set()
                self._stuck += 1
                exhausted = self._stuck >= self._concurrency
            if exhausted:
                self._on_stuck()
            return failure("timeout")
        return box.get("result") or failure("handler-exception")


def request_timeout(request) -> float:
    """요청의 `deadline_ms`(검사 전이면 기본 10초), 최대 60초."""
    value = request.get("deadline_ms") if isinstance(request, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 60000:
        value = 10000
    return value / 1000


def silence_output() -> None:
    """서버의 stdout·stderr 를 버린다. 개발자 코드가 print 한 질문·사번·결과가 컨테이너
    로그나 journald 로 나가지 않게 한다(파일 기술자 수준 — C 확장·하위 프로세스 포함)."""
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - 프로세스 끝까지 쓴다
    sys.stderr = sys.stdout


def serve(socket_path: str, root: Path, secret: bytes, *, max_bytes: int = HARD_RESULT_BYTES):
    """Unix socket HTTP 서버. 외부 포트는 열지 않는다(컨테이너 네트워크도 none)."""
    import socketserver
    from http.server import BaseHTTPRequestHandler

    silence_output()
    runner = BoundedInvoker(load_handler(root))
    source = os.environ.get("TYBOT_SOURCE_SHA256", "")
    version = os.environ.get("TYBOT_BOT_VERSION", "")

    class Handler(BaseHTTPRequestHandler):
        server_version = "tybot-runner"
        sys_version = ""
        # 느린 연결이 서버 스레드를 붙잡지 못하게 소켓 읽기·쓰기 상한.
        timeout = 15

        def log_message(self, *args) -> None:  # 요청 본문·경로를 로그에 남기지 않는다
            return

        def address_string(self) -> str:  # Unix socket 에는 주소가 없다
            return "unix"

        def _send(self, status: int, body: dict) -> None:
            data = encode(body)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-TYBot-Source-Sha256", source)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path != "/v1/health":
                self._send(404, failure("not-found"))
                return
            self._send(200, {"contract": CONTRACT, "version": version, "source_sha256": source})

        def do_POST(self) -> None:
            if self.path != "/v1/invoke":
                self._send(404, failure("not-found"))
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if not 0 < length <= MAX_REQUEST_BYTES:
                self._send(413, failure("request-too-large"))
                return
            body = self.rfile.read(length)
            expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(self.headers.get("X-TYBot-Signature", ""), expected):
                self._send(401, failure("signature-invalid"))
                return
            try:
                request = json.loads(body)
            except ValueError:
                self._send(400, failure("request-invalid"))
                return
            result = runner.run(request, max_bytes=max_bytes, timeout=request_timeout(request))
            self._send(429 if result["error_code"] == "busy" else 200, result)

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    if os.path.exists(socket_path):
        os.unlink(socket_path)
    with Server(socket_path, Handler) as server:
        os.chmod(socket_path, 0o660)
        server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tybot-runner")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--cases")
    mode.add_argument("--serve")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--max-result-bytes", type=int, default=DEFAULT_RESULT_BYTES)
    args = parser.parse_args(argv)
    root = Path(args.root)
    if args.cases:
        try:
            with contextlib.redirect_stdout(sys.stderr):
                failed = run_cases(root, Path(args.cases))
        except ContractError as exc:
            print(json.dumps({"status": "failed", "error_code": exc.code}))
            return 1
        print(json.dumps({"status": "failed" if failed else "passed", "failed": failed},
                         ensure_ascii=False))
        return 1 if failed else 0
    if args.serve:
        secret_file = os.environ.get("TYBOT_HMAC_FILE", "")
        secret = Path(secret_file).read_bytes().strip() if secret_file else b""
        if not secret:
            print("TYBOT_HMAC_FILE is required", file=sys.stderr)
            return 2
        serve(args.serve, root, secret)
        return 0
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    # 개발자 코드가 print 해도 결과 줄을 더럽히지 않는다.
    with contextlib.redirect_stdout(sys.stderr):
        if len(raw) > MAX_REQUEST_BYTES:
            result = failure("request-too-large")
        else:
            try:
                request = json.loads(raw)
                handle = load_handler(root)
            except ValueError as exc:
                result = failure(getattr(exc, "code", "request-invalid"))
            else:
                result = invoke(handle, request, max_bytes=args.max_result_bytes)
    sys.stdout.buffer.write(encode(result) + b"\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
