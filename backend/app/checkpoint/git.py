"""git 检查点底层操作（F-24 / F-25）：快照树、独立 ref、Diff、恢复工作区。

用临时 index 快照工作区（不改用户的 index / HEAD）；检查点提交落在
`refs/wca/checkpoints/<session>/<checkpoint_id>`，不污染业务分支。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

GIT_TIMEOUT_S = 30
_IDENTITY = ("-c", "user.name=wca-checkpoint", "-c", "user.email=wca@localhost")
# 工作区由模型写入（容器内 bash 可改 .git），本地配置里的 filter / fsmonitor / hooks /
# 外部 diff 都能让宿主机执行任意命令；只给 git 最小环境并拒绝危险配置键。
_SAFE_ENV_KEYS = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "USER",
)
_DENIED_CONFIG_PREFIXES = (
    "filter.", "diff.", "include.", "includeif.", "alias.", "credential.",
)
_DENIED_CONFIG_KEYS = frozenset(
    {
        "core.hookspath",
        "core.fsmonitor",
        "core.attributesfile",
        "core.sshcommand",
        "core.askpass",
        "core.editor",
        "core.pager",
        "core.gitproxy",
        "core.worktree",
        "commit.gpgsign",
        "tag.gpgsign",
    }
)


class GitError(RuntimeError):
    pass


async def _raw_git(
    workdir: str | Path, args: list[str], *, env: dict[str, str]
) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(workdir),
        "--no-pager",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=GIT_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise GitError(f"git 超时：{' '.join(args)}") from None
    return proc.returncode or 0, stdout


def _is_denied_config_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _DENIED_CONFIG_KEYS:
        return True
    return any(lowered.startswith(prefix) for prefix in _DENIED_CONFIG_PREFIXES)


async def _assert_safe_repo(workdir: str | Path) -> None:
    env = _git_env()
    rc, raw = await _raw_git(
        workdir,
        ["rev-parse", "--git-dir"],
        env=env,
    )
    text = raw.decode("utf-8", "ignore").strip()
    if rc != 0 or not text:
        return  # 不是 git 仓库：后续命令自行失败，交由调用方降级
    root = os.path.realpath(workdir)
    # git 2.25 不支持 --path-format=absolute，--git-dir 可能是相对路径
    git_dir = os.path.realpath(os.path.join(str(workdir), text.splitlines()[0]))
    try:
        inside = os.path.commonpath([root, git_dir]) == root
    except ValueError:
        inside = False
    if not inside:
        raise GitError("仓库元数据目录越出工作区，拒绝执行 git 检查点")
    rc, raw = await _raw_git(
        workdir, ["config", "--local", "--no-includes", "--list", "-z"], env=env
    )
    if rc != 0:
        raise GitError("无法读取仓库本地配置，拒绝执行 git 检查点")
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        key = entry.split(b"\n", 1)[0].decode("utf-8", "ignore")
        if _is_denied_config_key(key):
            raise GitError(f"仓库本地配置包含不安全的键，拒绝执行 git 检查点：{key}")


async def _run_git(
    workdir: str | Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    text: bool = True,
    timeout: int = GIT_TIMEOUT_S,
    check: bool = True,
) -> str | bytes:
    await _assert_safe_repo(workdir)
    command = [
        "git",
        "-C",
        str(workdir),
        "--no-pager",
        "-c",
        "core.quotepath=false",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=" + os.devnull,
        "-c",
        "commit.gpgsign=false",
        "-c",
        "tag.gpgsign=false",
        *_IDENTITY,
        *args,
    ]
    proc = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env if env is not None else _git_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise GitError(f"git 超时：{' '.join(args)}") from None
    if check and proc.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} 失败（exit={proc.returncode}）："
            + stderr.decode("utf-8", "ignore").strip()[:300]
        )
    if text:
        return stdout.decode("utf-8", "ignore")
    return stdout


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {key: os.environ[key] for key in _SAFE_ENV_KEYS if key in os.environ}
    env.setdefault("PATH", os.defpath)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["GIT_PAGER"] = "cat"
    if extra:
        env.update(extra)
    return env


async def is_git_repo(workdir: str | Path) -> bool:
    try:
        output = await _run_git(
            workdir, ["rev-parse", "--is-inside-work-tree"], check=False
        )
    except (OSError, GitError):
        return False
    return isinstance(output, str) and output.strip() == "true"


async def rev_parse(workdir: str | Path, rev: str) -> str | None:
    output = await _run_git(
        workdir, ["rev-parse", "--verify", "--quiet", rev], check=False
    )
    if not isinstance(output, str) or not output.strip():
        return None
    return output.strip().splitlines()[0]


async def tree_of(workdir: str | Path, rev: str) -> str:
    output = await _run_git(workdir, ["rev-parse", f"{rev}^{{tree}}"])
    return str(output).strip()


async def snapshot_tree(workdir: str | Path) -> str:
    """把当前工作区（遵守 .gitignore）写成临时 index 的 tree 对象，不动用户 index。"""
    fd, index_path = tempfile.mkstemp(prefix="wca-index-")
    os.close(fd)
    os.unlink(index_path)
    try:
        env = _git_env({"GIT_INDEX_FILE": index_path})
        await _run_git(workdir, ["add", "-A"], env=env)
        output = await _run_git(workdir, ["write-tree"], env=env)
        return str(output).strip()
    finally:
        try:
            os.unlink(index_path)
        except OSError:
            pass


async def commit_tree(
    workdir: str | Path, tree: str, parent: str | None, message: str
) -> str:
    args = ["commit-tree", tree]
    if parent:
        args += ["-p", parent]
    args += ["-m", message]
    output = await _run_git(workdir, args)
    return str(output).strip()


async def update_ref(workdir: str | Path, ref: str, commit: str) -> None:
    await _run_git(workdir, ["update-ref", ref, commit])


async def diff_text(workdir: str | Path, old: str, new: str) -> str:
    output = await _run_git(
        workdir,
        [
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--unified=3",
            "--find-renames",
            old,
            new,
            "--",
        ],
    )
    return str(output)


async def diff_names(
    workdir: str | Path, old: str, new: str, *, detect_renames: bool = True
) -> list[str]:
    args = ["diff", "--name-only"]
    if detect_renames:
        args.append("--find-renames")
    args += [old, new]
    output = await _run_git(workdir, args)
    return [line for line in str(output).splitlines() if line]


async def list_tree(workdir: str | Path, tree: str) -> dict[str, str]:
    """返回 {路径: 权限模式}（如 100644 / 100755）。"""
    raw = await _run_git(
        workdir, ["ls-tree", "-r", "-z", tree], text=False
    )
    assert isinstance(raw, bytes)
    result: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        meta, _, path_bytes = entry.partition(b"\t")
        parts = meta.decode("ascii", "ignore").split()
        if len(parts) < 3:
            continue
        result[path_bytes.decode("utf-8", "surrogateescape")] = parts[0]
    return result


async def show_file(workdir: str | Path, tree: str, path: str) -> bytes:
    raw = await _run_git(workdir, ["show", f"{tree}:{path}"], text=False)
    assert isinstance(raw, bytes)
    return raw


def _assert_no_symlink_parents(root: Path, rel_path: Path) -> None:
    """恢复前逐段检查父目录，防止经工作区内软链把文件写到工作区外。"""
    current = root
    for part in rel_path.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise GitError(f"恢复路径的父目录是符号链接，拒绝恢复：{rel_path}")


async def restore_tree(workdir: str | Path, target_tree: str) -> int:
    """把工作区恢复成目标 tree，返回被恢复 / 删除的路径数。"""
    root = Path(os.path.realpath(workdir))
    current_tree = await snapshot_tree(workdir)
    if current_tree == target_tree:
        return 0
    # 不识别重命名：否则旧路径不会出现在列表里，回滚时会留下残留文件
    changed = await diff_names(
        workdir, current_tree, target_tree, detect_renames=False
    )
    target_files = await list_tree(workdir, target_tree)
    for rel in changed:
        target_path = Path(rel)
        if target_path.is_absolute() or ".." in target_path.parts:
            raise GitError(f"拒绝恢复可疑路径：{rel}")
        absolute = root / target_path
        try:
            common = os.path.commonpath([str(root), str(absolute)])
        except ValueError:
            raise GitError(f"路径越出工作区：{rel}") from None
        if common != str(root):
            raise GitError(f"路径越出工作区：{rel}")
        _assert_no_symlink_parents(root, target_path)
        if rel in target_files:
            data = await show_file(workdir, target_tree, rel)
            absolute.parent.mkdir(parents=True, exist_ok=True)
            if absolute.is_dir() and not absolute.is_symlink():
                raise GitError(f"目标路径是目录，无法恢复文件：{rel}")
            fd, temp_name = tempfile.mkstemp(dir=str(absolute.parent), prefix=".wca-")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                mode = int(target_files[rel], 8) & 0o777
                os.chmod(temp_name, mode or 0o644)
                os.replace(temp_name, absolute)
            except BaseException:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
                raise
        else:
            if absolute.is_file() or absolute.is_symlink():
                absolute.unlink()
            parent = absolute.parent
            while parent != root and parent.exists():
                try:
                    next(parent.iterdir())
                    break
                except StopIteration:
                    parent.rmdir()
                    parent = parent.parent
    return len(changed)
