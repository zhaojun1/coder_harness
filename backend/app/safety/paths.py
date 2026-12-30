"""路径沙箱（F-14）与只读保护名单（F-15）。

每条拒绝规则都有对应单测：注释声称校验、实际只做 join 是最危险的一类缺陷。
"""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

Access = Literal["read", "write"]
Decision = Literal["allow", "deny"]

PATH_OUTSIDE_WORKDIR = "PATH_OUTSIDE_WORKDIR"
PATH_PROTECTED = "PATH_PROTECTED"
PATH_NOT_FOUND = "PATH_NOT_FOUND"
PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"


class PathDenied(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ProtectRule:
    patterns: tuple[str, ...]
    read: Decision
    write: Decision
    reason: str


# 默认名单不得放宽；放宽需 security-reviewer 审查
DEFAULT_PROTECT_RULES: tuple[ProtectRule, ...] = (
    ProtectRule((".git/**", "**/.git/**"), "allow", "deny", "版本控制目录"),
    ProtectRule(
        (".env*", "*.pem", "*.key", "id_rsa*", "*.p12"), "deny", "deny", "密钥文件"
    ),
    ProtectRule(
        (
            "node_modules/**",
            "**/node_modules/**",
            "__pycache__/**",
            "**/__pycache__/**",
            ".venv/**",
            "**/.venv/**",
        ),
        "allow",
        "deny",
        "依赖目录",
    ),
)


def _rule_matches(rel_posix: str, pattern: str) -> bool:
    if fnmatch.fnmatch(rel_posix, pattern):
        return True
    if pattern.endswith("/**"):
        base = pattern[: -len("/**")]
        if rel_posix == base or rel_posix.startswith(base + "/"):
            return True
        if fnmatch.fnmatch(rel_posix, base):
            return True
    if "/" not in pattern and fnmatch.fnmatch(PurePosixPath(rel_posix).name, pattern):
        return True
    return False


def _protect_verdict(
    rel_posix: str, access: Access, extra_globs: Sequence[str]
) -> str | None:
    hits: list[tuple[Decision, str]] = []
    for rule in DEFAULT_PROTECT_RULES:
        if any(_rule_matches(rel_posix, pattern) for pattern in rule.patterns):
            hits.append((getattr(rule, access), rule.reason))
    for pattern in extra_globs:
        if _rule_matches(rel_posix, pattern):
            hits.append(("deny", f"配置保护名单 {pattern}"))
    # 拒绝优先于允许；多条命中时返回最严格的一条
    for decision, reason in hits:
        if decision == "deny":
            return f"命中只读保护名单（{reason}）：{rel_posix}"
    return None


def _resolve(workdir_real: Path, path: str) -> Path:
    candidate = Path(path)
    target = candidate if candidate.is_absolute() else workdir_real / candidate
    if target.exists() or target.is_symlink():
        # 必须先展开符号链接，否则软链逃逸检查不到
        return Path(os.path.realpath(target))
    # 目标不存在：展开父目录；父目录可能也不存在，realpath 会规范化已存在的前缀，
    # 越界判定交给调用方先做，避免"越界"被误报成"不存在"
    return Path(os.path.realpath(target.parent)) / target.name


def check_path(
    workdir: str | os.PathLike[str],
    path: str,
    *,
    access: Access,
    max_file_bytes: int = 5 * 1024 * 1024,
    extra_protect_globs: Sequence[str] = (),
) -> Path:
    """返回解析后的真实路径；越界或命中保护名单时抛 PathDenied。"""
    workdir_real = Path(os.path.realpath(workdir))
    resolved = _resolve(workdir_real, path)

    try:
        common = os.path.commonpath([str(workdir_real), str(resolved)])
    except ValueError:
        common = ""
    if common != str(workdir_real):
        raise PathDenied(PATH_OUTSIDE_WORKDIR, f"路径越出工作区：{path}")

    if not resolved.exists() and not resolved.parent.is_dir():
        raise PathDenied(PATH_NOT_FOUND, f"路径不存在：{path}")

    rel_posix = (
        "." if resolved == workdir_real else resolved.relative_to(workdir_real).as_posix()
    )

    verdict = _protect_verdict(rel_posix, access, extra_protect_globs)
    if verdict is not None:
        raise PathDenied(PATH_PROTECTED, verdict)

    if resolved.is_file() and resolved.stat().st_size > max_file_bytes:
        raise PathDenied(
            PATH_PROTECTED,
            f"文件超过 {max_file_bytes} 字节（疑似大二进制），请用 bash 处理：{rel_posix}",
        )
    return resolved


def _open_nofollow(root_fd: int, parts: tuple[str, ...], *, write: bool) -> int:
    """从已打开的目录 fd 出发，逐段 O_NOFOLLOW 打开到文件，返回 fd。

    H3：check_path 用 realpath 校验（T1），到 world 真正 open（T2）之间有窗口，
    中间目录或末段若被换成软链，普通 open 会跟随它逃出 workdir。这里每段都带
    O_NOFOLLOW（中间段还带 O_DIRECTORY），软链一律 ELOOP，调用方转成拒绝。
    """
    dir_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
            )
            os.close(dir_fd)
            dir_fd = next_fd
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC if write else os.O_RDONLY
        # mode 不收窄：与 Path.write_bytes 一致（0o666 & umask），容器 uid 1000 可读
        return os.open(parts[-1], flags | os.O_NOFOLLOW, dir_fd=dir_fd, mode=0o666)
    finally:
        os.close(dir_fd)


def safe_file_io(
    host_root: str | os.PathLike[str],
    host_path: str | os.PathLike[str],
    *,
    write: bool,
    data: bytes | None = None,
) -> bytes | None:
    """对宿主 workdir 内的路径做抗 TOCTOU 的读/写。

    host_root / host_path 都是宿主视角的绝对路径；先校验 host_path 落在 root 内，
    再用 dir_fd 逐段 O_NOFOLLOW 打开。返回读取的字节（读）或 None（写）。
    任何一段是软链或越界都抛 PathDenied。
    """
    root = os.path.realpath(host_root)
    # H3：绝不 realpath(host_path)——那会先跟随软链，使 O_NOFOLLOW 失去意义，
    # 且校验对象与真正打开的对象不一致。只做词法规范化与越界判定；
    # path 里每一段（含软链）都原样交给逐段 O_NOFOLLOW 打开，软链一律 ELOOP。
    if not os.path.isabs(host_path):
        raise PathDenied(PATH_OUTSIDE_WORKDIR, "安全读写只接受绝对路径")
    normalized = os.path.normpath(host_path)
    try:
        rel = os.path.relpath(normalized, root)
    except ValueError:
        raise PathDenied(PATH_OUTSIDE_WORKDIR, "路径无法相对工作区计算") from None
    if rel == os.curdir or rel.startswith(".." + os.sep) or rel == "..":
        raise PathDenied(PATH_OUTSIDE_WORKDIR, "路径越出工作区")
    parts = tuple(Path(rel).parts)

    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = _open_nofollow(root_fd, parts, write=write)
    except (FileNotFoundError, IsADirectoryError):
        # 保留调用方（文件工具）对"不存在 / 是目录"的既有提示语义
        raise
    except OSError as exc:
        # ELOOP/EACCES/ENOTDIR 都归为拒绝，不把底层 errno 细节泄漏给模型
        raise PathDenied(PATH_PROTECTED, "路径含符号链接或不可安全访问") from exc
    finally:
        os.close(root_fd)
    try:
        with os.fdopen(fd, "wb" if write else "rb") as handle:
            if write:
                handle.write(data or b"")
                return None
            return handle.read()
    except OSError as exc:
        raise PathDenied(PATH_PROTECTED, "安全读写失败") from exc


def read_denied_globs(extra_globs: Sequence[str] = ()) -> tuple[str, ...]:
    """读被拒的 glob 模式，供检索工具排除用。

    保护名单只在 check_path 生效；grep / glob 递归检索不过 check_path，
    不排除就会把密钥文件内容读进上下文（security-reviewer M0-SEC H4）。
    """
    patterns: list[str] = []
    for rule in DEFAULT_PROTECT_RULES:
        if rule.read == "deny":
            patterns.extend(rule.patterns)
    patterns.extend(extra_globs)
    return tuple(patterns)


def check_workdir_allowed(
    workdir: str | os.PathLike[str], allowed_roots: Sequence[str]
) -> Path:
    resolved = Path(os.path.realpath(workdir))
    for root in allowed_roots:
        root_real = Path(os.path.realpath(root))
        try:
            common = os.path.commonpath([str(root_real), str(resolved)])
        except ValueError:
            continue
        if common == str(root_real):
            return resolved
    raise PathDenied(PATH_NOT_ALLOWED, f"工作区不在允许根目录内：{workdir}")
