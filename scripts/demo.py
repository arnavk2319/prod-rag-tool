"""Scripted walkthrough: upload, commit, cited answer, abstain, cross-tenant, kill switch, rollback.

Talks to the API over HTTP with the seeded users (synthetic data only). One PASS/FAIL line per
step; exit 1 on any failure. The default stack runs PROVIDER=fake, so answers come from the
deterministic fake-extractive path, NOT a real model; the banner says so.
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

BASE = os.environ.get("DEMO_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PASSWORD = os.environ.get("SEED_USER_PASSWORD", "change-me-dev-only")  # dev default, docs/auth.md
Q_LIMIT = "What is the daily ATM withdrawal limit per card?"
Q_OUT = "What is the capital city of Mongolia?"


def call(method: str, path: str, token: str | None = None, body: object = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)  # noqa: S310
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        # Base URL is the local demo server.
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # noqa: E501
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 - local base URL
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def login(user: str) -> str:
    code, out = call("POST", "/v1/auth/login", body={"username": user, "password": PASSWORD})
    if code != 200:
        raise RuntimeError(f"login {user} -> {code} (run make seed; check SEED_USER_PASSWORD)")
    return str(out["access_token"])


def ask(token: str, question: str) -> dict:
    code, chat = call("POST", "/v1/chats", token, {})
    if code != 201:
        raise RuntimeError(f"create chat -> {code}")
    code, msg = call("POST", f"/v1/chats/{chat['id']}/messages", token, {"content": question})
    if code != 200:
        raise RuntimeError(f"ask -> {code} {msg}")
    return msg


def versions(admin: str) -> list[dict]:
    return call("GET", "/v1/admin/index/versions", admin)[1].get("items", [])


results: list[tuple[str, bool, str]] = []


def step(name: str, fn) -> None:  # noqa: ANN001
    try:
        detail = fn()
        results.append((name, True, str(detail or "")))
    except Exception as e:  # noqa: BLE001 - any failure is a FAIL line
        results.append((name, False, f"{type(e).__name__}: {e}"))
    ok, detail = results[-1][1], results[-1][2]
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""), flush=True)


def main() -> int:
    print(f"demo: API {BASE}")
    print("demo: mode = fake-extractive (PROVIDER=fake). Answers are deterministic extracts from")
    print("demo: retrieved text; no real model is called and no real-model quality is claimed.")
    analyst, admin = login("analyst-bank-a"), login("admin-bank-a")
    viewer_a, viewer_b = login("viewer-bank-a"), login("viewer-bank-b")
    state: dict = {}

    def upload() -> str:
        text = f"Demo note {uuid.uuid4().hex[:8]}. The demo escalation contact is the duty officer."
        body = {
            "title": "Demo note", "filename": "demo-note.txt", "content_type": "text/plain",
            "content_base64": base64.b64encode((text + " " + text * 20).encode()).decode(),
            "acl_labels": ["public"],
        }  # fmt: skip
        code, out = call("POST", "/v1/documents", analyst, body)
        if code != 202:
            raise RuntimeError(f"upload -> {code} {out}")
        for _ in range(90):
            _, job = call("GET", f"/v1/jobs/{out['job_id']}", analyst)
            if job.get("state") == "succeeded":
                return f"job {out['job_id'][:12]} succeeded"
            if job.get("state") == "failed":
                raise RuntimeError(f"ingest job failed: {job.get('error')}")
            time.sleep(1)
        raise RuntimeError("ingest job did not finish in 90s (is the worker running?)")

    def commit() -> str:
        vs = [v for v in versions(admin) if v["status"] == "staged"]
        if not vs:
            raise RuntimeError("no staged version")
        newest = max(vs, key=lambda v: v["created_at"])
        state["parent"] = newest["parent"]
        code, out = call("POST", f"/v1/admin/index/versions/{newest['version']}/commit", admin)
        if code != 200 or out.get("status") != "committed":
            raise RuntimeError(f"commit -> {code} {out}")
        state["live"] = newest["version"]
        return f"live {newest['version']}"

    def cited() -> str:
        m = ask(viewer_a, Q_LIMIT)
        if m["answer_status"] == "abstained" or not m["citations"]:
            raise RuntimeError(f"expected a cited answer, got {m['answer_status']}")
        if "900" not in m["content"]:
            raise RuntimeError("answer does not state the tenant's limit")
        return f"{len(m['citations'])} citation(s), status {m['answer_status']}"

    def abstain() -> str:
        m = ask(viewer_a, Q_OUT)
        if m["answer_status"] != "abstained" or m["citations"]:
            raise RuntimeError(f"expected abstain, got {m['answer_status']}")
        return "abstained, no citations"

    def cross() -> str:
        m = ask(viewer_b, Q_LIMIT)  # bank-b's own limit is 1000; bank-a's 900 must not appear
        if "900" in m["content"]:
            raise RuntimeError("bank-a figure appeared in a bank-b answer")
        if "bank-a" in json.dumps(m["citations"]):
            raise RuntimeError("bank-a document cited for a bank-b user")
        return f"bank-b user saw own data only (status {m['answer_status']})"

    def kill() -> str:
        flag = "/v1/admin/flags/generation_enabled"
        if call("PUT", flag, admin, {"value": False})[0] != 200:
            raise RuntimeError("could not turn generation off")
        try:
            m = ask(viewer_a, "What is the monthly account fee?")
        finally:
            call("PUT", flag, admin, {"value": True})
        if m["answer_status"] != "evidence_only":
            raise RuntimeError(f"expected evidence_only, got {m['answer_status']}")
        return "evidence_only while off; flag restored"

    def rollback() -> str:
        if not state.get("parent"):
            raise RuntimeError("committed version has no parent to roll back to")
        path = f"/v1/admin/index/versions/{state['parent']}/rollback"
        code, out = call("POST", path, admin)
        if code != 200:
            raise RuntimeError(f"rollback -> {code} {out}")
        by = {v["version"]: v["status"] for v in versions(admin)}
        if by.get(state["live"]) != "rolled_back" or by.get(state["parent"]) != "committed":
            raise RuntimeError(
                f"unexpected statuses {by.get(state['live'])}/{by.get(state['parent'])}"
            )
        return f"live is {state['parent']} again"

    step("1 upload (analyst-bank-a) and ingest", upload)
    step("2 commit staged version (admin-bank-a)", commit)
    step("3 ask in scope: cited answer", cited)
    step("4 ask out of scope: abstain", abstain)
    step("5 ask as other tenant: no cross-tenant leak", cross)
    step("6 kill switch: generation off -> evidence only", kill)
    step("7 rollback to previous version", rollback)
    failed = [r for r in results if not r[1]]
    print(f"demo: {len(results) - len(failed)}/{len(results)} steps passed (fake-extractive mode)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
