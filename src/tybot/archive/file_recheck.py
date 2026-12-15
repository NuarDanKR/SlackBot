"""파일 탭 복구본의 **야간 자동 재확인** — 파일 목록만 읽는다(B-113).

복구본(`file-inventory/<F>.json` 영수증이 있는 파일)은 메시지 좌표가 없어, 사람이 파일을 지우거나
채널 공유를 거둬도 원문 기록에 흔적이 남지 않는다. 그래서 매일 밤 그 채널의 파일 목록을
끝까지 읽어 `file_freshness` 기록을 갱신한다 — 보이면 `present`, 끝까지 읽은 목록에서 사라졌으면
`gone`(근거에서 빠진다).

- **비용이 없다.** `files.list`·`conversations.info` 만 부른다. 내려받기·변환·LLM 없음 — 그래서
  기본 켬이고 DB 정책(`archiver_workspace_runtime.file_recheck_enabled`)으로 끈다
- **새 프로세스·타이머가 없다.** Archiver 의 소급 작업 대기열 루프가 한가할 때 부른다
  (`archiving_bot._backfill_loop` → `BackfillRunner.recheck_files`). 같은 프로세스 잠금 안이다
- **한 회차 상한과 재개.** 한 번에 `MAX_CHANNELS_PER_TICK` 채널만 보고, 어디까지 봤는지 derived
  상태 파일(`<root>/<ws>/.file-recheck.json`)에 남긴다. KST 날짜가 바뀌면 처음부터 다시 돈다
- 목록을 끝까지 못 읽은 채널은 아무것도 바꾸지 않는다(「없다」 가 아니라 「모른다」). 같은 날
  `MAX_FAILURES_PER_DAY` 번 실패하면 그날은 넘긴다 — 그 파일들은 확인이 오래돼 QA 에 「주의」 로
  보이지만 근거에서 빠지지는 않는다
- 권한(채널 수집 대상·현재 멤버십)은 `file_inventory.preview` 가 매번 확인한다
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path

from .. import kst

log = logging.getLogger("tybot.archive.file_recheck")

STATE_NAME = ".file-recheck.json"
#: 이 시각(KST) 뒤에 하루 한 번 돈다.
START_HOUR_KST = 2
MAX_CHANNELS_PER_TICK = 5
MAX_FAILURES_PER_DAY = 3


def recovered_channels(root: Path, workspace: str) -> dict[str, Path]:
    """복구 영수증이 있는 채널 → 채널 디렉터리."""
    out: dict[str, Path] = {}
    base = Path(root) / workspace
    if not base.is_dir():
        return out
    for receipt in base.glob("*__*/file-inventory/F*.json"):
        channel_dir = receipt.parent.parent
        channel_id = channel_dir.name.split("__", 1)[0]
        if re.fullmatch(r"[CG][A-Z0-9]{8,}", channel_id):
            out.setdefault(channel_id, channel_dir)
    return out


def _state_path(root: Path, workspace: str) -> Path:
    return Path(root) / workspace / STATE_NAME


def _read_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_state(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


def tick(
    client,
    membership,
    collector,
    workspace: str,
    *,
    policy,
    now: datetime | None = None,
    max_channels: int = MAX_CHANNELS_PER_TICK,
) -> dict:
    """한 회차. 돌린 결과(고정 키·정수·코드)를 돌려준다. 할 일이 없으면 `state` 만."""
    from . import file_inventory, file_sweep

    if not policy.enabled:
        return {"state": "disabled"}
    root = getattr(collector, "root", None)
    if root is None:
        return {"state": "no_archive"}
    moment = kst.now(now)
    if moment.hour < START_HOUR_KST:
        return {"state": "not_yet"}
    today = moment.date().isoformat()
    path = _state_path(root, workspace)
    state = _read_state(path)
    if state.get("day") != today:
        state = {"day": today, "done": [], "failures": {}, "finished": False}
    if state.get("finished"):
        return {"state": "done_today"}
    channels = recovered_channels(Path(root), workspace)
    done = set(state.get("done") or [])
    failures: dict = dict(state.get("failures") or {})
    pending = [ch for ch in sorted(channels) if ch not in done]
    out = {
        "state": "progress",
        "channels": 0,
        "confirmed": 0,
        "gone": 0,
        "unknown": 0,
        "failed": 0,
        "skipped": 0,
    }
    for channel_id in pending[: max(1, max_channels)]:
        out["channels"] += 1
        try:
            inventory = file_inventory.preview(
                client,
                membership,
                workspace,
                channel_id,
                live_root=Path(root),
                with_scan=True,
            )
        except PermissionError:
            # 수집 대상이 아니거나 멤버십이 없다 — 그 채널은 오늘 볼 수 없다(실패가 아니다).
            out["skipped"] += 1
            done.add(channel_id)
            continue
        except Exception:  # noqa: BLE001 - 한 채널 실패가 다른 채널을 막지 않는다
            log.warning("[%s] file recheck listing failed ch=%s", workspace, channel_id)
            inventory = None
        if inventory is None or not inventory["list_complete"]:
            out["failed"] += 1
            failures[channel_id] = int(failures.get(channel_id) or 0) + 1
            if failures[channel_id] >= MAX_FAILURES_PER_DAY:
                done.add(channel_id)
            continue
        counts = file_sweep.FileCounts()
        file_sweep.refresh_freshness(
            inventory["scan"],
            Path(inventory["channel_root"]),
            channel_id,
            file_sweep.FileScope(),
            counts,
            apply=True,
        )
        for key in ("confirmed", "gone", "unknown"):
            out[key] += int(counts.freshness.get(key) or 0)
        done.add(channel_id)
    state.update(done=sorted(done), failures=failures, finished=all(ch in done for ch in channels))
    _write_state(path, state)
    if state["finished"]:
        out["state"] = "finished"
    return out


def code_of(result: dict) -> str:
    """DB 관측 칸(`file_recheck_code`)에 남길 고정 낱말."""
    if result.get("failed"):
        return "partial"
    return "ok" if result.get("state") in {"progress", "finished"} else ""


__all__ = ["MAX_CHANNELS_PER_TICK", "START_HOUR_KST", "code_of", "recovered_channels", "tick"]
