"""F-57 / F-22：文件工具的正常路径、越界、先读后改。"""

from __future__ import annotations

import pytest

from app.tools import EditFileTool, ReadFileTool, WriteFileTool

pytestmark = pytest.mark.unit


def _seed(ctx, relative: str, text: str) -> str:
    path = ctx.host_root() / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


async def _read(ctx, path: str) -> None:
    result = await ReadFileTool().execute(ctx, {"path": path})
    assert result.ok is True


async def test_read_returns_numbered_lines(tool_ctx):
    _seed(tool_ctx, "a.py", "print(1)\nprint(2)\n")
    result = await ReadFileTool().execute(tool_ctx, {"path": "a.py"})
    assert result.ok is True
    assert "   1 | print(1)" in result.text
    assert result.meta["total_lines"] == 2
    assert result.meta["returned_range"] == [1, 2]


async def test_read_respects_range_and_reports_how_to_continue(tool_ctx):
    _seed(tool_ctx, "a.py", "\n".join(f"line{i}" for i in range(1, 11)))
    result = await ReadFileTool().execute(
        tool_ctx, {"path": "a.py", "start_line": 3, "end_line": 5}
    )
    assert result.ok is True
    assert result.meta["returned_range"] == [3, 5]
    assert result.truncated is True
    assert "start_line=6" in result.text


async def test_read_start_beyond_file_is_rejected(tool_ctx):
    _seed(tool_ctx, "a.py", "only\n")
    result = await ReadFileTool().execute(tool_ctx, {"path": "a.py", "start_line": 99})
    assert result.ok is False


async def test_read_outside_workdir_denied(tool_ctx):
    result = await ReadFileTool().execute(tool_ctx, {"path": "../../etc/passwd"})
    assert result.ok is False
    assert result.meta["code"] == "PATH_OUTSIDE_WORKDIR"


async def test_read_protected_file_denied(tool_ctx):
    _seed(tool_ctx, ".env", "TOKEN=1\n")
    result = await ReadFileTool().execute(tool_ctx, {"path": ".env"})
    assert result.ok is False
    assert result.meta["code"] == "PATH_PROTECTED"


async def test_read_binary_denied(tool_ctx):
    path = tool_ctx.host_root() / "a.bin"
    path.write_bytes(b"x\x00y")
    result = await ReadFileTool().execute(tool_ctx, {"path": "a.bin"})
    assert result.ok is False
    assert "二进制" in result.text


async def test_read_truncates_long_output(tool_ctx):
    _seed(tool_ctx, "a.py", "\n".join("x" * 50 for _ in range(200)))
    tool_ctx.max_output_bytes = 200
    result = await ReadFileTool().execute(tool_ctx, {"path": "a.py"})
    assert result.ok is True
    assert result.truncated is True
    assert "bytes omitted" in result.text


async def test_write_new_file_allowed_without_read(tool_ctx):
    result = await WriteFileTool().execute(
        tool_ctx, {"path": "new.py", "content": "print(1)\n"}
    )
    assert result.ok is True
    assert result.meta["bytes_written"] == 9
    assert (tool_ctx.host_root() / "new.py").read_text(encoding="utf-8") == "print(1)\n"


async def test_write_existing_without_read_rejected(tool_ctx):
    _seed(tool_ctx, "a.py", "old\n")
    result = await WriteFileTool().execute(
        tool_ctx, {"path": "a.py", "content": "new\n"}
    )
    assert result.ok is False
    assert "先 read_file" in result.text


async def test_write_existing_after_read_allowed(tool_ctx):
    _seed(tool_ctx, "a.py", "old\n")
    await _read(tool_ctx, "a.py")
    result = await WriteFileTool().execute(
        tool_ctx, {"path": "a.py", "content": "new\n"}
    )
    assert result.ok is True
    assert (tool_ctx.host_root() / "a.py").read_text(encoding="utf-8") == "new\n"


async def test_write_outside_workdir_denied(tool_ctx):
    result = await WriteFileTool().execute(
        tool_ctx, {"path": "../escape.txt", "content": "x"}
    )
    assert result.ok is False
    assert result.meta["code"] == "PATH_OUTSIDE_WORKDIR"


async def test_edit_requires_read_first(tool_ctx):
    _seed(tool_ctx, "a.py", "alpha\n")
    result = await EditFileTool().execute(
        tool_ctx, {"path": "a.py", "old_string": "alpha", "new_string": "beta"}
    )
    assert result.ok is False
    assert "先 read_file" in result.text


async def test_edit_missing_fragment_rejected(tool_ctx):
    _seed(tool_ctx, "a.py", "alpha\n")
    await _read(tool_ctx, "a.py")
    result = await EditFileTool().execute(
        tool_ctx, {"path": "a.py", "old_string": "gamma", "new_string": "beta"}
    )
    assert result.ok is False
    assert "未找到" in result.text


async def test_edit_ambiguous_fragment_rejected(tool_ctx):
    _seed(tool_ctx, "a.py", "x\nx\n")
    await _read(tool_ctx, "a.py")
    result = await EditFileTool().execute(
        tool_ctx, {"path": "a.py", "old_string": "x", "new_string": "y"}
    )
    assert result.ok is False
    assert "出现 2 次" in result.text


async def test_edit_replace_all(tool_ctx):
    _seed(tool_ctx, "a.py", "x\nx\n")
    await _read(tool_ctx, "a.py")
    result = await EditFileTool().execute(
        tool_ctx,
        {"path": "a.py", "old_string": "x", "new_string": "y", "replace_all": True},
    )
    assert result.ok is True
    assert result.meta["replacements"] == 2
    assert (tool_ctx.host_root() / "a.py").read_text(encoding="utf-8") == "y\ny\n"


async def test_edit_single_replacement(tool_ctx):
    _seed(tool_ctx, "a.py", "alpha beta\n")
    await _read(tool_ctx, "a.py")
    result = await EditFileTool().execute(
        tool_ctx, {"path": "a.py", "old_string": "alpha", "new_string": "gamma"}
    )
    assert result.ok is True
    assert (tool_ctx.host_root() / "a.py").read_text(encoding="utf-8") == "gamma beta\n"
