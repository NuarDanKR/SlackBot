"""정기 백필 잡 — 실시간 수집이 놓친 구간을 메운다.

`python -m tybot.collect` (systemd 타이머가 업무시간 매시 정시에 실행)

## rate limit 사실관계
Slack 은 2025-05 이후 만들어진 **비-마켓플레이스 앱**의 `conversations.history` 를
**분당 1요청 / 요청당 15건**으로 제한한다. "하루 15회"가 아니라 **요청당 15건**이다.

따라서:
- 매시 정시에 돌리면 채널당 시간별 최대 15건, 하루 13회 × 15건 = **채널당 하루 195건**.
- 그보다 대화가 많은 채널은 배치만으로 못 따라간다 → **실시간 수집이 본선**이고
  이 잡은 봇 재시작·네트워크 단절 구간을 메우는 보조 경로다.
- 채널이 N개면 페이싱 때문에 최소 N분이 걸린다. 그래서 채널 사이에 60초 이상 쉰다.

## 하는 일
1. 봇이 멤버인 채널 중 이름 규칙에 맞는 채널만 선택
2. 채널마다 최근 15건과 캔버스 스냅샷을 원문에 append (멱등)
3. 결과를 로그로 남기고, 새로 쌓인 게 있으면 건수를 집계
"""
from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime

from .archive import writer
from .archive.canvas import canvas_lines
from .archive.channel_files import ChannelFileScan, referenced_files
from .archive.channel_files import collect as collect_channel_files
from .archive.converter_bots import CONVERTER_MARK, converted_document_message
from .archive.files import (
    AttachmentOrigin,
    attachment_storage,
    stage_attachments,
)
from .archive.store import ArchiveStore
from .archive.write_owner import OwnerLookup
from .attachment_trace import confirm_archived
from .channels import should_collect
from .envfile import load_env_file
from .lock import AlreadyRunning, LockUnavailable, instance_lock
from .workspaces import load_workspaces

log = logging.getLogger("tybot.collect")

HISTORY_LIMIT = 15  # 신규 앱 요청당 상한
PACE_SECONDS = 65  # 분당 1요청 제한 + 여유


def _messages_from(
    client, event: dict, bot_token: str, name_cache: dict, storage,
    *, workspace: str = "", channel_id: str = "", staged_out: list | None = None,
    attachment_line_selector=None, separate_attachments: bool | None = None,
) -> list:
    ts = datetime.fromtimestamp(float(event["ts"]), tz=UTC)
    uid = event.get("user", "unknown")
    if uid not in name_cache:
        try:
            info = client.users_info(user=uid)["user"]
            name_cache[uid] = (
                info.get("profile", {}).get("real_name") or info.get("name") or uid
            )
        except Exception:
            name_cache[uid] = uid
    speaker = name_cache[uid]

    out = []
    body = (event.get("text") or "").strip()
    # 첨부에서 뽑은 줄에도 **그 파일을 올린 메시지**의 좌표를 남긴다. 링크를 누르면
    # 원본 파일이 붙은 메시지가 열리므로, 사람이 근거를 확인하러 갈 자리가 맞다.
    source_ts = str(event.get("ts") or "")
    if body:
        out.append(writer.IncomingMessage(
            ts=ts, speaker=speaker, text=body, source_ts=source_ts,
        ))
    if event.get("files"):
        # 실시간 수집과 **같은 구조**를 쓴다. 한쪽만 추적 좌표를 남기면 그 경로로
        # 들어온 첨부만 조용히 추적이 끊긴다(설계 §5).
        staged = stage_attachments(
            event["files"], bot_token, storage,
            origin=AttachmentOrigin(
                workspace=workspace,
                channel_id=channel_id,
                message_ts=str(event.get("ts") or ""),
                thread_ts=str(event.get("thread_ts") or ""),
                human_upload_confirmed=bool(
                    event.get("user")
                    and not event.get("bot_id")
                    and not event.get("app_id")
                    # 변환 앱 PDF 는 받지만 **사람이 올린 것은 아니다**.
                    and not event.get(CONVERTER_MARK)
                ),
                # 실시간·정기·소급이 모두 이 함수를 지난다 — provenance 도 한 자리에서 건넨다.
                converter_app_id=str(event.get(CONVERTER_MARK) or ""),
            ),
            separate_attachments=separate_attachments,
        )
        if staged_out is not None:
            staged_out.extend(staged)
        for item in staged:
            lines = (
                attachment_line_selector(item)
                if attachment_line_selector is not None
                else item.lines
            )
            out.extend(
                writer.IncomingMessage(
                    ts=ts, speaker=speaker, text=ln, source_ts=source_ts,
                )
                for ln in lines
            )
            for w in item.warnings:
                log.warning("첨부 처리 경고: %s", w)
    return out


def collect_workspace(cfg, archive_dir: str, *, pace: float = PACE_SECONDS) -> dict:
    from slack_sdk import WebClient

    client = WebClient(token=cfg.bot_token)
    stats = {
        "channels": 0, "written": 0, "skipped": 0, "skipped_rule": 0,
        # 인수돼서 Master 가 손을 뗀 채널. 규칙 밖(`skipped_rule`)과 나눠 센다 —
        # 합치면 「왜 이 채널이 안 들어오나」 를 로그로 구분할 수 없다.
        "skipped_owner": 0, "failed": 0,
        # 운영 루트에 옛 배치(`workspaces/`)로 쓰게 돼 거절한 채널(B-99). 실패로도 센다.
        "refused_layout": 0,
    }
    name_cache: dict[str, str] = {}
    owner = OwnerLookup(cfg.key)

    try:
        channels = []
        cursor = None
        while True:
            res = client.conversations_list(
                types="public_channel,private_channel",
                exclude_archived=True,
                limit=200,
                cursor=cursor,
            )
            for channel in res.get("channels", []):
                if not channel.get("is_member"):
                    continue
                if not should_collect("#" + channel.get("name", "")):
                    stats["skipped_rule"] += 1
                    continue
                channels.append(channel)
            cursor = (res.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
    except Exception as e:
        log.error("[%s] 채널 목록 조회 실패: %s", cfg.key, e)
        stats["failed"] += 1
        return stats

    log.info("[%s] 대상 채널 %d개 (채널당 %.0f초 간격)", cfg.key, len(channels), pace)

    for i, ch in enumerate(channels):
        name = "#" + ch["name"]
        verdict = owner.master_may_write(ch["id"])
        if not verdict:
            # 인수된 채널은 Archiving Bot 이 쓴다. 정시 잡이 계속 메우면 인수
            # 이후 구간을 두 봇이 쓰게 된다.
            log.info("[%s] %s 인수된 채널이라 건너뛴다: %s", cfg.key, name, verdict.reason)
            stats["skipped_owner"] += 1
            continue
        # 이 잡은 옛 배치(`workspaces/<ws>/channels`)로 쓴다. 운영 루트에 그 배치가 생기면
        # Archiver 가 다음 기동을 거부한다(B-99, 2026-11-20 장애). Slack 을 읽기 전에 멈추고
        # **실패로 센다** — 조용히 넘기면 「수집이 돈다」 고 읽힌다.
        refusal = writer.legacy_layout_refusal(archive_dir, cfg.key)
        if refusal:
            log.error(
                "[%s] %s 운영 아카이브 루트라 옛 배치로 쓰지 않는다 code=%s",
                cfg.key, ch["id"], refusal,
            )
            stats["refused_layout"] += 1
            stats["failed"] += 1
            continue
        storage = attachment_storage(archive_dir, cfg.key, ch["id"])
        if i:
            time.sleep(pace)  # 분당 1요청 페이싱
        try:
            res = client.conversations_history(channel=ch["id"], limit=HISTORY_LIMIT)
        except Exception as e:
            log.warning("[%s] %s 히스토리 실패: %s", cfg.key, name, e)
            stats["failed"] += 1
            continue

        msgs = []
        staged: list = []
        for m in reversed(res.get("messages", [])):
            if (
                m.get("bot_id")
                or m.get("app_id")
                or m.get("subtype") not in (None, "file_share")
            ):
                # 지정된 변환 앱의 PDF 만 예외로 받는다(파일만, 본문 없이).
                m = converted_document_message(m)
                if m is None:
                    continue
            msgs.extend(_messages_from(
                client, m, cfg.bot_token, name_cache, storage,
                workspace=cfg.key, channel_id=ch["id"], staged_out=staged,
            ))

        canvas = canvas_lines(client, ch["id"], cfg.bot_token)
        if canvas.lines:
            now = datetime.now(UTC)
            msgs.extend(
                writer.IncomingMessage(
                    ts=now,
                    speaker="캔버스",
                    text=line,
                    dedupe_key=canvas.dedupe_key,
                )
                for line in canvas.lines
            )
        if canvas.file_ids:
            events, warnings = referenced_files(client, ch["id"], canvas.file_ids)
            for warning in warnings:
                log.warning("[%s] %s 캔버스 첨부: %s", cfg.key, name, warning)
            if events:
                canvas_files = collect_channel_files(
                    ChannelFileScan(channel_id=ch["id"], candidates=events),
                    cfg.bot_token,
                    storage,
                    workspace=cfg.key,
                )
                staged.extend(canvas_files)
                now = datetime.now(UTC)
                msgs.extend(
                    writer.IncomingMessage(ts=now, speaker="캔버스 첨부", text=line)
                    for item in canvas_files
                    for line in item.lines
                )
        for warning in canvas.warnings:
            log.warning("[%s] %s 캔버스 처리 경고: %s", cfg.key, name, warning)
        if not msgs:
            continue

        try:
            r = writer.ingest(
                archive_dir,
                workspace=cfg.key,
                channel=name,
                channel_id=ch["id"],
                messages=msgs,
                acl=[name],
            )
        except Exception as e:
            log.error("[%s] %s 저장 실패(형식 검사): %s", cfg.key, name, e)
            stats["failed"] += 1
            continue

        stats["channels"] += 1
        stats["written"] += r.written
        stats["skipped"] += len(msgs) - r.written
        if r.written:
            log.info("[%s] %s 신규 %d건", cfg.key, name, r.written)
        if r.refused:
            log.warning("[%s] %s 제외 대상 %d건", cfg.key, name, len(r.refused))
        if staged:
            # 쓴 건수가 아니라 **원문에 줄이 있는지**로 판정한다. 재변환 스크립트와
            # 같은 함수를 쓴다 — 판정이 둘이면 한쪽은 성공이라고 한다(§6).
            try:
                confirm_archived(
                    ArchiveStore(archive_dir), staged,
                    workspace=cfg.key, channel_id=ch["id"],
                )
            except Exception as e:
                log.warning("[%s] %s 첨부 원문 반영 확인 실패: %s", cfg.key, name, e)
    return stats


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    log.info("환경설정 출처: %s", load_env_file())

    # 앞 회차가 아직 안 끝났는데 타이머가 다시 뜨면(채널이 많으면 회차가 길어진다)
    # 같은 채널을 두 번 긁어 rate limit 만 소모한다. 봇 프로세스와는 다른 이름이라 서로 막지 않는다.
    lock = instance_lock("collect")
    try:
        lock.acquire()
    except AlreadyRunning as e:
        log.warning("앞 회차 백필이 아직 실행 중입니다. 이번 회차는 건너뜁니다 — %s", e)
        return 0
    except LockUnavailable as e:
        log.error("단일 실행 락을 만들 수 없어 백필을 멈춥니다 — %s", e)
        return 1

    try:
        return _collect_all()
    finally:
        lock.release()


def _collect_all() -> int:
    archive_dir = os.getenv("ARCHIVE_DIR", "./archive")
    pace = float(os.getenv("COLLECT_PACE_SECONDS", PACE_SECONDS))

    total = {"channels": 0, "written": 0, "skipped": 0, "failed": 0, "refused_layout": 0}
    for cfg in load_workspaces():
        s = collect_workspace(cfg, archive_dir, pace=pace)
        for k in total:
            total[k] += s.get(k, 0)
    log.info(
        "백필 완료 - 채널 %d, 신규 %d건, 중복 %d건, 실패 %d, 옛 배치 거절 %d",
        total["channels"], total["written"], total["skipped"], total["failed"],
        total["refused_layout"],
    )
    # 옛 배치 거절은 다른 채널이 써졌어도 실패로 끝낸다 — 타이머 실패로 드러나야 한다.
    if total["refused_layout"]:
        return 1
    return 1 if total["failed"] and not total["written"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
