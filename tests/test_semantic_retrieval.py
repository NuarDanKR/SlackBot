"""Production semantic path: actual source reopening and zero-word-overlap answers."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.test_embedding_query_run import (  # noqa: F401 - shared synthetic archive fixture
    CHANNEL_ID,
    CTX,
    MODEL,
    OTHER,
    RAW_REL,
    WS,
    candidate_row,
)
from tests.test_embedding_query_run import archive as synthetic_archive  # noqa: F401
from tybot import attachment_lane_eval as lane_eval
from tybot import evidence_lanes
from tybot import semantic_retrieval as semantic
from tybot.archive.store import ArchiveStore
from tybot.embedding_search import VectorCandidate


@pytest.fixture
def archive(request):
    return request.getfixturevalue("synthetic_archive")


class Database:
    def __init__(self):
        self.enabled = True
        self.allowed = True
        self.approved = True
        self.transport = "external"
        self.index_ready = True
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def cursor(self):
        return self

    def execute(self, sql, params):
        self.sql = " ".join(sql.split())
        self.queries.append((self.sql, params))

    def fetchone(self):
        if "SELECT answer_enabled" in self.sql:
            return (self.enabled, MODEL, self.transport, 40, 2000, 0.001)
        if "SELECT q.allow_query" in self.sql:
            return (self.allowed, MODEL, self.transport, 1, self.approved, "active", True)
        if "SELECT revision, provider" in self.sql:
            return (MODEL, "openai", "test-embedding", 3, "active", 0.02)
        if "SELECT 1 FROM archive_search_document_revision" in self.sql:
            return (1,) if self.index_ready else None
        raise AssertionError(self.sql)


def _reader(root, monkeypatch, *, stale=False):
    db = Database()
    gateway = Mock()
    gateway.embed_search_query.return_value = SimpleNamespace(vectors=((0.1, 0.2, 0.3),))
    row = candidate_row(root, source_revision="f" * 64 if stale else None, number=2)
    query = Mock(return_value=[VectorCandidate(**row)])
    monkeypatch.setattr(semantic, "candidates", query)
    reader = semantic.SemanticReader(ArchiveStore(root), gateway, connect=lambda: db)
    return reader, db, gateway, query


def test_semantic_coordinates_reopen_actual_current_source(archive, monkeypatch):
    reader, _db, gateway, query = _reader(archive, monkeypatch)
    result = reader("다른 표현으로 물은 질문", CTX)
    assert result.state == "ok"
    assert [hit.line.text for hit in result.hits] == ["합성 본문 2"]
    assert gateway.embed_search_query.call_count == 1
    assert query.call_args.kwargs["scope"].channel_ids == frozenset({CHANNEL_ID})
    assert "다른 표현" not in repr(result)


def test_production_candidate_reader_gets_named_rows_after_positional_policy_reads(archive):
    from psycopg.rows import dict_row

    class CandidateDatabase(Database):
        row_factory = None

        def fetchone(self):
            assert self.row_factory is None
            return super().fetchone()

        def fetchall(self):
            row = candidate_row(archive, number=2)
            # Match psycopg's default tuple rows unless the connector requests
            # named columns. Do not mock candidates(): exercise its row parser.
            return [row if self.row_factory is dict_row else tuple(row.values())]

    connections = []

    def connect():
        conn = CandidateDatabase()
        connections.append(conn)
        return conn

    gateway = Mock()
    gateway.embed_search_query.return_value = SimpleNamespace(vectors=((0.1, 0.2, 0.3),))
    reader = semantic.SemanticReader(ArchiveStore(archive), gateway, connect=connect)
    result = reader("다른 표현의 질문", CTX)
    assert result.state == "ok"
    assert [hit.line.text for hit in result.hits] == ["합성 본문 2"]
    assert len(connections) == 2
    assert connections[0].row_factory is None
    assert connections[1].row_factory is dict_row
    assert gateway.embed_search_query.call_count == 1


@pytest.mark.parametrize("field", ["enabled", "allowed", "approved"])
def test_query_and_answer_approvals_are_required_before_calling(archive, monkeypatch, field):
    reader, db, gateway, query = _reader(archive, monkeypatch)
    setattr(db, field, False)
    assert not reader("질문", CTX).hits
    gateway.embed_search_query.assert_not_called()
    query.assert_not_called()


def test_declared_local_transport_cannot_hide_an_external_provider(archive, monkeypatch):
    reader, db, gateway, _query = _reader(archive, monkeypatch)
    db.transport = "local"
    assert not reader("질문", CTX).hits
    gateway.embed_search_query.assert_not_called()


def test_empty_acl_scope_does_not_embed_a_question(archive, monkeypatch):
    reader, _db, gateway, query = _reader(archive, monkeypatch)
    assert not reader("질문", OTHER).hits
    gateway.embed_search_query.assert_not_called()
    query.assert_not_called()


def test_changed_source_revision_cannot_resurrect_indexed_text(archive, monkeypatch):
    reader, _db, _gateway, _query = _reader(archive, monkeypatch, stale=True)
    assert not reader("질문", CTX).hits


def test_provider_error_is_not_retried_and_does_not_leak_a_body(archive, monkeypatch, caplog):
    reader, _db, gateway, query = _reader(archive, monkeypatch)
    gateway.embed_search_query.side_effect = RuntimeError("SECRET_QUESTION")
    assert reader("SECRET_QUESTION", CTX).state == "unavailable"
    assert gateway.embed_search_query.call_count == 1
    query.assert_not_called()
    assert "SECRET_QUESTION" not in caplog.text


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_common_answer_path_uses_semantic_hits_with_no_lexical_overlap(archive, monkeypatch, config):
    reader, _db, _gateway, _query = _reader(archive, monkeypatch)
    engine, capture = lane_eval._engine(reader.store, config)
    engine._semantic_reader = reader
    answer = engine.answer("자금이 묶인 건을 알려줘", CTX, terms=["미회수"])
    assert "합성 본문 2" in "\n".join(lane_eval._evidence_lines(capture))
    assert answer.evidence_refs


def test_query_size_limit_stops_before_the_gateway(archive, monkeypatch):
    reader, _db, gateway, _query = _reader(archive, monkeypatch)
    assert reader("가" * 2001, CTX).state == "limited"
    gateway.embed_search_query.assert_not_called()


def test_an_empty_vector_index_costs_no_embedding_call(archive, monkeypatch):
    reader, db, gateway, query = _reader(archive, monkeypatch)
    db.index_ready = False
    assert reader("질문", CTX).state == "empty"
    gateway.embed_search_query.assert_not_called()
    query.assert_not_called()


def test_missing_database_keeps_keyword_path_available(archive):
    reader = semantic.SemanticReader(ArchiveStore(archive), Mock(), connect=lambda: None)
    assert reader("질문", CTX).state == "disabled"


def test_candidate_reopening_does_not_canonicalize_unrelated_history(archive, monkeypatch):
    from tybot.archive import embedding_source

    source = archive / RAW_REL
    source.with_name("2026-01-02.md").write_text(
        source.read_text(encoding="utf-8").replace("2026-01-01", "2026-01-02")
        .replace("1767000", "1768000"), encoding="utf-8",
    )
    reader, _db, _gateway, _query = _reader(archive, monkeypatch)
    seen = []
    original = embedding_source.canonical_lines

    def capture(doc, lines, **options):
        seen.extend(str(line.source_path) for line in lines)
        return original(doc, lines, **options)

    monkeypatch.setattr(embedding_source, "canonical_lines", capture)
    assert reader("질문", CTX).hits
    assert seen and all("2026-01-01.md" in path for path in seen)


def test_plain_period_summary_and_scoped_followup_do_not_start_new_semantic_search(archive):
    engine, _capture = lane_eval._engine(ArchiveStore(archive), "tybot")
    reader = Mock(return_value=semantic.SemanticResult())
    engine._semantic_reader = reader
    engine.summarize(CTX, all_time=True)
    engine.summarize(CTX, all_time=True, evidence_hits=[], terms=["미회수"])
    reader.assert_not_called()


def test_topical_period_summary_reuses_verified_semantic_coordinates(archive, monkeypatch):
    reader, _db, gateway, _query = _reader(archive, monkeypatch)
    engine, capture = lane_eval._engine(reader.store, "tybot")
    engine._semantic_reader = reader
    engine._summary_engine = "internal"
    answer = engine.summarize(
        CTX, all_time=True, question="미회수 내역 정리", terms=["미회수"]
    )
    assert gateway.embed_search_query.call_count == 1
    assert "합성 본문 2" in "\n".join(lane_eval._evidence_lines(capture))
    assert answer.evidence_refs


def test_a_semantic_overlap_keeps_the_original_keyword_object_and_order(archive):
    store = ArchiveStore(archive)
    hits = store.search("합성 본문", CTX, limit=4)
    baseline = evidence_lanes.arrange("합성 본문", hits, limit=4)
    mixed = evidence_lanes.arrange("합성 본문", hits, limit=4, semantic_hits=[hits[0]])
    assert [evidence_lanes.hit_key(h) for h in mixed.hits] == [
        evidence_lanes.hit_key(h) for h in baseline.hits
    ]
    assert mixed.hits[0] is hits[0]
