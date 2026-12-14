"""소급 작업의 **채널 파일 탭** 단계 — 미리보기와 실제 실행이 같은 범위·상한을 쓴다(B-113).

## 범위 계약

- 범위는 작업의 기간(`from_ts`~`to_ts`, 올린 시각 기준·양끝 포함)과 `until_ts` 다. 기간 지정
  메시지 소급은 **그 기간에 올라온 파일만** 본다 — 짧은 구간 소급이 채널 전체 파일 다운로드로
  번지지 않는다. 채널 전체 파일 복구는 별도 작업 종류(`channel_files`)다
- 실제 실행의 `until_ts` 는 콘솔이 미리보기 작업에서 고정한다(미리보기 뒤에 올라온 파일은
  센 적이 없으므로 받지 않는다). `budget` 은 미리보기가 고른 수(`selected`)다
- 채널마다 한 회차에 복구 도구로 보내는 파일은 `FILE_SWEEP_MAX` 를 넘지 않는다. 넘친 수는
  `over_cap` 으로 센다 — 다음 회차가 이어 간다

## 같은 파일이 앞자리를 계속 차지하지 않는다

- 의도적 제외(봇 출력·생성 Canvas)는 목록 항목만으로 판정해 **자리를 쓰지 않는다**
- 복구를 시도해 실패한 파일은 원장(`file-inventory/sweep/<F>.json`, derived)에 횟수를 남기고
  다음 회차에는 **처음 보는 파일 뒤로** 간다. `MAX_ATTEMPTS` 번 실패하면 더는 고르지 않고
  `retry_exhausted` 로 센다
- 승인 안 된 앱의 PDF 판정은 그때의 변환 정책(App ID 목록)과 함께 적는다 — 정책이 바뀌면
  다시 확인한다

## 최신성

끝까지 읽은 목록에서 복구본(영수증 있는 파일)이 **보이면** `present`, 범위 안인데 **사라졌으면**
`gone`(삭제·공유 철회)을 기록한다(`file_freshness`). 미리보기는 세기만 하고 쓰지 않는다.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import file_freshness, file_tab

log = logging.getLogger("tybot.archive.file_sweep")

#: 채널 하나에서 한 회차가 복구 도구로 보내는 파일 상한(복구 도구 한 번의 상한과 같다).
FILE_SWEEP_MAX = 100
#: 같은 파일 복구를 몇 번까지 시도하나. 넘으면 `retry_exhausted`.
MAX_ATTEMPTS = 3

LEDGER_SCHEMA = "tybot.file-sweep.v1"
_RECOVERED = frozenset({"recovered", "published-index-pending"})
#: 다시 판정할 필요가 없는 제외(파일의 업로더·종류는 바뀌지 않는다).
_TERMINAL = frozenset({file_tab.EXCLUDED_BOT, file_tab.EXCLUDED_CANVAS})


@dataclass(frozen=True)
class FileScope:
    """파일 탭 단계의 범위. 미리보기와 실제 실행이 같은 값을 쓴다."""

    ts_from: str = ""
    ts_to: str = ""
    #: 작업 전체에서 복구 도구로 보낼 수 있는 파일 수. None 이면 채널 상한만.
    budget: int | None = None

    @property
    def bounded(self) -> bool:
        return bool(self.ts_from or self.ts_to)


def scope_for(job: dict) -> FileScope:
    """작업 행 → 범위. 끝은 `to_ts` 와 `file_until_ts` 중 이른 쪽이다."""
    ts_from = str(job.get("from_ts") or "")
    ends = [str(v) for v in (job.get("to_ts"), job.get("file_until_ts")) if v]
    ts_to = min(ends, key=float) if ends else ""
    limit = job.get("file_limit")
    budget = None if limit is None or job.get("dry_run") else max(0, int(limit))
    return FileScope(ts_from=ts_from, ts_to=ts_to, budget=budget)


@dataclass
class FileCounts:
    """파일 탭 단계의 집계. 키는 고정이고 값은 정수다(콘솔·DB `file_counts`)."""

    channels: int = 0
    incomplete: int = 0  # 목록을 끝까지 못 읽은 채널
    listed: int = 0  # 범위 안에서 목록에 나온 파일
    collected: int = 0  # 이미 수집 기록이 있는 파일
    candidates: int = 0  # 미수집 파일(생성 Canvas 제외)
    selected: int = 0  # 복구 도구로 보낸(미리보기: 보낼) 파일
    over_cap: int = 0  # 상한·예산을 넘어 이번에 안 보낸 파일
    recovered: int = 0
    excluded: int = 0
    pending: int = 0
    failed: int = 0
    reasons: dict = field(default_factory=dict)
    freshness: dict = field(default_factory=lambda: {"confirmed": 0, "gone": 0, "unknown": 0})

    def count(self, reason: str, n: int = 1) -> None:
        if reason not in file_tab.ALL or n <= 0:
            return
        self.reasons[reason] = self.reasons.get(reason, 0) + n
        if reason in file_tab.EXCLUDED:
            self.excluded += n
        elif reason in file_tab.PENDING:
            self.pending += n
        else:
            self.failed += n

    @property
    def unfinished(self) -> bool:
        """남은 일이 있나 — 있으면 작업을 succeeded 로 끝내지 않는다."""
        return bool(self.incomplete or self.failed or self.pending or self.over_cap)

    def error_code(self) -> str:
        if self.incomplete:
            return "files_list_incomplete"
        if self.failed:
            return "files_failed"
        if self.pending:
            return "files_pending"
        if self.over_cap:
            return "files_over_cap"
        return ""

    def to_json(self, scope: FileScope | None = None, *, dry_run: bool) -> dict:
        out = {
            "dry_run": bool(dry_run),
            "cap_per_channel": FILE_SWEEP_MAX,
            **{
                k: int(getattr(self, k))
                for k in (
                    "channels",
                    "incomplete",
                    "listed",
                    "collected",
                    "candidates",
                    "selected",
                    "over_cap",
                    "recovered",
                    "excluded",
                    "pending",
                    "failed",
                )
            },
            "reasons": {k: int(v) for k, v in sorted(self.reasons.items())},
            "freshness": {k: int(v) for k, v in self.freshness.items()},
        }
        if scope is not None:
            out["scope"] = {
                "from_ts": scope.ts_from,
                "to_ts": scope.ts_to,
                "budget": scope.budget,
                "bounded": scope.bounded,
            }
        return out


# ---------------------------------------------------------------------------
# 원장(derived) — 실패한 파일을 뒤로 보낸다
# ---------------------------------------------------------------------------


def _ledger_path(base: Path, file_id: str) -> Path:
    return file_freshness.inventory_dir(base) / "sweep" / f"{file_id}.json"


def read_ledger(base: Path, file_id: str) -> dict | None:
    if not re.fullmatch(r"F[A-Z0-9]+", file_id):
        return None
    try:
        value = json.loads(_ledger_path(base, file_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("schema") != LEDGER_SCHEMA
        or value.get("file_id") != file_id
        or value.get("reason") not in file_tab.ALL
    ):
        return None
    return value


def _write_ledger(
    base: Path, file_id: str, reason: str, *, attempt: bool, policy: tuple[str, ...]
) -> None:
    previous = read_ledger(base, file_id) or {}
    value = {
        "schema": LEDGER_SCHEMA,
        "file_id": file_id,
        "reason": reason,
        "attempts": int(previous.get("attempts") or 0) + (1 if attempt else 0),
        "terminal": reason in _TERMINAL,
        "policy": list(policy),
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    path = _ledger_path(base, file_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


def _clear_ledger(base: Path, file_id: str) -> None:
    _ledger_path(base, file_id).unlink(missing_ok=True)


def _policy() -> tuple[str, ...]:
    from .converter_bots import converter_app_ids

    return tuple(sorted(converter_app_ids()))


# ---------------------------------------------------------------------------
# 한 채널
# ---------------------------------------------------------------------------


@dataclass
class _Queue:
    selected: list[tuple[dict, str]]  # (raw, 분류)
    over_cap: int


def _queue(
    scan,
    base: Path,
    counts: FileCounts,
    *,
    client,
    excluded_users: set[str],
    policy: tuple[str, ...],
    limit: int,
    apply: bool,
) -> _Queue:
    users = file_tab.UserLookup(client)
    fresh: list[tuple[dict, str]] = []
    retry: list[tuple[int, str, dict, str]] = []
    for raw in scan.candidates:
        file_id = str(raw.get("id") or "")
        entry = read_ledger(base, file_id)
        if entry and entry.get("terminal") and tuple(entry.get("policy") or ()) == policy:
            counts.count(str(entry["reason"]))
            continue
        attempts = int(entry.get("attempts") or 0) if entry else 0
        if attempts >= MAX_ATTEMPTS:
            # 의도적 제외(앱 ID 불확실)는 끝까지 제외로, 실패는 영구 실패로 센다.
            last = str(entry.get("reason") or "")
            counts.count(last if last in file_tab.EXCLUDED else file_tab.RETRY_EXHAUSTED)
            continue
        try:
            kind = file_tab.classify(
                raw, excluded_users=excluded_users, users=users, converter_ids=frozenset(policy)
            )
        except file_tab.SlackUnavailable:
            kind = file_tab.HUMAN  # 복구 도구가 다시 묻고, 실패하면 slack_error 로 센다
        if kind in file_tab.EXCLUDED:
            counts.count(kind)
            if apply and kind in _TERMINAL:
                _write_ledger(base, file_id, kind, attempt=False, policy=policy)
            continue
        if kind not in (file_tab.HUMAN, file_tab.HWP, file_tab.CONVERTER):
            # 업로더를 확인하지 못했다(권한 확인 실패). 자리를 쓰지 않고 시도 한 번으로 센다.
            counts.count(kind)
            if apply:
                _write_ledger(base, file_id, kind, attempt=True, policy=policy)
            continue
        if attempts:
            retry.append((attempts, str(entry.get("updated_at") or ""), raw, kind))
        else:
            fresh.append((raw, kind))
    retry.sort(key=lambda item: (item[0], item[1]))
    queue = fresh + [(raw, kind) for _, _, raw, kind in retry]
    take = max(0, min(FILE_SWEEP_MAX, limit))
    return _Queue(selected=queue[:take], over_cap=max(0, len(queue) - take))


def _preview_converters(client, channel_id: str, selected, counts: FileCounts) -> int:
    """미리보기: 변환 앱 후보를 **읽기만** 해서 판정한다. 받을 수 있는 수를 돌려준다."""
    kept = 0
    for raw, kind in selected:
        if kind == file_tab.HWP:
            # 실제 실행에서도 연결 metadata 만 남기고 `excluded_hwp` 로 센다(내려받지 않는다).
            counts.count(file_tab.EXCLUDED_HWP)
        if kind != file_tab.CONVERTER:
            kept += 1
            continue
        try:
            info = client.files_info(file=str(raw.get("id") or "")).get("file") or raw
            file_tab.verify_converter(client, channel_id, info)
            kept += 1
        except file_tab.SlackUnavailable:
            counts.count(file_tab.SLACK_ERROR)
        except Exception as exc:  # noqa: BLE001 - 판정 실패는 사유로 센다
            counts.count(file_tab.reason_of(exc))
    return kept


def _apply_results(report: dict, base: Path, counts: FileCounts, policy) -> None:
    for item in report.get("results") or ():
        file_id = str(item.get("file_id") or "")
        status = str(item.get("status") or "")
        if status in _RECOVERED:
            counts.recovered += 1
            _clear_ledger(base, file_id)
            continue
        reason = str(item.get("reason") or "") or file_tab.status_reason(status)
        if reason not in file_tab.ALL:
            reason = file_tab.FAILED_OTHER
        counts.count(reason)
        if reason in file_tab.PENDING or reason == file_tab.EXCLUDED_HWP:
            _clear_ledger(base, file_id)  # 이제 staging 이 있어 목록 후보에서 빠진다
        else:
            _write_ledger(base, file_id, reason, attempt=reason not in _TERMINAL, policy=policy)


def _refresh_freshness(
    scan, base: Path, channel_id: str, scope: FileScope, counts: FileCounts, *, apply: bool
) -> None:
    """복구본마다 「끝까지 읽은 목록에 아직 있나」 를 본다. 미리보기는 세기만 한다."""
    folder = file_freshness.inventory_dir(base)
    if not folder.is_dir():
        return
    checked = file_freshness.now_iso()
    for receipt_path in sorted(folder.glob("F*.json")):
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        file_id = str(receipt.get("file_id") or "")
        if (
            receipt.get("schema") != "tybot.file-recovery.v1"
            or receipt.get("channel_id") != channel_id
            or receipt_path.stem != file_id
            or receipt.get("status") not in _RECOVERED
        ):
            continue
        raw = scan.listed.get(file_id)
        if raw is not None:
            counts.freshness["confirmed"] += 1
            if apply:
                from .channel_files import created_of

                file_freshness.write(
                    base,
                    file_id,
                    channel_id,
                    file_freshness.PRESENT,
                    checked_at=checked,
                    created=int(created_of(raw)),
                    share_ts=file_freshness.unique_share_ts(raw, channel_id),
                    source="channel-files-list",
                )
            continue
        record = file_freshness.read(base, file_id) or {}
        created = int(record.get("created") or 0)
        decidable = not scope.bounded or (
            created > 0
            and (not scope.ts_from or created >= float(scope.ts_from))
            and (not scope.ts_to or created <= float(scope.ts_to))
        )
        if not decidable:
            counts.freshness["unknown"] += 1
            continue
        counts.freshness["gone"] += 1
        if apply:
            file_freshness.write(
                base,
                file_id,
                channel_id,
                file_freshness.GONE,
                checked_at=checked,
                source="channel-files-list",
            )


def sweep(
    client,
    membership,
    collector,
    workspace: str,
    targets,
    scope: FileScope,
    *,
    apply: bool,
    indexer=None,
    actor: str = "archiver:channel-files",
) -> FileCounts:
    """대상 채널의 파일 탭을 범위 안에서 보고, 미리보기면 세고 실제 실행이면 복구한다."""
    from . import file_inventory, file_recovery

    counts = FileCounts()
    root = getattr(collector, "root", None)
    cfg = getattr(collector, "cfg", None)
    owner = getattr(collector, "_owner_lookup", None)
    if root is None or cfg is None or (apply and owner is None):
        return counts
    excluded_users = {
        v for v in (getattr(cfg, "bot_user_id", ""), getattr(cfg, "master_bot_user_id", "")) if v
    }
    policy = _policy()
    budget = scope.budget
    for target in targets:
        channel_id = target.channel_id
        counts.channels += 1
        try:
            inventory = file_inventory.preview(
                client,
                membership,
                workspace,
                channel_id,
                live_root=root,
                ts_from=scope.ts_from,
                ts_to=scope.ts_to,
                with_scan=True,
            )
        except Exception:  # noqa: BLE001 - 한 채널 목록 실패가 작업 전체를 멈추지 않는다
            log.warning("[%s] channel files listing failed ch=%s", workspace, channel_id)
            counts.incomplete += 1
            continue
        if not inventory["list_complete"]:
            counts.incomplete += 1
            continue
        scan, base = inventory["scan"], Path(inventory["channel_root"])
        counts.listed += scan.total
        counts.collected += scan.known
        counts.candidates += len(scan.candidates)
        counts.count(file_tab.EXCLUDED_CANVAS, scan.generated_excluded)
        limit = FILE_SWEEP_MAX if budget is None else budget
        queue = _queue(
            scan,
            base,
            counts,
            client=client,
            excluded_users=excluded_users,
            policy=policy,
            limit=limit,
            apply=apply,
        )
        counts.over_cap += queue.over_cap
        if budget is not None:
            budget -= len(queue.selected)
        if not apply:
            # 실제 실행과 같은 자리 수를 센다. 변환 앱 판정 실패는 사유로 따로 보인다.
            counts.selected += len(queue.selected)
            _preview_converters(client, channel_id, queue.selected, counts)
            _refresh_freshness(scan, base, channel_id, scope, counts, apply=False)
            continue
        ids = [str(raw["id"]) for raw, _kind in queue.selected]
        counts.selected += len(ids)
        if ids:
            try:
                report = file_recovery.recover(
                    client,
                    membership,
                    owner,
                    cfg,
                    ids,
                    live_root=root,
                    channel_id=channel_id,
                    apply=True,
                    actor=actor,
                    indexer=indexer,
                    allow_converter=True,
                )
            except Exception as exc:  # noqa: BLE001 - 채널 단위 실패. 파일 탓이 아니라 원장은 그대로
                log.warning("[%s] channel files recovery failed ch=%s", workspace, channel_id)
                counts.count(file_tab.reason_of(exc), len(ids))
            else:
                _apply_results(report, base, counts, policy)
        _refresh_freshness(scan, base, channel_id, scope, counts, apply=True)
    return counts
