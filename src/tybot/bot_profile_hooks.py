"""profile 의 hook 이름 → 구현 (B-105).

`bot_profile` 은 검증만 하는 순수 모듈로 둔다. 콘솔도 그것을 import 하는데, hook 구현은
봇 코드(`vip_profile` → `answer`)를 끌고 와서 콘솔이 봇 코드 변경마다 재시작 대상이 된다
(`scripts/deploy_scope.py`). 그래서 구현은 런타임만 import 하는 이 모듈에 둔다.
"""

from __future__ import annotations

from .bot_profile import BotProfile


def question_transform(profile: BotProfile):
    """profile 의 질문 변환 hook. 등록된 순수 함수만 돌려준다(없으면 None)."""
    if "strip_model_override" in profile.hooks:
        from .vip_profile import question_for_engine

        return question_for_engine
    return None


__all__ = ["question_transform"]
