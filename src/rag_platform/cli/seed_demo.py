"""`make seed`: role labels, then the synthetic corpus into a committed index version.

Uses only `data/corpus` (synthetic) and the seeded users. Active documents only; each tenant's
documents carry the ACL labels from the manifest. Idempotent: a document already ingested (same
tenant and bytes) is skipped, and when nothing is new no version is staged or committed.
Env: SEED_DATABASE_URL (owner role, role_labels), DATABASE_URL (service role, everything else).
"""

import asyncio
import json
import mimetypes
import os
import sys
from pathlib import Path

from rag_platform.adapters.fake_job_queue import FakeJobQueue
from rag_platform.adapters.sql_index_versions import SqlIndexVersionStore
from rag_platform.auth.boot_guard import assert_urls_have_passwords
from rag_platform.auth.seed import seed as seed_role_labels
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.services.index_versions import IndexVersionService
from rag_platform.services.ingest.jobs import JobStatus, index_version_for
from rag_platform.services.ingest.submit import submit_upload
from rag_platform.settings import get_settings
from rag_platform.worker.ingest_worker import IngestWorker
from rag_platform.worker.wiring import Ingest

CORPUS = Path(os.environ.get("SEED_CORPUS_DIR", "data/corpus"))
_MIME = {".md": "text/markdown", ".txt": "text/plain", ".html": "text/html"}


def _active_docs() -> list[dict[str, object]]:
    manifest = json.loads((CORPUS / "manifest.yaml").read_text())  # JSON text, valid YAML
    return [d for d in manifest["documents"] if d["status"] == "active"]


async def _ingest() -> tuple[int, int, str | None]:
    """Returns (new documents, total active documents, version committed or None)."""
    s = get_settings()
    assert_urls_have_passwords(s)
    admin = os.environ.get("DATABASE_ADMIN_URL")  # operator host only; never in a container
    ing = Ingest(s, admin_dsn=admin)
    queue = FakeJobQueue()
    worker = IngestWorker(queue, ing.pipeline, consumer="seed", claim_idle_ms=0, block_ms=0)
    docs = _active_docs()
    submitted = []
    for d in docs:
        path = CORPUS / str(d["source_file"])
        mime = _MIME.get(path.suffix) or mimetypes.guess_type(path.name)[0] or "application/pdf"
        sub = await submit_upload(
            store=ing.store, jobs=ing.jobs, queue=queue, docs=ing.docs, policies=ing.policies,
            tenant_id=str(d["tenant"]), filename=path.name, data=path.read_bytes(),
            acl_labels=tuple(d["labels"]),  # type: ignore[arg-type]
            mime=mime, max_bytes=get_ingest_settings().max_upload_bytes,
        )  # fmt: skip
        submitted.append((d, sub))
    svc = IndexVersionService(
        SqlIndexVersionStore(ing.dsn, admin_dsn=admin),
        ing.policies,
        ing.gate,
    )
    version = None
    count = 0
    for d, sub in submitted:
        if sub.duplicate:
            continue
        await worker.run_once()  # one job per version: each extends the live one, then commits
        status = await ing.jobs.status(str(d["tenant"]), sub.job_id)
        if status != JobStatus.DONE:
            raise RuntimeError(f"ingest of {d['source_file']} ended as {status}")
        version = index_version_for(sub.job_id)
        await svc.commit(version)
        count += 1
    return count, len(docs), version


def main() -> int:
    owner = os.environ.get("SEED_DATABASE_URL")
    if not owner or not os.environ.get("DATABASE_URL"):
        print("seed: set SEED_DATABASE_URL (owner) and DATABASE_URL (service)", file=sys.stderr)
        return 2
    users = seed_role_labels(owner)
    new, total, version = asyncio.run(_ingest())
    if new == 0:
        print(f"seed: unchanged ({total} documents already indexed; {users} seeded users)")
    else:
        print(f"seed: ingested {new}/{total} documents, committed {version}; {users} seeded users")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
