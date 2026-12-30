import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useParams } from "react-router-dom";

import {
  ApiError,
  decideApproval,
  getCost,
  getSession,
  interruptTurn,
  listEvents,
  openEventStream,
  sendMessage,
  switchSandboxMode,
  type ConnectionState,
} from "../api/client";
import ApprovalModal from "../components/ApprovalModal";
import ChatStream from "../components/ChatStream";
import Composer from "../components/Composer";
import CostPanel from "../components/CostPanel";
import DiffPanel from "../components/DiffPanel";
import FileTree from "../components/FileTree";
import FileViewer from "../components/FileViewer";
import StatusBar from "../components/StatusBar";
import TerminalView from "../components/TerminalView";
import TodoPanel from "../components/TodoPanel";
import TracePanel from "../components/TracePanel";
import { projectChat } from "../projection";
import type { CostResponse, SandboxMode, Session } from "../types/api";
import type { Event } from "../types/events";

function describe(exc: unknown, fallback: string): string {
  return exc instanceof ApiError ? `${exc.code}: ${exc.message}` : fallback;
}

/**
 * 工作台（F-02 / F-03）：先连流再拉历史，按 seq 合并去重；
 * 界面完全由事件推导，刷新后能从事件日志重建。
 */
export default function WorkbenchPage() {
  const { sessionId } = useParams();
  const [session, setSession] = useState<Session | null>(null);
  const [events, setEvents] = useState<Map<number, Event>>(new Map());
  const [connection, setConnection] = useState<ConnectionState>("connecting");
  const [error, setError] = useState<string | null>(null);
  const [interrupting, setInterrupting] = useState(false);
  const [costSeed, setCostSeed] = useState<CostResponse | null>(null);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const lastSeqRef = useRef(0);

  const merge = useCallback((incoming: Event[]) => {
    if (incoming.length === 0) {
      return;
    }
    setEvents((previous) => {
      const next = new Map(previous);
      for (const event of incoming) {
        next.set(event.seq, event);
      }
      return next;
    });
    for (const event of incoming) {
      lastSeqRef.current = Math.max(lastSeqRef.current, event.seq);
    }
  }, []);

  useEffect(() => {
    if (!sessionId) {
      return;
    }
    let cancelled = false;
    lastSeqRef.current = 0;
    setEvents(new Map());
    setSession(null);
    setError(null);
    setSelectedFile(null);

    getSession(sessionId)
      .then((loaded) => {
        if (!cancelled) {
          setSession(loaded);
        }
      })
      .catch((exc: unknown) => {
        if (!cancelled) {
          setError(describe(exc, "加载会话失败"));
        }
      });

    // 先连流再拉历史：两者之间新落的事件不会丢，重复的 seq 覆盖去重
    const close = openEventStream(
      sessionId,
      (event) => {
        if (cancelled) {
          return;
        }
        const known = lastSeqRef.current;
        merge([event]);
        if (event.seq > known + 1) {
          // 兜底：EventSource 重连会自动带 Last-Event-ID 由服务端补发（F-04），
          // 真出现空洞时再回事件列表补齐
          void listEvents(sessionId, known)
            .then((data) => {
              if (!cancelled) {
                merge(data.items);
              }
            })
            .catch(() => undefined);
        }
      },
      (state) => {
        if (!cancelled) {
          setConnection(state);
        }
      },
    );

    void listEvents(sessionId, 0)
      .then((data) => {
        if (!cancelled) {
          merge(data.items);
        }
      })
      .catch((exc: unknown) => {
        if (!cancelled) {
          setError(describe(exc, "加载事件失败"));
        }
      });

    return () => {
      cancelled = true;
      close();
    };
  }, [sessionId, merge]);

  // F-37：预算配置来自服务端；还没跑过轮次（没有 budget/updated 事件）时用 /cost 兜底
  useEffect(() => {
    if (!sessionId) {
      return;
    }
    let cancelled = false;
    setCostSeed(null);
    void getCost(sessionId)
      .then((data) => {
        if (!cancelled) {
          setCostSeed(data);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  const view = useMemo(() => projectChat([...events.values()]), [events]);

  const cost = view.cost.updated
    ? { ...view.cost, hasBudget: true }
    : costSeed
      ? {
          ...view.cost,
          budgetUsd: costSeed.budget_usd,
          remainingUsd: costSeed.remaining_usd,
          hasBudget: true,
        }
      : { ...view.cost, hasBudget: false };

  // 轮次收尾（完成 / 中断 / 失败）后解除"中断中"，状态以事件为准
  useEffect(() => {
    if (view.turn !== "running") {
      setInterrupting(false);
    }
  }, [view.turn]);

  async function handleSend(content: string) {
    if (!sessionId) {
      return;
    }
    setError(null);
    try {
      await sendMessage(sessionId, content);
    } catch (exc) {
      setError(describe(exc, "发送失败"));
    }
  }

  async function handleInterrupt() {
    if (!sessionId) {
      return;
    }
    setError(null);
    setInterrupting(true);
    try {
      await interruptTurn(sessionId);
    } catch (exc) {
      setError(describe(exc, "中断失败"));
      setInterrupting(false);
    }
  }

  async function handleSwitchMode(mode: SandboxMode, reason: string) {
    if (!sessionId) {
      return;
    }
    setError(null);
    try {
      // 切换成功与否都靠 sandbox/mode_changed 事件回到界面，这里不自己改状态
      await switchSandboxMode(sessionId, mode, {
        confirm: mode === "host",
        reason,
      });
    } catch (exc) {
      setError(describe(exc, "切换沙箱模式失败"));
      throw exc;
    }
  }

  async function handleApprovalDecision(
    decision: "approve" | "reject",
    options: { scope?: "once" | "pattern"; note?: string },
  ) {
    if (!sessionId || !view.pendingApproval) {
      return;
    }
    setError(null);
    try {
      await decideApproval(
        sessionId,
        view.pendingApproval.approvalId,
        decision,
        options,
      );
    } catch (exc) {
      setError(describe(exc, "提交审批失败"));
    }
  }

  if (!session) {
    return error ? <p className="error">{error}</p> : <p className="hint">加载中…</p>;
  }

  // 连接断开时禁止发送（docs/07-frontend.md 第 5 节）
  const sending = view.turn === "running" || connection !== "connected";
  // 轮次进行中服务端也会拒（409），这里先禁用入口
  const switchDisabled = sending;
  const canInterrupt = view.turn === "running" && connection === "connected" && !interrupting;

  return (
    <section className="workbench">
      <header className="workbench-head">
        <h2>{session.title || "未命名会话"}</h2>
        <StatusBar
          sandboxMode={view.sandboxMode}
          connection={connection}
          turn={view.turn}
          switchDisabled={switchDisabled}
          interrupting={interrupting}
          budgetUsd={cost.hasBudget ? cost.budgetUsd : undefined}
          remainingUsd={cost.hasBudget ? cost.remainingUsd : undefined}
          onSwitchMode={handleSwitchMode}
        />
      </header>
      <p className="workbench-meta">
        工作区：{session.workdir} · 已记录事件：{view.lastSeq}
      </p>
      {error && <p className="error">{error}</p>}
      {view.alerts.length > 0 && (
        <div className="alerts">
          {view.alerts.map((alert) => (
            <p key={alert.kind} className={`alert ${alert.level}`}>
              {alert.message}
            </p>
          ))}
        </div>
      )}
      {view.approvalNotice && <p className="hint">{view.approvalNotice}</p>}
      {view.turn === "interrupted" && (
        <p className="hint">已中断：已做的改动保留在工作区，没有自动回滚。</p>
      )}
      {view.pendingApproval && (
        <ApprovalModal
          key={view.pendingApproval.approvalId}
          approval={view.pendingApproval}
          onDecide={handleApprovalDecision}
        />
      )}
      <div className="workbench-body">
        <div className="workbench-chat">
          <TodoPanel items={view.todos} />
          <ChatStream items={view.items} />
          <Composer
            disabled={sending}
            onSend={handleSend}
            onInterrupt={handleInterrupt}
            canInterrupt={canInterrupt}
          />
        </div>
        <div className="workbench-side">
          <CostPanel cost={cost} hasBudget={cost.hasBudget} />
          <TracePanel key={sessionId} sessionId={sessionId ?? ""} turnState={view.turn} />
          <section className="file-panel">
            <h3>文件（只读）</h3>
            <div className="file-browse">
              <FileTree
                key={sessionId}
                sessionId={sessionId ?? ""}
                selected={selectedFile}
                onSelect={setSelectedFile}
              />
              {selectedFile && (
                <FileViewer
                  key={`${sessionId}:${selectedFile}`}
                  sessionId={sessionId ?? ""}
                  path={selectedFile}
                />
              )}
            </div>
          </section>
          <section className="terminal-panel">
            <h3>终端（只读）</h3>
            <TerminalView key={sessionId} sessionId={sessionId ?? ""} />
          </section>
          <DiffPanel
            key={sessionId}
            sessionId={sessionId ?? ""}
            groups={view.diffs}
            disabled={view.turn === "running"}
          />
        </div>
      </div>
    </section>
  );
}
