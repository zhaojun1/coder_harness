"""F-19 / F-20 / F-21：脱敏不出现在上下文与事件、外发/拦截/密钥审计、审计只读与 append-only。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult
from app.server.app import create_app
from app.store.audit import SqliteAuditStore
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class FakeWorld:
    def mode(self) -> str:
        return "host"

    async def run(self, cmd, *, cwd, timeout, env=None, net="deny") -> ExecResult:
        return ExecResult(exit_code=0, stdout="", stderr="", duration_ms=1, truncated=False)

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class FakeSandbox:
    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return FakeWorld()


async def test_secrets_are_redacted_from_context_and_events(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    raw_key = "sk-abcdefghijklmnopqrstuvwxyz012345"
    raw_id = "11010519491231002X"
    (workspace / "data.txt").write_text(
        f"key={raw_key}\nid={raw_id}\npassword=hunter2\n", encoding="utf-8"
    )
    seen: list[dict] = []

    def second(messages):
        seen.extend(messages)
        return ProviderResponse(content="看过了", model="fake")

    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="read_file", args={"path": "data.txt"}),
                ),
                model="fake",
                finish_reason="tool_use",
            ),
            second,
        ]
    )
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    audit = SqliteAuditStore(tmp_path / "audit.db")
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=FakeSandbox(),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
        audit=audit,
    )
    turn_id, _ = engine.begin_turn(session.id, "读 data.txt")
    await engine.run_turn(session.id, turn_id)

    tool_message = next(item for item in seen if item["role"] == "tool")
    assert raw_key not in tool_message["content"]
    assert raw_id not in tool_message["content"]
    assert "hunter2" not in tool_message["content"]
    assert "[REDACTED:api_key]" in tool_message["content"]
    # 事件与工具输出全文里也不留原始敏感信息
    assert raw_key not in json.dumps(
        [event.payload for event in session.events], ensure_ascii=False
    )
    assert raw_key not in session.tool_outputs["c1"]

    outbound = audit.list(session_id=session.id, category="outbound")
    assert len(outbound) == 2
    # 第二次外发带上了上一轮工具输出里被过滤的条数
    assert outbound[0].detail["redacted_count"] >= 3
    assert outbound[0].detail["model"] == "fake"
    assert outbound[1].detail["redacted_count"] == 0
    assert raw_key not in json.dumps([item.to_dict() for item in outbound])
    audit.close()


def test_secret_read_audit_records_key_name_only(tmp_path):
    audit = SqliteAuditStore(tmp_path / "audit.db")
    config = load_config(
        environ={
            "WCA_PROVIDER_BASE_URL": "http://model.test/v1",
            "WCA_PROVIDER_MODEL": "m",
            "WCA_PROVIDER_API_KEY": "sk-very-secret-value-1234567890",
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            "WCA_STORE_AUDIT_DB": str(tmp_path / "audit.db"),
            "WCA_LOG_DIR": str(tmp_path / "logs"),
        },
        secret_file=None,
    )
    create_app(config, audit_store=audit)
    entries = audit.list(category="secret")
    assert [item.target for item in entries] == ["provider.api_key"]
    assert "sk-very-secret" not in json.dumps([item.to_dict() for item in entries])
    audit.close()


async def test_audit_api_and_append_only_table(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hi", encoding="utf-8")
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        id="c1", name="read_file", args={"path": "../../etc/passwd"}
                    ),
                ),
                model="fake",
                finish_reason="tool_use",
            ),
            ProviderResponse(content="被拦了", model="fake"),
        ]
    )
    config = load_config(
        environ={
            "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
            "WCA_LOG_DIR": str(tmp_path / "logs"),
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            "WCA_STORE_AUDIT_DB": str(tmp_path / "audit.db"),
        },
        secret_file=None,
    )
    app = create_app(config, provider=provider)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        await client.post(
            f"/api/sessions/{session_id}/messages", json={"content": "读越界文件"}
        )
        while app.state.turn_tasks:
            import asyncio

            await asyncio.gather(*list(app.state.turn_tasks))

        blocks = (
            await client.get(
                f"/api/sessions/{session_id}/audit?category=block"
            )
        ).json()["items"]
        assert blocks and blocks[0]["category"] == "block"
        assert blocks[0]["action"] == "tool_blocked"
        assert blocks[0]["decision"] == "deny"

        outbound = (
            await client.get(
                f"/api/sessions/{session_id}/audit?category=outbound"
            )
        ).json()["items"]
        assert len(outbound) == 2
        assert outbound[0]["detail"]["redacted_count"] == 0

        # from/to 过滤（未来时间应过滤掉全部）
        future = (
            await client.get(
                f"/api/sessions/{session_id}/audit?from=2999-01-01T00:00:00.000+00:00"
            )
        ).json()["items"]
        assert future == []

    # 审计表 append-only：触发器拒绝 UPDATE / DELETE
    conn = sqlite3.connect(str(tmp_path / "audit.db"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit_events SET decision = 'allow'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit_events")
    conn.close()
