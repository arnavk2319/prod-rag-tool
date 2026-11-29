import pytest

from rag_platform.domain.errors import ValidationFailed
from rag_platform.services.audit_detail import safe_detail


def test_ids_and_counts_pass() -> None:
    d = {"index_version": "v1", "rows": 3, "gate": {"self_retrieval": 1.0}}
    assert safe_detail(d) == d


@pytest.mark.parametrize("key", ["message", "Content", "query", "prompt", "answer", "text"])
def test_content_keys_refused(key: str) -> None:
    with pytest.raises(ValidationFailed):
        safe_detail({key: "hi"})


def test_nested_and_long_values_refused() -> None:
    with pytest.raises(ValidationFailed):
        safe_detail({"meta": {"content": "x"}})
    with pytest.raises(ValidationFailed):
        safe_detail({"note": "x" * 300})
