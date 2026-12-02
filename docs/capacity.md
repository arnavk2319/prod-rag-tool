# Capacity model

**Single node, no production capacity claim.** Everything here is arithmetic from one measured
run on one laptop (Apple M2 Pro, 10 cpus, Docker VM 7.7 GiB, 2026-11-29, shared with other jobs;
`docs/perf/results.md`) plus linear extrapolation. Nothing was load-tested beyond 20 concurrent
requests and nothing was measured with a real model (pending: T-022 measurements).

## Rows

One child chunk is one `chunks` row (plus one `parent_chunks` row, ADR-0005). Measured corpus:
3,080 child rows, 3,080 parents (80 golden synthetic chunks plus 3,000 filler rows).

## Vector memory (384 dimensions)

`rows x 384 x 4 bytes` (float32), plus about 8 bytes of vector header per row.

| Rows | Raw vectors | HNSW index (about 2.05 KB/row, measured) | Whole `chunks` relation (about 4.4 KB/row, measured) |
| --- | --- | --- | --- |
| 3,080 (measured) | 4.7 MB | 6.3 MB (6,299,648 B) | 13.7 MB (13,680,640 B, incl. HNSW, GIN, b-tree, TOAST) |
| 100,000 (arithmetic) | 154 MB | about 205 MB | about 440 MB |
| 1,000,000 (arithmetic) | 1.54 GB | about 2.05 GB | about 4.4 GB |

HNSW parameters are `m=16, ef_construction=64` (migration 0001). The per-row HNSW figure comes
from a 3k-row index and is assumed constant; graph size per row is expected to grow slowly with
scale, so treat the larger rows as lower bounds. Parent text is extra and not counted.

## Memory limits today

`compose.yaml` caps Postgres at 768m (idle use 79 MiB, `docs/measurements/p1-memory.md`). Search is
fast only while the HNSW index and hot heap pages stay in RAM, so at about 4.4 KB/row the cap
is reached near 170k rows for the chunk relation alone, before parents, WAL and connections.
Treat about 100k rows as the practical ceiling of the shipped config; raise `mem_limit` and
`shared_buffers` first.

## Embedding models (real mode)
With `EMBEDDING_BACKEND` resolving to fastembed, the api and the worker each load bge-small and the MiniLM cross-encoder:
roughly 0.5 GB resident per process, so `compose.yaml` raises their `mem_limit` from 512m to 1g. The weights (about 220 MB)
are baked into the image; fake mode (hash) needs none of this.

## Requests per worker

Compose runs one uvicorn worker (one event loop) for the api. The load smoke (20 concurrent
clients x 5 requests = 100 requests, in-process, fake generation, host load 7 to 12) measured
16.2 and 24.4 requests/s in the two runs (latency p95 2.9 s and 1.8 s). Arithmetic: 16.2 to 24.4
requests/s is about 970 to 1,460 requests/minute per worker, or about 1.4 to 2.1 million per day
at a flat rate, for the pipeline only, on a contended laptop, with the hash embedder, lexical
reranker and no model. It excludes real generation and must not be read as chat capacity: a
real model on CPU will bound a worker far below this, and that figure is pending: T-022
measurements. Nothing here is a production capacity claim.

## Bottlenecks (in order)

1. Real generation: expected to dominate (CPU, one model loaded at a time,
   `OLLAMA_MAX_LOADED_MODELS=1`, no batching). Unverified, no artifact; pending: T-022
   measurements.
2. Postgres round trips (hypothesis, not per-hop timed): each request opens several short
   connections (auth and labels, live version, retrieval with `SET ROLE`, chat store, trace
   write) with no pool. Retrieval SQL leg was p50 25 to 35 ms and p95 56 to 125 ms in two runs.
   A bare connect with `SET ROLE` costs about 9 ms (p50), so four or five hops could be a large
   share of the hit path (p50 58 to 87 ms) but that share was not measured. A pool is the
   candidate fix.
3. HNSW memory and filtered search at larger sizes (iterative scan is relaxed-order).
4. Single api worker and single Postgres, Redis (cache, limits) as single points of failure.

## Scale path (designed, not built)

- Read replica for retrieval and trace reads; writes (ingest, traces) stay on the primary.
- Connection pooling (PgBouncer or an in-process pool) before adding workers.
- More api workers or replicas behind a load balancer; per-user and tenant limits already live in Redis.
- Dedicated vector store (or partitioned pgvector by tenant) once the HNSW index no longer fits in
  RAM on the primary.
- Ingest queue partitioning by tenant so one tenant's large upload cannot starve others.
- Model serving on a GPU host or a hosted endpoint; that changes latency and cost, and needs
  its own measurement and ADR.

## Cost per request

$0 API cost: there is no paid provider. Model tokens per request in the perf run: 0 (fake tier);
the real prompt is about 218 words at p50 before the answer. The local models run on CPU in
Docker here (no GPU); their cost is time and electricity. Real-model tokens and latency:
pending: T-022 measurements.
