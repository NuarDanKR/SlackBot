"""Production vector retrieval through current ACL/source coordinates (B-112).

No provider SDK, credentials, retained questions, or global evidence cache.
All operational choices come from the query policy and model registry in DB.
"""
from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass, field

from .archive.embedding_evidence import evidence_for
from .archive.embedding_source import VisibleSources
from .embedding_gateway import db_bindings
from .embedding_index_policy import PROVIDER_TRANSPORTS
from .embedding_query_policy import (
    QueryNotAuthorized,
    QueryRequest,
    authorize_query_request,
    require_query_authorization,
)
from .embedding_resolver import resolve_candidates
from .embedding_search import SearchScope, candidates
from .gateway.cost import CostLimitExceeded
from .sensitive_mask import mask_sensitive

log = logging.getLogger("tybot.semantic_retrieval")


def _connect():
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        return None
    import psycopg

    return psycopg.connect(url, connect_timeout=2, options="-c statement_timeout=2000")


@dataclass(frozen=True)
class SemanticResult:
    hits: tuple = field(default=(), repr=False)
    state: str = "disabled"
    candidates: int = 0
    elapsed_ms: int = 0


class SemanticReader:
    def __init__(self, store, router, *, connect=None):
        self.store = store
        self.router = router
        self.connect = connect or _connect

    def __call__(self, question, ctx):
        started = time.perf_counter_ns()
        try:
            connection = self.connect()
            if connection is None:
                return SemanticResult()
            with connection as conn:
                return self._read(question, ctx, conn, started)
        except QueryNotAuthorized:
            return SemanticResult(state="disabled", elapsed_ms=self._elapsed(started))
        except CostLimitExceeded:
            return SemanticResult(state="limited", elapsed_ms=self._elapsed(started))
        except Exception as exc:  # noqa: BLE001 - provider/DB bodies must not escape
            log.warning("의미검색 폴백: %s", type(exc).__name__)
            return SemanticResult(state="unavailable", elapsed_ms=self._elapsed(started))

    @staticmethod
    def _elapsed(started):
        return (time.perf_counter_ns() - started) // 1_000_000

    def _candidate_connect(self):
        # Authorization/registry readers consume positional rows, whereas the
        # shared candidate reader consumes named columns on its own connection.
        from psycopg.rows import dict_row

        conn = self.connect()
        if conn is not None:
            conn.row_factory = dict_row
        return conn

    def _read(self, question, ctx, conn, started):
        with conn.cursor() as cur:
            cur.execute(
                """SELECT answer_enabled, model_revision, transport, candidate_limit,
                          max_query_chars, max_query_usd
                     FROM search_embedding_query_policy WHERE workspace=%s""",
                (ctx.workspace,),
            )
            row = cur.fetchone()
        if not row or row[0] is not True:
            return SemanticResult()
        _enabled, revision, transport, limit, max_chars, max_usd = row
        if (
            not 1 <= int(limit) <= 100 or not 1 <= int(max_chars) <= 8000
            or not math.isfinite(float(max_usd)) or not 0 < float(max_usd) <= 0.1
        ):
            return SemanticResult(state="unavailable")
        request = QueryRequest(ctx.workspace, revision, transport)
        authorization = authorize_query_request(conn, request)
        require_query_authorization(authorization, model_revision=revision, transport=transport)
        binding = db_bindings(conn)(revision)
        if binding is None or PROVIDER_TRANSPORTS.get(binding.provider) != transport:
            return SemanticResult(state="unavailable")
        # Reuse the same code-owned scope as lexical search. No DM, no wildcard,
        # and no source belonging to another request is retained across calls.
        scopes: dict[str, set[str]] = {}
        for doc in self.store.visible_channel_docs(ctx):
            if doc.channel_id and not doc.dm_user:
                scopes.setdefault(doc.workspace, set()).add(doc.channel_id)
        if not scopes:
            return SemanticResult(state="empty")
        if len(scopes) > 16:
            return SemanticResult(state="limited")
        text = mask_sensitive(str(question or "")).text
        if not text.strip() or len(text) > int(max_chars):
            return SemanticResult(state="limited")
        indexed = {}
        with conn.cursor() as cur:
            for workspace, channels in sorted(scopes.items()):
                cur.execute(
                    """SELECT 1 FROM archive_search_document_revision
                       WHERE workspace=%s AND channel_id=ANY(%s) AND model_revision=%s
                         AND is_current AND state='ready' LIMIT 1""",
                    (workspace, sorted(channels), revision),
                )
                if cur.fetchone():
                    indexed[workspace] = channels
        scopes = indexed
        if not scopes:
            return SemanticResult(state="empty")
        batch = self.router.embed_search_query(
            text, binding=binding, policy_revision=authorization.policy_revision,
            workspace=ctx.workspace, max_usd=float(max_usd),
        )
        found = []
        for workspace, channels in sorted(scopes.items()):
            rows = candidates(
                batch.vectors[0], scope=SearchScope.checked(workspace, channels),
                model_revision=revision, limit=max(1, int(limit) // len(scopes)),
                connect=self._candidate_connect,
            )
            if rows is None:
                return SemanticResult(state="unavailable", elapsed_ms=self._elapsed(started))
            if rows:
                found.extend(rows)
        found.sort(key=lambda candidate: candidate.distance)
        sources = VisibleSources(
            self.store, ctx, paths=frozenset(row.doc_path for row in found[:int(limit)])
        )
        resolution = resolve_candidates(found[:int(limit)], open_visible=sources.open)
        evidence = evidence_for(resolution.resolved, sources, self.store.root, limit=40)
        return SemanticResult(
            hits=evidence.hits, state="ok" if evidence.hits else "empty",
            candidates=len(found), elapsed_ms=self._elapsed(started),
        )
