from unittest.mock import Mock

from tybot.slack.progress import RequestProgress


def make():
    client = Mock()
    client.chat_update.return_value = {"ts": "notice"}
    say = Mock(return_value={"ts": "notice"})
    return RequestProgress(client, say, channel="C1", root_ts="root"), client, say


def test_fast_completion_never_posts_notice():
    progress, client, say = make()
    progress.send(text="answer")
    progress.show()
    say.assert_called_once_with(text="answer")
    client.chat_update.assert_not_called()


def test_slow_request_updates_same_notice():
    progress, client, say = make()
    progress.show()
    progress.show()
    assert progress.send(text="answer") == {"ts": "notice"}
    say.assert_called_once()
    assert say.call_args.kwargs["thread_ts"] == "root"
    client.chat_update.assert_called_once_with(
        channel="C1", ts="notice", text="answer", blocks=[],
    )


def test_update_failure_posts_final_in_same_thread():
    progress, client, say = make()
    progress.show()
    client.chat_update.side_effect = RuntimeError("failed")
    progress.send(text="answer")
    assert say.call_args.kwargs == {"text": "answer", "thread_ts": "root"}


def test_notice_failure_does_not_prevent_answer():
    progress, _, say = make()
    say.side_effect = [RuntimeError("failed"), {"ts": "final"}]
    progress.show()
    assert progress.send(text="answer") == {"ts": "final"}


def test_slow_notice_updates_existing_message_and_stops_after_completion():
    progress, client, say = make()
    progress.show()
    progress.show_slow()
    assert client.chat_update.call_count == 1
    progress.send(text="done")
    progress.show_slow()
    assert client.chat_update.call_count == 2
    assert say.call_count == 1


# --- 재시작에 끊긴 요청 (2026-12-01) -----------------------------------------

from tybot.slack import progress as progress_mod  # noqa: E402


def _started(delay=60):
    client = Mock()
    client.chat_update.return_value = {"ts": "notice"}
    say = Mock(return_value={"ts": "notice"})
    p = RequestProgress(client, say, channel="C1", root_ts="root", delay=delay)
    p.start()
    return p, client, say


def test_interrupt_replaces_a_shown_notice():
    p, client, _say = _started()
    p.show()
    assert progress_mod.interrupt_all() == 1
    client.chat_update.assert_called_with(
        channel="C1", ts="notice", text=progress_mod.INTERRUPTED_TEXT, blocks=[]
    )
    assert progress_mod.active_count() == 0


def test_interrupt_before_the_notice_posts_in_the_thread():
    """안내가 뜨기 전(3초 안)에 끊겨도 사람에게 말 없이 끝나지 않는다."""
    p, _client, say = _started()
    assert progress_mod.interrupt_all() == 1
    say.assert_called_once_with(text=progress_mod.INTERRUPTED_TEXT, thread_ts="root")
    p.show()  # 늦게 깨어난 타이머가 「확인하고 있습니다」 를 다시 띄우지 않는다
    say.assert_called_once()


def test_finished_requests_are_not_interrupted():
    p, _client, say = _started()
    p.send(text="answer")
    assert progress_mod.active_count() == 0
    assert progress_mod.interrupt_all() == 0
    say.assert_called_once_with(text="answer")


def test_unstarted_private_requests_are_never_announced():
    """비공개 답변 요청은 안내를 띄우지 않는다 — 중단 안내도 채널에 쓰지 않는다."""
    client, say = Mock(), Mock()
    RequestProgress(client, say, channel="C1", root_ts="root")
    assert progress_mod.interrupt_all() == 0
    say.assert_not_called()


def test_an_answer_being_sent_is_not_overwritten():
    p, _client, _say = _started()
    p.show()
    p.lock.acquire()  # 답을 보내는 중
    try:
        assert p.interrupt(wait=0.01) is False
    finally:
        p.lock.release()
    p.close()


def test_a_slack_failure_does_not_block_shutdown():
    p, client, _say = _started()
    p.show()
    client.chat_update.side_effect = RuntimeError("down")
    assert progress_mod.interrupt_all() == 0
    assert progress_mod.active_count() == 0
