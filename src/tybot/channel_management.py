"""표준 Slack 업무 채널 생성·이름 변경 지원.

채널 메시지 원문과 섞이지 않도록 생성 요청자 정보는 STATE_DIR 아래에 둔다. Slack의
Channel Manager를 대체하는 권한이 아니라, 봇의 이름 변경 API를 누가 사용할 수 있는지
제한하는 최소 권한 기록이다.
"""
from __future__ import annotations

import contextlib
import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .channels import COLLECT_PREFIXES, PREFIX_ALIASES, ChannelSpec, parse
from .orgsearch import OrgHit, decode_value, option

logger = logging.getLogger("tybot.channel_management")

_OWNER_LOCK = threading.Lock()
_SPACE_RE = re.compile(r"\s+")
_CODE_RE = re.compile(r"^[0-9A-Za-z]+$")
_CHANNEL_PREFIX = {"본사팀": "팀"}

# 한 번에 만들 수 있는 채널 수.
# 상한을 두는 이유는 두 가지다. 오타로 줄바꿈이 잔뜩 들어간 입력이 그대로 실행되는 것을
# 막고, Slack 의 채널 생성 호출이 분당 제한에 걸려 절반만 만들어지는 상태를 피한다.
MAX_BATCH = 10
_ORG_BLOCK_IDS = {
    "본부": "org_hq",
    "실": "org_div",
    "본사팀": "org_team",
    "현장": "org_site",
    "업무": "org_task",
}


# 검토자·발송 시각 입력 칸. **생성 모달과 수정 모달이 같은 이름을 쓴다** -
# 갈리면 한쪽 제출이 조용히 「검토자 없음」 으로 읽힌다.
REVIEWER_BLOCK = "reviewers"
SEND_AT_BLOCK = "send_at"
SCHEDULE_KIND_BLOCK = "schedule_kind"
SCHEDULE_WEEKDAY_BLOCK = "schedule_weekday"
#: 일정 안내 블록. 입력이 아니라 읽기 전용이다(B-88).
SCHEDULE_NOTICE_BLOCK = "review_schedule_notice"

_SHORT_WEEKDAYS = "월화수목금토일"


#: 사람 검토가 퇴역한 뒤(B-107) 일정 자리에 보이는 안내.
AUTO_DIGEST_NOTICE = (
    "*채널 요약* — 봇이 매일 자동으로 만듭니다. 사람 승인 단계는 없고, 요약 항목은 "
    "원문 링크를 달고 원문이 고쳐지면 다시 만듭니다."
)


def review_retired() -> bool:
    """사람 요약 검토가 퇴역했나(B-107 · `summary_review.RETIRED`).

    퇴역 뒤에도 검토자 칸을 보이면 사람은 그 칸이 무언가를 한다고 믿는다 — 생성
    화면은 검토자를 **필수**로 요구하면서 「없으면 요약이 반영되지 않는다」 고까지 했다.
    함수 안에서 불러온다(`summary_review` 가 무거운 모듈을 끌어온다).
    """
    from . import summary_review

    return bool(getattr(summary_review, "RETIRED", False))


def global_review_label() -> str:
    """화면과 상태에 보이는 **유일한** 일정 문구.

    **실행 판단과 같은 상수에서 만든다**(`daily_review.GLOBAL_REVIEW_*`). 문구를
    따로 적어 두면 정책이 바뀌는 날 실행만 바뀌고 화면은 옛 시각을 말한다 —
    지금 고치는 고장과 같은 모양이 반대 방향으로 다시 생긴다.

    함수 안에서 불러온다. `daily_review` 가 이 모듈을 (함수 안에서) 쓰므로, 위에서
    불러오면 둘 중 하나를 고치는 날 순환 import 가 된다.
    """
    from .daily_review import GLOBAL_REVIEW_AT, GLOBAL_REVIEW_WEEKDAYS

    days = "·".join(_SHORT_WEEKDAYS[day] for day in sorted(GLOBAL_REVIEW_WEEKDAYS))
    return f"매주 {days} {GLOBAL_REVIEW_AT:%H:%M} KST"

#: DB 호환용 기본값. **실행에 쓰이지 않는다.**
LEGACY_SCHEDULE_KIND = "daily"
LEGACY_SEND_AT = "08:00"
MANAGER_BLOCK = "channel_managers"

_WEEKDAYS = (
    ("월요일", "0"), ("화요일", "1"), ("수요일", "2"), ("목요일", "3"),
    ("금요일", "4"), ("토요일", "5"), ("일요일", "6"),
)


class ChannelNameError(ValueError):
    """모달의 특정 입력 블록에 표시할 채널명 오류."""

    def __init__(self, message: str, block_id: str) -> None:
        super().__init__(message)
        self.block_id = block_id


@dataclass(frozen=True)
class ChannelRequest:
    prefix: str
    org_name: str
    org_code: str
    task: str
    visibility: str = "private"
    members: tuple[str, ...] = ()
    # 요약 검토자와 보낼 시각. **생성 시점에 정한다** — 나중에 정하게 두면
    # 안 정한 채널이 쌓이면 요약 후보가 아무에게도 가지 않고 반영되지 않는다.
    reviewers: tuple[str, ...] = ()
    send_at: str = "08:00"
    schedule_kind: str = "daily"
    weekday: int | None = None

    @property
    def name(self) -> str:
        return build_channel_name(self.prefix, self.org_name, self.org_code, self.task)


def _piece(value: str) -> str:
    return _SPACE_RE.sub("-", (value or "").strip())


def build_channel_name(prefix: str, org_name: str, org_code: str, task: str) -> str:
    """사람이 입력한 네 항목을 수집 규칙에 맞는 Slack 채널명으로 조립한다."""
    prefix = (prefix or "").strip()
    org_name = _piece(org_name)
    org_code = (org_code or "").strip().upper()
    task = _piece(task)

    if prefix not in COLLECT_PREFIXES:
        raise ChannelNameError("조직 구분을 선택해 주세요.", "prefix")
    if not org_name:
        raise ChannelNameError("조직명을 입력해 주세요.", "org_name")
    if "_" in org_name or "#" in org_name:
        raise ChannelNameError("조직명에는 밑줄(_)이나 #을 사용할 수 없습니다.", "org_name")
    if not _CODE_RE.fullmatch(org_code):
        raise ChannelNameError("조직코드는 영문과 숫자만 입력해 주세요.", "org_code")
    if not task:
        raise ChannelNameError("업무명을 입력해 주세요.", "task")
    if "#" in task:
        raise ChannelNameError("업무명에는 #을 사용할 수 없습니다.", "task")

    channel_prefix = _CHANNEL_PREFIX.get(prefix, prefix)
    name = f"{channel_prefix}-{org_name}_{org_code}-{task}"
    if len(name) > 80:
        raise ChannelNameError("채널명이 80자를 넘습니다. 조직명이나 업무명을 줄여 주세요.", "task")
    if parse(name) is None:
        raise ChannelNameError("표준 채널명으로 만들 수 없는 입력입니다.", "task")
    return name


def parse_tasks(raw: str) -> list[str]:
    """업무명 입력을 여러 개로 나눈다. 줄바꿈과 쉼표를 모두 구분자로 본다.

    초기 구축 때는 조직은 같고 업무만 다른 채널을 한꺼번에 만드는 일이 잦다.
    그때마다 모달을 다시 여는 것은 같은 값을 여러 번 고르게 만든다.

    **중복은 조용히 지우지 않고 막는다.** 같은 이름이 두 번 들어오면 두 번째는
    Slack 이 `name_taken` 으로 거절하는데, 그러면 "일부만 만들어졌다" 는 결과가
    나오고 사람이 무엇이 빠졌는지 되짚어야 한다. 만들기 전에 알려주는 편이 낫다.
    """
    parts = [chunk.strip() for line in (raw or "").splitlines()
             for chunk in line.split(",")]
    tasks = [p for p in parts if p]
    if not tasks:
        raise ChannelNameError("업무명을 입력해 주세요.", "task")

    seen: set[str] = set()
    for task in tasks:
        key = _piece(task).lower()
        if key in seen:
            raise ChannelNameError(
                f"업무명이 겹칩니다: {task}. 같은 채널을 두 번 만들 수 없습니다.", "task"
            )
        seen.add(key)

    if len(tasks) > MAX_BATCH:
        raise ChannelNameError(
            f"한 번에 {MAX_BATCH}개까지 만들 수 있습니다(지금 {len(tasks)}개). "
            "나눠서 만들어 주세요.",
            "task",
        )
    return tasks


def _selected(state: dict, block_id: str, action_id: str) -> dict:
    return state.get(block_id, {}).get(action_id, {})


def _selected_by_action(state: dict, action_id: str) -> tuple[str, dict]:
    for block_id, actions in state.items():
        if action_id in actions:
            return block_id, actions[action_id]
    return "", {}


def _review_schedule(state: dict) -> tuple[str, int | None]:
    """옛 입력이 있어도 **읽지 않는다** (B-88).

    실행 판단은 전역 정책이 한다(`daily_review.GLOBAL_REVIEW_*`). 화면에서 읽어
    저장하면 DB 에 「이 채널은 매일 09시」 라는 값이 계속 쌓이고, 다음 사람이
    그 값을 보고 그것이 실행된다고 믿는다.

    돌려주는 것은 **호환용 기본값**이다. 컬럼은 남아 있고 값은 무언가 들어가야
    한다. 옛 모달(배포 직전에 열려 있던 화면)이 제출돼도 그 값은 버려진다.
    """
    return LEGACY_SCHEDULE_KIND, None


def _schedule_blocks(schedule_kind: str = "daily", weekday: int | None = None) -> list[dict]:
    """요약 검토 일정을 **보여 주기만** 한다 (B-88).

    전에는 채널마다 주기와 시각을 고르게 했다. 2026-11-10 오너 결정으로 전역
    회차 하나(화·금 17:00 KST)로 묶였고, 그 뒤로 이 입력들은 **아무 데도 쓰이지
    않으면서 화면에만 남아 있었다.**

    그 상태가 가장 나쁘다. 사람은 고른 값이 먹는 줄 알고 「매일 09:00」 으로
    맞춰 두는데 DM 은 화·금 17시에 온다. 그러면 화면을 안 믿게 되고, 옆에 있는
    **진짜 설정(검토자)** 까지 같이 의심받는다.

    인자는 받되 쓰지 않는다 — 호출부와 옛 DB 값이 그대로 들어와도 깨지지 않게
    둔다.

    검토가 퇴역했으면(B-107) 검토 일정 대신 자동 요약 안내 한 줄만 보인다.
    """
    if review_retired():
        return [
            {
                "type": "context",
                "block_id": SCHEDULE_NOTICE_BLOCK,
                "elements": [{"type": "mrkdwn", "text": AUTO_DIGEST_NOTICE}],
            }
        ]
    return [
        {
            "type": "section",
            "block_id": SCHEDULE_NOTICE_BLOCK,
            "text": {
                "type": "mrkdwn",
                "text": f"*요약 검토 일정* — {global_review_label()}",
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        "전체 채널이 한 회차로 묶입니다. 채널별로 바꿀 수 없습니다. "
                        "기한 안에 검토하지 않은 후보는 자동으로 봇 요약이 됩니다."
                    ),
                }
            ],
        },
    ]


def request_from_view(view: dict, *, include_channel_options: bool) -> ChannelRequest:
    """Slack view_submission을 채널 요청으로 바꾼다.

    조직코드는 사용자가 입력하지 않는다. 조직 검색 선택값에서 코드와 이름을 함께 읽는다.
    """
    state = (view.get("state") or {}).get("values") or {}
    prefix = (_selected(state, "prefix", "prefix").get("selected_option") or {}).get(
        "value", ""
    )
    org_block_id, org_action = _selected_by_action(state, "org")
    selected_org = org_action.get("selected_option") or {}
    org_code, _derived_prefix, org_name = decode_value(selected_org.get("value", ""))
    if not org_code or not org_name:
        raise ChannelNameError(
            "조직명을 검색해 목록에서 선택해 주세요.", org_block_id or "org_team"
        )
    task = _selected(state, "task", "task").get("value", "")
    visibility = "private"
    members: tuple[str, ...] = ()
    # 생성 화면에만 있는 값들. 기본값을 **여기서** 정해 둔다 - `if` 안에서만
    # 만들면 다른 화면의 제출에서 이름 조립이 UnboundLocalError 로 터진다.
    reviewers: tuple[str, ...] = ()
    send_at = "08:00"
    schedule_kind = "daily"
    weekday = None
    if include_channel_options:
        visibility = (
            _selected(state, "visibility", "visibility").get("selected_option") or {}
        ).get("value", "private")
        members = tuple(
            _selected(state, "members", "members").get("selected_users") or ()
        )
        reviewers = tuple(
            _selected(state, REVIEWER_BLOCK, "reviewers").get("selected_users") or ()
        )
        if not reviewers and not review_retired():
            raise ChannelNameError(
                "검토 승인자를 한 명 이상 골라 주세요. 승인자가 없으면 요약이 "
                "반영되지 않습니다.",
                REVIEWER_BLOCK,
            )
        # 시각을 화면에서 읽지 않는다(B-88). 옛 모달이 제출돼도 버린다.
        send_at = LEGACY_SEND_AT
        schedule_kind, weekday = _review_schedule(state)
    request = ChannelRequest(
        prefix, org_name, org_code, task, visibility, members, reviewers, send_at,
        schedule_kind, weekday,
    )
    _ = request.name
    return request


def requests_from_view(view: dict) -> list[ChannelRequest]:
    """채널 생성 제출을 요청 목록으로 바꾼다. 업무명 줄 수만큼 나온다.

    구분·조직·공개범위·참여자는 모두 같고 업무명만 다르다. 이름 조립은
    `ChannelRequest.name` 이 하므로 여기서 규칙을 다시 쓰지 않는다.
    """
    base = request_from_view(view, include_channel_options=True)
    state = (view.get("state") or {}).get("values") or {}
    tasks = parse_tasks(_selected(state, "task", "task").get("value", ""))

    out = [
        ChannelRequest(base.prefix, base.org_name, base.org_code, task,
                       base.visibility, base.members,
                       base.reviewers, base.send_at, base.schedule_kind, base.weekday)
        for task in tasks
    ]
    # 이름까지 조립해 봐야 규칙 위반이 여기서 드러난다. 만들다가 중간에 실패하면
    # 절반만 만들어진 상태로 끝난다.
    names = [r.name for r in out]
    if len(set(names)) != len(names):
        raise ChannelNameError("같은 채널명이 두 번 나옵니다.", "task")
    return out


def selected_prefix(view: dict, *, default: str = "본사팀") -> str:
    """지금 고른 구분. 구분이 바뀔 때 화면을 다시 그리는 데 쓴다."""
    state = (view.get("state") or {}).get("values") or {}
    picked = (_selected(state, "prefix", "prefix").get("selected_option") or {}).get("value")
    return picked or default


def action_prefix(body: dict, *, default: str = "본사팀") -> str:
    """block_actions의 방금 선택한 구분을 읽는다.

    Slack은 action payload와 view.state를 함께 보내지만 view.state에는 변경 전 값이
    남을 수 있다. 화면을 다시 그릴 때는 actions의 새 값을 우선해야 한다.
    """
    actions = body.get("actions") or []
    selected = (actions[0].get("selected_option") or {}) if actions else {}
    picked = str(selected.get("value") or "")
    if picked in COLLECT_PREFIXES:
        return picked
    return selected_prefix(body.get("view") or {}, default=default)


def typed_task(view: dict) -> str:
    """다시 그릴 때 이미 입력한 업무명을 잃지 않게 한다."""
    state = (view.get("state") or {}).get("values") or {}
    return _selected(state, "task", "task").get("value", "") or ""


def _name_inputs(
    spec: ChannelSpec | None = None,
    *,
    prefix: str = "본사팀",
    defaults: dict | None = None,
    dispatch_prefix: bool = True,
    multi_task: bool = False,
) -> list[dict]:
    """구분·조직 검색·업무명을 받는다. 조직코드는 검색 선택값 안에 숨긴다."""
    options = [
        {"text": {"type": "plain_text", "text": p}, "value": p}
        for p in ("본부", "실", "본사팀", "현장", "업무")
    ]
    # 예전 이름으로 만들어진 채널을 이름 변경할 때 목록에 없는 값이 오지 않게 옮긴다.
    picked = PREFIX_ALIASES.get(prefix, prefix)
    if picked not in {o["value"] for o in options}:
        picked = "본사팀"

    hit = (defaults or {}).get(picked)
    selected_org = OrgHit(spec.org_code, spec.org_name) if spec else hit
    org_block_id = _ORG_BLOCK_IDS[picked]

    return [
        {
            "type": "input",
            "block_id": "prefix",
            # 고르는 즉시 아래 두 칸을 다시 채운다. 이 값이 없으면 Slack 이
            # 선택 사실을 서버에 보내지 않아 자동 채움이 동작하지 않는다.
            "dispatch_action": dispatch_prefix,
            "label": {"type": "plain_text", "text": "조직 구분"},
            "element": {
                "type": "static_select",
                "action_id": "prefix",
                "options": options,
                "initial_option": next(o for o in options if o["value"] == picked),
            },
            "hint": {
                "type": "plain_text",
                "text": "본부 > 본사팀 > 현장, 또는 실 > 본사팀. "
                        "업무는 조직이 아니라 다른 팀과 협업할 때 쓰는 채널이며, "
                        "주관 팀의 조직코드를 그대로 씁니다.",
            },
        },
        {
            "type": "input",
            # views.update는 block_id/action_id가 같으면 기존 선택을 보존한다.
            # 구분마다 block_id를 바꿔야 전산팀 → 경영본부 초기값이 실제로 반영된다.
            "block_id": org_block_id,
            "label": {"type": "plain_text", "text": "조직명"},
            "element": {
                "type": "external_select",
                "action_id": "org",
                "min_query_length": 1,
                "placeholder": {"type": "plain_text", "text": "조직명 또는 코드로 검색"},
                **({"initial_option": option(selected_org)} if selected_org else {}),
            },
            "hint": {
                "type": "plain_text",
                "text": "조직코드는 선택한 조직에서 자동으로 적용됩니다.",
            },
        },
        {
            "type": "input",
            "block_id": "task",
            "label": {
                "type": "plain_text",
                "text": "업무명" + (f" (한 줄에 하나, 최대 {MAX_BATCH}개)"
                                   if multi_task else ""),
            },
            "element": {
                "type": "plain_text_input",
                "action_id": "task",
                # 생성에서만 여러 줄을 받는다. 이름 변경은 채널 하나를 고치는 것이라
                # 여러 줄을 받으면 무엇이 되는지 알 수 없다.
                **({"multiline": True} if multi_task else {}),
                "placeholder": {
                    "type": "plain_text",
                    "text": ("예: 주간회의\n안전점검\n기성청구"
                             if multi_task else "예: 주간회의"),
                },
                **({"initial_value": spec.task} if spec else {}),
            },
            **({
                "hint": {
                    "type": "plain_text",
                    "text": "여러 개를 적으면 조직·공개범위·참여자는 같고 "
                            "업무명만 다른 채널이 한꺼번에 만들어집니다. "
                            "쉼표로 나눠도 됩니다.",
                },
            } if multi_task else {}),
        },
    ]


def create_modal(
    private_metadata: str,
    *,
    prefix: str = "본사팀",
    defaults: dict | None = None,
    task: str = "",
    default_reviewer: str = "",
    reviewers: tuple[str, ...] | None = None,
    schedule_kind: str = "daily",
    weekday: int | None = None,
) -> dict:
    """전역 바로가기와 `/채널 생성`이 공유하는 생성 모달.

    구분이 바뀔 때 이 함수로 다시 만들어 `views_update` 한다. 그래서 이미 입력한
    업무명(`task`)을 인자로 받아 되살린다 — 다시 그렸다고 입력이 사라지면 안 된다.
    """
    blocks = _name_inputs(prefix=prefix, defaults=defaults, multi_task=True)
    initial_reviewers = (
        list(reviewers)
        if reviewers is not None
        else ([default_reviewer] if default_reviewer else [])
    )
    if task:
        blocks[-1]["element"]["initial_value"] = task
    blocks.extend(
        [
            {
                "type": "input",
                "block_id": "visibility",
                "label": {"type": "plain_text", "text": "공개 범위"},
                "element": {
                    "type": "radio_buttons",
                    "action_id": "visibility",
                    "options": [
                        {
                            "text": {"type": "plain_text", "text": "비공개"},
                            "value": "private",
                        },
                        {
                            "text": {"type": "plain_text", "text": "공개"},
                            "value": "public",
                        },
                    ],
                    "initial_option": {
                        "text": {"type": "plain_text", "text": "비공개"},
                        "value": "private",
                    },
                },
            },
            {
                "type": "input",
                "block_id": "members",
                "optional": True,
                "label": {"type": "plain_text", "text": "추가 참여자"},
                "element": {
                    "type": "multi_users_select",
                    "action_id": "members",
                    "placeholder": {"type": "plain_text", "text": "나중에 초대해도 됩니다"},
                },
            },
            *_schedule_blocks(schedule_kind, weekday),
            # 검토 승인자는 **필수**다. 선택으로 두면 요약 후보가 아무에게도 가지 않고
            # 반영되지 않는다. 기본값은 만든 사람 자신이다. 검토가 퇴역했으면(B-107) 뺀다.
            *([] if review_retired() else [{
                "type": "input",
                "block_id": REVIEWER_BLOCK,
                "label": {"type": "plain_text", "text": "검토 승인자"},
                "element": {
                    "type": "multi_users_select",
                    "action_id": "reviewers",
                    "placeholder": {"type": "plain_text", "text": "검토 승인자를 고르세요"},
                    **({"initial_users": initial_reviewers} if initial_reviewers else {}),
                },
                "hint": {
                    "type": "plain_text",
                    "text": "봇이 만든 요약 후보를 선택한 주기에 이 사람에게 DM 으로 보냅니다. "
                            "확인한 것만 반영됩니다.",
                },
            }]),
        ]
    )
    return {
        "type": "modal",
        "callback_id": "tybot_create_channel",
        "private_metadata": private_metadata,
        "title": {"type": "plain_text", "text": "업무 채널 만들기"},
        "submit": {"type": "plain_text", "text": "만들기"},
        "close": {"type": "plain_text", "text": "취소"},
        "blocks": blocks,
    }


def rename_modal(private_metadata: str, spec: ChannelSpec) -> dict:
    return {
        "type": "modal",
        "callback_id": "tybot_rename_channel",
        "private_metadata": private_metadata,
        "title": {"type": "plain_text", "text": "채널 이름 변경"},
        "submit": {"type": "plain_text", "text": "변경"},
        "close": {"type": "plain_text", "text": "취소"},
        # 이름변경은 제출 시 선택값을 읽으면 된다. 여기서 prefix 액션을 보내면
        # 생성 모달 전용 views_update 핸들러가 화면을 생성 모달로 바꿔 버린다.
        "blocks": _name_inputs(spec, dispatch_prefix=False),
    }


# --- `/채널 수정` — 한 화면에서 이름·검토자·시각 ------------------------------
#
# 전에는 `/채널 이름변경` 과 `/채널 검토자` 가 따로였고, 이름 변경은 **현재 이름이
# 표준 형식일 때만** 열렸다. 그래서 정작 규칙 밖 이름을 고치려는 사람이 막혔다.
# 여기서는 이름 칸을 **선택 입력**으로 두고, 채운 것만 바꾼다.
EDIT_CALLBACK = "tybot_edit_channel"

@dataclass(frozen=True)
class ChannelEdit:
    """`/채널 수정` 제출 결과. 비어 있는 항목은 **바꾸지 않는다는 뜻**이다."""

    name: str = ""
    reviewers: tuple[str, ...] = ()
    send_at: str = ""
    schedule_kind: str = "daily"
    weekday: int | None = None
    # 검토자 칸을 비워서 제출했는가. 「그대로 두기」 와 「전부 해제」 를 가른다 —
    # 이 둘을 섞으면 실수로 검토가 멈추고 아무 표시도 안 난다.
    clear_reviewers: bool = False
    managers: tuple[str, ...] = ()
    # 담당자 입력란은 개설자나 Workspace Admin에게만 보인다. 블록이 없는
    # 제출을 전부 해제로 읽지 않도록 검토자와 같은 방식으로 구분한다.
    clear_managers: bool = False

    @property
    def renames(self) -> bool:
        return bool(self.name)


def edit_modal(
    private_metadata: str,
    *,
    spec: ChannelSpec | None,
    current_name: str = "",
    reviewers: tuple[str, ...] = (),
    send_at: str = "08:00",
    schedule_kind: str = "daily",
    weekday: int | None = None,
    managers: tuple[str, ...] | None = None,
    defaults: dict | None = None,
) -> dict:
    """이름·검토자·시각을 한 화면에서 고친다.

    이름 칸은 **선택 입력**이다. 검토자만 바꾸려는 사람에게 조직 검색을 강요하면,
    그 사람은 검토자 지정을 포기한다.
    """
    name_blocks = _name_inputs(
        spec,
        prefix=spec.prefix if spec else "본사팀",
        defaults=defaults,
        dispatch_prefix=False,
    )
    # 이름은 안 건드려도 된다. `prefix` 는 항상 초기값이 있어 비울 수 없으므로
    # 조직·업무만 선택으로 둔다 — 이름 변경은 그 둘이 다 채워졌을 때만 한다.
    for block in name_blocks:
        if block["block_id"] != "prefix":
            block["optional"] = True

    where = current_name or (spec.raw if spec else "")
    head = (
        f"*{where}*" if where else "*채널 수정*"
    ) + "\n이름은 바꿀 때만 채우세요. 검토 승인자만 고쳐도 됩니다."
    if spec is None and where:
        head += (
            "\n\n🔴 지금 이름이 표준 형식이 아니어서 **이 채널은 수집되지 않습니다.** "
            "조직과 업무명을 고르면 표준 이름으로 바꿉니다."
        )

    manager_blocks: list[dict] = []
    if managers is not None:
        manager_blocks = [
            {
                "type": "input",
                "block_id": MANAGER_BLOCK,
                "optional": True,
                "label": {"type": "plain_text", "text": "채널 관리자"},
                "element": {
                    "type": "multi_users_select",
                    "action_id": "channel_managers",
                    "placeholder": {"type": "plain_text", "text": "채널 관리자를 고르세요"},
                    **({"initial_users": list(managers)} if managers else {}),
                },
                "hint": {
                    "type": "plain_text",
                    "text": "선택한 사람은 이 채널의 이름과 검토 설정을 수정할 수 있습니다. "
                            "비우고 저장하면 위임된 담당자를 모두 해제합니다.",
                },
            },
        ]

    return {
        "type": "modal",
        "callback_id": EDIT_CALLBACK,
        "private_metadata": private_metadata,
        "title": {"type": "plain_text", "text": "채널 수정"},
        "submit": {"type": "plain_text", "text": "저장"},
        "close": {"type": "plain_text", "text": "취소"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": head}},
            {"type": "divider"},
            *name_blocks,
            *manager_blocks,
            {"type": "divider"},
            *_schedule_blocks(schedule_kind, weekday),
            # 검토가 퇴역했으면(B-107) 칸을 뺀다. 칸이 없던 제출은 `edit_from_view` 가
            # 「그대로 두기」 로 읽으므로 옛 검토자 행은 지워지지 않는다(롤백용 보존).
            *([] if review_retired() else [{
                "type": "input",
                "block_id": REVIEWER_BLOCK,
                "optional": True,
                "label": {"type": "plain_text", "text": "검토 승인자"},
                "element": {
                    "type": "multi_users_select",
                    "action_id": "reviewers",
                    "placeholder": {"type": "plain_text", "text": "검토 승인자를 고르세요"},
                    **({"initial_users": list(reviewers)} if reviewers else {}),
                },
                "hint": {
                    "type": "plain_text",
                    "text": "검토 승인자가 없으면 요약을 반영하지 않습니다. 첨부 변환 상세는 "
                            "관리 콘솔에서 확인합니다. 비우고 저장하면 전부 해제됩니다.",
                },
            }]),
        ],
    }


def edit_from_view(view: dict) -> ChannelEdit:
    """`/채널 수정` 제출을 읽는다.

    이름은 **조직과 업무명이 둘 다 채워졌을 때만** 조립한다. 하나만 채운 것은
    실수이므로 그 칸에 오류를 붙여 되돌려 준다 — 조용히 무시하면 사람은 바꿨다고
    믿고 나간다.
    """
    state = (view.get("state") or {}).get("values") or {}
    prefix = (_selected(state, "prefix", "prefix").get("selected_option") or {}).get(
        "value", ""
    )
    org_block_id, org_action = _selected_by_action(state, "org")
    selected_org = org_action.get("selected_option") or {}
    org_code, _derived, org_name = decode_value(selected_org.get("value", ""))
    task = (_selected(state, "task", "task").get("value") or "").strip()

    picked_org = bool(org_code and org_name)
    name = ""
    if picked_org and task:
        name = build_channel_name(prefix, org_name, org_code, task)
    elif picked_org and not task:
        raise ChannelNameError("업무명을 적어 주세요.", "task")
    elif task and not picked_org:
        raise ChannelNameError(
            "조직명을 검색해 목록에서 선택해 주세요.", org_block_id or "org_team"
        )

    reviewer_action = _selected(state, REVIEWER_BLOCK, "reviewers")
    picked = tuple(reviewer_action.get("selected_users") or ())
    # 검토자 칸이 화면에 있었는가. 없던 화면(옛 모달)의 제출을 「전부 해제」 로
    # 읽으면 검토가 조용히 멈춘다.
    had_block = REVIEWER_BLOCK in state
    # 시각을 화면에서 읽지 않는다(B-88). 옛 모달이 제출돼도 버린다.
    #
    # 빈 값은 「바꾸지 않음」 이 **아니다.** 검토자를 저장하면
    # `reviewers.parse_send_at("")` 이 기본값으로 바꿔 DB 의 옛 시각을 덮는다.
    # 그 컬럼은 호환용이고 실행에 쓰이지 않으므로 덮여도 동작은 같다 — 다만
    # 「옛 채널별 시각이 DB 에 보존된다」 고 기대하면 틀린다.
    send_at = ""
    schedule_kind, weekday = _review_schedule(state)
    manager_action = _selected(state, MANAGER_BLOCK, "channel_managers")
    picked_managers = tuple(manager_action.get("selected_users") or ())
    had_manager_block = MANAGER_BLOCK in state

    return ChannelEdit(
        name=name,
        reviewers=picked,
        send_at=send_at,
        schedule_kind=schedule_kind,
        weekday=weekday,
        clear_reviewers=had_block and not picked,
        managers=picked_managers,
        clear_managers=had_manager_block and not picked_managers,
    )


class ChannelOwnerBusy(RuntimeError):
    """담당자 기록을 지금 쓸 수 없다. 기다리지 않고 사람에게 돌려준다."""


class ChannelOwnerStore:
    """TYBot 생성 채널의 최초 요청자와 위임된 수정 담당자를 기록한다.

    ## 잠금은 프로세스를 넘는다
    `threading.Lock` 은 **한 프로세스 안에서만** 유효하다. 봇(`tybot`)과 콘솔
    (`tybot-console`)은 다른 프로세스라, 콘솔이 쓰기 시작하면 이렇게 된다.

    ```
    콘솔   읽기 ──────── 쓰기(내 변경만 담긴 전체 파일)
    봇          읽기 ── 쓰기(내 변경만 담긴 전체 파일)
                                  ↑ 콘솔 변경이 사라진다
    ```

    원자적 교체는 **파일이 깨지는 것**만 막는다. 읽고-고치고-쓰는 사이의 분실은
    막지 못한다. 그래서 쓰기는 `lock.FileLock` 으로 프로세스 간에도 잠근다.

    못 잡으면 **실패로 답한다.** 조용히 덮어쓰면 다른 쪽 변경이 사라지고, 그건
    화면에 성공으로 보인다.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    @contextlib.contextmanager
    def _locked(self):
        """읽기-수정-쓰기 한 묶음. 같은 서버의 다른 프로세스도 기다린다."""
        from .lock import AlreadyRunning, FileLock, LockUnavailable

        with _OWNER_LOCK:          # 같은 프로세스 안의 스레드
            lock = FileLock(self.path.with_suffix(".lock"), label="채널 담당자")
            try:
                with lock:         # 다른 프로세스
                    yield
                    return
            except AlreadyRunning as exc:
                raise ChannelOwnerBusy(
                    "다른 작업이 채널 담당자 기록을 쓰는 중입니다. 잠시 후 다시 시도하세요."
                ) from exc
            except LockUnavailable as exc:
                # 락 파일을 못 만드는 환경(권한·읽기전용). 여기서 멈추면 봇이 채널을
                # 만들지 못한다. 스레드 락만으로 진행하고 그 사실을 남긴다.
                logger.warning("채널 담당자 파일 잠금을 쓸 수 없다(%s) — 스레드 락만 사용", exc)
            yield

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "channels": {}}
        if not isinstance(data.get("channels"), dict):
            return {"version": 1, "channels": {}}
        return data

    def record(self, workspace: str, channel_id: str, owner_user_id: str, name: str) -> None:
        with self._locked():
            data = self._read()
            key = f"{workspace}:{channel_id}"
            existing = data["channels"].get(key) or {}
            data["channels"][key] = {
                "owner_user_id": owner_user_id,
                "name": name,
                "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "manager_user_ids": list(existing.get("manager_user_ids") or []),
            }
            self._save(data)

    def record_if_missing(
        self, workspace: str, channel_id: str, owner_user_id: str, name: str
    ) -> bool:
        """Slack 개설자를 내부 기록이 비어 있을 때만 보충한다.

        기존 owner는 TYBot 생성 당시의 실제 요청자일 수 있다. Slack API에서는
        그 채널의 creator가 봇으로 보이므로, 역채움이 기존 값을 덮으면 권한을 잃는다.
        """
        if not workspace or not channel_id or not owner_user_id:
            return False
        with self._locked():
            data = self._read()
            key = f"{workspace}:{channel_id}"
            existing = data["channels"].get(key)
            row = existing if isinstance(existing, dict) else {}
            if row.get("owner_user_id"):
                return False
            row["owner_user_id"] = owner_user_id
            row["name"] = name
            row.setdefault("created_at", datetime.now(UTC).isoformat(timespec="seconds"))
            row.setdefault("manager_user_ids", [])
            row["owner_source"] = "slack_creator_backfill"
            data["channels"][key] = row
            version = data.get("version")
            data["version"] = max(version if isinstance(version, int) else 1, 2)
            self._save(data)
        return True

    def _save(self, data: dict) -> None:
        """원자적 교체. **호출자가 이미 잠금을 쥐고 있어야 한다.**"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def set_owner(
        self,
        workspace: str,
        channel_id: str,
        owner_user_id: str,
        *,
        set_by: str,
        name: str = "",
        overwrite: bool = False,
    ) -> bool:
        """담당자를 지정한다. 바꿨으면 `True`.

        **이미 담당자가 있으면 덮지 않는다**(`overwrite` 를 줘야 바뀐다). 기존 값은
        그 채널을 만든 실제 요청자일 수 있고, 덮으면 그 사람이 권한을 잃는다.

        위임 목록(`manager_user_ids`)은 건드리지 않는다 — 담당자를 바꾸는 것과
        위임을 거두는 것은 다른 결정이다.
        """
        owner = str(owner_user_id or "").strip()
        if not workspace or not channel_id or not owner:
            raise ValueError("워크스페이스·채널·담당자가 모두 필요합니다.")
        with self._locked():
            data = self._read()
            key = f"{workspace}:{channel_id}"
            row = data["channels"].get(key)
            row = row if isinstance(row, dict) else {}
            current = str(row.get("owner_user_id") or "")
            if current and not overwrite:
                return False
            if current == owner:
                return False
            row["owner_user_id"] = owner
            if name:
                row["name"] = name
            row.setdefault("manager_user_ids", [])
            row.setdefault("created_at", datetime.now(UTC).isoformat(timespec="seconds"))
            # 누가 언제 정했는지 남긴다. 나중에 「이 사람이 왜 담당자인가」 를 답한다.
            row["owner_source"] = "console"
            row["owner_set_by"] = set_by
            row["owner_set_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            data["channels"][key] = row
            data["version"] = max(int(data.get("version") or 1), 2)
            self._save(data)
        return True

    def all(self) -> dict[tuple[str, str], dict]:
        """`{(워크스페이스, 채널ID): 행}` 전체. 화면이 한 번 읽어 표를 만든다."""
        with _OWNER_LOCK:
            rows = self._read()["channels"]
        out: dict[tuple[str, str], dict] = {}
        for key, row in rows.items():
            workspace, _, channel_id = str(key).partition(":")
            if channel_id and isinstance(row, dict):
                out[(workspace, channel_id)] = row
        return out

    def owner_of(self, workspace: str, channel_id: str) -> str:
        """이 채널을 만든 사람. 없으면 빈 문자열.

        검토자를 안 정한 채널의 **대체 수신자**다. 여기서 빈 값을 받은 쪽은
        조용히 넘어가지 말고 그 사실을 남겨야 한다 — 그 채널의 첨부는 아무도
        확인하지 않는 상태가 된다.
        """
        with _OWNER_LOCK:
            row = self._read()["channels"].get(f"{workspace}:{channel_id}") or {}
        return str(row.get("owner_user_id") or "")

    def managers_of(self, workspace: str, channel_id: str) -> tuple[str, ...]:
        """개설자 외에 `/채널 수정`을 위임받은 사용자들."""
        with _OWNER_LOCK:
            row = self._read()["channels"].get(f"{workspace}:{channel_id}") or {}
        raw = row.get("manager_user_ids") or []
        if not isinstance(raw, list):
            return ()
        return tuple(dict.fromkeys(str(user).strip() for user in raw if str(user).strip()))

    def set_managers(
        self,
        workspace: str,
        channel_id: str,
        manager_user_ids: list[str] | tuple[str, ...],
        *,
        set_by: str,
    ) -> tuple[str, ...]:
        """위임 목록을 교체한다. 개설자 기록은 그대로 보존한다."""
        managers = tuple(
            dict.fromkeys(str(user).strip() for user in manager_user_ids if str(user).strip())
        )
        with self._locked():
            data = self._read()
            key = f"{workspace}:{channel_id}"
            row = data["channels"].get(key)
            if not isinstance(row, dict):
                row = {}
                data["channels"][key] = row
            row["manager_user_ids"] = list(managers)
            row["managers_updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            row["managers_updated_by"] = set_by
            data["version"] = 2
            self._save(data)
        return managers

    def owners(self) -> dict[tuple[str, str], str]:
        """`{(워크스페이스, 채널ID): 개설자}` — 한 번 읽어 여러 채널에 쓴다."""
        with _OWNER_LOCK:
            rows = self._read()["channels"]
        out: dict[tuple[str, str], str] = {}
        for key, row in rows.items():
            workspace, _, channel_id = str(key).partition(":")
            owner = str((row or {}).get("owner_user_id") or "")
            if channel_id and owner:
                out[(workspace, channel_id)] = owner
        return out

    def responsibles(self) -> dict[tuple[str, str], tuple[str, ...]]:
        """개설자와 위임된 수정 담당자를 채널별 알림 수신자로 반환한다."""
        with _OWNER_LOCK:
            rows = self._read()["channels"]
        out: dict[tuple[str, str], tuple[str, ...]] = {}
        for key, row in rows.items():
            workspace, _, channel_id = str(key).partition(":")
            if not channel_id or not isinstance(row, dict):
                continue
            people = [str(row.get("owner_user_id") or "")]
            people.extend(str(user) for user in row.get("manager_user_ids") or [])
            unique = tuple(dict.fromkeys(user.strip() for user in people if user.strip()))
            if unique:
                out[(workspace, channel_id)] = unique
        return out

    def is_owner(self, workspace: str, channel_id: str, user_id: str) -> bool:
        with _OWNER_LOCK:
            row = self._read()["channels"].get(f"{workspace}:{channel_id}") or {}
        return bool(user_id) and row.get("owner_user_id") == user_id

    def is_manager(self, workspace: str, channel_id: str, user_id: str) -> bool:
        """개설자 또는 위임된 TYBot 수정 담당자인가."""
        if not user_id:
            return False
        return self.is_owner(workspace, channel_id, user_id) or user_id in self.managers_of(
            workspace, channel_id
        )
