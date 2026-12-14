"""Execute console backfill requests with the active shadow collector's Slack client."""

from __future__ import annotations

import logging

from . import backfill, backfill_adapter, channel_membership
from .supervisor_state import JobState

log = logging.getLogger("tybot.archive.backfill_runner")

#: 채널 하나에서 한 소급 작업이 파일 목록으로 복구하는 파일 상한. 복구 도구(`file_recovery.recover`)
#: 가 한 번에 받는 상한(100)과 같다 — 남은 파일은 다음 소급 작업이 이어 간다(이미 staging 된
#: 파일은 목록에서 빠지므로 같은 파일을 두 번 받지 않는다).
FILE_SWEEP_MAX = 100
#: 채널 파일 목록 복구의 결과 코드 → 소급 집계 칸.
_RECOVERED = frozenset({"recovered", "published-index-pending"})
_SKIPPED = frozenset({"hwp-excluded"})


class BackfillRunner:
    def __init__(self, workspace: str, client, collector, job_repo, membership_repo):
        self.workspace = workspace
        self.client = client
        self.collector = collector
        self.jobs = job_repo
        self.membership = membership_repo

    def recover_interrupted(self) -> int:
        """Only the holder of the workspace process lock may do this."""
        return self.jobs.fail_interrupted_backfills(self.workspace)

    def run_once(self) -> bool:
        job = self.jobs.claim_backfill(self.workspace)
        if job is None:
            return False
        job_id = int(job["id"])
        try:
            targets = self._targets(str(job.get("channel_id") or ""))
            if not targets:
                self.jobs.finish_backfill(
                    job_id, self.workspace, state=JobState.FAILED,
                    failed=1, error_code="no_collectible_channels",
                )
                return True

            oldest = str(job.get("from_ts") or "")
            latest = str(job.get("to_ts") or "")
            if job["dry_run"]:
                preview = backfill.plan(
                    self.client, targets, workspace=self.workspace,
                    oldest=oldest, latest=latest,
                )
                state = (
                    JobState.FAILED if not preview.channels and preview.denied
                    else JobState.PARTIAL if preview.denied or not preview.exhausted
                    else JobState.SUCCEEDED
                )
                self.jobs.finish_backfill(
                    job_id, self.workspace, state=state,
                    found=preview.found, failed=len(preview.denied),
                    error_code="channel_denied" if preview.denied else "",
                )
            else:
                counts, state = backfill.run(
                    self.client, targets, workspace=self.workspace,
                    ingest=backfill_adapter.make_ingest(self.collector, self.client),
                    save_cursor=lambda target, ts: self.jobs.save_history_cursor(
                        self.workspace, target.channel_id, ts,
                    ),
                    oldest=oldest, latest=latest,
                )
                # 메시지 기록에는 없고 **채널 파일 탭에만 있는** 파일(B-113). 같은 작업 안에서
                # 기존 파일 목록 조회(`channel_files.scan`)와 복구 도구(`file_recovery.recover`)를
                # 그대로 쓴다 — 수집기를 복제하지 않는다.
                files = self.sweep_files(targets)
                failed = counts.failed + files["failed"] + files["incomplete"]
                if state == JobState.SUCCEEDED and (files["failed"] or files["incomplete"]):
                    state = JobState.PARTIAL
                error_code = (
                    "files_list_incomplete" if files["incomplete"]
                    else "incomplete" if state != JobState.SUCCEEDED else ""
                )
                self.jobs.finish_backfill(
                    job_id, self.workspace, state=state,
                    found=counts.found + files["found"],
                    written=counts.written + files["recovered"],
                    duplicate=counts.duplicate, refused=counts.refused + files["skipped"],
                    failed=failed,
                    error_code=error_code,
                )
        except Exception as exc:
            log.exception("[%s] backfill job %s failed", self.workspace, job_id)
            self.jobs.finish_backfill(
                job_id, self.workspace, state=JobState.FAILED,
                failed=1, error_code=type(exc).__name__,
            )
        return True

    def sweep_files(self, targets) -> dict[str, int]:
        """대상 채널의 **파일 목록에만 있는** 미수집 파일을 복구 도구로 수집한다(B-113).

        - 목록은 `file_inventory.preview`(→ `channel_files.scan`, 채널 ID 필수·끝까지 페이지)로
          본다. 중간 페이지가 실패하면 「파일 없음」 이 아니라 `incomplete` 로 센다
        - 수집은 `file_recovery.recover` 다 — 현재 채널 멤버십·Archiver 소유권·사람 업로더·
          TYBot 생성 Canvas·봇 출력 제외·영수증(재개)·정본·색인을 그 도구가 그대로 한다.
          HWP/HWPX 는 받지 않는다(`hwp-excluded`)
        - 이미 staging 된 파일은 목록 단계에서 빠진다(중복 없음). 상한은 `FILE_SWEEP_MAX`
        """
        import os

        from .. import search_index
        from . import file_inventory, file_recovery

        out = {"found": 0, "recovered": 0, "failed": 0, "incomplete": 0, "skipped": 0, "pending": 0}
        root = getattr(self.collector, "root", None)
        cfg = getattr(self.collector, "cfg", None)
        owner = getattr(self.collector, "_owner_lookup", None)
        if root is None or cfg is None or owner is None:
            return out
        indexer = search_index.reindex if os.getenv("DATABASE_URL") else None
        for target in targets:
            channel_id = target.channel_id
            try:
                inventory = file_inventory.preview(
                    self.client, self.membership, self.workspace, channel_id, live_root=root
                )
            except Exception:  # noqa: BLE001 - 한 채널 목록 실패가 작업 전체를 멈추지 않는다
                log.warning("[%s] channel files listing failed ch=%s", self.workspace, channel_id)
                out["incomplete"] += 1
                continue
            if not inventory["list_complete"]:
                out["incomplete"] += 1
                continue
            missing = list(inventory["missing_metadata_ids"])[:FILE_SWEEP_MAX]
            out["found"] += len(missing)
            if not missing:
                continue
            try:
                report = file_recovery.recover(
                    self.client, self.membership, owner, cfg, missing,
                    live_root=root, channel_id=channel_id, apply=True,
                    actor="archiver:channel-files", indexer=indexer,
                )
            except Exception:  # noqa: BLE001 - 다음 작업에서 다시 본다
                log.warning("[%s] channel files recovery failed ch=%s", self.workspace, channel_id)
                out["failed"] += len(missing)
                continue
            for item in report.get("results") or ():
                status = str(item.get("status") or "")
                if status in _RECOVERED:
                    out["recovered"] += 1
                elif status in _SKIPPED or item.get("error") == "PermissionError":
                    # HWP·봇/앱 출력·생성 Canvas·공유 확인 불가 — 일부러 받지 않은 것이다.
                    out["skipped"] += 1
                elif status == "failed":
                    out["failed"] += 1
                else:
                    out["pending"] += 1
        return out

    def _targets(self, channel_id: str) -> list[backfill.Target]:
        rows = [
            row for row in self.membership.channels(self.workspace)
            if channel_membership.is_collectible(row)
            and (not channel_id or str(row["channel_id"]) == channel_id)
        ]
        cursors = {
            str(row["channel_id"]): str(row.get("last_history_ts") or "")
            for row in self.jobs.cursors(self.workspace)
        }
        for row in rows:
            row["last_history_ts"] = cursors.get(str(row["channel_id"]), "")
        return backfill_adapter.targets_from(rows, self.workspace)
