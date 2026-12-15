"""채널 파일 탭 항목의 **판정**과 고정 사유 코드(B-113 단계 B 보완).

수집하지 않는다. 파일 탭 항목 하나를 보고 「받을 것인가, 왜 안 받는가」 만 정한다.
미리보기(dry-run)·실제 실행(apply)·복구 도구(`file_recovery.recover`)가 **같은 판정**을 쓴다 —
둘이 갈리면 미리보기가 센 분량과 실제로 받은 분량이 달라진다.

## 사유 코드는 고정 낱말이다

본문·파일명·사용자 ID 를 사유로 남기지 않는다. 콘솔·DB 는 이 낱말만 센다.

| 코드 | 무리 | 뜻 |
|---|---|---|
| `excluded_hwp` | 의도적 제외 | HWP/HWPX — 연결 metadata 만 남고 원본·변환본은 없다 |
| `excluded_bot_output` | 의도적 제외 | 봇·앱(우리 봇 포함)이 올린 파일, 승인 안 된 앱, 변환 앱의 PDF 아닌 형식 |
| `excluded_generated_canvas` | 의도적 제외 | TYBot 이 만든 답변 Canvas |
| `excluded_converter_unverified` | 의도적 제외 | 봇 업로드 PDF 인데 앱 ID 를 확실히 알 수 없음(공유 ts 가 하나가 아님·메시지를 못 찾음) |
| `permission_unconfirmed` | 권한 확인 실패 | 이 채널 공유·사람 업로더를 확인하지 못함 |
| `slack_error` | 일시적 장애 | Slack API 호출 실패(rate limit·네트워크 등) |
| `download_failed` | 일시적 장애 | 원본을 받지 못했거나 원본 해시를 확인하지 못함 |
| `not_searchable` | 대기 | 원본은 보관했지만 변환이 끝나지 않음(차단·실패·미지원) |
| `needs_review` | 대기 | 영수증 없는 기존 산출물 — 덮어쓰지 않고 사람이 본다 |
| `retry_exhausted` | 영구 실패 | 같은 파일이 `MAX_ATTEMPTS` 번 실패해 더는 앞자리를 차지하지 않는다 |
| `failed_other` | 실패 | 그 밖의 예외 |
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .converter_bots import CONVERTER_MARK, app_id_of, converted_document_message, converter_app_ids
from .files import collection_excluded

EXCLUDED_HWP = "excluded_hwp"
EXCLUDED_BOT = "excluded_bot_output"
EXCLUDED_CANVAS = "excluded_generated_canvas"
EXCLUDED_CONVERTER_UNVERIFIED = "excluded_converter_unverified"
PERMISSION_UNCONFIRMED = "permission_unconfirmed"
SLACK_ERROR = "slack_error"
DOWNLOAD_FAILED = "download_failed"
NOT_SEARCHABLE = "not_searchable"
NEEDS_REVIEW = "needs_review"
RETRY_EXHAUSTED = "retry_exhausted"
FAILED_OTHER = "failed_other"

#: 일부러 받지 않은 것 — 실패가 아니고 작업 상태를 partial 로 만들지 않는다.
EXCLUDED = frozenset({EXCLUDED_HWP, EXCLUDED_BOT, EXCLUDED_CANVAS, EXCLUDED_CONVERTER_UNVERIFIED})
#: 다시 해 볼 만한 실패. 원장(`file_sweep`)이 횟수를 세고 뒤로 보낸다.
RETRYABLE = frozenset(
    {PERMISSION_UNCONFIRMED, SLACK_ERROR, FAILED_OTHER, EXCLUDED_CONVERTER_UNVERIFIED}
)
#: 남은 일이 있다 — 작업을 succeeded 로 끝내지 않는다.
PENDING = frozenset({NOT_SEARCHABLE, NEEDS_REVIEW})
FAILURES = frozenset(
    {PERMISSION_UNCONFIRMED, SLACK_ERROR, DOWNLOAD_FAILED, FAILED_OTHER, RETRY_EXHAUSTED}
)
ALL = EXCLUDED | RETRYABLE | PENDING | FAILURES

#: 분류 결과(사유가 아닌 것). 큐에 들어가 복구 도구로 간다.
HUMAN = "human"
HWP = "hwp"
CONVERTER = "converter"

_USER = re.compile(r"[UW][A-Z0-9]+")


def refusal(reason: str, message: str) -> PermissionError:
    """사유 코드를 단 `PermissionError`. 기존 호출부의 예외 이름(`PermissionError`)은 그대로다."""
    exc = PermissionError(message)
    exc.reason = reason  # type: ignore[attr-defined]
    return exc


class SlackUnavailable(RuntimeError):
    """Slack 호출이 실패했다 — 권한이 없다는 뜻이 아니다. 다음 회차에 다시 본다."""

    reason = SLACK_ERROR


def reason_of(exc: BaseException) -> str:
    """복구 중 예외 → 사유 코드. 사유가 달린 예외가 먼저다."""
    reason = getattr(exc, "reason", "")
    if reason in ALL:
        return reason
    module = type(exc).__module__ or ""
    if module.startswith("slack_sdk"):
        return SLACK_ERROR
    if isinstance(exc, PermissionError):
        # 복구 도구의 기존 거절 문장(시험이 문장을 계약으로 본다) → 의도적 제외.
        text = str(exc)
        if text.startswith("bot-generated files") or text.endswith("(bot account)"):
            return EXCLUDED_BOT
        return PERMISSION_UNCONFIRMED
    return FAILED_OTHER


def status_reason(status: str) -> str:
    """복구 도구의 결과 코드 → 사유 코드(성공·계획은 빈 문자열)."""
    return {
        "hwp-excluded": EXCLUDED_HWP,
        "original-unverified": DOWNLOAD_FAILED,
        "retained-not-searchable": NOT_SEARCHABLE,
        "existing-needs-review": NEEDS_REVIEW,
        "incomplete-needs-review": NEEDS_REVIEW,
        "reconversion-requires-receipt": NEEDS_REVIEW,
    }.get(status, "")


def _filetype(raw: dict) -> str:
    name = str(raw.get("name") or raw.get("title") or "")
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return suffix or str(raw.get("filetype") or "").lower()


def is_pdf(raw: dict) -> bool:
    return _filetype(raw) == "pdf"


@dataclass
class UserLookup:
    """업로더 판정 캐시 — 한 회차에 같은 사람을 두 번 묻지 않는다."""

    client: object
    cache: dict | None = None

    def kind(self, user_id: str) -> str:
        """`human` · `bot` · `unknown`. Slack 오류는 `SlackUnavailable`."""
        if self.cache is None:
            self.cache = {}
        if user_id in self.cache:
            return self.cache[user_id]
        try:
            user = self.client.users_info(user=user_id).get("user") or {}
        except Exception as exc:
            raise SlackUnavailable("users.info failed") from exc
        if user.get("id") != user_id:
            value = "unknown"
        elif user.get("is_bot") is True or user.get("is_app_user") is True:
            value = "bot"
        elif user.get("is_bot") is False and user_id != "USLACKBOT":
            value = "human"
        else:
            value = "unknown"
        self.cache[user_id] = value
        return value


def classify(
    raw: dict,
    *,
    excluded_users: set[str],
    users: UserLookup,
    converter_ids: frozenset[str] | None = None,
) -> str:
    """파일 탭 항목 하나 → `human`·`hwp`·`converter` 또는 사유 코드.

    목록 항목(`files.list`)에 있는 것과 업로더 조회만 본다 — 내려받지 않는다.
    `converter` 는 「승인된 변환 앱일 수 있는 봇 PDF」 다. 실제 승인은 `verify_converter` 가
    공유 메시지로 확인한다(메시지 수집과 같은 판정).
    """
    from .channel_files import _generated_canvas

    if _generated_canvas(raw):
        return EXCLUDED_CANVAS
    uploader = str(raw.get("user") or "")
    ids = converter_app_ids() if converter_ids is None else converter_ids
    botlike = bool(raw.get("bot_id")) or uploader in excluded_users or uploader == "USLACKBOT"
    if not botlike:
        if not _USER.fullmatch(uploader):
            return PERMISSION_UNCONFIRMED
        kind = users.kind(uploader)
        if kind == "unknown":
            return PERMISSION_UNCONFIRMED
        botlike = kind == "bot"
    if botlike:
        # 우리 봇의 출력은 어떤 형식이든 받지 않는다. 다른 앱의 PDF 만 변환 앱 후보다.
        if uploader in excluded_users or not ids or not is_pdf(raw):
            return EXCLUDED_BOT
        return CONVERTER
    if collection_excluded(str(raw.get("filetype") or ""), str(raw.get("name") or "")):
        return HWP
    return HUMAN


@dataclass(frozen=True)
class ConverterProof:
    """승인된 변환 앱의 PDF 라는 증거 — 공유 메시지 좌표와 그 메시지의 App ID."""

    app_id: str
    share_ts: str


def verify_converter(client, channel_id: str, raw: dict) -> ConverterProof:
    """봇이 올린 PDF 가 **승인된 rhwp 앱**의 것인지 메시지 수집과 같은 규칙으로 확인한다.

    - 파일 정보의 이 채널 공유 메시지 ts 가 **정확히 하나**여야 한다(`file_freshness.unique_share_ts`)
    - 그 메시지를 Slack 에서 다시 읽고 `converter_bots.converted_document_message` 에 넣는다 —
      메시지 수집이 쓰는 판정 그대로다(DB 승인 App ID·PDF 만·봇 문장은 버림)
    - 결과 메시지에 이 파일 ID 가 있어야 한다

    하나라도 확실하지 않으면 받지 않는다(`excluded_converter_unverified`). 앱 ID 는 알지만 승인
    목록에 없으면 `excluded_bot_output`. 사람 업로드로 위장하지 않는다.
    """
    from .file_freshness import channel_share_ts

    file_id = str(raw.get("id") or "")
    found = channel_share_ts(raw, channel_id)
    if len(found) != 1:
        raise refusal(EXCLUDED_CONVERTER_UNVERIFIED, "converter share message is not unique")
    share_ts = found[0]
    thread_ts = ""
    for visibility in ("public", "private"):
        for entry in ((raw.get("shares") or {}).get(visibility) or {}).get(channel_id) or []:
            if isinstance(entry, dict) and str(entry.get("ts") or "") == share_ts:
                thread_ts = str(entry.get("thread_ts") or "")
    try:
        if thread_ts and thread_ts != share_ts:
            res = client.conversations_replies(
                channel=channel_id,
                ts=thread_ts,
                latest=share_ts,
                oldest=share_ts,
                inclusive=True,
                limit=2,
            )
        else:
            res = client.conversations_history(
                channel=channel_id,
                latest=share_ts,
                oldest=share_ts,
                inclusive=True,
                limit=1,
            )
    except Exception as exc:
        raise SlackUnavailable("share message lookup failed") from exc
    message = next(
        (m for m in (res.get("messages") or []) if str(m.get("ts") or "") == share_ts), None
    )
    if message is None:
        raise refusal(EXCLUDED_CONVERTER_UNVERIFIED, "converter share message not found")
    kept = converted_document_message(message)
    if kept is None:
        if not app_id_of(message):
            raise refusal(EXCLUDED_CONVERTER_UNVERIFIED, "converter app id is unknown")
        raise refusal(EXCLUDED_BOT, "app is not an approved converter")
    if file_id not in {str(f.get("id") or "") for f in kept.get("files") or []}:
        raise refusal(EXCLUDED_CONVERTER_UNVERIFIED, "file is not in the converter message")
    return ConverterProof(app_id=str(kept[CONVERTER_MARK]), share_ts=share_ts)
