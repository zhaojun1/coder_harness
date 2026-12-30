"""阈值触发 LLM 摘要（F-28）：固定六段 + 自洽自检（docs/04-engine-context.md 3.3）。

摘要是"压缩上下文给模型看"的副本，不改事件日志；摘要结果随 `context/summarized`
事件落地，`build_messages` 据此重建后续上下文（刷新 / 重启可还原）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

SUMMARY_SECTIONS = (
    "任务目标",
    "已确认结论",
    "已改文件与关键位置",
    "工作区状态",
    "未解决问题",
    "下一步动作",
)

SUMMARY_MAX_TOKENS = 1024

_SUMMARY_SYSTEM = f"""你是上下文压缩器。请把给出的对话历史压缩成严格固定的六个小节，必须按以下顺序并使用这些标题：
## {SUMMARY_SECTIONS[0]}
## {SUMMARY_SECTIONS[1]}
## {SUMMARY_SECTIONS[2]}
## {SUMMARY_SECTIONS[3]}
## {SUMMARY_SECTIONS[4]}
## {SUMMARY_SECTIONS[5]}

要求：
- 只写对话历史里确实出现的信息，不编造文件路径、命令结果或结论。
- 引用的文件路径必须真实存在或已在历史中出现。
- “下一步动作”必须与“未解决问题”一致；没有未解决问题时下一步动作写当前收尾动作。
直接输出六段摘要，不要输出其他内容。"""

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*(.+?)\s*$")
_FILE_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]+")
_CHECKED_SUFFIXES = frozenset(
    {
        ".py",
        ".md",
        ".txt",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
        ".sh",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".css",
        ".html",
        ".cfg",
        ".ini",
        ".lock",
        ".sql",
        ".java",
        ".go",
        ".rs",
        ".c",
        ".h",
        ".cpp",
    }
)
_NONE_MARKERS = frozenset({"无", "暂无", "没有", "none", "n/a", "na", "-", "（无）", "(无)"})


def parse_summary_sections(text: str) -> dict[str, str]:
    """按固定六段的标题切分摘要；缺失的段落不出现。"""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        match = _HEADING_RE.match(line)
        title = match.group(1).strip() if match else ""
        if title in SUMMARY_SECTIONS:
            current = title
            sections[current] = []
            continue
        if current is not None:
            sections[current].append(line)
    return {name: "\n".join(lines).strip() for name, lines in sections.items()}


def _is_none_marker(text: str) -> bool:
    return not text.strip() or text.strip().lower() in _NONE_MARKERS


def check_summary(text: str, *, workdir: str | Path | None = None) -> tuple[bool, str]:
    """自洽自检：六段齐全非空、引用的文件真实存在、下一步动作与未解决问题一致。"""
    sections = parse_summary_sections(text)
    missing = [name for name in SUMMARY_SECTIONS if name not in sections]
    if missing:
        return False, "缺少段落：" + "、".join(missing)
    empty = [name for name in SUMMARY_SECTIONS if not sections[name]]
    if empty:
        return False, "段落为空：" + "、".join(empty)
    for line in text.splitlines():
        for token in _FILE_TOKEN_RE.findall(line):
            candidate = token.strip("`'\"()[]{}，。；、")
            if (
                not candidate
                or candidate.startswith("/")
                or candidate.startswith("..")
                or "://" in candidate
            ):
                continue
            if Path(candidate).suffix.lower() not in _CHECKED_SUFFIXES:
                continue
            if workdir is not None and not (Path(workdir) / candidate).exists():
                return False, f"引用了不存在的文件：{candidate}"
    unresolved = sections["未解决问题"]
    next_step = sections["下一步动作"]
    if not _is_none_marker(unresolved) and _is_none_marker(next_step):
        return False, "下一步动作与未解决问题不一致"
    return True, ""


def build_summary_messages(
    messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    """把当前上下文消息拼成给压缩模型看的请求（跳过第一条主系统提示词）。"""
    lines: list[str] = []
    for index, message in enumerate(messages):
        role = str(message.get("role") or "")
        content = str(message.get("content") or "")
        if role == "system":
            if index == 0:
                continue
            lines.append(f"[此前摘要]\n{content}")
            continue
        label = {
            "user": "用户",
            "assistant": "助手",
            "tool": "工具结果",
        }.get(role, role)
        calls = message.get("tool_calls")
        if calls:
            content += "\n工具调用：" + json.dumps(calls, ensure_ascii=False)
        lines.append(f"[{label}]\n{content}")
    transcript = "\n\n".join(lines) if lines else "（无历史内容）"
    return [
        {"role": "system", "content": _SUMMARY_SYSTEM},
        {"role": "user", "content": "请压缩以下对话历史：\n\n" + transcript},
    ]
