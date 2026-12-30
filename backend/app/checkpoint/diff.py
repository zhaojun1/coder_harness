"""把 `git diff` 文本解析成 `GET /api/sessions/{id}/diff` 的响应结构（F-23）。"""

from __future__ import annotations

from typing import Any


def _clean_path(raw: str) -> str:
    value = raw.split("\t", 1)[0].strip()
    if value.startswith("a/") or value.startswith("b/"):
        return value[2:]
    return value


def parse_unified_diff(text: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    hunk: dict[str, Any] | None = None

    for line in text.splitlines():
        if line.startswith("diff --git "):
            current = {
                "path": None,
                "old_path": None,
                "change": "modified",
                "additions": 0,
                "deletions": 0,
                "hunks": [],
            }
            files.append(current)
            hunk = None
            continue
        if current is None:
            continue
        if line.startswith("new file mode"):
            current["change"] = "added"
        elif line.startswith("deleted file mode"):
            current["change"] = "deleted"
        elif line.startswith("rename from "):
            current["old_path"] = line[len("rename from ") :].strip()
            current["change"] = "renamed"
        elif line.startswith("rename to "):
            current["path"] = line[len("rename to ") :].strip()
        elif line.startswith("--- "):
            raw = line[4:]
            if raw.strip() == "/dev/null":
                current["change"] = "added"
            else:
                current["old_path"] = _clean_path(raw)
        elif line.startswith("+++ "):
            raw = line[4:]
            if raw.strip() == "/dev/null":
                current["change"] = "deleted"
            else:
                path = _clean_path(raw)
                if current["path"] is None:
                    current["path"] = path
        elif line.startswith("@@ "):
            hunk = {"header": line, "lines": []}
            current["hunks"].append(hunk)
        elif hunk is not None:
            if line.startswith("\\"):
                continue
            if line.startswith("+"):
                current["additions"] += 1
                hunk["lines"].append({"type": "add", "text": line[1:]})
            elif line.startswith("-"):
                current["deletions"] += 1
                hunk["lines"].append({"type": "del", "text": line[1:]})
            elif line.startswith(" "):
                hunk["lines"].append({"type": "context", "text": line[1:]})

    for item in files:
        old_path = item.pop("old_path")
        if item["path"] is None:
            item["path"] = old_path or ""
    return files
