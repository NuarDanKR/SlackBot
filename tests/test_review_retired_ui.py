"""B-107 — 사람 요약 검토가 퇴역하면 채널 화면에서 검토자 칸이 빠진다.

퇴역 뒤에도 생성 모달은 검토자를 **필수**로 요구하면서 「없으면 요약이 반영되지
않는다」 고 안내했다. 요약은 이제 봇이 매일 만든다. 쓰이지 않는 칸이 남아 있으면
사람은 그 칸이 무언가를 한다고 믿고, 콘솔은 「검토자 없음」 을 할 일로 셌다.

옛 검토자 행은 지우지 않는다 — 수정 모달에 칸이 없으면 「그대로 두기」 로 읽는다.
"""

from __future__ import annotations

import pytest

from tybot import summary_review
from tybot.channel_management import (
    AUTO_DIGEST_NOTICE,
    REVIEWER_BLOCK,
    create_modal,
    edit_from_view,
    edit_modal,
    request_from_view,
)
from tybot.console import channel_admin as ca
from tybot.orgsearch import OrgHit, option


@pytest.fixture(autouse=True)
def _retired(monkeypatch):
    monkeypatch.setattr(summary_review, "RETIRED", True)


def _block_ids(view: dict) -> list[str]:
    return [str(b.get("block_id") or "") for b in view["blocks"]]


def _texts(view: dict) -> str:
    return str(view["blocks"])


def test_the_create_modal_has_no_reviewer_field_and_says_digests_are_automatic():
    view = create_modal("{}", default_reviewer="U1")
    assert REVIEWER_BLOCK not in _block_ids(view)
    assert AUTO_DIGEST_NOTICE in _texts(view)
    assert "요약 검토 일정" not in _texts(view)


def test_a_channel_can_be_created_without_a_reviewer():
    view = {
        "state": {
            "values": {
                "prefix": {"prefix": {"selected_option": {"value": "현장"}}},
                "org": {"org": {"selected_option": option(OrgHit("180182", "김해외동"))}},
                "task": {"task": {"value": "채팅방"}},
                "visibility": {"visibility": {"selected_option": {"value": "private"}}},
            }
        }
    }
    request = request_from_view(view, include_channel_options=True)
    assert request.name == "현장-김해외동_180182-채팅방"
    assert request.reviewers == ()


def test_the_edit_modal_has_no_reviewer_field_and_keeps_old_reviewers():
    view = edit_modal(
        "{}", spec=None, current_name="#현장-김해외동_180182-채팅방", reviewers=("U1",)
    )
    assert REVIEWER_BLOCK not in _block_ids(view)
    edit = edit_from_view({"state": {"values": {}}})
    assert not edit.clear_reviewers and edit.reviewers == ()


def test_the_console_does_not_count_a_missing_reviewer_as_work():
    rows = ca.build_rows(
        [
            {
                "workspace": "tyit",
                "workspaceLabel": "전산팀",
                "channel": "#팀-전산_ABB155-주간보고",
                "channelId": "C1",
                "lines": 40,
                "attachmentLines": 5,
                "lastIngestedAt": "2026-09-14T17:00+09:00",
            }
        ],
        owners={},
        reviewers={},
        answers={},
    )
    (row,) = rows
    assert not row.needs_reviewer
    head = ca.summary(rows)
    assert head["missingReviewer"] == 0 and head["reviewRetired"] is True
