"""B-102 Vision 이미지 재처리 요청.

한 번 호출이 끝난 이미지는 같은 조건으로 다시 보내지 않는다(`duplicate_job`). 모델 응답은
매번 달라서 같은 사진이 한 번은 가드에 걸리고 다음엔 통과한다 — 그래서 **사람이 요청한
이미지만**, 회차 상한(2) 안에서 한 번 더 보낸다. 회차는 작업 식별값에 들어간다
(`image_description_store.dispatch_identity`).

요청은 두 곳에서 온다. 둘 다 같은 DB 함수 `image_description_request_retry()` 를 부른다.

- Slack — 상태 댓글이 달린 이미지 스레드에 사람이 「재처리」 라고 답한다(Archiver).
  Archiver 는 Vision 표를 열지 못하므로 함수가 판정·기록·댓글 상태 변경을 한 번에 한다.
- 콘솔 — 이미지 설명 화면의 상태 댓글 표 「재처리」 단추.

여기서 하지 않는 것: 모델 호출. 요청은 줄을 세울 뿐이고, 다음 15분 배치가 권한·비용·
무료 한도·정본을 **전부 다시** 본 뒤에 보낸다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: 스키마 CHECK 와 같은 값. 원 호출 포함 최대 3번 보낸다.
MAX_RETRY = 2

#: 함수가 돌려주는 결과 코드.
REQUESTED = "requested"
CODES = frozenset({REQUESTED, "not_failed", "already_pending", "limit_reached", "not_found"})

_WORKSPACE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CHANNEL = re.compile(r"^[CG][A-Z0-9]{8,31}$")
_TS = re.compile(r"^[0-9]{1,20}\.[0-9]{1,9}$")
_FILE = re.compile(r"^F[A-Z0-9]{8,31}$")
_REQUESTER = re.compile(r"^[A-Za-z0-9._%+@-]{1,254}$")

#: 스레드 답글로 받는 말. 공백·끝 문장부호를 지운 뒤 **통째로** 같아야 한다 —
#: 「재처리 비용이 얼마죠?」 같은 대화가 요청이 되면 안 된다.
_COMMANDS = frozenset(
    {
        "재처리",
        "재처리해줘",
        "재처리해주세요",
        "재처리요청",
        "다시처리",
        "다시처리해줘",
        "다시처리해주세요",
    }
)
_TRAILING = re.compile(r"[.!?~。…\s]+$")


class RetryRequestError(RuntimeError):
    """본문 없는 고정 코드."""


@dataclass(frozen=True)
class RetryResult:
    file_id: str
    code: str
    generation: int

    @property
    def requested(self) -> bool:
        return self.code == REQUESTED


def is_retry_command(text: object) -> bool:
    """스레드 답글이 재처리 요청인가. 멘션·공백·끝 문장부호만 걷어 낸다."""
    if not isinstance(text, str):
        return False
    said = re.sub(r"<@[A-Z0-9]+>", "", text)
    said = _TRAILING.sub("", said.strip())
    return re.sub(r"\s+", "", said) in _COMMANDS


def request_retry(
    connection,
    *,
    workspace: str,
    channel_id: str,
    message_ts: str,
    file_id: str = "",
    source: str,
    requested_by: str,
) -> list[RetryResult]:
    """재처리를 줄 세운다. ``file_id`` 가 비면 그 메시지의 이미지 전부를 본다."""
    if (
        not _WORKSPACE.fullmatch(workspace or "")
        or not _CHANNEL.fullmatch(channel_id or "")
        or not _TS.fullmatch(message_ts or "")
        or (file_id and not _FILE.fullmatch(file_id))
        or source not in {"slack", "console"}
        or not _REQUESTER.fullmatch(requested_by or "")
    ):
        raise RetryRequestError("retry_request_invalid")
    with connection.cursor() as cur:
        cur.execute(
            "SELECT retry_file_id, retry_code, retry_generation "
            "FROM image_description_request_retry(%s, %s, %s, %s, %s, %s)",
            (workspace, channel_id, message_ts, file_id or "", source, requested_by),
        )
        rows = cur.fetchall()
    out = []
    for row in rows:
        code = str(row["retry_code"] or "")
        out.append(
            RetryResult(
                file_id=str(row["retry_file_id"] or ""),
                code=code if code in CODES else "not_found",
                generation=int(row["retry_generation"] or 0),
            )
        )
    return out


def slack_reply(results: list[RetryResult]) -> str:
    """요청한 사람에게만 보이는 안내(ephemeral). 파일 이름·본문은 넣지 않는다."""
    asked = [r for r in results if r.requested]
    if asked:
        top = max(r.generation for r in asked)
        return (
            f"재처리 요청을 받았습니다(이미지 {len(asked)}개, {top}/{MAX_RETRY}회). "
            "다음 Vision 배치(15분 안)에서 다시 보내고, 상태 댓글이 결과로 바뀝니다."
        )
    codes = {r.code for r in results}
    if "already_pending" in codes:
        return "이미 재처리 대기 중입니다. 다음 Vision 배치(15분 안)를 기다려 주세요."
    if "limit_reached" in codes:
        return (
            f"이 이미지는 재처리 한도({MAX_RETRY}회)를 모두 썼습니다. "
            "관리 콘솔 담당자에게 확인을 요청해 주세요."
        )
    if "not_failed" in codes:
        return "재처리할 실패 이미지가 없습니다. Vision 처리가 실패한 이미지 스레드에서만 받습니다."
    return "이 스레드에는 Vision 상태 댓글이 달린 이미지가 없습니다."


__all__ = [
    "CODES",
    "MAX_RETRY",
    "REQUESTED",
    "RetryRequestError",
    "RetryResult",
    "is_retry_command",
    "request_retry",
    "slack_reply",
]
