"""Execute console backfill requests with the active shadow collector's Slack client."""

from __future__ import annotations

import logging

from . import backfill, backfill_adapter, channel_membership, file_sweep
from .supervisor_state import JobState

log = logging.getLogger("tybot.archive.backfill_runner")

#: 채널 하나에서 한 회차가 파일 탭으로 복구하는 파일 상한(`file_sweep.FILE_SWEEP_MAX`).
FILE_SWEEP_MAX = file_sweep.FILE_SWEEP_MAX
#: 작업 종류. `messages` 는 메시지 기록 소급(+ 그 기간에 올라온 파일 탭 파일), `channel_files` 는
#: 메시지 없이 채널 파일 탭만 보는 명시적 파일 복구다(B-113 단계 B 보완).
KIND_MESSAGES = "messages"
KIND_CHANNEL_FILES = "channel_files"
KINDS = frozenset({KIND_MESSAGES, KIND_CHANNEL_FILES})


def json_counts(result: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in sorted(result.items()))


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
            kind = str(job.get("kind") or KIND_MESSAGES)
            if kind not in KINDS:
                self.jobs.finish_backfill(
                    job_id, self.workspace, state=JobState.FAILED,
                    failed=1, error_code="unknown_job_kind",
                )
                return True
            # 파일 탭 범위는 미리보기와 실제 실행이 같다(`file_sweep.scope_for`) — 기간 소급은 그
            # 기간에 올라온 파일만, 실제 실행은 미리보기가 고른 수(`file_limit`)와 시각
            # (`file_until_ts`)을 넘지 않는다.
            scope = file_sweep.scope_for(job)
            if job["dry_run"]:
                if kind == KIND_MESSAGES:
                    preview = backfill.plan(
                        self.client, targets, workspace=self.workspace,
                        oldest=oldest, latest=latest,
                    )
                    found, denied, exhausted = (
                        preview.found, preview.denied, preview.exhausted
                    )
                    channels = preview.channels
                else:
                    found, denied, exhausted, channels = 0, [], True, targets
                files = self.sweep_files(targets, scope, apply=False)
                state = (
                    JobState.FAILED if not channels and denied
                    else JobState.PARTIAL if denied or not exhausted or files.incomplete
                    else JobState.SUCCEEDED
                )
                self.jobs.finish_backfill(
                    job_id, self.workspace, state=state,
                    found=found + files.candidates, refused=files.excluded,
                    failed=len(denied) + files.incomplete,
                    error_code=(
                        "channel_denied" if denied
                        else "files_list_incomplete" if files.incomplete else ""
                    ),
                    file_counts=files.to_json(scope, dry_run=True),
                )
            else:
                if kind == KIND_MESSAGES:
                    counts, state = backfill.run(
                        self.client, targets, workspace=self.workspace,
                        ingest=backfill_adapter.make_ingest(self.collector, self.client),
                        save_cursor=lambda target, ts: self.jobs.save_history_cursor(
                            self.workspace, target.channel_id, ts,
                        ),
                        oldest=oldest, latest=latest,
                    )
                    found, written, duplicate = counts.found, counts.written, counts.duplicate
                    refused, failed = counts.refused, counts.failed
                else:
                    state = JobState.SUCCEEDED
                    found = written = duplicate = refused = failed = 0
                # 메시지 기록에는 없고 **채널 파일 탭에만 있는** 파일(B-113). 같은 작업 안에서
                # 기존 파일 목록 조회와 복구 도구(`file_recovery.recover`)를 그대로 쓴다.
                files = self.sweep_files(targets, scope, apply=True)
                # 남은 일(대기·실패·상한 초과·목록 미완)이 있으면 succeeded 가 아니다.
                if state == JobState.SUCCEEDED and files.unfinished:
                    state = JobState.PARTIAL
                error_code = files.error_code() or (
                    "incomplete" if state != JobState.SUCCEEDED else ""
                )
                self.jobs.finish_backfill(
                    job_id, self.workspace, state=state,
                    found=found + files.candidates,
                    written=written + files.recovered,
                    duplicate=duplicate, refused=refused + files.excluded,
                    failed=failed + files.failed + files.incomplete,
                    error_code=error_code,
                    file_counts=files.to_json(scope, dry_run=False),
                )
        except Exception as exc:
            log.exception("[%s] backfill job %s failed", self.workspace, job_id)
            self.jobs.finish_backfill(
                job_id, self.workspace, state=JobState.FAILED,
                failed=1, error_code=type(exc).__name__,
            )
        return True

    def sweep_files(self, targets, scope: file_sweep.FileScope | None = None, *,
                    apply: bool = True) -> file_sweep.FileCounts:
        """대상 채널의 **파일 목록에만 있는** 미수집 파일(B-113) — `file_sweep.sweep`.

        - 목록은 `file_inventory.preview`(채널 ID 필수·끝까지 페이지)로, 범위(`scope`) 안에서 본다.
          중간 페이지가 실패하면 「파일 없음」 이 아니라 `incomplete` 로 센다
        - 수집은 `file_recovery.recover` 다 — 현재 채널 멤버십·Archiver 소유권·사람 업로더·
          승인된 rhwp 앱 PDF(메시지 수집과 같은 판정)·봇 출력 제외·영수증(재개)·정본·색인을 그
          도구가 그대로 한다. HWP/HWPX 는 받지 않는다(`excluded_hwp`)
        - 미리보기(`apply=False`)는 같은 범위·상한으로 세기만 한다
        """
        import os

        from .. import search_index

        indexer = search_index.reindex if apply and os.getenv("DATABASE_URL") else None
        return file_sweep.sweep(
            self.client, self.membership, self.collector, self.workspace, targets,
            scope or file_sweep.FileScope(), apply=apply, indexer=indexer,
        )

    def recheck_files(self, *, now=None) -> dict:
        """대기열이 비었을 때 — 파일 탭 복구본의 야간 재확인 한 회차(`file_recheck.tick`, B-113).

        파일 목록만 읽는다(내려받기·LLM 없음). 정책은 DB(`file_recheck_policy`)가 정본이다.
        """
        from . import file_recheck, file_recheck_policy

        reader = getattr(self.jobs, "file_recheck_policy", None)
        try:
            policy = (
                file_recheck_policy.from_row(reader(self.workspace)) if callable(reader)
                else file_recheck_policy.current(self.workspace)
            )
        except Exception:  # noqa: BLE001 - 정책을 못 읽으면 기본값(켬·30일)
            log.warning("[%s] file recheck policy unavailable", self.workspace)
            policy = file_recheck_policy.FileRecheckPolicy(source="unknown")
        result = file_recheck.tick(
            self.client, self.membership, self.collector, self.workspace, policy=policy, now=now,
        )
        code = file_recheck.code_of(result)
        note = getattr(self.jobs, "note_file_recheck", None)
        if code and callable(note):
            try:
                note(self.workspace, code)
            except Exception:  # noqa: BLE001 - 관측 칸 실패가 재확인을 막지 않는다
                log.warning("[%s] file recheck observation write failed", self.workspace)
        if result.get("channels"):
            log.info("[%s] file recheck %s", self.workspace, json_counts(result))
        return result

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
