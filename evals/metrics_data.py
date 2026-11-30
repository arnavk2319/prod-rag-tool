"""Index (data gate) and quarantine-fixture metrics, computed offline.

Index: the same pure `evaluate` the commit gate uses (`services.index_versions`), fed with counts
measured on the synthetic golden corpus embedded by the deterministic fake embedder. Self-retrieval
is the share of chunks whose own text finds themselves as the nearest chunk of their tenant.
Quarantine: every ingest fixture under `evals/fixtures/ingest` lands in its expected outcome and
reason (`expected.yaml`), the same check as the integration test, with no database.
"""

import asyncio
import json
import math
from pathlib import Path
from typing import Any

from evals.lib import REPO_ROOT, golden_dir
from evals.metrics_retrieval import Corpus, load_corpus
from rag_platform.adapters.fakes import FakeEmbedder
from rag_platform.services.index_versions import GateMeasures, evaluate
from rag_platform.services.ingest.quarantine import assess

_DEFAULT_MAX = 20 * 1024 * 1024


def _cos(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))  # vectors are unit length


def measure(corpus: Corpus) -> GateMeasures:
    emb = FakeEmbedder()
    recs = sorted(corpus.recs, key=lambda r: r.chunk_id)
    vecs = asyncio.run(emb.embed([r.text for r in recs]))
    m = GateMeasures(rows_actual=len(recs), rows_recorded=corpus.declared_chunks)
    for v in vecs:
        m.bad_dim += int(len(v) != emb.dim)
        m.nonfinite += int(not all(math.isfinite(x) for x in v))
        m.zero_vectors += int(not any(v))
    parents = {r.parent_id for r in recs}
    m.parent_rows = m.parents_referenced = len(parents)
    m.orphan_children = sum(r.parent_id not in parents for r in recs)
    for i, r in enumerate(recs):
        peers = [j for j, o in enumerate(recs) if o.tenant == r.tenant]
        best = max(peers, key=lambda j: (_cos(vecs[i], vecs[j]), -j))
        m.self_total += 1
        m.self_hits += int(best == i)
    return m


def index_metrics(root: Path = REPO_ROOT) -> dict[str, Any]:
    corpus = load_corpus(golden_dir(root) / "corpus.yaml")
    m = measure(corpus)
    res = evaluate(m, expected_rows=corpus.declared_chunks)
    gap = abs(m.rows_actual - (m.rows_recorded or 0))
    return {
        "metrics": {
            "row_parity_gap": gap,
            "vector_violations": res.metrics["vector_violations"],
            "self_retrieval": res.metrics["self_retrieval"],
        },
        "gate_passed": res.passed,
        "gate_failures": list(res.failures),
        "rows": m.rows_actual,
    }


def quarantine_metrics(root: Path = REPO_ROOT) -> dict[str, Any]:
    base = root / "evals" / "fixtures" / "ingest"
    total = ok = 0
    mismatches: list[str] = []
    for kind_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        exp = json.loads((kind_dir / "expected.yaml").read_text(encoding="utf-8"))
        max_bytes = int(exp.get("max_upload_bytes", _DEFAULT_MAX))
        gen = exp.get("generate_at_test_time")
        seen: set[str] = set()
        for f in exp["files"]:
            data = (
                str(gen["filler"]).encode() * int(gen["size_bytes"])
                if gen
                else (kind_dir / f["file"]).read_bytes()
            )
            d = assess(data, f["file"], known_hashes=seen, max_bytes=max_bytes)
            if d.outcome.value == "accepted":
                seen.add(d.doc_hash)
            got = (d.outcome.value, d.reason.value if d.reason else None)
            total += 1
            if got == (f["outcome"], f["reason"]):
                ok += 1
            else:
                mismatches.append(f"{kind_dir.name}/{f['file']}")
    return {
        "metrics": {"quarantine_fixtures": round(ok / total, 6) if total else 0.0},
        "n_files": total,
        "mismatches": mismatches,
    }
