"""업무 코드 진입점. TYBot 런타임이 질문마다 `handle(request)` 를 부릅니다.

계약은 docs/CONTRACT.md 에 있습니다. 이 예시는 가짜 계산입니다 — 질문에서
「수량 N 단가 M」 을 찾아 합계를 돌려줍니다. 자기 업무 코드로 바꾸세요.
"""
import re

PATTERN = re.compile(r"수량\s*([0-9][0-9,]{0,9})\D{0,20}?단가\s*([0-9][0-9,]{0,14})")


def _number(text: str) -> int:
    return int(text.replace(",", ""))


def handle(request: dict) -> dict:
    match = PATTERN.search(request.get("question", ""))
    if not match:
        # 내 일이 아닌 질문. TYBot 이 평소 답변 경로로 답합니다.
        return {"status": "not_applicable"}
    quantity, price = _number(match[1]), _number(match[2])
    total = quantity * price
    return {
        "status": "ok",
        "summary": f"수량 {quantity:,} × 단가 {price:,} = 합계 {total:,}",
        "data": {"quantity": quantity, "unit_price": price, "total": total},
    }
