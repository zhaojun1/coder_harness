"""M0-SEC H3 回归：safe_file_io 逐段 O_NOFOLLOW，防 check→open 软链替换。

修复前：world.read/write 直接 Path.read_bytes/write_bytes，check_path（realpath）
与 open 之间若中间目录被换成软链，写操作跟随软链逃逸 workdir。
"""

from __future__ import annotations

import os

import pytest

from app.safety import PathDenied, safe_file_io

pytestmark = pytest.mark.unit


def test_normal_read_write(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    safe_file_io(root, root / "a.txt", write=True, data=b"hello")
    assert safe_file_io(root, root / "a.txt", write=False) == b"hello"


def test_write_through_symlink_leaf_is_denied(tmp_path):
    """末段是软链时拒绝写入，不跟随它写到工作区外。"""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("原值", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)

    with pytest.raises(PathDenied):
        safe_file_io(root, root / "link.txt", write=True, data=b"overwrite")
    assert outside.read_text(encoding="utf-8") == "原值"


def test_symlink_pointing_inside_root_is_denied(tmp_path):
    """软链指向 workdir 内部也要拒绝：不能靠 realpath 展开后跟随到敏感文件。"""
    root = tmp_path / "root"
    root.mkdir()
    secret = root / "secret.txt"
    secret.write_text("机密", encoding="utf-8")
    (root / "link.txt").symlink_to(secret)

    # 读：若实现跟随软链会读到"机密"；正确实现必须拒绝
    with pytest.raises(PathDenied):
        safe_file_io(root, root / "link.txt", write=False)
    # 写：若跟随会覆盖 secret.txt；正确实现必须拒绝
    with pytest.raises(PathDenied):
        safe_file_io(root, root / "link.txt", write=True, data=b"hack")
    assert secret.read_text(encoding="utf-8") == "机密"


def test_write_through_symlink_intermediate_dir_is_denied(tmp_path):
    """中间目录被换成软链时拒绝写入（TOCTOU 的核心场景）。"""
    root = tmp_path / "root"
    root.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    victim = outside_dir / "victim.txt"
    victim.write_text("原值", encoding="utf-8")
    # sub 曾经是真目录，check 之后被换成指向工作区外的软链
    (root / "sub").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(PathDenied):
        safe_file_io(root, root / "sub" / "victim.txt", write=True, data=b"escape")
    assert victim.read_text(encoding="utf-8") == "原值"


def test_absolute_path_outside_root_is_denied(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(PathDenied):
        safe_file_io(root, outside, write=False)


def test_missing_file_keeps_not_found(tmp_path):
    """保留 FileNotFoundError 语义，文件工具才能提示"文件不存在"。"""
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(FileNotFoundError):
        safe_file_io(root, root / "nope.txt", write=False)
