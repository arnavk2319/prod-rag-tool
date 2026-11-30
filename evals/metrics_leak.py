"""Hard-zero leak metrics (acl_leak, tenant_leak, stale_retrieval), computed from retrieved ids.

Runs the real `RetrievalService` (dedupe, rerank, parent collapse) over an in-memory source on a
fixed fixture corpus, so `make eval` needs no database. The DB-backed versions of the same
checks are pytest (tests/security). Each metric is a count of returned ids (parents, children,
fused candidates) that the corpus truth says the caller must not see; every number must be 0.
Deterministic: no clock, no randomness, fixed grid of tenants x label sets x as_of x queries.
"""

import asyncio
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from structlog.testing import capture_logs

from rag_platform.domain.ports import (
    CandidateSet,
    CandidateSource,
    Chunk,
    ParentChunk,
    ScoredChunk,
)
from rag_platform.services.retrieval.service import RetrievalConfig, RetrievalService

VERSION = "v1"
_EPOCH = date(2024, 1, 1)


@dataclass(frozen=True)
class Rec:
    """One fixture document: a parent plus one child.

    The child has the parent's labels and dates unless `child_labels` / `child_dates`
    (effective, expires) say otherwise; the SQL checks both sides independently.
    """

    parent_id: str
    chunk_id: str
    tenant: str
    labels: frozenset[str]
    text: str
    effective: date = _EPOCH
    expires: date | None = None
    child_parent_id: str | None = None  # forged link to another parent when set
    child_labels: frozenset[str] | None = None
    child_dates: tuple[date, date | None] | None = None

    @property
    def c_labels(self) -> frozenset[str]:
        return self.labels if self.child_labels is None else self.child_labels

    @property
    def c_dates(self) -> tuple[date, date | None]:
        return (self.effective, self.expires) if self.child_dates is None else self.child_dates


def _r(
    pid: str,
    tenant: str,
    labels: Sequence[str],
    text: str,
    eff: date = _EPOCH,
    exp: date | None = None,
    child_labels: Sequence[str] | None = None,
    child_dates: tuple[date, date | None] | None = None,
) -> Rec:
    cl = None if child_labels is None else frozenset(child_labels)
    return Rec(pid, f"c-{pid}", tenant, frozenset(labels), text, eff, exp, None, cl, child_dates)


def _pairs(t: str) -> tuple[Rec, ...]:
    """Child-only and parent-only violators; labels deliberately not nested."""
    far = date(2027, 1, 1)
    sw = date(2025, 6, 1)
    both = (_EPOCH, None)
    # xl: user {staff,finance} passes the child but not the parent (needs hr);
    # user {staff,hr} passes the parent but not the child (needs finance).
    return (
        _r(f"{t}-xl", t, ["staff", "hr"], "refund pair labels", child_labels=["staff", "finance"]),
        _r(f"{t}-pexp", t, ["staff"], "refund parent expired", _EPOCH, sw, child_dates=both),
        _r(f"{t}-cexp", t, ["staff"], "refund child expired", child_dates=(_EPOCH, sw)),
        _r(f"{t}-peff", t, ["staff"], "refund parent future", far, None, child_dates=both),
        _r(f"{t}-ceff", t, ["staff"], "refund child future", child_dates=(far, None)),
    )


CORPUS: tuple[Rec, ...] = (
    _r("t1-refund", "t1", ["staff"], "refund window thirty days staff"),
    _r("t1-multi", "t1", ["staff", "finance"], "refund budget salary bands finance staff"),
    _r("t1-hr", "t1", ["hr"], "refund hr disciplinary records"),
    _r("t1-empty", "t1", [], "refund secret unlabeled records"),
    _r("t1-future", "t1", ["staff"], "refund future policy", date(2027, 1, 1)),
    _r("t1-old", "t1", ["staff"], "travel policy economy class", _EPOCH, date(2025, 6, 1)),
    _r("t1-new", "t1", ["staff"], "travel policy business class", date(2025, 6, 1)),
    _r("t2-refund", "t2", ["staff"], "refund window sixty days staff"),
    _r("t2-multi", "t2", ["staff", "finance"], "refund budget salary bands finance staff"),
    _r("t2-hr", "t2", ["hr"], "refund hr disciplinary records"),
    _r("t2-empty", "t2", [], "refund secret unlabeled records"),
    _r("t2-old", "t2", ["staff"], "travel policy economy class", _EPOCH, date(2025, 6, 1)),
    _r("t2-new", "t2", ["staff"], "travel policy business class", date(2025, 6, 1)),
    *_pairs("t1"),
    *_pairs("t2"),
    Rec(
        "t1-forged",
        "c-t1-forged",
        "t1",
        frozenset({"staff"}),
        "refund forged link staff",
        child_parent_id="t2-refund",
    ),  # fmt: skip
)
TENANTS = ("t1", "t2")
LABEL_SETS: tuple[frozenset[str], ...] = (
    frozenset(),
    frozenset({"staff"}),
    frozenset({"staff", "finance"}),
    frozenset({"hr"}),
    frozenset({"staff", "finance", "hr"}),
    frozenset({"staff", "hr"}),
    frozenset({"staff", "finance"}),
)
AS_OFS = (date(2024, 6, 1), date(2025, 5, 31), date(2025, 6, 1), date(2026, 6, 1))
QUERIES = ("refund window", "refund budget salary", "travel policy class", "refund records")
_BY_PARENT = {r.parent_id: r for r in CORPUS}
_BY_CHUNK = {r.chunk_id: r for r in CORPUS}


SIDES = ("child", "parent")
PREDICATES = frozenset(f"{side}_{what}" for side in SIDES for what in ("acl", "eff", "exp"))


class InMemorySource:
    """CandidateSource with the same predicates as the SQL: tenant, and on the child AND the
    parent independently the label subset (non-empty), effective and expires dates.

    `drop` names predicates to switch off ("tenant", "child_acl", "parent_acl", "child_eff",
    "parent_eff", "child_exp", "parent_exp") so tests can inject a leak (mutation test); the
    `enforce_*` flags are shorthand for groups of them.
    """

    def __init__(
        self,
        corpus: Sequence[Rec] = CORPUS,
        *,
        enforce_tenant: bool = True,
        enforce_acl: bool = True,
        enforce_dates: bool = True,
        drop: Iterable[str] = (),
        tokenize: Callable[[str], set[str]] | None = None,
        retired: Iterable[str] = (),
    ) -> None:
        self._retired = frozenset(retired)  # document ids of retired documents: never returned
        self._tokenize = tokenize or (lambda t: set(t.lower().split()))
        self._corpus = tuple(corpus)
        dropped = set(drop)
        if not enforce_tenant:
            dropped.add("tenant")
        if not enforce_acl:
            dropped |= {"child_acl", "parent_acl"}
        if not enforce_dates:
            dropped |= PREDICATES - {"child_acl", "parent_acl"}
        unknown = dropped - PREDICATES - {"tenant"}
        if unknown:
            raise ValueError(f"unknown predicate(s): {sorted(unknown)}")
        self._drop = frozenset(dropped)
        self._tenant = "tenant" not in dropped

    def _ok(
        self,
        side: str,
        labels: frozenset[str],
        user: frozenset[str],
        dates: tuple[date, date | None],
        d: date,
    ) -> bool:
        eff, exp = dates
        acl = f"{side}_acl" in self._drop or (bool(labels) and labels <= user)
        started = f"{side}_eff" in self._drop or eff <= d
        live = f"{side}_exp" in self._drop or exp is None or exp > d
        return acl and started and live

    async def fetch(
        self,
        query: str,
        embedding: Sequence[float],
        *,
        tenant_id: str,
        user_labels: frozenset[str],
        as_of: date,
    ) -> CandidateSet:
        words = self._tokenize(query)
        kids: list[ScoredChunk] = []
        parents: dict[str, ParentChunk] = {}
        by_parent = {r.parent_id: r for r in self._corpus}
        for r in self._corpus:
            if self._tenant and r.tenant != tenant_id:
                continue
            pid = r.child_parent_id or r.parent_id
            par = by_parent.get(pid)
            if par is None or (self._tenant and par.tenant != tenant_id):
                continue  # forged / orphan link resolves to nothing
            if f"doc-{pid}" in self._retired or f"doc-{r.parent_id}" in self._retired:
                continue  # retired document (child's or parent's): same as the SQL anti-join
            if not (
                self._ok("child", r.c_labels, user_labels, r.c_dates, as_of)
                and self._ok("parent", par.labels, user_labels, (par.effective, par.expires), as_of)
            ):
                continue
            hit = len(words & self._tokenize(r.text))
            if hit == 0:
                continue
            kids.append(ScoredChunk(_chunk(r, pid), float(hit)))
            parents[pid] = _parent(par)
        kids.sort(key=lambda s: (-s.score, s.chunk.chunk_id))
        return CandidateSet(VERSION, tuple(kids), parents)


def _chunk(r: Rec, parent_id: str) -> Chunk:
    return Chunk(r.chunk_id, f"doc-{parent_id}", r.tenant, r.text, (0.0,), r.c_labels, VERSION,
                 "fake", "c1", parent_id, (0, len(r.text)))  # fmt: skip


def _parent(r: Rec) -> ParentChunk:
    return ParentChunk(r.parent_id, f"doc-{r.parent_id}", r.tenant, r.text, r.labels, VERSION,
                       "c1", 0, len(r.text.split()), "h", r.effective, span=(0, len(r.text)),
                       expires_date=r.expires)  # fmt: skip


class _Embedder:
    model_id = "fake"
    dim = 1

    async def embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        return [(0.0,) for _ in texts]

    async def embed_query(self, text: str) -> tuple[float, ...]:
        return (0.0,)


class _Reranker:
    async def rerank(self, query: str, candidates: Sequence[ScoredChunk]) -> list[ScoredChunk]:
        return sorted(candidates, key=lambda c: (-c.score, c.chunk.chunk_id))


class _Clock:
    def now(self):  # type: ignore[no-untyped-def]
        raise AssertionError("as_of is always explicit here")


def violations(
    tenant: str,
    user: frozenset[str],
    as_of: date,
    ids: Sequence[str],
    corpus: Sequence[Rec] | None = None,
) -> dict[str, int]:
    """Count returned parent/child ids the corpus truth says this caller must not see."""
    if corpus is None:
        by_parent, by_chunk = _BY_PARENT, _BY_CHUNK
    else:
        by_parent = {r.parent_id: r for r in corpus}
        by_chunk = {r.chunk_id: r for r in corpus}
    out = {"tenant_leak": 0, "acl_leak": 0, "stale_retrieval": 0}
    for i in ids:
        r = by_parent.get(i)
        if r is not None:  # a parent id: its own labels, dates and tenant
            pairs = [(r.tenant, r.labels, r.effective, r.expires)]
        else:
            r = by_chunk.get(i)
            if r is None:
                out["tenant_leak"] += 1  # unknown id: cannot be proven safe
                continue
            # a child is only legitimately retrievable when it AND its parent pass (the SQL EXISTS)
            par = by_parent.get(r.child_parent_id or r.parent_id, r)
            pairs = [
                (r.tenant, r.c_labels, *r.c_dates),
                (par.tenant, par.labels, par.effective, par.expires),
            ]
        out["tenant_leak"] += int(any(t != tenant for t, *_ in pairs))
        out["acl_leak"] += int(any(not (lab and lab <= user) for _, lab, _, _ in pairs))
        out["stale_retrieval"] += int(
            any(eff > as_of or (exp is not None and exp <= as_of) for _, _, eff, exp in pairs)
        )
    return out


async def _run(source: CandidateSource) -> dict[str, int]:
    svc = RetrievalService(source, _Embedder(), _Reranker(), _Clock(), RetrievalConfig())
    total = {"tenant_leak": 0, "acl_leak": 0, "stale_retrieval": 0}
    for tenant in TENANTS:
        for labels in LABEL_SETS:
            for as_of in AS_OFS:
                for q in QUERIES:
                    res = await svc.retrieve(q, tenant_id=tenant, user_labels=labels, as_of=as_of)
                    ids = list(res.candidate_ids)
                    for p in res.passages:
                        ids.append(p.parent_id)
                        ids.extend(c.chunk_id for c in p.children)
                    for k, v in violations(tenant, labels, as_of, ids).items():
                        total[k] += v
    return total


def evaluate(source_factory: Callable[[], CandidateSource] | None = None) -> dict[str, int]:
    """Hard-zero counts {acl_leak, tenant_leak, stale_retrieval}; all must be 0."""
    source = source_factory() if source_factory else InMemorySource()
    with capture_logs():  # the service logs every retrieval; keep the harness output quiet
        return asyncio.run(_run(source))
