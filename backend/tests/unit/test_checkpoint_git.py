"""M1-SEC：检查点对不可信工作区 git 配置与软链恢复的防护。"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.checkpoint import git as checkpoint_git
from app.checkpoint.git import GitError, restore_tree, snapshot_tree

pytestmark = pytest.mark.unit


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


def _make_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    _git(workspace, "init", "-q")
    for rel, content in files.items():
        path = workspace / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(workspace, "add", "-A")
    _git(workspace, "commit", "-q", "-m", "init")
    return workspace


def test_snapshot_tree_refuses_hostile_filter_config(tmp_path):
    workspace = _make_repo(tmp_path, {"tracked.txt": "x\n"})
    marker = tmp_path / "host-command-ran"
    config = workspace / ".git" / "config"
    with config.open("a", encoding="utf-8") as handle:
        handle.write(
            '\n[filter "evil"]\n'
            f"\tclean = sh -c 'touch {marker}'\n"
            "\tsmudge = cat\n"
        )
    (workspace / ".gitattributes").write_text("* filter=evil\n", encoding="utf-8")

    with pytest.raises(GitError):
        asyncio.run(snapshot_tree(workspace))
    assert not marker.exists()


def test_restore_tree_refuses_symlink_parent(tmp_path, monkeypatch):
    workspace = _make_repo(tmp_path, {"sub/a.txt": "old\n"})
    old_tree = asyncio.run(snapshot_tree(workspace))
    (workspace / "sub" / "a.txt").write_text("new\n", encoding="utf-8")
    new_tree = asyncio.run(snapshot_tree(workspace))

    outside = tmp_path / "outside"
    outside.mkdir()
    shutil.rmtree(workspace / "sub")
    os.symlink(outside, workspace / "sub")

    async def fake_snapshot(workdir):
        return old_tree

    monkeypatch.setattr(checkpoint_git, "snapshot_tree", fake_snapshot)
    with pytest.raises(GitError):
        asyncio.run(restore_tree(workspace, new_tree))
    assert not (outside / "a.txt").exists()
