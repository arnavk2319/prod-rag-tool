"""Seed corpus and oracle for the leak tests: two tenants, label shapes, dates, forged links."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

import psycopg
from retrieval_helpers import EMB, Doc

from rag_platform.adapters.sql_index_writer import vector_literal

LABELS = ("staff", "finance", "hr", "public")
VOCAB = ("refund", "window", "policy", "travel", "salary", "records", "class", "budget")
D0 = date(2024, 1, 1)
SWITCH = date(2025, 6, 1)


@dataclass(frozen=True)
class Truth:
    tenant: str
    parent_labels: frozenset[str]
    child_labels: frozenset[str]
    effective: date
    expires: date | None
    marker: str
    child_effective: date | None = None  # None = same as the parent
    child_has_dates: bool = False
    child_expires: date | None = None

    def visible(self, tenant: str, user: frozenset[str], as_of: date) -> bool:
        """Both the parent and its child must pass labels and dates, independently."""
        if self.tenant != tenant:
            return False
        for labels in (self.parent_labels, self.child_labels):
            if not labels or not labels <= user:
                return False
        c_eff = self.child_effective if self.child_has_dates else self.effective
        c_exp = self.child_expires if self.child_has_dates else self.expires
        assert c_eff is not None
        return (
            self.effective <= as_of
            and (self.expires is None or self.expires > as_of)
            and c_eff <= as_of
            and (c_exp is None or c_exp > as_of)
        )


FAR = date(2027, 1, 1)
Dates = tuple[date, date | None]


def _specs() -> list[
    tuple[str, tuple[str, ...], tuple[str, ...] | None, date, date | None, Dates | None]
]:
    return [
        ("a", ("staff",), None, D0, None, None),
        ("b", ("staff", "finance"), None, D0, None, None),
        ("c", ("hr",), None, D0, None, None),
        ("d", (), None, D0, None, None),  # empty labels on parent and child
        ("e", ("staff",), (), D0, None, None),  # child empty
        ("f", (), ("staff",), D0, None, None),  # parent empty
        ("g", ("public",), None, D0, None, None),
        ("h", ("staff", "hr"), ("staff",), D0, None, None),  # parent stricter than child
        ("i", ("staff",), None, D0, SWITCH, None),  # superseded on SWITCH
        ("j", ("staff",), None, SWITCH, None, None),  # the superseding doc
        ("k", ("staff", "finance", "hr"), None, D0, None, None),
        # not nested: {staff,finance} passes the child only, {staff,hr} the parent only
        ("l", ("staff", "hr"), ("staff", "finance"), D0, None, None),
        # child valid, parent only is the violator (and the other way round)
        ("m", ("staff",), None, D0, SWITCH, (D0, None)),  # parent expired
        ("n", ("staff",), None, D0, None, (D0, SWITCH)),  # child expired
        ("o", ("staff",), None, FAR, None, (D0, None)),  # parent not yet effective
        ("p", ("staff",), None, D0, None, (FAR, None)),  # child not yet effective
    ]


def build() -> tuple[list[Doc], dict[str, Truth]]:
    """Docs for tenants t1 and t2 (text carries a tenant marker); truth keyed by parent id."""
    docs: list[Doc] = []
    truth: dict[str, Truth] = {}
    for t, mark in (("t1", "alphaone"), ("t2", "alphatwo")):
        for n, (key, labels, child, eff, exp, cd) in enumerate(_specs()):
            pid = f"{t}-{key}"
            words = " ".join(VOCAB[(n + j) % len(VOCAB)] for j in range(4))
            text = f"{words} {mark} refund window policy"
            kw = {} if cd is None else {"child_effective": cd[0], "child_expires": cd[1]}
            docs.append(Doc(pid, text, tenant=t, labels=labels, child_labels=child,
                            effective=eff, expires=exp, **kw))  # type: ignore[arg-type]  # fmt: skip
            cl = labels if child is None else child
            truth[pid] = Truth(
                t, frozenset(labels), frozenset(cl), eff, exp, mark,
                cd[0] if cd else None, cd is not None, cd[1] if cd else None,
            )  # fmt: skip
    return docs, truth


def add_forged(dsn: str) -> list[str]:
    """Best-matching children in each tenant that name the OTHER tenant's parent. Returns ids."""
    ids = []
    with psycopg.connect(dsn) as c:
        for t, other in (("t1", "t2"), ("t2", "t1")):
            cid = f"forged-{t}"
            ids.append(cid)
            c.execute(
                "INSERT INTO chunks (chunk_id, index_version, tenant_id, doc_id, ordinal, text, "
                "span_start, span_end, acl_labels, effective_date, embedding_model, "
                "chunker_version, embedding, parent_id) VALUES (%s,'v1',%s,'dx',0,"
                "'refund window policy',0,20,'{staff,finance,hr,public}','2024-01-01',%s,'c1',"
                "%s::vector,%s)",
                (cid, t, EMB.model_id, vector_literal(EMB._one("refund window policy")),  # noqa: SLF001
                 f"{other}-a"),
            )  # fmt: skip
        c.commit()
    return ids


def returned_ids(result: object) -> tuple[set[str], set[str]]:
    """(parent ids, child ids) a RetrievalResult exposes, including fused candidates."""
    parents: set[str] = set()
    kids: set[str] = set(result.candidate_ids)  # type: ignore[attr-defined]
    for p in result.passages:  # type: ignore[attr-defined]
        parents.add(p.parent_id)
        kids.update(c.chunk_id for c in p.children)
    return parents, kids


def texts(result: object) -> Iterable[str]:
    return (p.text for p in result.passages)  # type: ignore[attr-defined]
