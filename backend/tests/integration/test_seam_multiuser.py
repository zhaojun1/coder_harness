"""F-54 验收：加一个多用户实现只需实现 seam，不改引擎与工具层。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.engine.loop import Engine
from app.provider.base import ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.seam import (
    CREDENTIAL_PROVIDER_API_KEY,
    Principal,
    Quota,
    register_seam,
)
from app.server.app import create_app
from app.store.audit import AuditEvent, AuditStore
from app.store.base import Session
from app.store.memory import SessionStore
from app.tools import build_default_registry

pytestmark = pytest.mark.integration


class MultiUserIsolation:
    def __init__(self, roots_by_user: dict[str, list[str]]) -> None:
        self._roots = roots_by_user

    def resolve_principal(self, headers) -> Principal:
        user = headers.get("x-user") or ""
        return Principal(id=user or "anonymous", name=user or "anonymous")

    def allowed_roots(self, principal: Principal) -> list[str]:
        return self._roots.get(principal.id, [])

    def can_access(self, principal: Principal, session: Session) -> bool:
        real = os.path.realpath(session.workdir)
        for root in self._roots.get(principal.id, []):
            root_real = os.path.realpath(root)
            try:
                if os.path.commonpath([root_real, real]) == root_real:
                    return True
            except ValueError:
                continue
        return False


class MultiUserCredentials:
    def __init__(self) -> None:
        self.resolved: list[tuple[str, str | None]] = []

    def resolve(self, name: str, principal: Principal | None = None) -> str:
        user = principal.id if principal else None
        self.resolved.append((name, user))
        if name != CREDENTIAL_PROVIDER_API_KEY:
            return ""
        return f"vault:{user or 'default'}"


class MultiUserAuditExporter:
    def __init__(self, audit: AuditStore) -> None:
        self._audit = audit
        self.calls: list[tuple[str, str | None]] = []

    def export(
        self,
        principal: Principal,
        *,
        session_id: str | None = None,
        category: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
    ) -> list[AuditEvent]:
        self.calls.append((principal.id, session_id))
        items = self._audit.list(session_id=session_id, category=category)
        if from_ts is not None:
            items = [item for item in items if item.ts >= from_ts]
        if to_ts is not None:
            items = [item for item in items if item.ts <= to_ts]
        return items


class MultiUserQuota:
    def __init__(self, session_usd_by_root: dict[str, float]) -> None:
        self._by_root = session_usd_by_root

    def quota(self, session: Session) -> Quota:
        real = os.path.realpath(session.workdir)
        budget = 0.0
        for root, value in self._by_root.items():
            if real == os.path.realpath(root):
                budget = value
        return Quota(
            session_usd=budget,
            warn_ratio=0.5,
            max_steps_per_turn=1,
            max_tokens_per_turn=2048,
        )

    def max_sessions(self, principal: Principal) -> int | None:
        return 1 if principal.id == "bob" else None


class MultiUserSeam:
    def __init__(
        self,
        roots_by_user: dict[str, list[str]],
        budget_by_root: dict[str, float],
        audit: AuditStore,
    ) -> None:
        self.isolation = MultiUserIsolation(roots_by_user)
        self.credentials = MultiUserCredentials()
        self.audit_export = MultiUserAuditExporter(audit)
        self.quota = MultiUserQuota(budget_by_root)


async def test_multiuser_seam_replaces_isolation_credentials_export_and_quota(
    tmp_path,
):
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    ws_a.mkdir()
    ws_b.mkdir()
    seam_holder: dict[str, MultiUserSeam] = {}

    def builder(cfg, audit):
        seam = MultiUserSeam(
            roots_by_user={"alice": [str(ws_a)], "bob": [str(ws_b)]},
            budget_by_root={str(ws_a): 2.5, str(ws_b): 1.25},
            audit=audit,
        )
        seam_holder["seam"] = seam
        return seam

    register_seam("multi-user-test", builder)
    config = load_config(
        environ={
            "WCA_SEAM_KIND": "multi-user-test",
            "WCA_LOG_DIR": str(tmp_path / "logs"),
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            "WCA_STORE_AUDIT_DB": str(tmp_path / "audit.db"),
        },
        secret_file=None,
    )
    app = create_app(config, provider=ScriptedProvider())
    seam = seam_holder["seam"]
    assert seam.credentials.resolve("provider.api_key", Principal("alice")) == (
        "vault:alice"
    )

    alice = {"X-User": "alice"}
    bob = {"X-User": "bob"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 隔离：alice 只能在 ws-a 建会话，bob 只能在 ws-b
        response = await client.post(
            "/api/sessions", json={"workdir": str(ws_a)}, headers=alice
        )
        assert response.status_code == 201
        alice_session = response.json()["id"]
        response = await client.post(
            "/api/sessions", json={"workdir": str(ws_b)}, headers=alice
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "PATH_NOT_ALLOWED"

        response = await client.post(
            "/api/sessions", json={"workdir": str(ws_b)}, headers=bob
        )
        assert response.status_code == 201
        bob_session = response.json()["id"]
        # 配额：bob 的 max_sessions=1，再建会话被拒
        response = await client.post(
            "/api/sessions", json={"workdir": str(ws_b)}, headers=bob
        )
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "QUOTA_EXCEEDED"

        # 会话列表与详情按身份隔离，跨用户按 404 处理
        alice_list = (await client.get("/api/sessions", headers=alice)).json()
        bob_list = (await client.get("/api/sessions", headers=bob)).json()
        assert [item["id"] for item in alice_list["items"]] == [alice_session]
        assert [item["id"] for item in bob_list["items"]] == [bob_session]
        assert (
            await client.get(f"/api/sessions/{alice_session}", headers=bob)
        ).status_code == 404
        assert (
            await client.get(
                f"/api/sessions/{alice_session}/events", headers=bob
            )
        ).status_code == 404

        # 配额：/cost 的预算上限来自 seam 的 QuotaPolicy
        bob_cost = (
            await client.get(f"/api/sessions/{bob_session}/cost", headers=bob)
        ).json()
        alice_cost = (
            await client.get(f"/api/sessions/{alice_session}/cost", headers=alice)
        ).json()
        assert bob_cost["budget_usd"] == 1.25
        assert alice_cost["budget_usd"] == 2.5

        # 审计导出走 seam
        response = await client.get(
            f"/api/sessions/{alice_session}/audit", headers=alice
        )
        assert response.status_code == 200
        assert seam.audit_export.calls[-1] == ("alice", alice_session)
        assert (
            await client.get(f"/api/sessions/{alice_session}/audit", headers=bob)
        ).status_code == 404


class _Sandbox:
    def __init__(self, world) -> None:
        self._world = world

    def world(self, session_id: str, host_workdir: str):
        return self._world


class _World:
    def mode(self) -> str:
        return "host"

    async def read(self, path: str) -> bytes:
        return Path(path).read_bytes()

    async def write(self, path: str, data: bytes) -> None:
        Path(path).write_bytes(data)


class _FixedQuota:
    def quota(self, session: Session) -> Quota:
        return Quota(
            session_usd=5.0,
            warn_ratio=0.8,
            max_steps_per_turn=1,
            max_tokens_per_turn=4096,
        )

    def max_sessions(self, principal: Principal) -> int | None:
        return None


async def test_engine_takes_quota_from_seam(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("hi\n", encoding="utf-8")
    store = SessionStore()
    session = store.create(workdir=str(workspace))
    provider = ScriptedProvider(
        [
            ProviderResponse(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="read_file", args={"path": "a.txt"}),
                ),
                model="fake",
                finish_reason="tool_use",
            ),
            ProviderResponse(content="完成", model="fake"),
        ]
    )
    engine = Engine(
        store=store,
        registry=build_default_registry(),
        sandbox=_Sandbox(_World()),
        provider=provider,
        config=load_config(environ={}, secret_file=None),
        quota=_FixedQuota(),
    )
    turn_id, _ = engine.begin_turn(session.id, "干活")
    await engine.run_turn(session.id, turn_id)

    # 配置默认 50 步，seam 配额 1 步：引擎只请求一次模型并以 max_steps 收尾
    assert len(provider.calls) == 1
    finished = [
        event for event in session.events if event.type == "turn/finished"
    ][-1]
    assert finished.payload["steps"] == 1
    assert finished.payload["stop_reason"] == "max_steps"
