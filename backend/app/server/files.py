"""只读文件树与文件查看（F-42）。

路径全部经 `safety.check_path` 校验：越界（含软链逃逸）与保护名单读拒绝一律走同一条规则；
文件树里命中保护名单的节点只标记 `protected=true`、不返回内容，也不继续展开。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from app.safety.paths import PathDenied, check_path
from app.tools.base import truncate_text

# 树接口单层最多返回的条目数，防止依赖目录把响应撑爆
MAX_TREE_ENTRIES = 1000
# 查看接口单次最多返回的行数
MAX_CONTENT_LINES = 2000


class FileBrowseError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _rel_posix(workdir_real: Path, resolved: Path) -> str:
    if resolved == workdir_real:
        return "."
    return resolved.relative_to(workdir_real).as_posix()


def _join_rel(parent: str, name: str) -> str:
    return name if parent == "." else f"{parent}/{name}"


def _scan_entries(
    directory: Path,
    workdir_real: Path,
    rel_dir: str,
    *,
    depth: int,
    extra_protect_globs: tuple[str, ...],
) -> tuple[list[dict[str, Any]], bool]:
    try:
        raw = list(os.scandir(directory))
    except OSError as exc:
        raise FileBrowseError("READ_FAILED", f"无法读取目录：{exc}") from None
    entries: list[dict[str, Any]] = []
    truncated = False
    for entry in raw:
        if len(entries) >= MAX_TREE_ENTRIES:
            truncated = True
            break
        rel = _join_rel(rel_dir, entry.name)
        try:
            # 只做包含性 / 保护名单 / 软链解析；树不读内容，不设文件大小上限
            resolved = check_path(
                workdir_real,
                rel,
                access="read",
                max_file_bytes=1 << 62,
                extra_protect_globs=extra_protect_globs,
            )
        except PathDenied as exc:
            if exc.code == "PATH_PROTECTED":
                is_dir = entry.is_dir(follow_symlinks=False)
                entries.append(
                    {
                        "name": entry.name,
                        "path": rel,
                        "type": "dir" if is_dir else "file",
                        "protected": True,
                    }
                )
                continue
            # 越界软链 / 损坏软链不展示，避免把工作区外的路径带进界面
            continue
        is_dir = resolved.is_dir()
        node: dict[str, Any] = {
            "name": entry.name,
            "path": rel,
            "type": "dir" if is_dir else "file",
            "protected": False,
        }
        if is_dir and depth > 1:
            children, child_truncated = _scan_entries(
                resolved,
                workdir_real,
                rel,
                depth=depth - 1,
                extra_protect_globs=extra_protect_globs,
            )
            node["children"] = children
            if child_truncated:
                node["truncated"] = True
        entries.append(node)
    entries.sort(key=lambda item: (item["type"] != "dir", item["name"].lower()))
    return entries, truncated


def build_tree(
    workdir: str,
    path: str,
    *,
    depth: int,
    extra_protect_globs: tuple[str, ...] = (),
) -> dict[str, Any]:
    workdir_real = Path(os.path.realpath(workdir))
    resolved = check_path(
        workdir,
        path or ".",
        access="read",
        max_file_bytes=1 << 62,
        extra_protect_globs=extra_protect_globs,
    )
    if not resolved.exists():
        raise FileBrowseError("NOT_FOUND", f"路径不存在：{path}")
    if not resolved.is_dir():
        raise FileBrowseError("NOT_A_DIRECTORY", f"{path} 不是目录")
    rel = _rel_posix(workdir_real, resolved)
    entries, truncated = _scan_entries(
        resolved,
        workdir_real,
        rel,
        depth=depth,
        extra_protect_globs=extra_protect_globs,
    )
    result: dict[str, Any] = {
        "path": "" if rel == "." else rel,
        "entries": entries,
    }
    if truncated:
        result["truncated"] = True
    return result


def read_content(
    workdir: str,
    path: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    max_file_bytes: int,
    max_output_bytes: int,
    default_lines: int,
    extra_protect_globs: tuple[str, ...] = (),
) -> dict[str, Any]:
    if not path:
        raise FileBrowseError("VALIDATION_ERROR", "path 不能为空")
    workdir_real = Path(os.path.realpath(workdir))
    try:
        resolved = check_path(
            workdir,
            path,
            access="read",
            max_file_bytes=max_file_bytes,
            extra_protect_globs=extra_protect_globs,
        )
    except PathDenied as exc:
        if exc.code == "PATH_NOT_FOUND":
            raise FileBrowseError("NOT_FOUND", exc.message) from None
        raise
    if not resolved.exists():
        raise FileBrowseError("NOT_FOUND", f"文件不存在：{path}")
    if resolved.is_dir():
        raise FileBrowseError("NOT_A_FILE", f"{path} 是目录，不能按文件查看")
    rel = _rel_posix(workdir_real, resolved)
    data = resolved.read_bytes()
    if b"\x00" in data[:8192]:
        raise FileBrowseError("BINARY_FILE", f"{path} 是二进制文件，无法查看")

    lines = data.decode("utf-8", "replace").splitlines()
    total = len(lines)
    start = start_line or 1
    if total == 0:
        return {
            "path": rel,
            "content": "",
            "start_line": 1,
            "end_line": 0,
            "total_lines": 0,
            "truncated": False,
        }
    if start > total:
        raise FileBrowseError(
            "VALIDATION_ERROR", f"start_line={start} 超出文件总行数 {total}"
        )
    end = end_line if end_line is not None else min(total, start + default_lines - 1)
    if end < start:
        raise FileBrowseError(
            "VALIDATION_ERROR", f"end_line={end} 不能小于 start_line={start}"
        )
    end = min(end, total)
    truncated = False
    if end - start + 1 > MAX_CONTENT_LINES:
        end = start + MAX_CONTENT_LINES - 1
        truncated = True
    body = "\n".join(lines[start - 1 : end])
    if len(body.encode("utf-8")) > max_output_bytes:
        body, _ = truncate_text(body, max_output_bytes)
        truncated = True
    if end < total:
        truncated = True
    return {
        "path": rel,
        "content": body,
        "start_line": start,
        "end_line": end,
        "total_lines": total,
        "truncated": truncated,
    }
