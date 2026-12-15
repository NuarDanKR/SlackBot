"""Independent Slack archive collector. Writes the live archive (per-channel layout) only.

B-99 2단계(2026-11-24): 섀도 루트·섀도 모드·DM 인계 소비자를 없앴다. Archiver 가 쓰는
곳은 `ARCHIVE_DIR` 하나다.
"""
from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from slack_sdk.errors import SlackApiError

from .archive import (
    attachment_ack,
    channel_membership,
    image_description_notification,
    ingest_ack,
    shadow_paths,
    writer,
)
from .archive.archiving_state import IngestState
from .archive.attachment_writer import raw_lines_for
from .archive.attachment_writer import write_docs as write_attachment_docs
from .archive.converter_bots import converted_document_message
from .archive.revision_reader import CURRENT_MARKER, strip_marker
from .archive.revision_store import record_revision
from .archive.store import ArchiveStore
from .archive.write_owner import OwnerLookup
from .attachment_trace import ARCHIVE_DONE, confirm_archived, line_hash
from .collect import _messages_from
from .lock import AlreadyRunning, instance_lock
from .workspaces import env_suffix

log = logging.getLogger("tybot.archiving_bot")


class ArchiverConfigError(RuntimeError):
    """A missing or unsafe archiver configuration must prevent startup."""


@dataclass(frozen=True)
class ArchiverWorkspace:
    key: str
    bot_token: str
    app_token: str
    team_id: str
    master_bot_user_id: str
    allowed_channels: frozenset[str]
    separate_attachments: bool = False
    bot_user_id: str = ""


def deliver_image_description_notice(client, cfg: ArchiverWorkspace, notice) -> bool:
    """Post the completion reply (fixed status, or the published recognition) after a current membership check."""
    if notice.channel_id not in cfg.allowed_channels:
        log.warning("[%s] image notice discarded: unregistered channel=%s", cfg.key, notice.channel_id)
        return True
    try:
        info = client.conversations_info(channel=notice.channel_id).get("channel") or {}
        if not info.get("is_member"):
            log.warning("[%s] image notice discarded: not a member channel=%s", cfg.key, notice.channel_id)
            return True
        client.chat_postMessage(
            channel=notice.channel_id,
            thread_ts=notice.message_ts,
            text=notice.text,
            client_msg_id=notice.client_msg_id,
        )
        return True
    except SlackApiError:
        log.warning("[%s] image notice delivery deferred channel=%s", cfg.key, notice.channel_id)
        return False


def record_image_receipts(workspace: str, channel_id: str, message_ts: str, docs) -> int:
    """B-100 — 수집한 이미지마다 「접수」 상태를 DB 에 적는다. 댓글은 전달 루프가 단다.

    Vision 정책이 켜졌는지는 Vision 표를 열지 않고 `image_notice_vision_enabled()`
    (SECURITY DEFINER, 참·거짓만)로 본다. 꺼져 있으면 「기본 OCR 만 씀」 으로 보인다.
    """
    from .archive import image_status_notice as notices

    targets = [
        doc for doc in docs
        if str(getattr(doc, "filetype", "") or "").lower() in notices.VISION_FILETYPES
    ]
    if not targets or not os.getenv("DATABASE_URL"):
        return 0
    recorded = 0
    with notices.connect() as connection:
        with connection.cursor() as cur:
            cur.execute("SELECT image_notice_vision_enabled(%s) AS enabled", (workspace,))
            enabled = bool((cur.fetchone() or {}).get("enabled"))
        repo = notices.PostgresNoticeRepo(connection)
        for doc in targets:
            key = notices.NoticeKey(workspace, channel_id, message_ts, str(doc.file_id))
            payload = notices.receipt_payload(
                name=str(getattr(doc, "name", "") or ""),
                conversion_state=str(getattr(doc, "conversion_state", "") or ""),
                has_text=bool(str(getattr(doc, "text", "") or "").strip()),
                vision_enabled=enabled,
            )
            if repo.record(notices.NoticeRow(key=key, phase=notices.ACCEPTED, payload=payload)):
                recorded += 1
    return recorded


def handle_image_retry_command(client, cfg: ArchiverWorkspace, event: dict, *, connect=None) -> str:
    """B-102 — 이미지 스레드에 사람이 「재처리」 라고 답하면 Vision 재처리를 줄 세운다.

    모델은 부르지 않는다. DB 함수가 실패한 이미지인지·한도(2회)·대기 중복을 판정하고 상태
    댓글을 「재처리 대기」 로 바꾼다. 결과는 요청한 사람에게만(ephemeral) 알린다. 답글
    자체는 다른 사람 발언처럼 원문으로 수집된다(이 함수와 무관).
    """
    from .archive import image_description_retry as retry
    from .archive import image_status_notice as notices

    if event.get("channel_type") not in ("channel", "group"):
        return "skipped"
    if event.get("bot_id") or event.get("app_id") or event.get("subtype"):
        return "skipped"
    user = str(event.get("user") or "")
    channel_id = str(event.get("channel") or "")
    ts = str(event.get("ts") or "")
    thread_ts = str(event.get("thread_ts") or "")
    if not user or not thread_ts or thread_ts == ts:
        return "skipped"
    if not retry.is_retry_command(event.get("text")):
        return "skipped"
    if channel_id not in cfg.allowed_channels:
        return "skipped-channel"
    if connect is None and not os.getenv("DATABASE_URL"):
        return "skipped-database"
    try:
        with (connect or notices.connect)() as connection:
            results = retry.request_retry(
                connection,
                workspace=cfg.key,
                channel_id=channel_id,
                message_ts=thread_ts,
                source="slack",
                requested_by=user,
            )
        text = retry.slack_reply(results)
        outcome = ",".join(sorted({r.code for r in results})) or "not_found"
    except Exception as exc:  # noqa: BLE001 - DB 본문을 사용자·로그에 싣지 않는다
        log.warning("[%s] image retry request failed: %s", cfg.key, type(exc).__name__)
        text = "지금은 재처리 요청을 받을 수 없습니다. 잠시 뒤 다시 답하거나 관리 콘솔 담당자에게 알려 주세요."
        outcome = "failed"
    try:
        client.chat_postEphemeral(channel=channel_id, user=user, thread_ts=thread_ts, text=text)
    except Exception as exc:  # noqa: BLE001 - 안내 실패가 요청을 되돌리지는 않는다
        log.warning("[%s] image retry reply failed: %s", cfg.key, type(exc).__name__)
    log.info("[%s] image retry request channel=%s outcome=%s", cfg.key, channel_id, outcome)
    return outcome


def validate_slack_identity(cfg: ArchiverWorkspace, identity: dict) -> None:
    if identity.get("team_id") != cfg.team_id:
        raise ArchiverConfigError(f"archiver token belongs to the wrong workspace: {cfg.key}")
    if not identity.get("user_id"):
        raise ArchiverConfigError(f"archiver bot identity is missing: {cfg.key}")
    if cfg.bot_user_id and identity.get("user_id") != cfg.bot_user_id:
        raise ArchiverConfigError(f"archiver token belongs to the wrong bot: {cfg.key}")
    if cfg.master_bot_user_id and identity.get("user_id") == cfg.master_bot_user_id:
        raise ArchiverConfigError(f"archiver app is the TYBot app in workspace {cfg.key}")


def load_archiver_workspaces(env: dict[str, str] | None = None) -> list[ArchiverWorkspace]:
    values = os.environ if env is None else env
    source = values.get("ARCHIVER_CONFIG_SOURCE", "db").strip().lower()
    if source == "db":
        key = values.get("ARCHIVER_WORKSPACE", "").strip().lower()
        if not key:
            raise ArchiverConfigError("ARCHIVER_WORKSPACE is required for DB configuration")
        from .archiver_runtime_store import load_runtime_config

        row = load_runtime_config(key)
        channel_ids = frozenset(str(value) for value in row["channel_ids"])
        return [ArchiverWorkspace(
            key=key,
            bot_token=str(row["bot_token"]),
            app_token=str(row["app_token"]),
            team_id=str(row["team_id"]),
            master_bot_user_id=str(row["master_bot_user_id"]),
            allowed_channels=channel_ids,
            separate_attachments=bool(row.get("separate_attachments", False)),
            bot_user_id=str(row.get("bot_user_id") or ""),
        )]
    if source != "env":
        raise ArchiverConfigError("ARCHIVER_CONFIG_SOURCE must be db or env")
    keys = [key.strip() for key in values.get("ARCHIVER_WORKSPACES", "").split(",") if key.strip()]
    if len(keys) != 1:
        raise ArchiverConfigError("one archiver workspace is required per process")
    configs = []
    for key in keys:
        suffix = env_suffix(key)
        bot = values.get(f"ARCHIVER_BOT_TOKEN_{suffix}", "")
        app = values.get(f"ARCHIVER_APP_TOKEN_{suffix}", "")
        team_id = values.get(f"ARCHIVER_TEAM_ID_{suffix}", "")
        master_user_id = values.get(f"ARCHIVER_MASTER_BOT_USER_{suffix}", "")
        channel_ids = [
            item.strip()
            for item in values.get(f"ARCHIVER_CHANNEL_IDS_{suffix}", "").split(",")
            if item.strip()
        ]
        if not bot or not app or not team_id:
            raise ArchiverConfigError(f"archiver identity or token pair missing for {key}")
        if not channel_ids or any(
            re.fullmatch(r"[CG][A-Z0-9]{8,}", item) is None for item in channel_ids
        ):
            raise ArchiverConfigError(f"archiver needs valid channel IDs for {key}")
        master_bot = values.get(f"SLACK_BOT_TOKEN_{suffix}") or values.get("SLACK_BOT_TOKEN")
        master_app = values.get(f"SLACK_APP_TOKEN_{suffix}") or values.get("SLACK_APP_TOKEN")
        if bot == master_bot or app == master_app:
            raise ArchiverConfigError(f"archiver and TYBot tokens must differ for {key}")
        configs.append(
            ArchiverWorkspace(
                key,
                bot,
                app,
                team_id,
                master_user_id,
                frozenset(channel_ids),
                values.get("ARCHIVE_SEPARATE_ATTACHMENTS", "").strip().lower()
                in {"1", "true", "yes", "on"},
            )
        )
    return configs


#: B-99 2단계로 은퇴한 설정. 남아 있어도 읽지 않고, 기동 로그에 한 줄 남긴다.
#: 조용히 무시하면 운영자는 그 값이 아직 무언가를 하고 있다고 믿는다.
RETIRED_SETTINGS = (
    "ARCHIVER_SHADOW_DIR",
    "ARCHIVER_SHADOW_LAYOUT",
    "ARCHIVER_DM_CONSUME_ENABLED",
    "ARCHIVER_DM_POLL_SECONDS",
)

_OFF_VALUES = frozenset({"0", "false", "no", "off"})


def retired_settings(env: dict[str, str] | None = None) -> list[str]:
    values = os.environ if env is None else env
    return [name for name in RETIRED_SETTINGS if str(values.get(name, "")).strip()]


def archive_root(workspace: str, env: dict[str, str] | None = None) -> Path:
    """Archiver 가 쓰는 **유일한** 루트(`ARCHIVE_DIR`).

    전에는 섀도 루트와 운영 루트 둘을 받았다. 두 쓰기 경로가 남아 있는 한 한쪽이 만든
    디렉터리가 다른 쪽의 기동을 막았다(2026-11-20 장애, B-99).
    """
    values = os.environ if env is None else env
    if values.get("ARCHIVER_LIVE_WRITES_ENABLED", "").strip().lower() in _OFF_VALUES:
        # 운영 쓰기가 아닌 모드는 이제 없다. 끈 값을 「섀도로 돌아간다」 로 읽으면 안 된다.
        raise ArchiverConfigError(
            "ARCHIVER_LIVE_WRITES_ENABLED is off, but the Archiver has no non-live mode "
            "since B-99 stage 2. Remove the setting, or stop the unit to stop collection."
        )
    supplied = values.get("ARCHIVE_DIR", "")
    if not supplied or not Path(supplied).is_absolute():
        raise ArchiverConfigError("ARCHIVE_DIR must be an explicit absolute path")
    root = Path(supplied).resolve()
    if not root.is_dir():
        raise ArchiverConfigError("live archive root must already exist")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", workspace):
        raise ArchiverConfigError("invalid workspace key for live archive")
    # Unrelated legacy namespaces must not prevent a new workspace starting.
    # Keep the same-workspace guard to avoid two canonical layouts for its data.
    legacy = root / "workspaces" / workspace
    if legacy.exists() or legacy.is_symlink():
        # 원인과 조치를 같이 적는다(B-99). 2026-11-20 Master 의 옛 DM 쓰기가 이 디렉터리를
        # 다시 만들었고, 메시지만으로는 무엇을 해야 하는지 알 수 없었다.
        raise ArchiverConfigError(
            f"live archive root still contains legacy workspace: {workspace} "
            f"({legacy}). Move it out (do not delete) to an "
            "archive-legacy-quarantine-<date>/workspaces directory, merge it with "
            "scripts/promote_legacy_archive.py (B-98), then restart. See BACKLOG B-99."
        )
    return root


class ArchiveCollector:
    """한 워크스페이스의 채널 원문을 운영 아카이브에 쓴다.

    채널마다 `<root>/<ws>/<cid>__<name>/archive` 에 쓴다(`shadow_paths` — 이름만 옛것이다).
    쓸지 말지는 채널 모드(`active`)와 DB 의 소유 기록이 정한다 — Master 와 동시에 쓰지 않는다.
    """

    def __init__(self, cfg: ArchiverWorkspace, root: Path, *, membership_repo=None,
                 owner_lookup=None, image_receipts=record_image_receipts) -> None:
        # 채널별 배치의 원문에는 추출 본문을 넣지 않는다 — 첨부 본문은 정본 문서로 따로 간다.
        # 섀도 시절에는 기동 설정이 켰다. 이제 배치가 하나뿐이라 항상 켠다.
        if not cfg.separate_attachments:
            cfg = replace(cfg, separate_attachments=True)
        self.cfg = cfg
        self.root = root
        self._membership_repo = membership_repo
        self._names: dict[str, str] = {}
        self._store = ArchiveStore(root)
        self._owner_lookup = owner_lookup
        self._image_receipts = image_receipts

    def _channel_archive(self, channel_id: str, channel: str,
                         root: Path | None = None) -> Path:
        return shadow_paths.archive_dir(root or self.root, self.cfg.key, channel_id, channel)

    def _destination(self, channel_id: str) -> tuple[Path, str, ArchiveStore] | None:
        if self._membership_repo is None:
            # 오프라인 시험 전용이다. `_serve` 는 항상 멤버십 저장소와 소유 조회를 넘긴다.
            return self.root, ingest_ack.LIVE, self._store
        try:
            row = channel_membership.channel_row(
                self._membership_repo, self.cfg.key, channel_id
            )
            if not channel_membership.is_collectible(row):
                return None
            if self._owner_lookup is None:
                return None
            flag = self._owner_lookup.archiver_live_flag()
            if not flag or not self._owner_lookup.archiver_may_write_live(
                channel_id, archiver_flag=flag
            ):
                return None
            return self.root, ingest_ack.LIVE, self._store
        except Exception:
            log.exception("[%s] live destination authorization failed ch=%s", self.cfg.key, channel_id)
            return None

    def _collection_channel(self, client, channel_id: str) -> tuple[str, bool] | None:
        """Resolve an invited channel while respecting the operator stop switch."""
        if self._membership_repo is not None:
            channel_membership.ensure_registered(
                client, self._membership_repo, self.cfg.key, channel_id
            )
            row = channel_membership.channel_row(
                self._membership_repo, self.cfg.key, channel_id
            )
            if not channel_membership.is_collectible(row):
                return None
            if not self._membership_repo.mark_channel_event(self.cfg.key, channel_id):
                return None
            name = str(row.get("channel_name") or "")
            channel = "#" + name.removeprefix("#") if name else f"#{channel_id}"
            return channel, bool(row.get("is_private"))

        # Legacy environment configuration remains available for offline tests
        # and emergency rollback. Production DB configuration passes a repo and
        # uses Slack membership as the source of truth instead of this snapshot.
        if channel_id not in self.cfg.allowed_channels:
            return None
        info = client.conversations_info(channel=channel_id).get("channel") or {}
        if info.get("id") != channel_id or not info.get("is_member"):
            return None
        return "#" + str(info.get("name") or ""), bool(info.get("is_private"))

    def ingest_event(self, client, event: dict) -> str:
        """Ingest a human channel event; skip unsupported events without guessing."""
        if event.get("channel_type") not in ("channel", "group"):
            return "skipped-scope"
        subtype = str(event.get("subtype") or "")
        channel_id = str(event.get("channel") or "")
        if not channel_id:
            return "skipped-channel"
        channel_info = self._collection_channel(client, channel_id)
        if channel_info is None:
            return "skipped-membership"
        channel, is_private = channel_info

        if subtype in ("message_changed", "message_deleted"):
            return self._ingest_revision(client, event, channel, channel_id)
        if event.get("bot_id") or event.get("app_id") or subtype not in ("", "file_share"):
            # 지정된 변환 앱(rhwp)의 PDF 만 예외로 받는다 — 파일만, 본문 없이.
            converted = converted_document_message(event)
            if converted is None:
                return "skipped-bot-or-system"
            return self.ingest_message(
                client, converted, channel=channel, channel_id=channel_id,
                is_private=is_private,
            )
        if not event.get("user") or not event.get("ts"):
            return "skipped-identity"

        # 여기서부터는 실시간·소급이 **같은 경로**를 쓴다. 규칙을 복제하면
        # 같은 대화가 들어온 길에 따라 다르게 남는다. 다른 것은 접수 댓글 하나다 —
        # 소급이 옛 이미지 스레드마다 댓글을 달면 안 된다(B-100).
        return self.ingest_message(
            client, event, channel=channel, channel_id=channel_id, is_private=is_private,
            announce_images=True,
        )

    def ingest_message(
        self, client, event: dict, *, channel: str, channel_id: str, is_private: bool,
        announce_images: bool = False,
    ) -> str:
        """사람 메시지 하나를 **원문·첨부·revision·ACK 까지** 처리한다.

        실시간 이벤트와 소급(`conversations.history`) 메시지가 이 메서드를 함께
        쓴다. Slack 은 둘을 같은 모양(`ts`·`user`·`text`·`files`)으로 주므로 규칙을
        복제할 이유가 없다 — 복제하면 PII 검사·ACL·중복 방지·첨부 처리가 두 벌이
        되고, 한쪽만 고치는 날 **같은 대화가 들어온 길에 따라 다르게 남는다.**

        돌려주는 값은 `written`·`duplicate`·`refused`·`partial` 등이고, 소급
        engine 은 그 값으로 건수를 센다(`backfill.run`).
        """
        # 여기서부터가 **이 메시지를 우리가 맡았다**는 뜻이다. 앞의 skip 들은
        # 범위 밖이라 상태를 남기지 않는다 — 남기면 「받았는데 안 됐다」 가
        # 쌓여서 진짜 미완료를 덮는다.
        destination = self._destination(channel_id)
        if destination is None:
            return "refused"
        root, written_to, archive_store = destination
        message_ts = str(event["ts"])
        self._ack(channel_id, message_ts, IngestState.RECEIVED, written_to=written_to)

        from .archive.files import attachment_storage

        channel_archive = self._channel_archive(channel_id, channel, root)
        storage = attachment_storage(
            root, self.cfg.key, channel_id,
            channel_root=channel_archive.parent if channel_archive else None,
        )
        staged: list = []
        messages = _messages_from(
            client, event, self.cfg.bot_token, self._names, storage,
            workspace=self.cfg.key, channel_id=channel_id, staged_out=staged,
            attachment_line_selector=lambda item: raw_lines_for(
                item, separate=self.cfg.separate_attachments
            ),
            separate_attachments=self.cfg.separate_attachments,
        )
        # 수집하지 않는 첨부(HWP/HWPX, B-113)는 참조 줄만 원문에 들어가고 결말 계산에서 빠진다.
        # 일부러 받지 않은 파일을 「원본 없음」 으로 세면 메시지가 영원히 partial 로 남는다.
        linked = staged
        staged = [item for item in staged if not getattr(item, "collection_excluded", False)]
        if not messages:
            self._ack(channel_id, message_ts, IngestState.FAILED,
                      written_to=written_to, error_code="no-message")
            return "skipped-empty"
        result = writer.ingest(
            root,
            workspace=self.cfg.key,
            channel=channel,
            channel_id=channel_id,
            messages=messages,
            visibility="private" if is_private else "public",
            acl=[channel],
            channel_directory=channel_archive,
        )
        # 원문이 파일에 들어갔다. **아직 ready 가 아니다** — 뒤에 볼 것이 남았다.
        # 새로 쓴 경우뿐 아니라 Slack 재전달로 이미 같은 원문이 확인된 경우도
        # raw_written 이다. ACK 장애 때 원문만 저장된 뒤 재전달되면 이 단계를
        # 다시 남겨야 received -> ready 점프가 거부되어 영원히 received 에
        # 머무는 일을 막는다.
        raw_confirmed = bool(result.written) or (
            not result.refused and result.path.is_file()
        )
        if not raw_confirmed and not result.refused:
            self._ack(
                channel_id, message_ts, IngestState.PARTIAL,
                written_to=written_to, error_code="raw-unconfirmed",
            )
            return "partial"
        if raw_confirmed:
            self._ack(
                channel_id, message_ts, IngestState.RAW_WRITTEN,
                attachment_total=len(staged), attachment_ready=0,
                doc_path=self._relative_doc_path(result.path, root),
                written_to=written_to,
            )
        canonical_docs = []
        if linked and raw_confirmed:
            # A canonical attachment without its raw Slack reference has no
            # verifiable provenance. Publish it only after raw is confirmed.
            canonical_docs = write_attachment_docs(
                root,
                linked,
                workspace=self.cfg.key,
                channel_id=channel_id,
                channel=channel,
                visibility="private" if is_private else "public",
                acl=frozenset({channel}),
                channel_archive=channel_archive,
            )
        if announce_images and canonical_docs and self._image_receipts is not None:
            try:
                self._image_receipts(self.cfg.key, channel_id, message_ts, canonical_docs)
            except Exception:  # noqa: BLE001 - 상태 기록 실패가 수집을 멈추지 않는다
                # 상태 댓글은 수집을 막지 않는다. 원문·첨부는 이미 들어갔다.
                log.warning("[%s] image receipt not recorded ch=%s", self.cfg.key, channel_id)
        if staged:
            # 첨부가 있으면 **본문만으로 ready 라고 하지 않는다.**
            self._ack(
                channel_id, message_ts, IngestState.ATTACHMENT_PENDING,
                attachment_total=len(staged), attachment_ready=0,
                written_to=written_to,
            )
            try:
                archive_states = confirm_archived(
                    archive_store,
                    linked,
                    workspace=self.cfg.key,
                    channel_id=channel_id,
                    hash_selector=lambda item: [
                        line_hash(line)
                        for line in raw_lines_for(
                            item, separate=self.cfg.separate_attachments
                        )
                    ],
                )
            except Exception:
                log.exception("[%s] attachment archive confirmation failed", self.cfg.key)
                self._ack(
                    channel_id, message_ts, IngestState.PARTIAL,
                    error_code="attachment-unconfirmed", written_to=written_to,
                )
                return "metadata-unconfirmed"
            # 결말 판정은 `attachment_ack.classify` 한 곳이 한다. 변환 완료 뒤
            # 갱신하는 경로(`ack_reconcile`)도 같은 함수를 쓴다 — 규칙이 두 벌이면
            # 들어온 길에 따라 다른 말이 나간다.
            # **둘 다 참이어야 보관이다.**
            #
            # `ARCHIVE_DONE` 은 「첨부 참조 줄이 원문에 들어갔나」 다. 들어갔다고
            # 원본 바이트가 남은 것은 아니다 — digest 는 쓰기 **전에** 계산되므로
            # 원본 쓰기가 실패해도 참조 줄과 정본은 나온다. 둘을 같은 것으로 보면
            # 없는 원본을 있다고 세고, 그 메시지가 `ready` 가 된다.
            outcome = attachment_ack.classify(
                [item.file_id for item in staged],
                stored={
                    item.file_id: (
                        archive_states.get(item.file_id) == ARCHIVE_DONE
                        and attachment_ack.retained_from_metadata(
                            getattr(item, "metadata_path", None)
                        ) is True
                    )
                    for item in staged
                },
                conversion={doc.file_id: doc.conversion_state for doc in canonical_docs},
                has_text={doc.file_id: bool(doc.text.strip()) for doc in canonical_docs},
            )
            attachment_ready = outcome.ready
        else:
            outcome = attachment_ack.Outcome(0, 0, "")
            attachment_ready = 0
        if result.refused:
            # 일부만 들어갔으면 partial, 하나도 못 들어갔으면 refused 다.
            # 거부 본문은 남기지 않는다(절대 원칙 5) — 사유 코드만 든다.
            self._ack(
                channel_id, message_ts,
                IngestState.PARTIAL if result.written else IngestState.REFUSED,
                error_code="screened", written_to=written_to,
            )
            return "partial" if result.written else "refused"
        if (
            (event.get("text") or "").strip()
            and not self._record_revision(
                channel_id=channel_id,
                message_ts=str(event["ts"]),
                kind="create",
                body=str(event.get("text") or "").strip(),
                line_body=writer.stored_text(str(event.get("text") or "").strip()),
                author_id=str(event.get("user") or ""),
                doc_path=self._relative_doc_path(result.path, root),
            )
        ):
            self._ack(
                channel_id, message_ts, IngestState.PARTIAL,
                error_code="revision-unconfirmed", written_to=written_to,
            )
            return "metadata-unconfirmed"
        # **여기가 마지막이다.** 첨부 확인·거부 판정·revision 기록을 전부 지난
        # 뒤에만 ready 다. 앞에서 찍으면 그 뒤 단계가 실패해도 이미 「됐다」 고
        # 적힌 상태로 남고, 그 상태는 되돌리지 않는다(terminal).
        # **`ready` 는 「전부 검색된다」 는 뜻이다.** 변환할 수 없는 형식처럼
        # 더 할 일이 없는 경우도 검색은 안 되므로 `ready` 로 올리지 않는다 —
        # 올리면 그 상태의 뜻이 조용히 바뀌고 `is_searchable()` 을 믿는 경로가
        # 함께 틀린다. 끝났다는 것은 상태가 아니라 **문장**으로 말한다.
        final_state = (
            IngestState.READY if outcome.all_ready else IngestState.PARTIAL
        )
        self._ack(
            channel_id,
            message_ts,
            final_state,
            attachment_total=len(staged),
            attachment_ready=attachment_ready,
            doc_path=self._relative_doc_path(result.path, root) if raw_confirmed else "",
            error_code=outcome.error_code,
            written_to=written_to,
        )
        if final_state != IngestState.READY:
            return "partial"
        return "written" if result.written else "duplicate"

    def _speaker(self, client, user_id: str) -> str:
        if user_id not in self._names:
            try:
                user = client.users_info(user=user_id)["user"]
                self._names[user_id] = (
                    user.get("profile", {}).get("real_name")
                    or user.get("name")
                    or user_id
                )
            except (KeyError, SlackApiError):
                self._names[user_id] = user_id
        return self._names[user_id]

    def _ingest_revision(self, client, event: dict, channel: str, channel_id: str) -> str:
        destination = self._destination(channel_id)
        if destination is None:
            return "refused"
        root, written_to, _ = destination
        subtype = str(event.get("subtype") or "")
        current = event.get("message") or {}
        previous = event.get("previous_message") or {}
        source = current if subtype == "message_changed" else previous
        if source.get("bot_id"):
            return "skipped-bot-or-system"
        message_ts = str(source.get("ts") or event.get("deleted_ts") or "")
        user_id = str(source.get("user") or previous.get("user") or "")
        if not message_ts or not user_id:
            return "skipped-identity"
        # 수정·삭제도 수집이다. 다만 **`ready` 로 올리지 않는다** —
        # revision reader 가 붙기 전에는 검색이 `[수정 전]`·`[삭제 전]` 줄을
        # 그대로 집는다. 「검색 가능」 이라고 말하면 지워진 문장을 찾아 주겠다고
        # 약속하는 셈이다.
        self._ack(channel_id, message_ts, IngestState.RECEIVED, written_to=written_to)
        event_ts = str(event.get("event_ts") or event.get("ts") or message_ts)
        when = datetime.fromtimestamp(float(event_ts), tz=UTC)
        speaker = self._speaker(client, user_id)
        old_body = str(previous.get("text") or "").strip()

        if subtype == "message_changed":
            new_body = str(current.get("text") or "").strip()
            if not new_body:
                return "skipped-empty"
            messages = [
                writer.IncomingMessage(
                    when, speaker, f"[수정 전] {old_body}",
                    dedupe_key=f"revision:{message_ts}:{event_ts}:before",
                    source_ts=message_ts,
                ),
                writer.IncomingMessage(
                    when, speaker, f"[수정 후] {new_body}",
                    dedupe_key=f"revision:{message_ts}:{event_ts}:after",
                    source_ts=message_ts,
                ),
            ]
            kind = "change"
            body = new_body
            # 파일에 남는 모양으로도 해시를 남긴다. 여러 줄은 접히고 민감정보는
            # 가려져 원문 해시와 달라진다 — 그 차이로 고친 문장이 근거에서 빠졌다.
            line_body = strip_marker(writer.stored_text(f"{CURRENT_MARKER} {new_body}"))[1]
            edited_ts = str((current.get("edited") or {}).get("ts") or event_ts)
        else:
            messages = [
                writer.IncomingMessage(
                    when, speaker, f"[삭제 전] {old_body}",
                    dedupe_key=f"revision:{message_ts}:{event_ts}:before-delete",
                    source_ts=message_ts,
                ),
                writer.IncomingMessage(
                    when, speaker, "[삭제됨] Slack에서 삭제된 메시지",
                    dedupe_key=f"revision:{message_ts}:{event_ts}:deleted",
                    source_ts=message_ts,
                ),
            ]
            kind = "delete"
            body = ""
            line_body = ""
            edited_ts = event_ts

        result = writer.ingest(
            root,
            workspace=self.cfg.key,
            channel=channel,
            channel_id=channel_id,
            messages=messages,
            acl=[channel],
            channel_directory=self._channel_archive(channel_id, channel, root),
        )
        if result.refused:
            self._ack(
                channel_id, message_ts,
                IngestState.PARTIAL if result.written else IngestState.REFUSED,
                error_code="screened", written_to=written_to,
            )
            return "partial" if result.written else "refused"
        if not self._record_revision(
            channel_id=channel_id,
            message_ts=message_ts,
            kind=kind,
            body=body,
            line_body=line_body,
            edited_ts=edited_ts,
            author_id=user_id,
            doc_path=self._relative_doc_path(result.path, root),
            previous_body=old_body,
        ):
            self._ack(
                channel_id, message_ts, IngestState.PARTIAL,
                error_code="revision-unconfirmed", written_to=written_to,
            )
            return "metadata-unconfirmed"
        # 원문에는 들어갔다. **여기서 멈춘다** — `raw_written` 까지다.
        # `ready` 는 revision reader 가 붙어 「최신 비삭제만 보인다」 가 참이
        # 된 뒤에나 말할 수 있다.
        self._ack(
            channel_id, message_ts, IngestState.RAW_WRITTEN,
            doc_path=self._relative_doc_path(result.path, root),
            written_to=written_to,
        )
        return "revision-written" if result.written else "revision-duplicate"

    def _ack(self, channel_id: str, message_ts: str, target, **values) -> None:
        """수집 상태를 남긴다. **실패해도 수집을 막지 않는다.**

        놓친 원본은 되돌릴 수 없다 — Slack 백필은 분당 1요청이라 사실상 복구가
        안 된다. 반대로 ACK 는 나중에 다시 만들 수 있다.

        좌표를 **인자로 받는다.** 전에는 인스턴스에 들고 있었는데, 두 채널의
        이벤트가 번갈아 들어오면 뒤에 온 것이 앞의 좌표를 덮어 **엉뚱한 채널에
        기록**한다. 한 프로세스가 여러 채널을 보는 것이 정상 동작이다.

        쓰는 곳은 운영 아카이브 하나라 `written_to=LIVE` 다(B-99 2단계).
        """
        try:
            ingest_ack.advance(
                workspace=self.cfg.key,
                channel_id=channel_id,
                message_ts=message_ts,
                target=target,
                written_to=values.pop("written_to", ingest_ack.LIVE),
                **values,
            )
        except Exception:
            # `advance` 도 안에서 삼키지만 여기서 한 번 더 막는다. 저 안의 처리가
            # 바뀌어도 수집은 계속 돌아야 한다 — 한쪽만 고치는 날이 오기 때문이다.
            log.exception("[%s] 수집 상태 기록 실패 ts=%s", self.cfg.key, message_ts)

    def _relative_doc_path(self, path: Path | str, root: Path | None = None) -> str:
        candidate = Path(path)
        try:
            return candidate.resolve().relative_to((root or self.root).resolve()).as_posix()
        except ValueError:
            raise ArchiverConfigError("revision document escaped the archive root") from None

    def _record_revision(self, **values) -> bool:
        if not os.getenv("DATABASE_URL"):
            return True
        try:
            record_revision(
                workspace=self.cfg.key,
                **values,
            )
        except Exception:
            log.exception("[%s] revision metadata write failed", self.cfg.key)
            return False
        return True


def _membership_sync_loop(client, repo, workspace: str, stop: threading.Event,
                          interval_seconds: int) -> None:
    """Refresh invitations between process starts without stopping collection."""
    while not stop.wait(interval_seconds):
        try:
            channel_membership.sync(client, repo, workspace, actor="periodic-membership-sync")
        except Exception:
            log.exception("[%s] periodic channel membership sync failed", workspace)


def _backfill_loop(runner, stop: threading.Event, interval_seconds: int) -> None:
    while not stop.is_set():
        try:
            if runner.run_once():
                continue
        except Exception:
            log.exception("[%s] backfill queue poll failed", runner.workspace)
        try:
            # 대기열이 비었을 때 — 파일 탭 복구본의 야간 재확인(B-113). 파일 목록만 읽고, 하루
            # 한 번(KST 02시 뒤) 상한씩 이어 간다. 새 프로세스·타이머를 만들지 않는다.
            recheck = getattr(runner, "recheck_files", None)
            if recheck is not None:
                recheck()
        except Exception:
            log.exception("[%s] file recheck failed", runner.workspace)
        stop.wait(interval_seconds)


def _serve(cfg: ArchiverWorkspace, root: Path) -> None:
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    from .console.archiving_repo import default_repo

    app = App(token=cfg.bot_token)
    validate_slack_identity(cfg, app.client.auth_test())
    repo = default_repo()
    channel_membership.sync(app.client, repo, cfg.key, actor="startup-membership-sync")
    collector = ArchiveCollector(
        cfg, root, membership_repo=repo,
        owner_lookup=OwnerLookup(cfg.key, cache_seconds=0),
    )
    recovered = ingest_ack.drain_outbox(cfg.key)
    if recovered["applied"] or recovered["left"]:
        log.info(
            "[%s] ACK outbox recovery applied=%s left=%s",
            cfg.key, recovered["applied"], recovered["left"],
        )

    def image_notice_loop() -> None:
        from .archive import image_status_notice as notices

        while not stop.is_set():
            # 배포 전에 쌓인 옛 완료 알림(JSONL)만 비운다. 새 상태는 DB 로만 온다.
            outcome = image_description_notification.drain(
                cfg.key, lambda notice: deliver_image_description_notice(app.client, cfg, notice)
            )
            if outcome["sent"] or outcome["invalid"] or outcome.get("error"):
                log.info("[%s] image notice outbox sent=%s left=%s invalid=%s", cfg.key,
                         outcome["sent"], outcome["left"], outcome["invalid"])
            if os.getenv("DATABASE_URL"):
                try:
                    with notices.connect() as connection:
                        counts = notices.deliver_pending(
                            app.client,
                            notices.PostgresNoticeRepo(connection),
                            cfg.key,
                            allowed_channels=cfg.allowed_channels,
                            bot_user_id=cfg.bot_user_id,
                        )
                    if any(counts.values()):
                        log.info("[%s] image status notices %s", cfg.key, counts)
                except Exception as exc:  # noqa: BLE001 - 전달 실패는 다음 회차에 다시 본다
                    # 본문 없이 종류만. 다음 회차에 다시 본다 — 상태는 DB 에 남아 있다.
                    log.warning("[%s] image status delivery deferred: %s",
                                cfg.key, type(exc).__name__)
            stop.wait(15)

    @app.event("message")
    def on_message(event, client):
        try:
            outcome = collector.ingest_event(client, event)
            log.info("[%s] archive event outcome=%s channel=%s", cfg.key, outcome, event.get("channel"))
        except Exception:
            log.exception("[%s] archive event failed channel=%s", cfg.key, event.get("channel"))
        # B-102 재처리 요청. 수집 결과와 무관하게 본다 — 수집이 실패해도 요청은 받는다.
        try:
            handle_image_retry_command(client, cfg, event)
        except Exception:
            log.exception("[%s] image retry command failed channel=%s", cfg.key, event.get("channel"))

    stop = threading.Event()
    interval = int(os.getenv("ARCHIVER_MEMBERSHIP_SYNC_SECONDS", "300"))
    if interval < 60:
        raise ArchiverConfigError("ARCHIVER_MEMBERSHIP_SYNC_SECONDS must be at least 60")
    sync_thread = threading.Thread(
        target=_membership_sync_loop,
        args=(app.client, repo, cfg.key, stop, interval),
        name=f"archiver-membership-{cfg.key}",
        daemon=True,
    )
    notice_thread = threading.Thread(
        target=image_notice_loop,
        name=f"archiver-image-notice-{cfg.key}",
        daemon=True,
    )
    backfill_thread = None
    if os.getenv("ARCHIVER_BACKFILL_ENABLED", "").strip().lower() in {
        "1", "true", "yes", "on",
    }:
        from .archive.backfill_runner import BackfillRunner
        from .console.supervisor_repo import default_repo as supervisor_repo

        interval_seconds = int(os.getenv("ARCHIVER_BACKFILL_POLL_SECONDS", "15"))
        if interval_seconds < 5:
            raise ArchiverConfigError("ARCHIVER_BACKFILL_POLL_SECONDS must be at least 5")
        runner = BackfillRunner(cfg.key, app.client, collector, supervisor_repo(), repo)
        interrupted = runner.recover_interrupted()
        if interrupted:
            log.warning("[%s] marked %s interrupted backfill jobs failed", cfg.key, interrupted)
        backfill_thread = threading.Thread(
            target=_backfill_loop,
            args=(runner, stop, interval_seconds),
            name=f"archiver-backfill-{cfg.key}",
            daemon=True,
        )
    sync_thread.start()
    notice_thread.start()
    if backfill_thread is not None:
        backfill_thread.start()
    try:
        SocketModeHandler(app, cfg.app_token).start()
    finally:
        stop.set()
        sync_thread.join(timeout=1)
        notice_thread.join(timeout=1)
        if backfill_thread is not None:
            backfill_thread.join(timeout=1)


def _instance_lock_name(workspace: str) -> str:
    # 옛 유닛(`tybot-archiving-shadow@`)과 동시에 도는 것은 잠금이 아니라 유닛의
    # `Conflicts=` 가 막는다 — 두 유닛의 LOCK_DIR 이 다르다.
    return f"archiving-bot-{workspace}"


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    env_file = os.getenv("TYBOT_ENV_FILE", "")
    if not env_file or not Path(env_file).is_absolute() or not Path(env_file).is_file():
        raise ArchiverConfigError("TYBOT_ENV_FILE must name the dedicated archiver env file")
    from dotenv import load_dotenv

    load_dotenv(env_file, override=False)
    log.info("archiver environment loaded from dedicated file")
    configs = load_archiver_workspaces()
    config = configs[0]
    workspace = config.key
    root = archive_root(workspace)
    for name in retired_settings():
        log.warning("[%s] retired setting ignored (B-99 stage 2): %s", workspace, name)
    lock = instance_lock(_instance_lock_name(workspace))
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        raise ArchiverConfigError(
            f"another archiver is running for {workspace}"
        ) from exc
    try:
        _serve(config, root)
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
