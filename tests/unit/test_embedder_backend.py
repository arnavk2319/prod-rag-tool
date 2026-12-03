"""EMBEDDING_BACKEND=auto resolution, versions, fail-closed loading, mismatch refusal (ADR-0016).

Offline: fastembed is stubbed or its loader replaced; nothing here loads a model or hits a network.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from evals import backend_compare as bc
from evals import metrics_retrieval as mr
from evals import tune_rerank

import rag_platform.adapters.embedders as emb
from rag_platform.domain.errors import EmbedderMismatch, EmbedderUnavailable
from rag_platform.services.generation.service import GenerationService
from rag_platform.services.ingest.pipeline import IngestPipeline
from rag_platform.services.readiness import Readiness
from rag_platform.settings import Settings

FE = emb.FastembedEmbedder
CASES = [
    ("fake", "auto", "hash"),
    ("real", "auto", "fastembed"),
    ("fake", "hash", "hash"),
    ("real", "hash", "hash"),
    ("fake", "fastembed", "fastembed"),
    ("real", "fastembed", "fastembed"),
]


def _s(provider: str, backend: str) -> Settings:
    return Settings(_env_file=None, provider=provider, embedding_backend=backend)  # type: ignore[call-arg,arg-type]


@pytest.mark.parametrize(("provider", "backend", "want"), CASES)
def test_resolver_matrix_and_adapters_agree(provider: str, backend: str, want: str) -> None:
    s = _s(provider, backend)
    assert emb.resolve_embedding_backend(s) == want
    e, r = emb.build_embedder(s), emb.build_reranker(s)
    if want == "hash":
        assert isinstance(e, emb.HashEmbedder) and isinstance(r, emb.LexicalReranker)
        assert e.embedder_version == "1"
    else:
        assert isinstance(e, FE) and isinstance(r, emb.FastembedReranker)
        assert e.embedder_version == "fastembed-0.9.1"
        assert r.reranker_id == emb.FASTEMBED_RERANK_MODEL


def test_default_settings_resolve_to_hash_in_fake_mode() -> None:
    assert Settings(_env_file=None).embedding_backend == "auto"  # type: ignore[call-arg]
    assert emb.resolve_embedding_backend(Settings(_env_file=None)) == "hash"  # type: ignore[call-arg]


def test_fastembed_instances_are_shared_per_process() -> None:
    s = _s("real", "auto")
    assert emb.build_embedder(s) is emb.build_embedder(s)
    assert emb.build_reranker(s) is emb.build_reranker(s)


async def test_warm_up_hash_is_noop_and_never_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emb, "_load_model", lambda *a: pytest.fail("loaded"))
    await emb.warm_up(_s("fake", "auto"))


async def test_warm_up_fails_closed_when_cache_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(kind: str, name: str) -> Any:
        raise EmbedderUnavailable

    monkeypatch.setattr(emb, "_load_model", boom)
    with pytest.raises(EmbedderUnavailable) as ei:
        await emb.warm_up(_s("real", "auto"))
    assert ei.value.status_code == 503 and ei.value.details == {
        "flag": "retrieval_unavailable",
        "reason": "embedder_unavailable",
    }


async def test_model_load_error_never_falls_back_to_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    import fastembed

    def missing(*a: object, **k: object) -> None:
        raise OSError("offline and not cached")

    monkeypatch.setattr(fastembed, "TextEmbedding", missing)
    e = emb.build_embedder(_s("real", "auto"))
    with pytest.raises(EmbedderUnavailable):
        await e.embed_query("anything")


async def test_readiness_embedder_check_fails_closed() -> None:
    async def ok() -> None: ...

    async def bad() -> None:
        raise EmbedderUnavailable

    r = await Readiness({"postgres": ok, "redis": ok, "dbadmin": ok, "embedder": bad}).check()
    assert r.checks["embedder"] == "fail" and not r.ready
    r = await Readiness({"postgres": ok, "redis": ok, "dbadmin": ok, "embedder": ok}).check()
    assert r.ready
    r = await Readiness({"postgres": ok, "redis": ok, "dbadmin": ok}).check()
    assert r.ready  # fake mode has no embedder check


class _Policy:
    policy_hash = "h"
    embedder_id = emb.FASTEMBED_EMBED_MODEL
    embedder_version = "fastembed-0.9.1"


class _Repo:
    async def get_for_version(self, v: str) -> _Policy:
        return _Policy()


class _Retriever:
    def __init__(self, ref: tuple[str, str] | None) -> None:
        self.embedder_ref = ref


def _svc(ref: tuple[str, str] | None) -> GenerationService:
    g = object.__new__(GenerationService)
    g._policies = _Repo()  # type: ignore[assignment]  # noqa: SLF001
    g._retriever = _Retriever(ref)  # type: ignore[assignment]  # noqa: SLF001
    return g


async def test_query_embedder_must_match_active_policy() -> None:
    ok = await _svc((emb.FASTEMBED_EMBED_MODEL, "fastembed-0.9.1"))._policy("iv-1")  # noqa: SLF001
    assert ok[0] == "h"
    for ref in (("hash-384-v1", "1"), (emb.FASTEMBED_EMBED_MODEL, "1")):
        with pytest.raises(EmbedderMismatch) as ei:
            await _svc(ref)._policy("iv-1")  # noqa: SLF001
        assert ei.value.details == {"flag": "retrieval_unavailable", "reason": "embedder_mismatch"}
    assert (await _svc(None)._policy("iv-1"))[0] == "h"  # no declared version: nothing to compare  # noqa: SLF001


async def test_policy_written_before_fastembed_default_still_matches_hash_embedder() -> None:
    """Upgrade safety: hash policies recorded ("hash-384-v1", "1") by the pre-fastembed pipeline
    equal the hash embedder's declared identity, so an existing hash index keeps serving chat."""

    class Legacy(_Policy):
        embedder_id = "hash-384-v1"
        embedder_version = "1"

    class LegacyRepo(_Repo):
        async def get_for_version(self, v: str) -> _Policy:
            return Legacy()

    h = emb.HashEmbedder()
    g = _svc((h.model_id, h.embedder_version))
    g._policies = LegacyRepo()  # type: ignore[assignment]  # noqa: SLF001
    assert (await g._policy("iv-1"))[0] == "h"  # noqa: SLF001


async def test_ingest_fails_closed_before_any_write() -> None:
    class Dead:
        model_id = "m"
        dim = 384

        async def ensure_ready(self) -> None:
            raise EmbedderUnavailable

    p = object.__new__(IngestPipeline)
    p._embedder = Dead()  # type: ignore[assignment]  # noqa: SLF001
    # no writer, gate or store attribute exists: touching any of them would raise AttributeError
    with pytest.raises(EmbedderUnavailable):
        await p._stage("iv-1", "r", [])  # noqa: SLF001


def test_pipeline_records_the_embedders_version() -> None:
    p = object.__new__(IngestPipeline)
    p._cfg = type("C", (), {"embedder_version": "1"})()  # type: ignore[assignment]  # noqa: SLF001
    p._embedder = emb.build_embedder(_s("real", "auto"))  # noqa: SLF001
    assert p._embedder_version == "fastembed-0.9.1"  # noqa: SLF001
    p._embedder = emb.HashEmbedder()  # noqa: SLF001
    assert p._embedder_version == "1"  # noqa: SLF001


def test_tuning_value_is_per_reranker_with_lexical_fallback(tmp_path: Path) -> None:
    f = tmp_path / mr.TUNING_FILE
    f.parent.mkdir(parents=True)
    f.write_text(
        json.dumps({"rerank_min_score": 0.2, "by_reranker": {"m": {"rerank_min_score": -1.5}}})
    )
    assert mr.read_min_score(tmp_path)[0] == 0.2
    assert mr.read_min_score(tmp_path, "lexical-idf-v1")[0] == 0.2
    assert mr.read_min_score(tmp_path, "m") == (-1.5, f"{mr.TUNING_FILE}#m")


def test_tune_with_a_runner_uses_only_the_tune_split() -> None:
    gold = Path(mr.__file__).resolve().parents[1] / "evals" / "golden"
    corpus = mr.load_corpus(gold / "corpus.yaml")
    cases = mr.load_cases(gold / "smoke.yaml", corpus)
    seen: list[str] = []

    def runner(c: Any, subset: Any, m: float) -> dict[str, dict[str, Any]]:
        seen.extend(x.split for x in subset)
        return {x.id: {"weak": m > 0, "hit5": 1.0 if x.gold_chunks else None} for x in subset}

    out = tune_rerank.tune(
        corpus, mr.select_split(cases, "tune"), grid=tune_rerank.LOGIT_GRID, runner=runner
    )
    assert set(seen) == {"tune"} and out["split"] == "tune"
    assert out["rerank_min_score"] in tune_rerank.LOGIT_GRID
    with pytest.raises(ValueError):
        tune_rerank.tune(corpus, cases, runner=runner)  # gate cases rejected


def test_backend_compare_hash_runs_and_is_deterministic() -> None:
    a = bc.compare(Path(mr.__file__).resolve().parents[1], ["hash"], "tune")
    b = bc.compare(Path(mr.__file__).resolve().parents[1], ["hash"], "tune")
    assert a["text"] == b["text"] and "num-01 (R4 miss)" in a["text"]


def test_backend_compare_pending_without_cache(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(bc, "models_cached", lambda: False)
    assert bc.main(["--backend", "fastembed"]) == bc.EXIT_PENDING
    assert "PENDING" in capsys.readouterr().out


async def test_embedder_mismatch_trace_has_no_wrong_space_chunks() -> None:
    from rag_platform.domain.ports import ChildMatch, RetrievedPassage
    from rag_platform.generation_settings import GenerationSettings
    from rag_platform.llm import ChainConfig, LLMClient, MockProvider
    from rag_platform.services.generation.trace import InMemoryTraceWriter
    from rag_platform.services.retrieval.service import RetrievalResult

    class Hit(_Retriever):
        async def retrieve(self, query: str, **kw: Any) -> RetrievalResult:
            p = RetrievedPassage("p1", "d1", "text", 3, 0.9, (ChildMatch("c-secret", 0.9, (0, 4)),))
            return RetrievalResult("ok", (p,), {}, "iv-1", 0.9, ("c-secret",))

    chain = ChainConfig.model_validate(
        {"models": [{"name": "fake-extractive", "kind": "fake-extractive"}]}
    )
    w = InMemoryTraceWriter()
    svc = GenerationService(
        Hit(("hash-384-v1", "1")),  # type: ignore[arg-type]
        LLMClient(chain, MockProvider()),
        policies=_Repo(),  # type: ignore[arg-type]
        settings=GenerationSettings(),
        traces=w,
    )
    with pytest.raises(EmbedderMismatch):
        await svc.answer("q?", tenant_id="t", user_labels=frozenset())
    (rec,) = w.records
    assert rec.outcome == "error" and "c-secret" not in json.dumps(rec.retrieval, default=str)
    assert not rec.retrieval.get("chunks")
