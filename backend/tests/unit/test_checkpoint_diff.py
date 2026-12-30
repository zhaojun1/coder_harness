"""F-23：把 git diff 文本解析成前端 Diff 结构。"""

from __future__ import annotations

from app.checkpoint.diff import parse_unified_diff


SAMPLE = """diff --git a/src/a.py b/src/a.py
index 111..222 100644
--- a/src/a.py
+++ b/src/a.py
@@ -1,3 +1,4 @@
 line1
-old
+new
+extra
 line3
diff --git a/added.txt b/added.txt
new file mode 100644
index 0000000..333
--- /dev/null
+++ b/added.txt
@@ -0,0 +1,2 @@
+hello
+world
diff --git a/gone.txt b/gone.txt
deleted file mode 100644
index 444..000
--- a/gone.txt
+++ /dev/null
@@ -1 +0,0 @@
-bye
diff --git a/old.txt b/new.txt
similarity index 90%
rename from old.txt
rename to new.txt
index 555..666 100644
--- a/old.txt
+++ b/new.txt
@@ -1 +1 @@
-was
+now
"""


def test_parse_unified_diff_handles_add_modify_delete_rename():
    files = parse_unified_diff(SAMPLE)
    by_path = {item["path"]: item for item in files}

    modified = by_path["src/a.py"]
    assert modified["change"] == "modified"
    assert (modified["additions"], modified["deletions"]) == (2, 1)
    assert modified["hunks"][0]["header"].startswith("@@ -1,3 +1,4 @@")
    assert modified["hunks"][0]["lines"] == [
        {"type": "context", "text": "line1"},
        {"type": "del", "text": "old"},
        {"type": "add", "text": "new"},
        {"type": "add", "text": "extra"},
        {"type": "context", "text": "line3"},
    ]

    added = by_path["added.txt"]
    assert added["change"] == "added"
    assert (added["additions"], added["deletions"]) == (2, 0)

    deleted = by_path["gone.txt"]
    assert deleted["change"] == "deleted"
    assert (deleted["additions"], deleted["deletions"]) == (0, 1)

    renamed = by_path["new.txt"]
    assert renamed["change"] == "renamed"
    assert (renamed["additions"], renamed["deletions"]) == (1, 1)
    assert renamed["hunks"][0]["lines"] == [
        {"type": "del", "text": "was"},
        {"type": "add", "text": "now"},
    ]


def test_parse_unified_diff_empty_is_empty_list():
    assert parse_unified_diff("") == []
