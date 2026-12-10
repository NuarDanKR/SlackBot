#!/usr/bin/env python3
"""Invite every required app (Archiver · rhwp) into TYBot's channels.

Hermes 는 필수 앱이 아니다(B-106 P0-1, 2026-12-10) — 요약은 TYBot 이 직접 한다
(`summary_engine=internal`). 이 배치는 Hermes 를 다시 넣지 않는다. 예외는 DB 에 퇴역한
`specialist` 판이 명시적으로 적용돼 있을 때뿐이고, 그때도 결과에 `legacy_specialist_rollout`
이 적힌다(`--migrate-internal` 로 옮긴다).

2026-12-09 오너 결정: **필수 앱은 사람이 내보냈더라도 다시 넣는다.** 실수로 내보낸
경우와, 감사를 피하려고 일부러 내보낸 경우를 구분할 수 없기 때문이다. 그래서 이
스크립트(와 이것을 부르는 배치)는 「예전에 있었나」 를 보지 않고 **지금 없으면 넣는다.**

- 필수 앱의 정체성은 `/채널 상태` 와 같은 곳에서 읽는다(`channel_app_probe.bindings`,
  B-87). 요약 경로는 봇과 같은 DB 적용 판을 본다(`bot_profile_store.current`) — 코드
  기본값만 보면 DB 와 어긋난다. 이름으로 추측하지 않는다. 필수가 아니거나(rhwp 위임 꺼짐,
  Hermes 내부 요약·외부 RPC) 정체성을 모르면 넣지 않고 사유를 적는다
- 초대는 **TYBot 토큰으로** 한다. 채널에 있는 봇만 다른 봇을 넣을 수 있고, TYBot 은
  `channels:manage`·`groups:write` 를 가졌다. Archiver 는 읽기 전용이라 초대 권한이
  없다 — 그래서 TYBot 이 빠진 채널은 넣지 못하고 **목록으로 보고**한다(사람이 초대)
- 멤버 목록을 끝까지 못 읽은 채널은 건너뛴다. 반쪽 목록으로 「없다」 고 판단해
  이미 있는 앱을 다시 초대하지 않는다
- 기본은 dry-run 이다. ``--apply`` 를 붙여야 초대한다
- 토큰은 서버 설정에서 읽고 출력하지도, 명령행으로 받지도 않는다

이 파일은 배포 전 서버에도 복사해 쓸 수 있게 **이미 있던 모듈만** 쓴다.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

#: TYBot 이 넣는 역할. TYBot 자신은 넣을 주체가 없어 보고만 한다.
INVITABLE_ROLES = ("archiver", "rhwp", "hermes")
LABELS = {"archiver": "Archiver", "rhwp": "rhwp", "hermes": "Hermes", "tybot": "TYBot"}
#: 초대 사이 간격(초). `conversations.invite` 는 Tier 3(분당 50 안팎)이다.
INVITE_PAUSE_SECONDS = 1.3
#: `ratelimited` 를 받으면 이만큼 기다렸다가 **한 번만** 다시 한다.
MAX_RETRY_AFTER_SECONDS = 60


@dataclass
class RoleTarget:
    role: str
    user_id: str = ""
    #: 넣지 않는 이유(필수 아님·정체성 모름). 비어 있으면 넣는다.
    skip_reason: str = ""


@dataclass
class ChannelResult:
    channel_id: str
    name: str
    is_private: bool
    missing: list[str] = field(default_factory=list)
    invited: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    #: 멤버 목록을 못 읽어 판단하지 못한 이유.
    unknown: str = ""


@dataclass
class WorkspaceResult:
    workspace: str
    targets: list[RoleTarget] = field(default_factory=list)
    channels: list[ChannelResult] = field(default_factory=list)
    #: Archiver 만 있고 TYBot 이 없는 채널 — 사람이 TYBot 을 초대해야 한다.
    tybot_missing: list[tuple[str, str]] = field(default_factory=list)
    error: str = ""

    @property
    def invited(self) -> int:
        return sum(len(c.invited) for c in self.channels)

    @property
    def failed(self) -> int:
        return sum(len(c.failed) for c in self.channels)

    @property
    def missing(self) -> int:
        return sum(len(c.missing) for c in self.channels)


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    with contextlib.suppress(Exception):
        code = response.get("error") if response is not None else ""
        if code:
            return str(code)
    data = getattr(response, "data", None)
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])
    return type(exc).__name__


def _retry_after(exc: Exception) -> int:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    with contextlib.suppress(Exception):
        return max(1, min(int(headers.get("Retry-After", 5)), MAX_RETRY_AFTER_SECONDS))
    return 5


def resolve_targets(bindings, app_map) -> list[RoleTarget]:
    """역할마다 초대할 봇 사용자 ID. 모르면 사유와 함께 건너뛴다(추측하지 않는다)."""
    by_role = {getattr(b, "role", ""): b for b in bindings}
    out: list[RoleTarget] = []
    for role in INVITABLE_ROLES:
        binding = by_role.get(role)
        if binding is None:
            out.append(RoleTarget(role, skip_reason="정체성 정보 없음"))
            continue
        if not getattr(binding, "required", True):
            out.append(RoleTarget(role, skip_reason=f"필수 아님({binding.missing_code})"))
            continue
        users = sorted(getattr(binding, "bot_user_ids", ()) or ())
        if not users and getattr(binding, "app_ids", ()):
            if app_map is None:
                out.append(RoleTarget(role, skip_reason="봇 사용자 목록을 읽지 못함"))
                continue
            wanted = set(binding.app_ids)
            users = sorted(user for user, app in app_map.items() if app in wanted)
        if not users:
            out.append(
                RoleTarget(
                    role,
                    skip_reason=f"정체성 미확인({getattr(binding, 'missing_code', '') or 'unknown'})",
                )
            )
            continue
        out.append(RoleTarget(role, user_id=users[0]))
    return out


def run_workspace(
    workspace: str,
    master_client,
    archiver_client,
    *,
    bindings,
    apply: bool,
    fetch_joined,
    members,
    bot_app_map,
    sleep=time.sleep,
) -> WorkspaceResult:
    result = WorkspaceResult(workspace)
    app_map = bot_app_map(master_client, workspace)
    result.targets = resolve_targets(bindings, app_map)
    wanted = [t for t in result.targets if t.user_id]

    master_channels = fetch_joined(master_client)
    master_ids = {c.channel_id for c in master_channels}
    if archiver_client is not None:
        with contextlib.suppress(Exception):
            for channel in fetch_joined(archiver_client):
                if channel.channel_id not in master_ids:
                    result.tybot_missing.append((channel.channel_id, channel.name or ""))

    for channel in master_channels:
        row = ChannelResult(
            channel.channel_id, channel.name or "", bool(getattr(channel, "is_private", False))
        )
        member_ids, reason = members(master_client, channel.channel_id)
        if member_ids is None:
            row.unknown = reason or "unknown"
            result.channels.append(row)
            continue
        missing = [t for t in wanted if t.user_id not in member_ids]
        row.missing = [t.role for t in missing]
        if apply:
            for target in missing:
                for attempt in (1, 2):
                    try:
                        master_client.conversations_invite(
                            channel=channel.channel_id, users=target.user_id
                        )
                        row.invited.append(target.role)
                        break
                    except Exception as exc:  # noqa: BLE001 - 채널마다 사유를 남긴다
                        code = _error_code(exc)
                        if code == "already_in_channel":
                            break
                        if code == "ratelimited" and attempt == 1:
                            sleep(_retry_after(exc))
                            continue
                        row.failed.append((target.role, code))
                        break
                sleep(INVITE_PAUSE_SECONDS)
        if row.missing or row.unknown:
            result.channels.append(row)
    return result


def _clients(workspace: str):
    from slack_sdk import WebClient

    from tybot.console.bot_identity import bot_token_for_admin_operation
    from tybot.workspaces import load_workspaces

    master = next((row for row in load_workspaces() if row.key == workspace), None)
    if master is None:
        raise RuntimeError(f"Master workspace configuration not found: {workspace}")
    archiver = None
    with contextlib.suppress(Exception):
        token = bot_token_for_admin_operation(workspace, "archiver")
        archiver = WebClient(token=token) if token else None
        token = ""
    return WebClient(token=master.bot_token), archiver


def _all_workspaces() -> list[str]:
    from tybot.workspaces import load_workspaces

    return [row.key for row in load_workspaces()]


def report(result: WorkspaceResult, *, apply: bool) -> list[str]:
    lines = [f"[{result.workspace}]"]
    if result.error:
        return [*lines, f"  실패: {result.error}"]
    for target in result.targets:
        state = "대상" if target.user_id else f"건너뜀 — {target.skip_reason}"
        lines.append(f"  {LABELS[target.role]}: {state}")
    verb = "초대" if apply else "초대할 것"
    for row in result.channels:
        kind = "비공개" if row.is_private else "공개"
        head = f"  · {row.channel_id} · {kind} · #{row.name or '-'}"
        if row.unknown:
            lines.append(f"{head} — 멤버 확인 불가({row.unknown}), 건너뜀")
            continue
        names = ", ".join(LABELS[r] for r in row.missing)
        tail = f" — 빠짐: {names}"
        if apply:
            done = ", ".join(LABELS[r] for r in row.invited) or "없음"
            tail += f" / 초대: {done}"
            if row.failed:
                tail += " / 실패: " + ", ".join(f"{LABELS[r]}({c})" for r, c in row.failed)
        lines.append(head + tail)
    for channel_id, name in result.tybot_missing:
        lines.append(f"  ! {channel_id} · #{name or '-'} — TYBot 없음(사람이 TYBot 을 초대해야 함)")
    lines.append(
        f"  합계: 빠진 앱 {result.missing}건 · {verb} "
        f"{result.invited if apply else result.missing}건 · 실패 {result.failed}건 · "
        f"TYBot 없음 {len(result.tybot_missing)}개"
    )
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--workspace")
    scope.add_argument("--all", action="store_true", help="every configured workspace")
    parser.add_argument("--apply", action="store_true", help="actually invite")
    parser.add_argument("--json-out", help="write the result as JSON (for the batch/console)")
    args = parser.parse_args()

    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from tybot import channel_app_probe
    from tybot.archive.channel_membership import fetch_joined
    from tybot.envfile import load_env_file

    load_env_file()
    workspaces = _all_workspaces() if args.all else [args.workspace.strip().lower()]
    results: list[WorkspaceResult] = []
    for workspace in workspaces:
        try:
            master, archiver = _clients(workspace)
            result = run_workspace(
                workspace,
                master,
                archiver,
                bindings=channel_app_probe.bindings(workspace),
                apply=args.apply,
                fetch_joined=fetch_joined,
                members=channel_app_probe.members,
                bot_app_map=channel_app_probe.bot_app_map,
            )
        except Exception as exc:  # noqa: BLE001 - 토큰이 든 예외 문구를 출력하지 않는다
            result = WorkspaceResult(workspace, error=type(exc).__name__)
        results.append(result)
        print("\n".join(report(result, apply=args.apply)))

    if args.json_out:
        payload = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "apply": args.apply,
            "workspaces": [asdict(r) for r in results],
        }
        Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    if not args.apply:
        print("dry-run 이었습니다. 실제 초대는 --apply 를 붙여 다시 실행하세요.")
        return 0
    return 1 if any(r.error or r.failed for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
