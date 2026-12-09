"""B-108 — 실시간 채널 대화는 아카이브와 같은 권한 기준 하나로만 읽는다.

`WorkspaceBot.recent_messages` 는 권한을 보지 않는다. 그래서 실시간 대화를 근거로 쓰는
자리는 모두 `live_channel_messages` 를 거친다. 볼 수 없는 채널이면 Slack 을 부르지도 않고,
봇 발언은 빠진다(원칙 1).
"""

from __future__ import annotations

from types import SimpleNamespace

from tybot.specialist_tools import live_channel_messages, pick_visible_channel


class _Store:
    def __init__(self, *names: str) -> None:
        self.docs = [
            SimpleNamespace(channel=n, channel_id=f"C{i}", workspace="mgmt")
            for i, n in enumerate(names, start=1)
        ]

    def visible_docs(self, ctx):
        return list(self.docs)


class _Fetch:
    def __init__(self, messages: list[dict]) -> None:
        self.messages = messages
        self.calls: list[tuple[str, int]] = []

    def __call__(self, channel_id: str, limit: int) -> list[dict]:
        self.calls.append((channel_id, limit))
        return list(self.messages)


CTX = SimpleNamespace(workspace="mgmt")


def test_an_invisible_channel_is_never_fetched():
    fetch = _Fetch([{"text": "비밀", "is_bot": False}])
    doc, got = live_channel_messages(_Store("#전산_업무"), CTX, fetch, "#경영_내부", 20)
    assert doc is None and got == [] and fetch.calls == []


def test_bot_messages_are_dropped():
    fetch = _Fetch(
        [
            {"text": "기성금 12억 확정", "is_bot": False},
            {"text": "봇 답변: 15억", "is_bot": True},
        ]
    )
    doc, got = live_channel_messages(_Store("#전산_업무"), CTX, fetch, "전산_업무", 20)
    assert doc.channel_id == "C1" and fetch.calls == [("C1", 20)]
    assert [m["text"] for m in got] == ["기성금 12억 확정"]


def test_no_fetcher_means_no_live_context():
    assert live_channel_messages(_Store("#전산_업무"), CTX, None, "#전산_업무", 20) == (None, [])


def test_an_ambiguous_partial_name_picks_nothing():
    store = _Store("#현장_김해_채팅방", "#현장_김해_공지")
    assert pick_visible_channel(store, CTX, "김해") is None
    assert pick_visible_channel(store, CTX, "김해_공지").channel_id == "C2"
    assert pick_visible_channel(store, CTX, "  ") is None
