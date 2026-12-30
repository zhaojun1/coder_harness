"""skills 渐进加载（F-30）：提示词只放名称 + 一句话，正文由 `read_skill` 按需读取。

技能文件是目录下的 `*.md`，可选 YAML 风格头部：
```
---
name: tdd
description: 测试驱动开发流程
---
正文...
```
缺省 name 用文件名，description 缺省取正文第一行非标题文本，索引里最多 100 字符。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from app.context.prompt import SkillIndex
from app.context.trim import estimate_tokens

DESCRIPTION_LIMIT = 100


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    content: str
    path: str = ""


def _parse_skill(text: str, fallback_name: str, path: str) -> Skill | None:
    name = fallback_name
    description = ""
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            front, body = parts[1], parts[2].lstrip("\n")
            for line in front.splitlines():
                if ":" not in line:
                    continue
                key, raw = line.split(":", 1)
                key = key.strip().lower()
                value = raw.strip().strip("\"'")
                if key == "name" and value:
                    name = value
                elif key == "description" and value:
                    description = value
    if not description:
        for line in body.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                description = stripped
                break
    name = name.strip()
    if not name:
        return None
    return Skill(
        name=name,
        description=description.strip()[:DESCRIPTION_LIMIT],
        content=body.strip(),
        path=path,
    )


class SkillLibrary:
    """启动时从目录加载的只读技能集合；按 name 精确查询，不把参数当路径。"""

    def __init__(self, skills: Sequence[Skill] = ()) -> None:
        unique: dict[str, Skill] = {}
        for skill in sorted(skills, key=lambda item: item.name):
            unique.setdefault(skill.name, skill)
        self._skills = tuple(unique[name] for name in sorted(unique))

    @classmethod
    def empty(cls) -> "SkillLibrary":
        return cls(())

    @classmethod
    def from_dir(cls, directory: str | Path | None) -> "SkillLibrary":
        if not directory:
            return cls.empty()
        root = Path(directory)
        if not root.is_dir():
            return cls.empty()
        skills: list[Skill] = []
        try:
            files = sorted(root.glob("*.md"))
        except OSError:
            return cls.empty()
        for file_path in files:
            if not file_path.is_file():
                continue
            try:
                text = file_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            skill = _parse_skill(text, file_path.stem, str(file_path))
            if skill is not None:
                skills.append(skill)
        return cls(skills)

    def items(self) -> tuple[Skill, ...]:
        return self._skills

    def index(self) -> tuple[SkillIndex, ...]:
        return tuple(
            SkillIndex(name=skill.name, description=skill.description)
            for skill in self._skills
        )

    def get(self, name: str) -> Skill | None:
        for skill in self._skills:
            if skill.name == name:
                return skill
        return None

    def names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self._skills)


def skill_tokens(text: str) -> int:
    return estimate_tokens(text)
