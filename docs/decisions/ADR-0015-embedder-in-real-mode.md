# ADR-0015 Embedder in real provider mode
Status: proposed; superseded in part by ADR-0016 (the real-mode default is now fastembed)
## Context
`PROVIDER=real` switches only the answer models. The embedder is chosen by `EMBEDDING_BACKEND`, which defaults to
`hash`, so a real-mode stack still embeds with `hash-384-v1@1` (a bag-of-words hashing embedder, no semantics).
An end-to-end run with real models found 3 of 10 in-scope questions where the gold chunk was missed or ranked low
and the model abstained (finding R4-12).

A real embedder already ships: `FastembedEmbedder` (`BAAI/bge-small-en-v1.5`, 384 dims, fastembed 0.9.1 ONNX, already
a pinned dependency), selected with `EMBEDDING_BACKEND=fastembed`. It also switches the reranker from the lexical
one to the cross-encoder. Same dimension as the hash embedder, so no column or schema change.

Switching is still not free. Chunks carry the embedder id and version (ADR-0002), so a different embedder means a new
index version and a full re-embed of every document. The cross-encoder scores on a different scale from the lexical
reranker, so `RERANK_MIN_SCORE` and the retrieval and answer evals must be re-run and re-approved. The model weights
(about 130 MB plus the reranker) need a download or a baked cache, and the Docker host has 8 GB shared with Ollama.

## Decision
1. Now (docs only): state in `docs/ai-design.md` and `docs/model-card.md` that the default stack, including
   `PROVIDER=real`, retrieves with the hash embedder; its quality is lexical, and real-model answer quality numbers do
   not reflect semantic retrieval. Name `EMBEDDING_BACKEND=fastembed` as the supported way to get a semantic
   embedder, with the re-index requirement.
2. Later ticket: make the real embedder the default for real mode (fastembed, not Ollama), covering the new index
   version and re-index path, `RERANK_MIN_SCORE` retuning, eval re-run with the table attached, and a model cache
   in compose.

## Alternatives
- Ollama embedding model through httpx: rejected. It adds a second path next to a working, pinned, in-process
  adapter; a new model to pull and keep resident on an 8 GB host; and its dimension (768 for nomic-embed-text)
  would need a schema and index migration. Fastembed gives the same benefit at 384 dims with no new dependency.
- Flip the default to fastembed in this ticket: rejected. It changes retrieval behaviour for every deployment,
  invalidates existing indexes until re-embedded, and moves the reranker scale, all of which need an eval re-run and
  approval of thresholds first.
- Leave undocumented: rejected; the release report would quote quality numbers that do not reflect the retriever.

## Consequences (cost, risk, reversibility)
- Cost: zero now. The later ticket costs one re-embed of the corpus (CPU only, no paid API) and about 150 MB of cache.
- Risk: until the later ticket lands, real-mode retrieval misses paraphrased questions. The honest limit is documented, and
  weak retrieval still abstains rather than guessing.
- Reversibility: documentation is trivially reversible. The later switch is reversible by setting the backend back
  and re-indexing; the index version records which embedder built each chunk.
