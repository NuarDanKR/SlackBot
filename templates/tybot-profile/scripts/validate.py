"""개발 PC·CI에서 선언·가짜 시험 사례 형식과 업무 코드 사례를 확인한다."""
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUSINESS_KEYS = {"runtime", "handler", "timeout_seconds", "max_result_bytes", "capabilities"}


def check_business(section):
    if set(section) - BUSINESS_KEYS:
        raise ValueError("[business]에 모르는 키가 있습니다")
    if section.get("runtime") != "python312" or section.get("handler") != "business/handler.py":
        raise ValueError("runtime은 python312, handler는 business/handler.py여야 합니다")
    if not 1 <= section.get("timeout_seconds", 10) <= 60:
        raise ValueError("timeout_seconds는 1~60입니다")
    if not 1024 <= section.get("max_result_bytes", 16000) <= 65536:
        raise ValueError("max_result_bytes는 1024~65536입니다")
    if set(section.get("capabilities", [])) - {"question", "requires_employee_id"}:
        raise ValueError("capabilities는 question, requires_employee_id만 씁니다")
    if (ROOT / "business" / "requirements.txt").exists():
        raise ValueError("외부 패키지는 아직 쓸 수 없습니다")
    run = subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts" / "tybot_runner.py"),
         "--cases", str(ROOT / "tests" / "business_cases.json"), "--root", str(ROOT)],
        capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )
    if run.returncode != 0:
        raise ValueError("업무 코드 가짜 사례 실패: " + run.stdout.strip())


def main():
    data = tomllib.loads((ROOT / "bot.toml").read_text(encoding="utf-8"))
    if data.get("schema") != "tybot-bot-profile/v1":
        raise ValueError("schema를 확인하세요")
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,31}", data.get("key", "")):
        raise ValueError("key를 확인하세요")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", data.get("version", "")):
        raise ValueError("version을 확인하세요")
    if data.get("prompts", {}).get("answer_file") != "prompts/answer.md":
        raise ValueError("answer_file은 prompts/answer.md여야 합니다")
    prompt = (ROOT / "prompts/answer.md").read_text(encoding="utf-8")
    if not prompt.strip() or len(prompt.encode("utf-8")) > 16000:
        raise ValueError("프롬프트는 1~16000바이트여야 합니다")
    cases = json.loads((ROOT / "tests/cases.json").read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("시험 사례가 필요합니다")
    for case in cases:
        if set(case) != {"id", "question", "evidence", "must_include", "must_not_include"}:
            raise ValueError("시험 사례 필드를 확인하세요")
    if "business" in data:
        check_business(data["business"])
    print("Manifest·프롬프트·시험 사례·업무 코드 검사를 통과했습니다.")


if __name__ == "__main__":
    main()
