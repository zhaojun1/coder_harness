"""F-36 迁移定义与库状态检查：版本连续、待应用顺序、库比代码新要拒启动。"""

from __future__ import annotations

import pytest

from app.store.migrations import (
    MIGRATIONS,
    Migration,
    MigrationError,
    check_definitions,
    pending,
    unknown_versions,
)

pytestmark = pytest.mark.unit


def _migration(version: int) -> Migration:
    return Migration(version=version, name=f"v{version}", statements=("SELECT 1",))


def test_shipped_migrations_are_contiguous_from_one():
    check_definitions()
    assert [item.version for item in MIGRATIONS] == list(range(1, len(MIGRATIONS) + 1))


def test_check_definitions_rejects_gap():
    with pytest.raises(MigrationError):
        check_definitions((_migration(1), _migration(3)))


def test_check_definitions_rejects_duplicate_version():
    with pytest.raises(MigrationError):
        check_definitions((_migration(1), _migration(1)))


def test_pending_returns_unapplied_in_ascending_order():
    migrations = (_migration(1), _migration(2), _migration(3))
    assert [item.version for item in pending({1}, migrations)] == [2, 3]
    assert pending({1, 2, 3}, migrations) == []


def test_unknown_versions_reports_db_newer_than_code():
    migrations = (_migration(1), _migration(2))
    assert unknown_versions({1, 2}, migrations) == []
    assert unknown_versions({1, 2, 5}, migrations) == [5]
