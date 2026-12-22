"""B-114 실제 PostgreSQL에서 제출·빌드·승인·연결·해제를 확인한다."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from tybot import bot_profile_store as profiles
from tybot import bot_repository as repository
from tybot import business_store as business
from tybot.bot_profile import BotProfileError
from tybot.console.business_executor import BusinessRepo

DSN = os.getenv("TYBOT_BUSINESS_TEST_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="업무 코드 전용 임시 PostgreSQL DSN이 없습니다")
ROOT = Path(__file__).resolve().parents[1]


def test_real_database_business_lifecycle(monkeypatch):
    import psycopg
    from cryptography.fernet import Fernet

    schema = "b114_" + uuid.uuid4().hex
    monkeypatch.setenv("DATABASE_URL", DSN)
    monkeypatch.setenv("WORKSPACE_SECRET_KEY", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
    with psycopg.connect(DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        try:
            sql = (ROOT / "deploy/sql/bot_profile_schema.sql").read_text(encoding="utf-8")
            conn.execute(sql)
            conn.execute(sql)  # 스키마를 재적용해도 기존 판을 보존한다.
            raw = repository.inspect(
                repository.TEMPLATE, key="example-bot",
                repo="https://github.com/example/fake-business", tag="v0.1.0",
                commit="a" * 40,
            )
            author, approver = "fake-author@example.test", "fake-admin@example.test"
            with conn.transaction():
                revision = profiles.save_draft(
                    raw, key="example-bot", actor=author, reason="가짜 시험",
                    expected_latest=0, repository_import=True, conn=conn,
                )
                build_id = business.queue_build(
                    conn, key="example-bot", revision=revision, raw=raw,
                    snapshot=repository.snapshot(repository.TEMPLATE), actor=author,
                )
            with pytest.raises(BotProfileError, match="business-build-required"):
                profiles.set_active(
                    "example-bot", revision=revision, action="rollout", actor=approver,
                    reason="가짜 시험", expected_active=0, conn=conn,
                )
            worker = BusinessRepo()
            claimed = worker.claim_builds(2)
            assert [row["id"] for row in claimed] == [build_id]
            assert worker.claim_builds(2) == []
            image = "sha256:" + "b" * 64
            assert worker.finish_build(build_id, digest=image, code="")
            assert not worker.finish_build(build_id, digest=image, code="")
            with pytest.raises(BotProfileError, match="separation-required"):
                profiles.set_active(
                    "example-bot", revision=revision, action="rollout", actor=author,
                    reason="가짜 시험", expected_active=0, conn=conn,
                )
            profiles.set_active(
                "example-bot", revision=revision, action="rollout", actor=approver,
                reason="가짜 시험", expected_active=0, conn=conn,
            )
            business.bind_tybot("example-bot", workspaces=["fake-ws"], actor=approver, conn=conn)
            bindings = business.active_bindings(conn=conn)
            assert [(row.key, row.revision) for row in bindings] == [("example-bot", revision)]
            assert worker.prepare_deploy("example-bot", revision=revision, digest=image)
            assert worker.finish_deploy(
                "example-bot", revision=revision, status="running", digest=image, code="",
            )
            assert business.read_deployment("example-bot", conn=conn).ready
            business.set_enabled("example-bot", enabled=False, actor=approver, conn=conn)
            assert not business.read_deployment("example-bot", conn=conn).ready
            business.unbind_tybot("example-bot", actor=approver, conn=conn)
            assert business.active_bindings(conn=conn) == []
            profiles.set_active(
                "example-bot", revision=0, action="rollback", actor=approver,
                reason="가짜 시험", expected_active=revision, conn=conn,
            )
            assert worker.desired()[0]["revision"] == 0
        finally:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")
