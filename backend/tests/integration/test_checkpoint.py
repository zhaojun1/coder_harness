"""F-24 / F-23 / F-25：检查点、逐轮 Diff、审阅接受/拒绝与回滚。"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.base import ProviderResponse, ToolCall
from app.provider.fake import ScriptedProvider
from app.sandbox import ExecResult
from app.server.app import create_app
from app.store.audit import SqliteAuditStore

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
    def __init__(self, world: FakeWorld) -> None:
        self._world = world

    def world(self, session_id: str, host_workdir: str) -> FakeWorld:
        return self._world


def _git(workspace: Path, *args: str) -> str:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(workspace),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _make_repo(tmp_path: Path) -> Path:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _git(workspace, "init", "-q")
    (workspace / "tracked.txt").write_text("line1\nline2\n", encoding="utf-8")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "init")
    return workspace


def _call(name: str, args: dict, call_id: str = "c1") -> ProviderResponse:
    return ProviderResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name=name, args=args),),
        model="fake",
        finish_reason="tool_use",
    )


def _final(text: str = "完成") -> ProviderResponse:
    return ProviderResponse(content=text, model="fake")


def _client(tmp_path: Path, provider: ScriptedProvider):
    config = load_config(
        environ={
            "WCA_WORKSPACE_ALLOWED_ROOTS": '["' + str(tmp_path) + '"]',
            "WCA_LOG_DIR": str(tmp_path / "logs"),
            "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
            "WCA_STORE_AUDIT_DB": str(tmp_path / "audit.db"),
        },
        secret_file=None,
    )
    app = create_app(
        config,
        provider=provider,
        audit_store=SqliteAuditStore(tmp_path / "audit.db"),
    )
    app.state.engine._sandbox = FakeSandbox(FakeWorld())
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return client, app


async def _drain(app) -> None:
    while app.state.turn_tasks:
        await asyncio.gather(*list(app.state.turn_tasks))


async def _run_turn(client, app, session_id: str, content: str) -> str:
    response = await client.post(
        f"/api/sessions/{session_id}/messages", json={"content": content}
    )
    assert response.status_code == 202
    await _drain(app)
    return response.json()["turn_id"]


async def _events(client, session_id: str) -> list[dict]:
    return (await client.get(f"/api/sessions/{session_id}/events")).json()["items"]


async def test_write_turn_creates_checkpoint_diff_and_review(tmp_path):
    workspace = _make_repo(tmp_path)
    provider = ScriptedProvider(
        [
            _call("write_file", {"path": "new.txt", "content": "hello\n"}),
            _final("已写入"),
            ProviderResponse(
                content="",
                tool_calls=(
                    ToolCall(
                        id="r1", name="read_file", args={"path": "tracked.txt"}
                    ),
                    ToolCall(
                        id="e1",
                        name="edit_file",
                        args={
                            "path": "tracked.txt",
                            "old_string": "line2",
                            "new_string": "line2-changed",
                        },
                    ),
                ),
                model="fake",
                finish_reason="tool_use",
            ),
            _final("已修改"),
            _final("后续轮次"),
        ]
    )
    client, app = _client(tmp_path, provider)
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]

        turn1 = await _run_turn(client, app, session_id, "新建文件")
        assert (workspace / "new.txt").read_text(encoding="utf-8") == "hello\n"
        events = await _events(client, session_id)
        created = [e for e in events if e["type"] == "checkpoint/created"]
        assert len(created) == 1
        assert created[0]["payload"]["turn_id"] == turn1
        assert created[0]["payload"]["files_changed"] == 1
        # 检查点事件在 turn/finished 之前
        types = [e["type"] for e in events]
        assert types.index("checkpoint/created") < types.index("turn/finished")

        # 检查点是独立 ref，不改 HEAD 指向
        cp_ref = created[0]["payload"]["git_ref"]
        assert cp_ref.startswith(f"refs/wca/checkpoints/{session_id}/")
        assert _git(workspace, "rev-parse", "--verify", cp_ref).strip()

        diff = (await client.get(f"/api/sessions/{session_id}/diff?turn_id={turn1}")).json()
        assert diff["checkpoint_id"] == created[0]["payload"]["checkpoint_id"]
        assert [f["path"] for f in diff["files"]] == ["new.txt"]
        assert diff["files"][0]["change"] == "added"
        assert diff["files"][0]["additions"] == 1

        accepted = await client.post(
            f"/api/sessions/{session_id}/turns/{turn1}/review",
            json={"decision": "accept"},
        )
        assert accepted.status_code == 200
        assert accepted.json()["reviewed"] == "accepted"
        types = [e["type"] for e in await _events(client, session_id)]
        assert "review/decided" in types

        turn2 = await _run_turn(client, app, session_id, "改 tracked")
        assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "line1\nline2-changed\n"
        diff2 = (await client.get(f"/api/sessions/{session_id}/diff?turn_id={turn2}")).json()
        assert [f["path"] for f in diff2["files"]] == ["tracked.txt"]
        assert diff2["files"][0]["change"] == "modified"
        assert (diff2["files"][0]["additions"], diff2["files"][0]["deletions"]) == (1, 1)

        checkpoints = (
            await client.get(f"/api/sessions/{session_id}/checkpoints")
        ).json()["items"]
        assert len(checkpoints) == 2
        cp1 = next(c for c in checkpoints if c["turn_id"] == turn1)

        # 手动回滚到第 1 个检查点：turn1 的改动保留，turn2 的改动撤销
        rolled = await client.post(
            f"/api/sessions/{session_id}/checkpoints/{cp1['checkpoint_id']}/rollback"
        )
        assert rolled.status_code == 200
        assert rolled.json() == {
            "checkpoint_id": cp1["checkpoint_id"],
            "restored_files": 1,
        }
        assert (workspace / "new.txt").read_text(encoding="utf-8") == "hello\n"
        assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "line1\nline2\n"
        events = await _events(client, session_id)
        back = [e for e in events if e["type"] == "checkpoint/rolled_back"]
        assert back[-1]["payload"]["trigger"] == "manual"
        assert back[-1]["payload"]["restored_files"] == 1

        # 再次拒绝第 2 轮：目标树已是当前树，不报错且记事件
        rejected = await client.post(
            f"/api/sessions/{session_id}/turns/{turn2}/review",
            json={"decision": "reject"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["rolled_back"] is True
        events = await _events(client, session_id)
        assert any(
            e["type"] == "checkpoint/rolled_back"
            and e["payload"]["trigger"] == "review_reject"
            for e in events
        )
        assert any(
            e["type"] == "review/decided" and e["payload"]["decision"] == "reject"
            for e in events
        )
        audit_items = (await client.get(f"/api/sessions/{session_id}/audit")).json()["items"]
        assert any(
            item["category"] == "rollback" and item["action"] == "rollback"
            for item in audit_items
        )


async def test_reject_review_rolls_back_turn_changes(tmp_path):
    workspace = _make_repo(tmp_path)
    provider = ScriptedProvider(
        [
            _call("write_file", {"path": "new.txt", "content": "story\n"}),
            _final("写好了"),
        ]
    )
    client, app = _client(tmp_path, provider)
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        turn_id = await _run_turn(client, app, session_id, "写文件")
        assert (workspace / "new.txt").exists()

        rejected = await client.post(
            f"/api/sessions/{session_id}/turns/{turn_id}/review",
            json={"decision": "reject"},
        )
        assert rejected.status_code == 200
        body = rejected.json()
        assert body["reviewed"] == "rejected"
        assert body["rolled_back"] is True
        assert body["restored_files"] == 1
        assert not (workspace / "new.txt").exists()
        events = await _events(client, session_id)
        back = next(e for e in events if e["type"] == "checkpoint/rolled_back")
        assert back["payload"]["trigger"] == "review_reject"
        assert "checkpoint/created" in [e["type"] for e in events]


async def test_rollback_conflict_when_workspace_has_user_changes(tmp_path):
    workspace = _make_repo(tmp_path)
    provider = ScriptedProvider(
        [
            _call("write_file", {"path": "new.txt", "content": "story\n"}),
            _final("写好了"),
        ]
    )
    client, app = _client(tmp_path, provider)
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        turn_id = await _run_turn(client, app, session_id, "写文件")
        (workspace / "tracked.txt").write_text("manual edit\n", encoding="utf-8")

        rejected = await client.post(
            f"/api/sessions/{session_id}/turns/{turn_id}/review",
            json={"decision": "reject"},
        )
        assert rejected.status_code == 409
        assert rejected.json()["error"]["code"] == "CHECKPOINT_CONFLICT"
        assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "manual edit\n"
        assert (workspace / "new.txt").exists()

        checkpoints = (
            await client.get(f"/api/sessions/{session_id}/checkpoints")
        ).json()["items"]
        rollback = await client.post(
            f"/api/sessions/{session_id}/checkpoints/{checkpoints[0]['checkpoint_id']}/rollback"
        )
        assert rollback.status_code == 409
        assert rollback.json()["error"]["code"] == "CHECKPOINT_CONFLICT"


async def test_review_and_rollback_validation(tmp_path):
    workspace = _make_repo(tmp_path)
    provider = ScriptedProvider(
        [
            _call("write_file", {"path": "new.txt", "content": "story\n"}),
            _final("写好了"),
        ]
    )
    client, app = _client(tmp_path, provider)
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        invalid = await client.post(
            f"/api/sessions/{session_id}/turns/whatever/review",
            json={"decision": "maybe"},
        )
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"

        missing = await client.post(
            f"/api/sessions/{session_id}/turns/not-a-turn/review",
            json={"decision": "accept"},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "NOT_FOUND"

        not_found = await client.post(
            f"/api/sessions/{session_id}/checkpoints/nope/rollback"
        )
        assert not_found.status_code == 404
        assert not_found.json()["error"]["code"] == "NOT_FOUND"

        turn_id = await _run_turn(client, app, session_id, "写文件")
        checkpoints = (
            await client.get(f"/api/sessions/{session_id}/checkpoints")
        ).json()["items"]
        session = app.state.store.get(session_id)
        assert session is not None
        session.active_turn_id = "t-running"
        try:
            busy_reject = await client.post(
                f"/api/sessions/{session_id}/turns/{turn_id}/review",
                json={"decision": "reject"},
            )
            assert busy_reject.status_code == 409
            assert busy_reject.json()["error"]["code"] == "TURN_IN_PROGRESS"
            busy_rollback = await client.post(
                f"/api/sessions/{session_id}/checkpoints/{checkpoints[0]['checkpoint_id']}/rollback"
            )
            assert busy_rollback.status_code == 409
            assert busy_rollback.json()["error"]["code"] == "TURN_IN_PROGRESS"
        finally:
            session.active_turn_id = None


async def test_non_git_workspace_degrades_gracefully(tmp_path):
    workspace = tmp_path / "plain"
    workspace.mkdir()
    provider = ScriptedProvider(
        [
            _call("write_file", {"path": "new.txt", "content": "story\n"}),
            _final("写好了"),
        ]
    )
    client, app = _client(tmp_path, provider)
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        turn_id = await _run_turn(client, app, session_id, "写文件")
        assert (workspace / "new.txt").exists()
        events = await _events(client, session_id)
        assert "checkpoint/created" not in [e["type"] for e in events]
        assert events[-1]["type"] == "turn/finished"
        diff = (await client.get(f"/api/sessions/{session_id}/diff?turn_id={turn_id}")).json()
        assert diff == {"turn_id": turn_id, "files": [], "checkpoint_id": None}
        checkpoints = (
            await client.get(f"/api/sessions/{session_id}/checkpoints")
        ).json()["items"]
        assert checkpoints == []


async def test_diff_without_turn_id_uses_latest_checkpoint(tmp_path):
    workspace = _make_repo(tmp_path)
    provider = ScriptedProvider(
        [
            _call("write_file", {"path": "a.txt", "content": "a\n"}),
            _final("a"),
            _call("write_file", {"path": "b.txt", "content": "b\n"}, call_id="c2"),
            _final("b"),
        ]
    )
    client, app = _client(tmp_path, provider)
    async with client:
        session_id = (
            await client.post("/api/sessions", json={"workdir": str(workspace)})
        ).json()["id"]
        turn1 = await _run_turn(client, app, session_id, "写 a")
        await _run_turn(client, app, session_id, "写 b")
        checkpoints = (
            await client.get(f"/api/sessions/{session_id}/checkpoints")
        ).json()["items"]
        latest = checkpoints[0]
        diff = (await client.get(f"/api/sessions/{session_id}/diff")).json()
        assert diff["checkpoint_id"] == latest["checkpoint_id"]
        assert latest["turn_id"] != turn1
        assert [f["path"] for f in diff["files"]] == ["b.txt"]
