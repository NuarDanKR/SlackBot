"""필수 앱 강제 초대(2026-12-09 오너 결정: 사람이 내보냈어도 다시 넣는다)."""

from __future__ import annotations

from types import SimpleNamespace

from scripts import invite_required_apps as job
from tybot.archive.channel_membership import Channel
from tybot.channel_apps import AppBinding


def _bindings(**over):
    rows = {
        "archiver": AppBinding(role="archiver", bot_user_ids=frozenset({"U_ARCH"})),
        "tybot": AppBinding(role="tybot", bot_user_ids=frozenset({"U_TY"})),
        "rhwp": AppBinding(role="rhwp", app_ids=frozenset({"A_RHWP"})),
        "hermes": AppBinding(role="hermes", bot_user_ids=frozenset({"U_HER"})),
    }
    rows.update(over)
    return tuple(rows.values())


class Client:
    def __init__(self, *, failures=None):
        self.invites: list[tuple[str, str]] = []
        self.failures = dict(failures or {})

    def conversations_invite(self, *, channel, users):
        self.invites.append((channel, users))
        code = self.failures.pop((channel, users), None)
        if code:
            exc = RuntimeError(code)
            exc.response = {"error": code}
            raise exc
        return {"ok": True}


def _run(master, *, joined, members, archiver_joined=(), bindings=None, apply=True, app_map=None):
    archiver = SimpleNamespace() if archiver_joined is not None else None

    def fetch(client):
        return list(archiver_joined if client is archiver else joined)

    return job.run_workspace(
        "tyit",
        master,
        archiver,
        bindings=bindings or _bindings(),
        apply=apply,
        fetch_joined=fetch,
        members=lambda client, cid: members[cid],
        bot_app_map=lambda client, ws: {"U_RHWP": "A_RHWP"} if app_map is None else app_map,
        sleep=lambda _s: None,
    )


def test_every_missing_required_app_is_invited_with_the_tybot_token():
    master = Client()
    result = _run(
        master,
        joined=[Channel("C1", "공지"), Channel("G2", "자금", True)],
        members={
            "C1": (frozenset({"U_TY", "U_ARCH", "U_RHWP", "U_HER"}), ""),
            "G2": (frozenset({"U_TY"}), ""),
        },
    )

    assert sorted(master.invites) == [("G2", "U_ARCH"), ("G2", "U_HER"), ("G2", "U_RHWP")]
    assert [(r.channel_id, sorted(r.invited)) for r in result.channels] == [
        ("G2", ["archiver", "hermes", "rhwp"])
    ]


def test_an_app_removed_by_a_person_is_invited_again():
    """예전에 있었는지 보지 않는다. 지금 없으면 넣는다(감사 회피 방지)."""
    master = Client()

    _run(
        master, joined=[Channel("C1")], members={"C1": (frozenset({"U_TY", "U_RHWP", "U_HER"}), "")}
    )

    assert master.invites == [("C1", "U_ARCH")]


def test_dry_run_lists_without_inviting():
    master = Client()

    result = _run(
        master, joined=[Channel("C1")], members={"C1": (frozenset({"U_TY"}), "")}, apply=False
    )

    assert master.invites == []
    assert result.missing == 3


def test_unreadable_members_are_skipped_not_reinvited():
    master = Client()

    result = _run(master, joined=[Channel("C1")], members={"C1": (None, "too_many_members")})

    assert master.invites == []
    assert result.channels[0].unknown == "too_many_members"


def test_optional_or_unidentified_apps_are_not_invited():
    master = Client()
    bindings = _bindings(
        rhwp=AppBinding(role="rhwp", required=False, missing_code="delegation_off"),
        hermes=AppBinding(role="hermes", missing_code="binding_missing"),
    )

    result = _run(
        master, joined=[Channel("C1")], members={"C1": (frozenset({"U_TY"}), "")}, bindings=bindings
    )

    assert master.invites == [("C1", "U_ARCH")]
    reasons = {t.role: t.skip_reason for t in result.targets}
    assert "필수 아님" in reasons["rhwp"] and "정체성 미확인" in reasons["hermes"]


def test_app_id_only_identity_needs_the_bot_user_map():
    master = Client()

    result = _run(
        master, joined=[Channel("C1")], members={"C1": (frozenset({"U_TY"}), "")}, app_map={}
    )

    assert ("C1", "U_RHWP") not in master.invites
    assert "정체성 미확인" in {t.role: t.skip_reason for t in result.targets}["rhwp"]


def test_one_failure_does_not_stop_the_rest_and_ratelimit_retries_once():
    master = Client(failures={("C1", "U_ARCH"): "ratelimited", ("C2", "U_ARCH"): "not_in_channel"})

    result = _run(
        master,
        joined=[Channel("C1"), Channel("C2")],
        members={
            "C1": (frozenset({"U_TY", "U_RHWP", "U_HER"}), ""),
            "C2": (frozenset({"U_TY", "U_RHWP", "U_HER"}), ""),
        },
    )

    assert master.invites.count(("C1", "U_ARCH")) == 2
    assert {r.channel_id: r.invited for r in result.channels}["C1"] == ["archiver"]
    assert {r.channel_id: r.failed for r in result.channels}["C2"] == [
        ("archiver", "not_in_channel")
    ]


def test_channels_without_tybot_are_reported_for_a_person_to_fix():
    master = Client()

    result = _run(
        master,
        joined=[Channel("C1")],
        members={"C1": (frozenset({"U_TY", "U_ARCH", "U_RHWP", "U_HER"}), "")},
        archiver_joined=[Channel("C1"), Channel("G9", "비밀방", True)],
    )

    assert result.tybot_missing == [("G9", "비밀방")]
    assert master.invites == []
    assert any("TYBot 없음" in line for line in job.report(result, apply=True))


def test_report_never_prints_tokens_and_names_kinds():
    result = job.WorkspaceResult(
        "tyit",
        channels=[job.ChannelResult("G2", "자금", True, missing=["archiver"])],
    )

    text = "\n".join(job.report(result, apply=False))

    assert "G2 · 비공개 · #자금" in text and "xox" not in text
# --- B-106 P0-1: 내부 요약이면 Hermes 를 다시 넣지 않는다 ---------------------------


def test_hermes_is_not_reinvited_when_the_summary_is_internal(monkeypatch):
    """운영 배선(`channel_app_probe.bindings`) 그대로 — 기본 profile 이면 Hermes 는 대상이 아니다.

    Slack 연결이 켜져 있고 채널에 Hermes 가 빠져 있어도 넣지 않는다.
    """
    from tybot import bot_profile_store
    from tybot import channel_app_probe as probe
    from tybot.bot_profile import builtin

    row = {"state": "enabled", "bot_user_id": "U_HER", "identity_ok": True}
    monkeypatch.setattr(
        probe,
        "_connections",
        lambda ws: {
            "archiver": {**row, "bot_user_id": "U_ARCH"},
            "master": {**row, "bot_user_id": "U_TY"},
            "hermes": row,
        },
    )
    monkeypatch.setattr(probe, "_hermes_route_mode", lambda ws: "active")
    monkeypatch.setattr(
        bot_profile_store,
        "current",
        lambda key, read=None: bot_profile_store.Loaded(builtin("tybot"), 0, True),
    )
    bindings = probe.bindings("tyit", converter_ids=["A_RHWP"], delegated=True)
    master = Client()

    result = _run(
        master,
        joined=[Channel("C1", "#팀_자금(ABB540)_주간보고", False)],
        members={"C1": (frozenset({"U_TY"}), "")},
        bindings=bindings,
    )

    hermes = next(t for t in result.targets if t.role == "hermes")
    assert hermes.user_id == "" and "summary_internal" in hermes.skip_reason
    assert "U_HER" not in {user for _, user in master.invites}
    assert {user for _, user in master.invites} == {"U_ARCH", "U_RHWP"}
