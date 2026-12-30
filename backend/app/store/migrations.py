"""事件库迁移（F-36）：按版本顺序应用，幂等；库比代码新时拒绝启动。

每条迁移是一个版本号 + 名称 + 一组语句。启动时在一个写事务里按版本升序应用未应用的
迁移，并把版本记进 `schema_migrations`。已应用的迁移不会重复执行，所以同一套迁移可以
重复"回放"（升级、回滚后重升、重启）而不报错。
"""

from __future__ import annotations

from dataclasses import dataclass


class MigrationError(RuntimeError):
    """迁移定义或库状态不可用；调用方必须让启动失败。"""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]


# 只建已落地条目需要的表；审计 / 检查点 / 成本表由各自条目（F-21 / F-24 / F-37）建
MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="会话、append-only 事件与工具输出全文",
        statements=(
            """
            CREATE TABLE sessions (
              id              TEXT PRIMARY KEY,
              title           TEXT NOT NULL DEFAULT '',
              workdir         TEXT NOT NULL,
              sandbox_mode    TEXT NOT NULL DEFAULT 'container'
                              CHECK (sandbox_mode IN ('container','host')),
              status          TEXT NOT NULL DEFAULT 'active'
                              CHECK (status IN ('active','archived','deleted')),
              schema_version  INTEGER NOT NULL DEFAULT 1,
              created_at      TEXT NOT NULL,
              updated_at      TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_sessions_status ON sessions(status, updated_at DESC)",
            """
            CREATE TABLE events (
              session_id      TEXT NOT NULL REFERENCES sessions(id),
              seq             INTEGER NOT NULL,
              event_id        TEXT NOT NULL UNIQUE,
              ts              TEXT NOT NULL,
              type            TEXT NOT NULL,
              schema_version  INTEGER NOT NULL DEFAULT 1,
              payload         TEXT NOT NULL CHECK (json_valid(payload)),
              PRIMARY KEY (session_id, seq)
            )
            """,
            "CREATE INDEX idx_events_type ON events(session_id, type, seq)",
            """
            CREATE TRIGGER trg_events_no_update BEFORE UPDATE ON events
            BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
            """,
            """
            CREATE TRIGGER trg_events_no_delete BEFORE DELETE ON events
            BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
            """,
            # 工具输出全文不进事件表（02-data-model.md 3.3），单独存放
            """
            CREATE TABLE tool_outputs (
              session_id    TEXT NOT NULL REFERENCES sessions(id),
              tool_call_id  TEXT NOT NULL,
              text          TEXT NOT NULL,
              created_at    TEXT NOT NULL,
              PRIMARY KEY (session_id, tool_call_id)
            )
            """,
        ),
    ),
    Migration(
        version=2,
        name="审批单（F-17）",
        statements=(
            """
            CREATE TABLE approvals (
              id            TEXT PRIMARY KEY,
              session_id    TEXT NOT NULL REFERENCES sessions(id),
              turn_id       TEXT NOT NULL,
              tool_call_id  TEXT NOT NULL,
              kind          TEXT NOT NULL CHECK (kind IN ('command','path','mode_switch')),
              target        TEXT NOT NULL,
              risk          TEXT NOT NULL,
              reason        TEXT NOT NULL,
              status        TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','expired')),
              scope         TEXT CHECK (scope IN ('once','session','pattern')),
              decision_note TEXT,
              created_at    TEXT NOT NULL,
              expires_at    TEXT NOT NULL,
              decided_at    TEXT
            )
            """,
            "CREATE INDEX idx_approvals_pending ON approvals(session_id, status, created_at)",
        ),
    ),
    Migration(
        version=3,
        name="检查点（F-24）",
        statements=(
            """
            CREATE TABLE checkpoints (
              id             TEXT PRIMARY KEY,
              session_id     TEXT NOT NULL REFERENCES sessions(id),
              turn_id        TEXT NOT NULL,
              git_ref        TEXT NOT NULL,
              files_changed  INTEGER NOT NULL DEFAULT 0,
              created_at     TEXT NOT NULL,
              rolled_back_at TEXT
            )
            """,
            "CREATE INDEX idx_checkpoints_session ON checkpoints(session_id, created_at DESC)",
        ),
    ),
    Migration(
        version=4,
        name="成本账本（F-37）",
        statements=(
            """
            CREATE TABLE cost_ledger (
              id             INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id     TEXT NOT NULL REFERENCES sessions(id),
              turn_id        TEXT NOT NULL,
              step           INTEGER NOT NULL,
              model          TEXT NOT NULL,
              input_tokens   INTEGER NOT NULL DEFAULT 0,
              cached_tokens  INTEGER NOT NULL DEFAULT 0,
              output_tokens  INTEGER NOT NULL DEFAULT 0,
              cost_usd       REAL NOT NULL DEFAULT 0,
              ts             TEXT NOT NULL
            )
            """,
            "CREATE INDEX idx_cost_session ON cost_ledger(session_id, ts)",
        ),
    ),
    Migration(
        version=5,
        name="trace span（F-38）",
        statements=(
            """
            CREATE TABLE spans (
              span_id      TEXT PRIMARY KEY,
              session_id   TEXT NOT NULL REFERENCES sessions(id),
              turn_id      TEXT NOT NULL,
              parent_id    TEXT,
              name         TEXT NOT NULL,
              start        TEXT NOT NULL,
              duration_ms  INTEGER NOT NULL DEFAULT 0,
              attrs        TEXT NOT NULL CHECK (json_valid(attrs))
            )
            """,
            "CREATE INDEX idx_spans_session ON spans(session_id, turn_id, start)",
        ),
    ),
)

LATEST_VERSION = MIGRATIONS[-1].version


def check_definitions(migrations: tuple[Migration, ...] | None = None) -> None:
    """版本号必须从 1 开始、严格递增；否则应用顺序不确定，回放结果不可预期。"""
    items = MIGRATIONS if migrations is None else migrations
    expected = 1
    for migration in items:
        if migration.version != expected:
            raise MigrationError(
                f"迁移版本号必须从 1 开始连续递增：期望 {expected}，实际 {migration.version}"
            )
        expected += 1


def pending(
    applied: set[int], migrations: tuple[Migration, ...] | None = None
) -> list[Migration]:
    """尚未应用的迁移，按版本升序。"""
    items = MIGRATIONS if migrations is None else migrations
    return [item for item in items if item.version not in applied]


def unknown_versions(
    applied: set[int], migrations: tuple[Migration, ...] | None = None
) -> list[int]:
    """库里记着本代码不认识的迁移版本：库比代码新，必须拒绝启动而不是瞎读。"""
    items = MIGRATIONS if migrations is None else migrations
    known = {item.version for item in items}
    return sorted(applied - known)
