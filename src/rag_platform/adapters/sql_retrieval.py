# ruff: noqa: S608
"""Hybrid retrieval in ONE SQL statement over the live index version, as `rag_app` under RLS.

The statement reads the live alias, runs a vector leg (HNSW, cosine) and a full-text leg
(`websearch_to_tsquery`), each limited to the tenant, the user's ACL labels and `as_of`, fuses
them with reciprocal rank fusion, and returns the kept children and their parents as two JSON
arrays. The same ACL and date predicates apply to the child and to its parent (the parent's
dates and labels are authoritative); a row with empty `acl_labels` never matches. A chunk or
parent whose document is `retired` never matches (anti-join on `documents`, all legs and the
parent fetch). The filters
are written out in both legs on purpose (no composed SQL). Filters sit in the
scan quals so pgvector's iterative scan keeps walking the graph until the limit is met.

All SQL is module constants with bound parameters. Pipelining sends the GUCs and the statement
in one network round trip. Logs carry ids only.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any

from rag_platform.adapters._pg import tx
from rag_platform.adapters.sql_index_writer import vector_literal
from rag_platform.domain.ports import CandidateSet, Chunk, ParentChunk, ScoredChunk
from rag_platform.services.retrieval.service import RetrievalConfig

_SET_ITERATIVE = "SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)"
_SET_EF = "SELECT set_config('hnsw.ef_search', %s, true)"

# Retired documents never surface (ADR-0002 tenancy-in-query; document delete). An anti-join on the
# documents primary key prefix (tenant_id, doc_id): a chunk whose document row is missing is kept
# (no failure), RLS on `documents` scopes the probe to the caller's tenant. By document status, not
# index version, so an old version rolled back to still hides a retired document.
_RETIRED_C = (
    "SELECT 1 FROM documents d WHERE d.tenant_id = c.tenant_id AND d.doc_id = c.doc_id "
    "AND d.status = 'retired'"
)
_RETIRED_P = _RETIRED_C.replace("c.", "p.")

HYBRID_SQL = (
    "WITH live AS (SELECT index_version FROM index_alias WHERE alias = 'live'), "
    "vec AS (SELECT chunk_id, row_number() OVER (ORDER BY dist, chunk_id) AS rnk FROM ("
    "SELECT c.chunk_id, c.embedding <=> %(qvec)s::vector AS dist FROM chunks c WHERE "
    "c.index_version = (SELECT index_version FROM live) AND c.tenant_id = %(tenant_id)s::text "
    "AND c.acl_labels <@ %(labels)s::text[] AND cardinality(c.acl_labels) > 0 "
    "AND c.effective_date <= %(as_of)s::date "
    "AND (c.expires_date IS NULL OR c.expires_date > %(as_of)s::date) "
    "AND NOT EXISTS (" + _RETIRED_C + ") "
    "AND EXISTS (SELECT 1 FROM parent_chunks p WHERE p.index_version = c.index_version "
    "AND p.tenant_id = c.tenant_id AND p.parent_id = c.parent_id "
    "AND p.acl_labels <@ %(labels)s::text[] AND cardinality(p.acl_labels) > 0 "
    "AND p.effective_date <= %(as_of)s::date "
    "AND (p.expires_date IS NULL OR p.expires_date > %(as_of)s::date) "
    "AND NOT EXISTS (" + _RETIRED_P + ")) "
    "ORDER BY c.embedding <=> %(qvec)s::vector LIMIT %(n_vec)s::int) v), "
    "txt AS (SELECT chunk_id, row_number() OVER (ORDER BY rk DESC, chunk_id) AS rnk FROM ("
    "SELECT c.chunk_id, ts_rank_cd(c.tsv, q.query) AS rk "
    "FROM chunks c, websearch_to_tsquery('english', %(q)s::text) AS q(query) WHERE "
    "c.index_version = (SELECT index_version FROM live) AND c.tenant_id = %(tenant_id)s::text "
    "AND c.acl_labels <@ %(labels)s::text[] AND cardinality(c.acl_labels) > 0 "
    "AND c.effective_date <= %(as_of)s::date "
    "AND (c.expires_date IS NULL OR c.expires_date > %(as_of)s::date) "
    "AND NOT EXISTS (" + _RETIRED_C + ") "
    "AND EXISTS (SELECT 1 FROM parent_chunks p WHERE p.index_version = c.index_version "
    "AND p.tenant_id = c.tenant_id AND p.parent_id = c.parent_id "
    "AND p.acl_labels <@ %(labels)s::text[] AND cardinality(p.acl_labels) > 0 "
    "AND p.effective_date <= %(as_of)s::date "
    "AND (p.expires_date IS NULL OR p.expires_date > %(as_of)s::date) "
    "AND NOT EXISTS (" + _RETIRED_P + ")) "
    "AND c.tsv @@ q.query ORDER BY rk DESC, c.chunk_id LIMIT %(n_txt)s::int) t), "
    "fused AS (SELECT coalesce(v.chunk_id, t.chunk_id) AS chunk_id, "
    "coalesce(1.0 / (%(k)s::int + v.rnk), 0) + coalesce(1.0 / (%(k)s::int + t.rnk), 0) AS rrf "
    "FROM vec v FULL OUTER JOIN txt t ON t.chunk_id = v.chunk_id "
    "ORDER BY 2 DESC, 1 LIMIT %(keep)s::int), "
    "cand AS (SELECT c.*, f.rrf FROM fused f JOIN chunks c ON c.chunk_id = f.chunk_id "
    "AND c.index_version = (SELECT index_version FROM live) "
    "AND c.tenant_id = %(tenant_id)s::text AND NOT EXISTS (" + _RETIRED_C + ")), "
    "par AS (SELECT p.* FROM parent_chunks p WHERE "
    "p.index_version = (SELECT index_version FROM live) AND p.tenant_id = %(tenant_id)s::text "
    "AND p.acl_labels <@ %(labels)s::text[] AND cardinality(p.acl_labels) > 0 "
    "AND p.effective_date <= %(as_of)s::date "
    "AND (p.expires_date IS NULL OR p.expires_date > %(as_of)s::date) "
    "AND NOT EXISTS (" + _RETIRED_P + ") "
    "AND p.parent_id IN (SELECT parent_id FROM cand)) "
    "SELECT (SELECT index_version FROM live) AS index_version, "
    "(SELECT coalesce(jsonb_agg(jsonb_build_object("
    "'chunk_id', chunk_id, 'parent_id', parent_id, 'doc_id', doc_id, 'tenant_id', tenant_id, "
    "'text', text, 'span_start', span_start, 'span_end', span_end, 'acl_labels', acl_labels, "
    "'index_version', index_version, 'embedding_model', embedding_model, "
    "'chunker_version', chunker_version, 'rrf', rrf::float8) ORDER BY rrf DESC, chunk_id), "
    "'[]'::jsonb) FROM cand) AS children, "
    "(SELECT coalesce(jsonb_agg(jsonb_build_object("
    "'parent_id', parent_id, 'doc_id', doc_id, 'tenant_id', tenant_id, 'text', text, "
    "'acl_labels', acl_labels, 'index_version', index_version, "
    "'chunker_version', chunker_version, 'ordinal', ordinal, 'token_count', token_count, "
    "'doc_hash', doc_hash, 'effective_date', effective_date, 'doc_version', doc_version, "
    "'heading_path', heading_path, 'span_start', span_start, 'span_end', span_end, "
    "'expires_date', expires_date)), '[]'::jsonb) FROM par) AS parents"
)


def _parent(r: dict[str, Any]) -> ParentChunk:
    return ParentChunk(
        parent_id=r["parent_id"], doc_id=r["doc_id"], tenant_id=r["tenant_id"], text=r["text"],
        acl_labels=frozenset(r["acl_labels"]), index_version=r["index_version"],
        chunker_version=r["chunker_version"], ordinal=r["ordinal"], token_count=r["token_count"],
        doc_hash=r["doc_hash"], effective_date=date.fromisoformat(r["effective_date"]),
        doc_version=r["doc_version"],
        heading_path=tuple(h for h in (r["heading_path"] or "").split(" > ") if h),
        span=(r["span_start"], r["span_end"]),
        expires_date=date.fromisoformat(r["expires_date"]) if r["expires_date"] else None,
    )  # fmt: skip


def _child(r: dict[str, Any]) -> ScoredChunk:
    chunk = Chunk(
        chunk_id=r["chunk_id"], doc_id=r["doc_id"], tenant_id=r["tenant_id"], text=r["text"],
        embedding=(), acl_labels=frozenset(r["acl_labels"]), index_version=r["index_version"],
        embedding_model=r["embedding_model"], chunker_version=r["chunker_version"],
        parent_id=r["parent_id"], span=(r["span_start"], r["span_end"]),
    )  # fmt: skip
    return ScoredChunk(chunk, float(r["rrf"]))


class SqlHybridSearch:
    """`CandidateSource` over Postgres. Runs as `rag_app`; there is no owner connection here."""

    def __init__(self, dsn: str, config: RetrievalConfig | None = None) -> None:
        self._dsn = dsn
        self._cfg = config or RetrievalConfig()

    async def fetch(
        self,
        query: str,
        embedding: Sequence[float],
        *,
        tenant_id: str,
        user_labels: frozenset[str],
        as_of: date,
    ) -> CandidateSet:
        cfg = self._cfg
        params = {
            "tenant_id": tenant_id,
            "labels": sorted(user_labels),
            "as_of": as_of,
            "qvec": vector_literal(embedding),
            "q": query,
            "n_vec": cfg.vector_top_k,
            "n_txt": cfg.text_top_k,
            "k": cfg.rrf_k,
            "keep": cfg.rrf_keep,
        }
        async with tx(self._dsn, role="rag_app", tenant_id=tenant_id) as c:
            async with c.pipeline():  # GUCs + the statement: one network round trip
                await c.execute(_SET_ITERATIVE)
                await c.execute(_SET_EF, (str(cfg.hnsw_ef_search),))
                # HYBRID_SQL is a constant; user values bind via params.
                # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
                cur = await c.execute(HYBRID_SQL, params)
            row = await cur.fetchone()
        if row is None:  # an aggregate query always yields a row; defensive
            return CandidateSet(None, (), {})
        parents = {p.parent_id: p for p in map(_parent, row["parents"])}
        return CandidateSet(row["index_version"], tuple(map(_child, row["children"])), parents)
