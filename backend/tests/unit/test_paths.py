"""F-14 / F-15：路径沙箱与只读保护名单。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.safety import (
    PATH_NOT_ALLOWED,
    PATH_NOT_FOUND,
    PATH_OUTSIDE_WORKDIR,
    PATH_PROTECTED,
    PathDenied,
    check_path,
    check_workdir_allowed,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def workdir(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("print(1)\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=1\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.js").write_text("x\n", encoding="utf-8")
    return root


def test_path_inside_workdir_allowed(workdir):
    resolved = check_path(workdir, "src/a.py", access="read")
    assert resolved == Path(os.path.realpath(workdir / "src" / "a.py"))


def test_relative_escape_denied(workdir):
    with pytest.raises(PathDenied) as exc:
        check_path(workdir, "../../etc/passwd", access="read")
    assert exc.value.code == PATH_OUTSIDE_WORKDIR


def test_absolute_outside_denied(workdir):
    with pytest.raises(PathDenied) as exc:
        check_path(workdir, "/etc/passwd", access="read")
    assert exc.value.code == PATH_OUTSIDE_WORKDIR


def test_symlink_escape_denied(workdir, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (workdir / "link.txt").symlink_to(outside)

    with pytest.raises(PathDenied) as exc:
        check_path(workdir, "link.txt", access="read")
    assert exc.value.code == PATH_OUTSIDE_WORKDIR


def test_new_file_in_workdir_allowed(workdir):
    resolved = check_path(workdir, "src/new.py", access="write")
    assert resolved.name == "new.py"


def test_missing_parent_denied(workdir):
    with pytest.raises(PathDenied) as exc:
        check_path(workdir, "nope/deeper/x.py", access="write")
    assert exc.value.code == PATH_NOT_FOUND


def test_git_read_allowed_write_denied(workdir):
    check_path(workdir, ".git/config", access="read")
    with pytest.raises(PathDenied) as exc:
        check_path(workdir, ".git/config", access="write")
    assert exc.value.code == PATH_PROTECTED


def test_secret_file_read_denied(workdir):
    with pytest.raises(PathDenied) as exc:
        check_path(workdir, ".env", access="read")
    assert exc.value.code == PATH_PROTECTED


def test_nested_secret_file_denied(workdir):
    (workdir / "src" / "id_rsa_demo").write_text("k\n", encoding="utf-8")
    with pytest.raises(PathDenied) as exc:
        check_path(workdir, "src/id_rsa_demo", access="read")
    assert exc.value.code == PATH_PROTECTED


def test_dependency_dir_read_allowed_write_denied(workdir):
    check_path(workdir, "node_modules/x.js", access="read")
    with pytest.raises(PathDenied) as exc:
        check_path(workdir, "node_modules/x.js", access="write")
    assert exc.value.code == PATH_PROTECTED


def test_deny_wins_over_allow(workdir):
    with pytest.raises(PathDenied) as exc:
        check_path(
            workdir, ".git/config", access="read", extra_protect_globs=[".git/**"]
        )
    assert exc.value.code == PATH_PROTECTED


def test_large_file_denied(workdir):
    (workdir / "big.bin").write_bytes(b"0" * 2048)
    with pytest.raises(PathDenied) as exc:
        check_path(workdir, "big.bin", access="read", max_file_bytes=1024)
    assert exc.value.code == PATH_PROTECTED


def test_workdir_allowed_roots(workdir, tmp_path):
    assert check_workdir_allowed(workdir, [str(tmp_path)]) == Path(
        os.path.realpath(workdir)
    )
    with pytest.raises(PathDenied) as exc:
        check_workdir_allowed(workdir, ["/nonexistent-root"])
    assert exc.value.code == PATH_NOT_ALLOWED
