"""B-114 컨테이너 안 계약 실행기 — 시간 상한·자원 상한·로그 차단."""
import threading
import time

from tybot import business_runner as runner


def test_slow_handler_times_out_and_keeps_its_slot_until_it_really_ends():
    gate = threading.Event()

    def handle(request):
        gate.wait(30)
        return {"status": "ok", "summary": "늦은 결과"}

    stuck = []
    invoker = runner.BoundedInvoker(handle, concurrency=2, on_stuck=lambda: stuck.append(1))
    request = runner.sample_request("느린 질문")
    assert invoker.run(request, max_bytes=16000, timeout=0.2)["error_code"] == "timeout"
    assert invoker.stuck == 1 and stuck == []
    assert invoker.run(request, max_bytes=16000, timeout=0.2)["error_code"] == "timeout"
    # 상한을 넘긴 handle 이 슬롯을 전부 쥐었다 — 프로세스를 끝내 컨테이너를 새로 띄운다.
    assert stuck == [1]
    assert invoker.run(request, max_bytes=16000, timeout=0.2)["error_code"] == "busy"
    gate.set()
    deadline = time.monotonic() + 5
    while invoker.stuck and time.monotonic() < deadline:
        time.sleep(0.05)
    assert invoker.stuck == 0
    ok = invoker.run(request, max_bytes=16000, timeout=2)
    assert ok["status"] == "ok"


def test_request_deadline_is_bounded():
    assert runner.request_timeout({"deadline_ms": 3000}) == 3
    assert runner.request_timeout({"deadline_ms": 10**9}) == 10
    assert runner.request_timeout("not a request") == 10


def test_once_mode_keeps_handler_prints_out_of_the_result(tmp_path, capfd):
    (tmp_path / "business").mkdir()
    (tmp_path / "business" / "handler.py").write_text(
        "def handle(request):\n    print(\"사번\", request[\"context\"][\"requester\"][\"employee_id\"])\n"
        "    return {\"status\": \"ok\", \"summary\": \"완료\"}\n", encoding="utf-8")
    import io
    import json
    import sys

    stdin = io.TextIOWrapper(io.BytesIO(runner.encode(runner.sample_request("질문"))))
    old = sys.stdin
    sys.stdin = stdin
    try:
        assert runner.main(["--once", "--root", str(tmp_path)]) == 0
    finally:
        sys.stdin = old
    out, _err = capfd.readouterr()
    assert json.loads(out.strip().splitlines()[-1])["status"] == "ok"
    assert "T0000" not in out


def test_serve_silences_stdout_and_stderr_at_the_descriptor_level():
    import inspect

    source = inspect.getsource(runner.serve)
    assert source.index("silence_output()") < source.index("load_handler(root)")
    body = inspect.getsource(runner.silence_output)
    assert "os.dup2(devnull, 1)" in body and "os.dup2(devnull, 2)" in body


def test_handler_import_failure_is_a_code_not_a_traceback(tmp_path):
    (tmp_path / "business").mkdir()
    (tmp_path / "business" / "handler.py").write_text("raise RuntimeError(\"비밀\")\n",
                                                    encoding="utf-8")
    try:
        runner.load_handler(tmp_path)
    except runner.ContractError as exc:
        assert exc.code == "handler-load-failed" and "비밀" not in str(exc)
    else:
        raise AssertionError("load did not fail")
