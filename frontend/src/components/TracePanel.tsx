import { useCallback, useEffect, useMemo, useState } from "react";

import { ApiError, getTrace } from "../api/client";
import type { TurnState } from "../projection";
import type { Span } from "../types/api";

function describe(exc: unknown, fallback: string): string {
  return exc instanceof ApiError ? `${exc.code}: ${exc.message}` : fallback;
}

function summarizeAttrs(span: Span): string {
  const attrs = span.attrs ?? {};
  const parts: string[] = [];
  if (typeof attrs.model === "string") {
    parts.push(`model=${attrs.model}`);
  }
  if (typeof attrs.tool_name === "string") {
    parts.push(`tool=${attrs.tool_name}`);
  }
  if (typeof attrs.step === "number") {
    parts.push(`step=${attrs.step}`);
  }
  if (typeof attrs.status === "string") {
    parts.push(`status=${attrs.status}`);
  }
  if (typeof attrs.stop_reason === "string" && attrs.stop_reason) {
    parts.push(`stop=${attrs.stop_reason}`);
  }
  if (typeof attrs.input_tokens === "number" || typeof attrs.output_tokens === "number") {
    parts.push(
      `tokens=${attrs.input_tokens ?? 0}/${attrs.cached_tokens ?? 0}/${attrs.output_tokens ?? 0}`,
    );
  }
  if (attrs.ok === false) {
    parts.push(
      typeof attrs.error_code === "string" && attrs.error_code
        ? `error=${attrs.error_code}`
        : "ok=false",
    );
  }
  if (attrs.blocked === true) {
    parts.push(`blocked=${String(attrs.blocker ?? "")}`);
  }
  return parts.join(" · ");
}

interface SpanNode {
  span: Span;
  children: SpanNode[];
}

function buildTree(spans: Span[]): SpanNode[] {
  const nodes = new Map<string, SpanNode>();
  for (const span of spans) {
    nodes.set(span.span_id, { span, children: [] });
  }
  const roots: SpanNode[] = [];
  for (const span of spans) {
    const node = nodes.get(span.span_id)!;
    const parent = span.parent_id ? nodes.get(span.parent_id) : undefined;
    if (parent) {
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  }
  return roots;
}

function SpanTree({ nodes, depth = 0 }: { nodes: SpanNode[]; depth?: number }) {
  return (
    <ul className="trace-tree">
      {nodes.map((node) => (
        <li key={node.span.span_id} className="trace-node">
          <div className="trace-row" style={{ paddingLeft: depth * 14 }}>
            <span className="trace-name">{node.span.name}</span>
            <span className="trace-duration">{node.span.duration_ms} ms</span>
            <span className="trace-attrs">{summarizeAttrs(node.span)}</span>
            <span className="trace-time">{node.span.start.slice(11, 19)}</span>
          </div>
          {node.children.length > 0 && (
            <SpanTree nodes={node.children} depth={depth + 1} />
          )}
        </li>
      ))}
    </ul>
  );
}

/**
 * F-38 / F-44 Trace 面板：按轮次回放 span 树（turn → step → model / tool）。
 * 数据来自事件日志配套的 spans 表，刷新页面后仍可回放。
 */
export default function TracePanel({
  sessionId,
  turnState,
}: {
  sessionId: string;
  turnState: TurnState;
}) {
  const [spans, setSpans] = useState<Span[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [selectedTurn, setSelectedTurn] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);

  const load = useCallback(() => {
    if (!sessionId) {
      return;
    }
    let cancelled = false;
    setError(null);
    getTrace(sessionId)
      .then((items) => {
        if (!cancelled) {
          setSpans(items);
        }
      })
      .catch((exc: unknown) => {
        if (!cancelled) {
          setError(describe(exc, "加载 Trace 失败"));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  useEffect(() => {
    setSelectedTurn(null);
    return load();
  }, [load, reloadKey]);

  // 轮次收尾后刷新一次，不需要每来一条事件都重拉
  useEffect(() => {
    if (turnState !== "running") {
      return load();
    }
    return undefined;
  }, [turnState, load]);

  const turns = useMemo(() => {
    const order: string[] = [];
    const groups = new Map<string, Span[]>();
    for (const span of spans) {
      if (!groups.has(span.turn_id)) {
        order.push(span.turn_id);
        groups.set(span.turn_id, []);
      }
      groups.get(span.turn_id)!.push(span);
    }
    return order.reverse().map((turnId) => ({
      turnId,
      spans: groups.get(turnId) ?? [],
    }));
  }, [spans]);

  const activeTurn =
    turns.find((item) => item.turnId === selectedTurn) ?? turns[0];

  return (
    <section className="trace-panel">
      <div className="trace-head">
        <h3>Trace 回放</h3>
        <button type="button" onClick={() => setReloadKey((value) => value + 1)}>
          刷新
        </button>
      </div>
      {error && <p className="error">{error}</p>}
      {turns.length === 0 && <p className="hint">暂无 trace（发送消息后生成）。</p>}
      {turns.length > 0 && (
        <>
          <div className="trace-turns">
            {turns.map((item, index) => (
              <button
                key={item.turnId}
                type="button"
                className={
                  item.turnId === activeTurn?.turnId ? "trace-turn active" : "trace-turn"
                }
                onClick={() => setSelectedTurn(item.turnId)}
                title={item.turnId}
              >
                轮次 {turns.length - index}（{item.spans.length} span）
              </button>
            ))}
          </div>
          {activeTurn && <SpanTree nodes={buildTree(activeTurn.spans)} />}
        </>
      )}
    </section>
  );
}
