"""命令分级（F-16，ADR-09）。

判定顺序见 `docs/security.md` 6.1：
1. 拆开未加引号的管道 / 拼接；只豁免"每段都只读 + 管道下游是安全过滤器"的链；
2. 无法安全拆分的写法（命令替换、后台、非 /dev/null 重定向等）→ high_risk；
3. 结构化解析后按高危规则表匹配 → high_risk；
4. 只读白名单 → readonly；
5. 其余（含解析失败）→ workspace_write。

判定结果附原因：给用户看，也进审计事件。
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

CommandRisk = Literal["readonly", "workspace_write", "high_risk"]

# 管道下游只接受这些不写文件、不执行命令的过滤器；其余（bash / xargs / python 等）一律高危
_SAFE_PIPE_SINKS = frozenset(
    {"head", "tail", "grep", "rg", "wc", "sort", "uniq", "cut", "cat", "column"}
)

_READONLY_COMMANDS = frozenset(
    {
        "ls",
        "ll",
        "cd",
        "cat",
        "head",
        "tail",
        "grep",
        "rg",
        "pwd",
        "echo",
        "printf",
        "wc",
        "sort",
        "uniq",
        "cut",
        "diff",
        "stat",
        "file",
        "du",
        "df",
        "which",
        "tree",
        "whoami",
        "date",
        "env",
        "printenv",
        "true",
        "false",
    }
)

_READONLY_GIT = frozenset({"status", "diff", "log", "show", "rev-parse", "blame"})
_WRITE_GIT = frozenset({"add", "commit", "checkout", "switch", "restore", "stash"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash"})
# 会转去执行后续命令的包装器；不剥掉它们就能用 `env rm -rf /` 之类绕过高危判定
_WRAPPERS = frozenset(
    {"env", "command", "nohup", "setsid", "exec", "timeout", "nice", "stdbuf"}
)
_FIND_EXEC_FLAGS = ("-delete", "-exec", "-execdir", "-ok", "-okdir")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SECRET_PATH = re.compile(
    r"(?:^|/)(?:\.ssh|\.aws)(?:/|$)|/etc/shadow(?:$|/)|(?:^|/)\.env(?:\.[^/]*)?$"
)


_SECRET_GLOB_PREFIXES = (
    "/etc",
    "/root/.ssh",
    "~/.ssh",
    "~/.aws",
    ".ssh",
    ".aws",
    "id_rsa",
    ".env",
)


def _secret_token(token: str) -> bool:
    """字面量或 glob 形式指向敏感路径时都算命中。"""
    if _SECRET_PATH.search(token):
        return True
    if not any(char in token for char in "*?["):
        return False
    prefix = re.split(r"[*?[]", token, maxsplit=1)[0]
    if not prefix:
        return any(name in token for name in ("shadow", "id_rsa", ".env", ".ssh", ".aws"))
    return any(
        prefix == s or s.startswith(prefix.rstrip("/")) or prefix.startswith(s)
        for s in _SECRET_GLOB_PREFIXES
    )


@dataclass(frozen=True)
class CommandVerdict:
    risk: CommandRisk
    reason: str


def _split_chain(command: str) -> tuple[list[str], list[str]] | None:
    """拆开只读链的拼接；遇到无法安全判定的 shell 结构返回 None。

    用 shlex 的 punctuation_chars 而不是手写扫描，引号 / 转义交给标准库处理；
    片段用 shlex.join 还原，避免丢失引号后 -c 里的命令被误判为只读。
    """
    if "\n" in command or "\r" in command:
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";|&<>()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return None

    segments: list[str] = []
    separators: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in (";", "&&", "||", "|"):
            if current:
                segments.append(shlex.join(current))
                current = []
            separators.append(token)
            index += 1
            continue
        if token in ("&", "(", ")"):
            return None
        if token == "$" and index + 1 < len(tokens) and tokens[index + 1] == "(":
            return None
        if "`" in token:
            return None
        # <<<（here-string）、<<、<& 等输入重定向能让 bash 执行任意命令，一律高危
        if token.startswith("<"):
            return None
        if token.startswith(">"):
            # 只放行丢弃输出（>/dev/null）与合并 stderr（2>&1）；其余都是写文件
            target = tokens[index + 1] if index + 1 < len(tokens) else ""
            if token in (">", ">>") and target == "/dev/null":
                index += 2
                continue
            if token == ">&" and target == "1":
                index += 2
                continue
            if (
                token == ">"
                and target == "&"
                and index + 2 < len(tokens)
                and tokens[index + 2] == "1"
            ):
                index += 3
                continue
            return None
        current.append(token)
        index += 1
    if current:
        segments.append(shlex.join(current))
    return segments, separators


def _has_flag(tokens: Sequence[str], *flags: str) -> bool:
    for token in tokens:
        if token in flags:
            return True
        if token.startswith("-") and not token.startswith("--"):
            # 合并短选项（如 -rf）里只要包含目标字母就算命中
            if any(
                flag[1:] in token[1:]
                for flag in flags
                if len(flag) == 2 and flag.startswith("-")
            ):
                return True
    return False


def _shell_c_command(args: list[str]) -> str | None:
    """找到 shell 的 -c 参数（含 -lc 这类合并短选项）并返回其后的命令文本。"""
    for index, token in enumerate(args):
        if token == "--":
            break
        is_short_flag = token.startswith("-") and not token.startswith("--")
        if token == "-c" or (is_short_flag and "c" in token[1:]):
            if index + 1 < len(args):
                return args[index + 1]
            return None
    return None


def _strip_wrapper(tokens: list[str]) -> list[str] | None:
    """剥掉包装器与选项，返回真正被执行的命令 token；None 表示只做查询。"""
    wrapper = tokens[0].rsplit("/", 1)[-1]
    rest = tokens[1:]

    def skip_opts(items: list[str], with_arg: tuple[str, ...] = ()) -> list[str]:
        while items and items[0].startswith("-") and items[0] != "-":
            opt = items[0]
            items = items[1:]
            if opt in with_arg and items:
                items = items[1:]
        return items

    if wrapper == "env":
        while rest:
            token = rest[0]
            if token == "--":
                return rest[1:]
            if token in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
                rest = rest[2:]
                continue
            if token.startswith("-"):
                rest = rest[1:]
                continue
            if _ENV_ASSIGN.match(token):
                rest = rest[1:]
                continue
            break
        return rest
    if wrapper == "command":
        if rest and rest[0] in ("-v", "-V"):
            return None
        return skip_opts(rest)
    if wrapper == "nohup":
        return rest[1:] if rest[:1] == ["--"] else rest
    if wrapper == "exec":
        if rest[:1] == ["-a"]:
            return rest[2:]
        return rest[1:] if rest[:1] == ["--"] else rest
    if wrapper == "setsid":
        return skip_opts(rest)
    if wrapper == "timeout":
        rest = skip_opts(rest, with_arg=("-s", "--signal", "-k", "--kill-after"))
        return rest[1:] if rest else []
    if wrapper == "nice":
        return skip_opts(rest, with_arg=("-n", "--adjustment"))
    if wrapper == "stdbuf":
        return skip_opts(
            rest,
            with_arg=("-i", "--input", "-o", "--output", "-e", "--error"),
        )
    return rest


def _high_risk_reason(tokens: list[str], raw: str) -> str | None:
    if not tokens:
        return None
    command = tokens[0].rsplit("/", 1)[-1]
    args = tokens[1:]

    # 子 shell 继续按被执行的命令判定，防止用引号藏住高危命令
    if command in _SHELLS:
        nested_command = _shell_c_command(args)
        if nested_command is not None:
            nested = classify_command(nested_command)
            if nested.risk == "high_risk":
                return f"子 shell 内高危：{nested.reason}"
            if nested.risk == "workspace_write":
                return None

    if command == "rm" and (_has_flag(args, "-r", "-R", "--recursive")):
        return "递归删除目录（rm -r / rm -rf）"
    if command == "find" and any(arg in _FIND_EXEC_FLAGS for arg in args):
        return "find 删除文件或执行命令"
    if command == "sort" and (
        _has_flag(args, "-o") or any(arg.startswith("--output") for arg in args)
    ):
        return "sort -o 会写文件"
    if command == "rg" and any(
        arg in ("--pre", "--prefile", "--pre-file") or arg.startswith("--pre=")
        for arg in args
    ):
        return "rg --pre 会执行命令"
    if command in ("awk", "gawk") and any(
        "system(" in arg or "getline" in arg or ">" in arg or "|" in arg for arg in args
    ):
        return f"{command} 脚本可执行命令或读写文件"
    if command == "sed" and any(
        re.search(r"[0-9$]*[ew](\s|$)", arg) for arg in args
    ):
        return "sed 的 e / w 标志可执行命令或写文件"
    if command == "git":
        sub = args[0] if args else ""
        rest = args[1:]
        if sub == "reset" and "--hard" in rest:
            return "git reset --hard 会覆盖未提交改动"
        if sub == "clean" and _has_flag(rest, "-f", "--force"):
            return "git clean 会删除未跟踪文件"
        if sub == "checkout" and "--" in rest and "." in rest:
            return "git checkout -- . 会丢弃工作区改动"
        if sub == "push" and _has_flag(rest, "-f", "--force", "--force-with-lease"):
            return "git push --force 会覆盖远端历史"
    if command in ("dd", "fdisk", "sfdisk", "parted"):
        return f"{command} 可能直接写磁盘"
    if command.startswith("mkfs"):
        return "mkfs 会格式化磁盘"
    if command in ("mount", "umount"):
        return f"{command} 会改动挂载点"
    if command == "chmod" and _has_flag(args, "-R") and any(
        token == "777" for token in args
    ):
        return "chmod -R 777 放开全部权限"
    if command == "chown" and _has_flag(args, "-R"):
        return "chown -R 递归改动属主"
    if command in ("nc", "ncat", "netcat", "ssh", "scp"):
        return f"{command} 可能建立外联网络"
    if command in ("sudo", "su", "doas"):
        return f"{command} 提权"
    if command == "docker" and args[:1] == ["run"] and "--privileged" in args:
        return "docker run --privileged 提权"
    if command in ("apt", "apt-get", "yum", "dnf") and "install" in args:
        return f"{command} install 改动系统软件"
    if command in ("pip", "pip3") and "install" in args and "--user" in args:
        return "pip install --user 会装到工作区外"
    if command == "kill" and _has_flag(args, "-9") or (
        command == "kill" and "-SIGKILL" in args
    ):
        return "kill -9 强杀进程"
    if command in ("ulimit", "sysctl"):
        return f"{command} 改动系统资源限制"
    if any(_secret_token(token) for token in args):
        return "命令访问密钥或敏感文件（.env / ~/.ssh / ~/.aws / /etc/shadow）"
    return None


def _classify_single(
    raw: str, *, extra_patterns: Sequence[str] = ()
) -> CommandVerdict:
    """判定单个命令片段（调用方已拆开管道 / 拼接）。"""
    raw = raw.strip()
    if not raw:
        return CommandVerdict("workspace_write", "空命令按写工作区处理")

    for pattern in extra_patterns:
        try:
            matched = re.search(pattern, raw) is not None
        except re.error:
            matched = pattern in raw
        if matched:
            return CommandVerdict("high_risk", f"命中配置高危规则：{pattern}")

    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError as exc:
        # 解析失败说明有引号 / 转义让判定失真（注释等写法可以藏住真实命令），按高危处理
        return CommandVerdict(
            "high_risk", f"命令解析失败（{exc}），无法可靠判定，按高危处理"
        )
    if not tokens:
        return CommandVerdict("workspace_write", "空命令按写工作区处理")

    # 跳过前置环境变量赋值，如 FOO=1 ls
    while tokens and _ENV_ASSIGN.match(tokens[0]):
        tokens = tokens[1:]
    if not tokens:
        return CommandVerdict("workspace_write", "仅环境变量赋值，按写工作区处理")

    while tokens:
        name = tokens[0].rsplit("/", 1)[-1]
        if name not in _WRAPPERS:
            break
        stripped = _strip_wrapper(tokens)
        if stripped is None:
            return CommandVerdict("readonly", f"{name} 仅查询，不执行命令")
        if not stripped:
            if name == "env":
                return CommandVerdict("readonly", "env 只读命令")
            return CommandVerdict("workspace_write", f"{name} 没有后续命令")
        tokens = stripped

    reason = _high_risk_reason(tokens, raw)
    if reason is not None:
        return CommandVerdict("high_risk", reason)

    command_name = tokens[0].rsplit("/", 1)[-1]
    args = tokens[1:]

    if command_name == "git":
        sub = args[0] if args else ""
        if sub in _READONLY_GIT:
            return CommandVerdict("readonly", f"git {sub} 只读")
        if sub in _WRITE_GIT:
            return CommandVerdict("workspace_write", f"git {sub} 写工作区")
        return CommandVerdict("workspace_write", f"git {sub or '（无子命令）'} 按写工作区处理")

    if command_name in ("python", "python3") and any(
        arg == "-c" or (arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:])
        for arg in args
    ):
        # 任意 Python 代码能读密钥、起子进程、删文件，不能当只读白名单放行
        return CommandVerdict("high_risk", "python -c 可执行任意代码")
    if command_name == "node" and any(
        arg in ("-e", "--eval") or arg.startswith("--eval=") for arg in args
    ):
        return CommandVerdict("high_risk", "node -e 可执行任意代码")
    if command_name == "find" and not any(arg in _FIND_EXEC_FLAGS for arg in args):
        return CommandVerdict("readonly", "find 只读（未带删除 / 执行）")
    if command_name in _READONLY_COMMANDS:
        return CommandVerdict("readonly", f"{command_name} 只读命令")

    if command_name in (
        "mkdir",
        "cp",
        "mv",
        "touch",
        "ln",
        "sed",
        "awk",
        "tee",
        "npm",
        "pnpm",
        "yarn",
        "pytest",
        "make",
        "cmake",
        "cargo",
        "go",
        "gcc",
        "g++",
        "node",
        "uv",
    ) or command_name in _SHELLS:
        return CommandVerdict("workspace_write", f"{command_name} 写工作区")

    return CommandVerdict(
        "workspace_write", f"未识别命令 {command_name}，按写工作区处理"
    )


# 会改变后续相对路径含义的命令；只读链里只允许 cd 到工作区
_CWD_CHANGERS = frozenset({"cd", "pushd", "popd", "builtin", "eval", "source", "."})


def _unsafe_path_token(token: str) -> bool:
    """只读链里的路径只允许工作区内相对路径：绝对路径 / ../ / $ / glob 都会扩大可读范围。"""
    if "$" in token or "=" in token or "`" in token:
        return True
    if "/" not in token:
        return False
    if token == "/dev/null":
        return False
    return any(
        part in ("..", "~") or any(char in part for char in "$*?[`")
        for part in token.replace(":", "/").split("/")
    )


def _unsafe_cd(segments: Sequence[str]) -> bool:
    """只读链里的 cd 只允许留在工作区；其余目标会改变后续相对路径语义，按高危处理。"""
    for segment in segments:
        try:
            tokens = shlex.split(segment)
        except ValueError:
            return True
        for index, token in enumerate(tokens):
            if token.rsplit("/", 1)[-1] not in _CWD_CHANGERS:
                continue
            for following in tokens[index + 1 :]:
                if following.startswith("-") and following != "--":
                    continue
                if following.startswith("/"):
                    if (
                        following != "/workspace"
                        and not following.startswith("/workspace/")
                    ) or ".." in following.split("/"):
                        return True
                elif _unsafe_path_token(following):
                    return True
    return False


def _unsafe_chain_paths(segments: Sequence[str]) -> bool:
    """只读链里除 cd 段外的路径参数必须是工作区内相对路径。"""
    for segment in segments:
        try:
            tokens = shlex.split(segment)
        except ValueError:
            return True
        if tokens and tokens[0].rsplit("/", 1)[-1] in _CWD_CHANGERS:
            continue
        for token in tokens:
            if token.startswith("/") or _unsafe_path_token(token):
                return True
    return False


def classify_command(
    command: str, *, extra_patterns: Sequence[str] = ()
) -> CommandVerdict:
    """按整条命令的最终危害判定：纯只读链放行，含写 / 高危动作才升级。"""
    raw = command.strip()
    if not raw:
        return CommandVerdict("workspace_write", "空命令按写工作区处理")

    parsed = _split_chain(raw)
    if parsed is None:
        return CommandVerdict(
            "high_risk",
            "包含无法按只读链判定的 shell 结构（命令替换 / 后台 / 写重定向等）",
        )
    segments, separators = parsed
    if not segments:
        return CommandVerdict("workspace_write", "空命令按写工作区处理")

    verdicts = [_classify_single(seg, extra_patterns=extra_patterns) for seg in segments]
    for verdict in verdicts:
        if verdict.risk == "high_risk":
            return verdict
    if _unsafe_cd(segments) or _unsafe_chain_paths(segments):
        return CommandVerdict("high_risk", "命令链中的路径会离开工作区")

    for index, separator in enumerate(separators):
        if separator != "|" or index + 1 >= len(verdicts):
            continue
        try:
            sink = shlex.split(segments[index + 1])[0].rsplit("/", 1)[-1]
        except (ValueError, IndexError):
            return CommandVerdict("high_risk", "管道下游命令无法解析，按高危处理")
        if sink not in _SAFE_PIPE_SINKS:
            return CommandVerdict("high_risk", f"管道下游 {sink} 不是安全过滤器")

    if all(verdict.risk == "readonly" for verdict in verdicts):
        return CommandVerdict("readonly", "只读命令链")
    return CommandVerdict("workspace_write", "命令链含写工作区操作")
