"""개발 PC·CI에서 선언과 가짜 시험 사례의 형식을 확인한다."""
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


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
    print("Manifest·프롬프트·시험 사례 형식 검사를 통과했습니다.")


if __name__ == "__main__":
    main()
