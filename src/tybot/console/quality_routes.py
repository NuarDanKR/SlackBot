"""콘솔 「답변 품질」 지표 API(F).

`GET /api/quality/weekly?bot=tybot|vipbot&weeks=8` — 주별 결말 비율·근거 0건·전문 봇 실패·
요약 길잡이 사용·지연·비용·피드백 수. **수량만** 나간다. 질문·답변 본문과 사람 이름은 없다.

- 관리자만. 부분 관리자는 자기 워크스페이스 행만 센다(전체 합을 보면 다른 워크스페이스의
  사용량이 드러난다)
- VIPBot 은 경영진 질문이라 전체 관리자만
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Query

from .auth import ConsoleUser


def build_router(
    *,
    current_user: Callable,
    require_admin: Callable[[ConsoleUser], None],
    qa_dir: Callable[[], object],
    vip_qa_dir: Callable[[], object],
) -> APIRouter:
    router = APIRouter()
    user_dependency = Depends(current_user)

    @router.get("/api/quality/weekly")
    def weekly(
        bot: str = Query("tybot", pattern="^(tybot|vipbot)$"),
        weeks: int = Query(8, ge=1, le=26),
        user: ConsoleUser = user_dependency,
    ) -> dict:
        from .. import answer_quality

        require_admin(user)
        if bot == "vipbot" and not user.all_workspaces:
            raise HTTPException(
                status_code=403, detail="VIPBot 지표는 전체 관리자만 볼 수 있습니다."
            )
        scope = None if user.all_workspaces else frozenset(user.workspaces)
        root = vip_qa_dir() if bot == "vipbot" else qa_dir()
        return {
            "bot": bot,
            "scope": "all" if scope is None else "workspaces",
            "weeks": answer_quality.weekly(root, weeks=weeks, workspaces=scope),
            "note": (
                "guided(요약 길잡이가 근거를 보탠 질문)는 2026-12 B-108 배포 뒤 기록부터 잡힙니다. "
                "답은 했는데 틀린 경우는 결말 코드로 안 보입니다 — feedback 의 negative·missing 을 함께 보세요."
            ),
        }

    return router


__all__ = ["build_router"]
