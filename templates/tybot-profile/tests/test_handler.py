"""업무 코드 단위 시험. `python -m unittest discover -s tests` 로 돌립니다.

scripts/tybot_runner.py 는 서버가 쓰는 것과 같은 계약 코드입니다. 고치지 마세요 —
서버는 저장소의 사본이 아니라 자기 사본을 씁니다.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import tybot_runner  # noqa: E402


class HandlerTest(unittest.TestCase):
    def setUp(self):
        self.handle = tybot_runner.load_handler(ROOT)

    def ask(self, question):
        return tybot_runner.invoke(self.handle, tybot_runner.sample_request(question))

    def test_calculation_follows_the_contract(self):
        result = self.ask("수량 3 단가 1200 합계 알려줘")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["data"]["total"], 3600)

    def test_other_questions_are_not_applicable(self):
        self.assertEqual(self.ask("회의 일정 알려줘")["status"], "not_applicable")

    def test_fake_cases_pass(self):
        cases = ROOT / "tests" / "business_cases.json"
        self.assertEqual(tybot_runner.run_cases(ROOT, cases), [])


if __name__ == "__main__":
    unittest.main()
