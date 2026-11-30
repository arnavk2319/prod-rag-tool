"""Register `prompts/*.md` in the MLflow prompt registry and manage `champion` (ADR-0009).

Tooling only (CLI): serving never imports this module. API verified against mlflow 3.18.0.
"""

import hashlib
from pathlib import Path
from typing import Any

CHAMPION = "champion"


def _mlflow(uri: str) -> Any:
    import mlflow  # lazy: serving and tests without MLflow never import it

    mlflow.set_tracking_uri(uri)
    return mlflow


def prompt_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.md"))


def register_prompts(uri: str, directory: Path) -> dict[str, str]:
    """Register each file as a prompt version; unchanged files (same sha256) are skipped.

    Returns {prompt name: MLflow version (str)} for the version matching the file now.
    """
    mlflow = _mlflow(uri)
    from mlflow.tracking import MlflowClient

    client = MlflowClient(tracking_uri=uri)
    out: dict[str, str] = {}
    for path in prompt_files(directory):
        raw = path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        name = path.stem
        existing = _find_by_sha(client, name, sha)
        if existing is not None:
            out[name] = str(existing)
            continue
        pv = mlflow.genai.register_prompt(
            name,
            raw.decode("utf-8"),
            commit_message=f"register {path.name}",
            tags={"file_sha256": sha, "file": path.name},
        )
        out[name] = str(pv.version)
    return out


def _find_by_sha(client: Any, name: str, sha: str) -> int | None:
    try:
        versions = list(client.search_prompt_versions(name))
    except Exception:  # noqa: BLE001 - unknown prompt: nothing registered yet
        return None
    for v in versions:
        if (v.tags or {}).get("file_sha256") == sha:
            return int(v.version)
    return None


def promote_champion(uri: str, name: str, version: str) -> None:
    _mlflow(uri).genai.set_prompt_alias(name, CHAMPION, int(version))


def champion_version(uri: str, name: str) -> str | None:
    from mlflow.tracking import MlflowClient

    _mlflow(uri)
    try:
        return str(
            MlflowClient(tracking_uri=uri).get_prompt_version_by_alias(name, CHAMPION).version
        )
    except Exception:  # noqa: BLE001 - no champion alias
        return None
