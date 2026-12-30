"""F-42 只读文件树与文件查看：路径沙箱、保护名单、行范围与错误码。"""

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import load_config
from app.provider.fake import ScriptedProvider
from app.server.app import create_app

pytestmark = pytest.mark.integration


@pytest.fixture()
def workspace(tmp_path):
    path = tmp_path / "ws"
    path.mkdir()
    (path / "src").mkdir()
    (path / "src" / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (path / ".git").mkdir()
    (path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (path / "bin.dat").write_bytes(b"\x00\x01\x02")
    outside = tmp_path / "secret.txt"
    outside.write_text("outside-secret\n", encoding="utf-8")
    (path / "escape.txt").symlink_to(outside)
    return path


@pytest.fixture()
def make_client(tmp_path):
    def factory():
        config = load_config(
            environ={
                "WCA_WORKSPACE_ALLOWED_ROOTS": json.dumps([str(tmp_path)]),
                "WCA_LOG_DIR": str(tmp_path / "logs"),
                "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
                "WCA_TOOLS_READ_DEFAULT_LINES": "2",
            },
            secret_file=None,
        )
        app = create_app(config, provider=ScriptedProvider([]))
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        return client

    return factory


async def _session(client, workspace) -> str:
    response = await client.post("/api/sessions", json={"workdir": str(workspace)})
    assert response.status_code == 201
    return response.json()["id"]


async def test_tree_lists_entries_marks_protected_and_hides_escaping_symlink(
    make_client, workspace
):
    client = make_client()
    async with client:
        session_id = await _session(client, workspace)
        response = await client.get(
            "/api/files/tree", params={"session_id": session_id}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["path"] == ""
        names = [item["name"] for item in body["entries"]]
        # 目录优先、名称排序；越界软链不出现
        assert names == [".git", "src", ".env", "bin.dat"]
        by_name = {item["name"]: item for item in body["entries"]}
        assert by_name[".env"] == {
            "name": ".env",
            "path": ".env",
            "type": "file",
            "protected": True,
        }
        assert by_name["src"]["type"] == "dir"
        assert by_name["src"]["children"][0]["path"] == "src/app.py"
        assert "escape.txt" not in by_name

        shallow = await client.get(
            "/api/files/tree",
            params={"session_id": session_id, "path": "src", "depth": 1},
        )
        assert shallow.status_code == 200
        assert shallow.json()["path"] == "src"
        assert "children" not in shallow.json()["entries"][0]


async def test_tree_and_content_reject_escape_and_protected(make_client, workspace):
    client = make_client()
    async with client:
        session_id = await _session(client, workspace)

        escaped = await client.get(
            "/api/files/tree",
            params={"session_id": session_id, "path": "../../etc"},
        )
        assert escaped.status_code == 403
        assert escaped.json()["error"]["code"] == "PATH_OUTSIDE_WORKDIR"

        protected = await client.get(
            "/api/files/tree", params={"session_id": session_id, "path": ".env"}
        )
        assert protected.status_code == 403
        assert protected.json()["error"]["code"] == "PATH_PROTECTED"

        content_protected = await client.get(
            "/api/files/content", params={"session_id": session_id, "path": ".env"}
        )
        assert content_protected.status_code == 403
        assert content_protected.json()["error"]["code"] == "PATH_PROTECTED"

        content_escape = await client.get(
            "/api/files/content",
            params={"session_id": session_id, "path": "escape.txt"},
        )
        assert content_escape.status_code == 403
        assert content_escape.json()["error"]["code"] == "PATH_OUTSIDE_WORKDIR"

        unknown = await client.get(
            "/api/files/tree", params={"session_id": "不存在"}
        )
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "NOT_FOUND"


async def test_content_returns_line_range_and_marks_truncated(make_client, workspace):
    client = make_client()
    async with client:
        session_id = await _session(client, workspace)

        ranged = await client.get(
            "/api/files/content",
            params={
                "session_id": session_id,
                "path": "src/app.py",
                "start_line": 2,
                "end_line": 3,
            },
        )
        assert ranged.status_code == 200
        assert ranged.json() == {
            "path": "src/app.py",
            "content": "line2\nline3",
            "start_line": 2,
            "end_line": 3,
            "total_lines": 3,
            "truncated": False,
        }

        # 默认只返回 read_default_lines=2 行，并标记截断
        default_range = await client.get(
            "/api/files/content",
            params={"session_id": session_id, "path": "src/app.py"},
        )
        assert default_range.status_code == 200
        assert default_range.json() == {
            "path": "src/app.py",
            "content": "line1\nline2",
            "start_line": 1,
            "end_line": 2,
            "total_lines": 3,
            "truncated": True,
        }

        assert (
            await client.get(
                "/api/files/content",
                params={"session_id": session_id, "path": "bin.dat"},
            )
        ).json()["error"]["code"] == "BINARY_FILE"

        directory = await client.get(
            "/api/files/content",
            params={"session_id": session_id, "path": "src"},
        )
        assert directory.status_code == 400
        assert directory.json()["error"]["code"] == "NOT_A_FILE"

        missing = await client.get(
            "/api/files/content",
            params={"session_id": session_id, "path": "nope.txt"},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "NOT_FOUND"

        bad_range = await client.get(
            "/api/files/content",
            params={
                "session_id": session_id,
                "path": "src/app.py",
                "start_line": 9,
            },
        )
        assert bad_range.status_code == 400
        assert bad_range.json()["error"]["code"] == "VALIDATION_ERROR"
