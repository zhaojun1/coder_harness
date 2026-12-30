"""todo_write 工具（F-31）：全量覆盖任务清单，供动态后缀与前端面板展示。"""

from __future__ import annotations

from typing import Any

from app.tools.base import ToolContext, ToolDefinition, ToolOutput

TODO_STATUSES = ("pending", "in_progress", "completed", "cancelled")


class TodoWriteTool:
    name = "todo_write"
    risk = "readonly"

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "维护当前任务清单（全量覆盖，每次传完整清单）。"
                "同一时刻最多一个 in_progress；开始 / 完成一项时及时更新。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "description": "完整的任务清单",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string"},
                                "content": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": list(TODO_STATUSES),
                                },
                            },
                            "required": ["id", "content", "status"],
                        },
                    }
                },
                "required": ["items"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        raw_items = args.get("items")
        if not isinstance(raw_items, list):
            return ToolOutput(ok=False, text="items 必须是任务数组")
        normalized: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        in_progress = 0
        for index, item in enumerate(raw_items):
            if not isinstance(item, dict):
                return ToolOutput(ok=False, text=f"items[{index}] 必须是对象")
            item_id = item.get("id")
            content = item.get("content")
            status = item.get("status")
            if not isinstance(item_id, str) or not item_id.strip():
                return ToolOutput(ok=False, text=f"items[{index}].id 必须是非空字符串")
            if not isinstance(content, str) or not content.strip():
                return ToolOutput(
                    ok=False, text=f"items[{index}].content 必须是非空字符串"
                )
            if status not in TODO_STATUSES:
                return ToolOutput(
                    ok=False,
                    text=(
                        f"items[{index}].status 只能是 "
                        + " / ".join(TODO_STATUSES)
                    ),
                )
            if item_id in seen_ids:
                return ToolOutput(ok=False, text=f"任务 id 重复：{item_id}")
            seen_ids.add(item_id)
            if status == "in_progress":
                in_progress += 1
            normalized.append(
                {"id": item_id, "content": content, "status": str(status)}
            )
        if in_progress > 1:
            return ToolOutput(
                ok=False, text="同一时刻最多一个 in_progress，请把其他项改为 pending"
            )
        lines = [
            f"- [{item['status']}] {item['id']}：{item['content']}"
            for item in normalized
        ]
        text = f"已更新任务清单（{len(normalized)} 项）"
        if lines:
            text += "\n" + "\n".join(lines)
        return ToolOutput(ok=True, text=text, meta={"todo_items": normalized})
