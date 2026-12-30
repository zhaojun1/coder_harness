"""F-30 skills 渐进加载：目录解析、索引只放名称与一句话、正文不进稳定前缀。"""

from __future__ import annotations

import pytest

from app.context.prompt import assemble_system_prompt
from app.context.skills import DESCRIPTION_LIMIT, SkillLibrary, Skill
from app.tools import build_default_registry

pytestmark = pytest.mark.unit


def test_library_parses_front_matter_and_fallbacks(tmp_path):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    (skills_dir / "tdd.md").write_text(
        "---\nname: tdd\ndescription: 测试驱动开发流程\n---\n正文：先写失败的测试。\n",
        encoding="utf-8",
    )
    (skills_dir / "review.md").write_text(
        "# 代码审查\n\n审查时先看边界条件\n更多正文\n", encoding="utf-8"
    )
    (skills_dir / "long.md").write_text(
        "---\nname: long\ndescription: " + "说" * 150 + "\n---\n正文\n",
        encoding="utf-8",
    )
    library = SkillLibrary.from_dir(skills_dir)
    assert library.names() == ("long", "review", "tdd")
    tdd = library.get("tdd")
    assert tdd is not None
    assert tdd.description == "测试驱动开发流程"
    assert "先写失败的测试" in tdd.content
    assert "---" not in tdd.content
    review = library.get("review")
    assert review is not None
    assert review.description == "审查时先看边界条件"
    assert len(library.get("long").description) == DESCRIPTION_LIMIT


def test_missing_dir_is_empty_and_duplicate_names_keep_first(tmp_path):
    assert SkillLibrary.from_dir(tmp_path / "nope").items() == ()
    library = SkillLibrary([Skill("a", "重复", "正文1"), Skill("a", "重复2", "正文2")])
    assert len(library.items()) == 1
    assert library.get("a").content == "正文1"


def test_prompt_grows_only_by_index_not_skill_bodies(tmp_path):
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    body = "很长的技能正文内容。" * 4000
    for index in range(30):
        (skills_dir / f"s{index:02d}.md").write_text(
            f"---\nname: skill-{index:02d}\ndescription: 第 {index} 个技能的一句话说明\n---\n{body}\n",
            encoding="utf-8",
        )
    library = SkillLibrary.from_dir(skills_dir)
    prompt = assemble_system_prompt(
        build_default_registry().list_definitions(), skills=library.index()
    )
    assert "很长的技能正文内容" not in prompt.stable
    assert "- skill-29：第 29 个技能的一句话说明" in prompt.stable
    # 30 个技能总正文约 38 万字符，前缀只多了 30 行索引
    assert len(prompt.stable) < 12000
    assert len(prompt.stable) < len(body)  # 至少小于单个正文
