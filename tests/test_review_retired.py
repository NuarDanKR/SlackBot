"""B-107 — 사람 요약 검토 퇴역.

요약은 봇이 매일 자동으로 만든다(CLAUDE.md 원칙 1, 2026-12-08 오너 결정). 이 파일이 지키는 것:

- 타이머를 끄지 못한 서버가 있어도 검토 회차는 DM·LLM 호출 없이 끝난다
- 옛 검토 DM 의 버튼은 아무것도 쓰지 않고 종료 사실만 알린다
- 콘솔의 소급·발송 실행은 거절된다
- 채널 점검은 검토자·검토 DM 을 빨간 항목으로 보이지 않는다
- 배포는 검토 타이머를 켜지 않고 끈다
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tybot import channel_health as ch
from tybot import daily_review, summary_review
from tybot.console import review_jobs

ROOT = Path(__file__).resolve().parents[1]


def test_the_switch_is_down():
    assert summary_review.RETIRED is True
    assert "자동" in summary_review.RETIRED_MESSAGE


def test_a_leftover_timer_run_sends_nothing(monkeypatch, capsys):
    def boom(*a, **kw):
        raise AssertionError("검토 회차가 돌았다")

    for name in ("run", "run_forced", "run_backfill"):
        if hasattr(daily_review, name):
            monkeypatch.setattr(daily_review, name, boom)
    assert daily_review.main([]) == 0
    assert "종료" in capsys.readouterr().out


class _App:
    def __init__(self):
        self.actions, self.views = {}, {}

    def action(self, key):
        return lambda fn: self.actions.setdefault(key, fn)

    def view(self, key):
        return lambda fn: self.views.setdefault(key, fn)


def test_old_dm_buttons_only_say_review_is_over():
    app = _App()
    summary_review.register_slack_handlers(app, workspace="mgmt", feedback_log=None)
    for key in (
        summary_review.ACTION_APPROVE,
        summary_review.ACTION_APPROVE_ALL,
        summary_review.ACTION_DEFER,
        summary_review.ACTION_REJECT,
    ):
        calls: list[str] = []
        app.actions[key](
            ack=lambda calls=calls: calls.append("ack"),
            respond=lambda text, calls=calls, **kw: calls.append(text),
        )
        assert calls == ["ack", summary_review.RETIRED_MESSAGE]
    acked = []
    app.views[summary_review.REJECT_CALLBACK](ack=lambda: acked.append(1))
    assert acked == [1]


def test_the_console_refuses_review_runs():
    with pytest.raises(review_jobs.ReviewJobError, match="종료"):
        review_jobs.start([("mgmt", "C0PLAN0001")], actor="admin@example.com", generate_only=True)


def test_channel_status_no_longer_lists_review_items():
    labels = {fn.__name__ for fn in ch.CHECKS}
    assert not labels & {"check_reviewer", "check_digest", "check_review_canvas"}


def test_deploy_turns_the_review_timer_off():
    install = (ROOT / "deploy/install.sh").read_text(encoding="utf-8")
    timers = next(r for r in install.splitlines() if r.startswith("TIMERS="))
    retired = next(r for r in install.splitlines() if r.startswith("RETIRED_TIMERS="))
    assert "tybot-review-dm" not in timers and "tybot-review-dm" in retired
    update = (ROOT / "deploy/update.sh").read_text(encoding="utf-8")
    assert "enable --now tybot-review-dm" not in update
    helper = (ROOT / "deploy/tybot-console-timers").read_text(encoding="utf-8")
    assert "tybot-review-dm.timer" not in helper


def test_the_slash_command_answers_with_the_retirement():
    src = (ROOT / "src/tybot/slack/pilot.py").read_text(encoding="utf-8")
    head = src.index('if head in ("검토자", "검토자지정", "요약검토자"):')
    assert "summary_review.RETIRED_MESSAGE" in src[head : head + 400]
