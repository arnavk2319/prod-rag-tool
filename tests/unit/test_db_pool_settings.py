import pytest
from pydantic import ValidationError

from rag_platform.db_pool_settings import DbPoolSettings


def test_defaults_match_adr_0011() -> None:
    s = DbPoolSettings()
    assert (s.db_pool_min_size, s.db_pool_max_size) == (2, 10)
    assert s.db_pool_acquire_timeout_s == 2.0
    assert (s.db_pool_max_idle_s, s.db_pool_max_lifetime_s) == (300.0, 1800.0)
    assert s.db_pool_enabled and s.db_pool_expected_user == "rag_svc"


@pytest.mark.parametrize(
    "kw",
    [
        {"db_pool_min_size": 5, "db_pool_max_size": 4},
        {"db_pool_max_size": 0},
        {"db_pool_max_size": 101},
        {"db_pool_acquire_timeout_s": 0},
        {"db_pool_acquire_timeout_s": 31},
        {"db_pool_max_idle_s": 0},
        {"db_pool_expected_user": ""},
    ],
)
def test_unbounded_or_inconsistent_values_are_rejected(kw: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DbPoolSettings(**kw)
