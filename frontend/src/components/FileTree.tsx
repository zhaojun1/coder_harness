import { useEffect, useState } from "react";

import { ApiError, getFileTree } from "../api/client";
import type { FileNode } from "../types/api";

function describe(exc: unknown, fallback: string): string {
  return exc instanceof ApiError ? `${exc.code}: ${exc.message}` : fallback;
}

/** F-42：只读文件树；目录按需展开（每次 depth=1），受保护节点只显示不打开。 */
export default function FileTree({
  sessionId,
  selected,
  onSelect,
}: {
  sessionId: string;
  selected: string | null;
  onSelect: (path: string) => void;
}) {
  const [entries, setEntries] = useState<FileNode[]>([]);
  const [children, setChildren] = useState<Record<string, FileNode[]>>({});
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [error, setError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    setChildren({});
    setExpanded(new Set());
    getFileTree(sessionId, "", 1)
      .then((data) => {
        if (!cancelled) {
          setEntries(data.entries);
        }
      })
      .catch((exc: unknown) => {
        if (!cancelled) {
          setError(describe(exc, "加载文件树失败"));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, reloadKey]);

  async function toggle(node: FileNode) {
    if (node.protected || node.type !== "dir") {
      return;
    }
    if (expanded.has(node.path)) {
      const next = new Set(expanded);
      next.delete(node.path);
      setExpanded(next);
      return;
    }
    setExpanded(new Set(expanded).add(node.path));
    if (!children[node.path]) {
      try {
        const data = await getFileTree(sessionId, node.path, 1);
        setChildren((previous) => ({ ...previous, [node.path]: data.entries }));
      } catch (exc) {
        setError(describe(exc, "展开目录失败"));
      }
    }
  }

  function renderNodes(nodes: FileNode[], depth: number) {
    return nodes.map((node) => (
      <li key={node.path}>
        <button
          type="button"
          className={`file-node ${node.type} ${
            node.path === selected ? "active" : ""
          } ${node.protected ? "protected" : ""}`}
          style={{ paddingLeft: 6 + depth * 12 }}
          onClick={() => {
            if (node.type === "dir") {
              void toggle(node);
            } else if (!node.protected) {
              onSelect(node.path);
            }
          }}
          disabled={node.protected}
          title={node.protected ? "命中只读保护名单，不可查看" : node.path}
        >
          {node.protected
            ? "🔒"
            : node.type === "dir"
              ? expanded.has(node.path)
                ? "▾"
                : "▸"
              : "·"}{" "}
          {node.name}
        </button>
        {node.type === "dir" &&
          expanded.has(node.path) &&
          children[node.path] && (
            <ul>{renderNodes(children[node.path], depth + 1)}</ul>
          )}
      </li>
    ));
  }

  return (
    <div className="file-tree">
      <div className="file-tree-head">
        <span className="hint">只读</span>
        <button
          type="button"
          onClick={() => setReloadKey((value) => value + 1)}
        >
          刷新
        </button>
      </div>
      {error && <p className="error">{error}</p>}
      {entries.length === 0 && !error ? (
        <p className="hint">空目录</p>
      ) : (
        <ul>{renderNodes(entries, 0)}</ul>
      )}
    </div>
  );
}
