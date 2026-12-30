import type { SandboxMode, TodoItem, TodoStatus } from "./types/api";
import type { Event } from "./types/events";

/**
 * 事件 → 界面投影（F-63 的基础）：纯函数，同样的事件序列得到同样的界面。
 * 前端不是事实源，刷新后靠事件日志完整重建（docs/07-frontend.md 第 1、4 节）。
 */

export type ToolStatus =
  | "requested"
  | "awaiting_approval"
  | "running"
  | "ok"
  | "failed"
  | "blocked";
export type TurnState = "idle" | "running" | "finished" | "failed" | "interrupted";

export interface MessageView {
  kind: "user" | "assistant";
  seq: number;
  text: string;
  step?: number;
}

export interface ToolView {
  kind: "tool";
  seq: number;
  toolCallId: string;
  name: string;
  args: unknown;
  risk: string;
  status: ToolStatus;
  durationMs?: number;
  summary?: string;
  truncated?: boolean;
  blocker?: string;
  reason?: string;
  cancelled?: boolean;
}

export interface ErrorView {
  kind: "error";
  seq: number;
  code: string;
  message: string;
}

export type AlertKind =
  | "budget"
  | "sandbox"
  | "loop"
  | "trim"
  | "summary"
  | "blocked";
export type AlertLevel = "info" | "warn" | "error";

export interface AlertView {
  kind: AlertKind;
  seq: number;
  level: AlertLevel;
  message: string;
}

export type ChatItem = MessageView | ToolView | ErrorView;

export interface ApprovalView {
  approvalId: string;
  toolCallId: string;
  kind: string;
  target: string;
  risk: string;
  reason: string;
  expiresAt: string;
  seq: number;
}

/** 每轮检查点对应的 Diff 分组（F-23 / F-24）；只存摘要，文件内容由接口拉取 */
export interface DiffGroupView {
  checkpointId: string;
  turnId: string;
  filesChanged: number;
  seq: number;
  rolledBack: boolean;
  restoredFiles?: number;
  review?: "accepted" | "rejected";
}

/** F-37：成本视图；token / 步数 / 压缩次数由事件逐条累加，预算字段来自 budget/updated */
export interface CostView {
  sessionUsd: number;
  turnUsd: number;
  budgetUsd: number;
  remainingUsd: number;
  inputTokens: number;
  cachedTokens: number;
  outputTokens: number;
  steps: number;
  trims: number;
  skills: number;
  updated: boolean;
}

export interface ChatView {
  items: ChatItem[];
  turn: TurnState;
  stopReason?: string;
  lastSeq: number;
  sandboxMode: SandboxMode;
  pendingApproval?: ApprovalView;
  approvalNotice?: string;
  diffs: DiffGroupView[];
  todos: TodoItem[];
  cost: CostView;
  alerts: AlertView[];
}

const TERMINAL: ToolStatus[] = ["ok", "failed", "blocked"];

function payloadOf(event: Event): Record<string, unknown> {
  return event.payload as Record<string, unknown>;
}

function formatBudget(unit: string, value: number): string {
  if (unit === "usd") {
    return `$${value.toFixed(4)}`;
  }
  return `${value} tokens`;
}

export function projectChat(events: Event[]): ChatView {
  const ordered = [...events].sort((left, right) => left.seq - right.seq);
  const items: ChatItem[] = [];
  const toolIndex = new Map<string, ToolView>();
  // 流式回复按 轮次+步骤 归并：增量先拼进气泡，assistant/message 再定稿
  const streamingIndex = new Map<string, MessageView>();
  let turn: TurnState = "idle";
  let stopReason: string | undefined;
  let lastSeq = 0;
  let sandboxMode: SandboxMode = "container";
  let pendingApproval: ApprovalView | undefined;
  let approvalNotice: string | undefined;
  const diffs: DiffGroupView[] = [];
  let todos: TodoItem[] = [];
  const cost: CostView = {
    sessionUsd: 0,
    turnUsd: 0,
    budgetUsd: 0,
    remainingUsd: 0,
    inputTokens: 0,
    cachedTokens: 0,
    outputTokens: 0,
    steps: 0,
    trims: 0,
    skills: 0,
    updated: false,
  };
  const alerts: AlertView[] = [];
  const pushAlert = (alert: AlertView) => {
    const index = alerts.findIndex((item) => item.kind === alert.kind);
    if (index >= 0) {
      alerts[index] = alert;
    } else {
      alerts.push(alert);
    }
  };

  for (const event of ordered) {
    const payload = payloadOf(event);
    lastSeq = Math.max(lastSeq, event.seq);

    switch (event.type) {
      case "session/created":
        sandboxMode = payload.sandbox_mode === "host" ? "host" : "container";
        break;
      case "sandbox/mode_changed":
        // 模式以事件为准：切换成功与否都只看服务端落的事件
        sandboxMode = payload.to === "host" ? "host" : "container";
        break;
      case "user/message":
        items.push({ kind: "user", seq: event.seq, text: String(payload.content ?? "") });
        break;
      case "assistant/text_delta": {
        const key = `${String(payload.turn_id ?? "")}-${Number(payload.step ?? 0)}`;
        const delta = String(payload.delta ?? "");
        const current = streamingIndex.get(key);
        if (current) {
          current.text += delta;
        } else {
          const view: MessageView = {
            kind: "assistant",
            // 保持首个增量事件的 seq：后续增量不改它，React key 才稳定
            seq: event.seq,
            step: Number(payload.step ?? 0),
            text: delta,
          };
          streamingIndex.set(key, view);
          items.push(view);
        }
        break;
      }
      case "assistant/message": {
        const key = `${String(payload.turn_id ?? "")}-${Number(payload.step ?? 0)}`;
        const current = streamingIndex.get(key);
        if (current) {
          // 定稿以完整回复为准（中断的流没有这一步，气泡停在已收到的部分）
          current.text = String(payload.content ?? "");
        } else {
          items.push({
            kind: "assistant",
            seq: event.seq,
            step: Number(payload.step ?? 0),
            text: String(payload.content ?? ""),
          });
        }
        const usage = payload.usage as Record<string, unknown> | undefined;
        if (usage) {
          cost.inputTokens += Number(usage.input_tokens ?? 0);
          cost.cachedTokens += Number(usage.cached_tokens ?? 0);
          cost.outputTokens += Number(usage.output_tokens ?? 0);
          cost.steps += 1;
        }
        break;
      }
      case "tool/call_requested": {
        const toolCallId = String(payload.tool_call_id);
        const view: ToolView = {
          kind: "tool",
          seq: event.seq,
          toolCallId,
          name: String(payload.name ?? ""),
          args: payload.args,
          risk: String(payload.risk ?? ""),
          status: "requested",
        };
        toolIndex.set(toolCallId, view);
        items.push(view);
        break;
      }
      case "tool/call_started": {
        const view = toolIndex.get(String(payload.tool_call_id));
        // 卡片状态只能按 requested → started → finished|blocked 前进，不可回退
        if (view && !TERMINAL.includes(view.status)) {
          view.status = "running";
        }
        break;
      }
      case "tool/call_finished": {
        const view = toolIndex.get(String(payload.tool_call_id));
        if (view && !TERMINAL.includes(view.status)) {
          view.status = payload.ok ? "ok" : "failed";
          view.durationMs = Number(payload.duration_ms ?? 0);
          view.summary = String(payload.output_summary ?? "");
          view.truncated = Boolean(payload.truncated);
          // F-06：被中断取消的工具不是业务失败，卡片上单独标出来
          view.cancelled = payload.reason === "cancelled";
        }
        break;
      }
      case "tool/call_blocked": {
        const view = toolIndex.get(String(payload.tool_call_id));
        if (view && !TERMINAL.includes(view.status)) {
          view.status = "blocked";
          view.blocker = String(payload.blocker ?? "");
          view.reason = String(payload.reason ?? "");
        }
        pushAlert({
          kind: "blocked",
          seq: event.seq,
          level: "warn",
          message: `工具 ${view?.name ?? ""} 被拦截（${String(payload.blocker ?? "")}）：${String(payload.reason ?? "")}`,
        });
        break;
      }
      case "approval/requested": {
        pendingApproval = {
          approvalId: String(payload.approval_id ?? ""),
          toolCallId: String(payload.tool_call_id ?? ""),
          kind: String(payload.kind ?? ""),
          target: String(payload.target ?? ""),
          risk: String(payload.risk ?? ""),
          reason: String(payload.reason ?? ""),
          expiresAt: String(payload.expires_at ?? ""),
          seq: event.seq,
        };
        approvalNotice = undefined;
        const tool = toolIndex.get(pendingApproval.toolCallId);
        if (tool && !TERMINAL.includes(tool.status)) {
          tool.status = "awaiting_approval";
        }
        break;
      }
      case "approval/decided": {
        const approvalId = String(payload.approval_id ?? "");
        if (pendingApproval?.approvalId === approvalId) {
          const tool = toolIndex.get(pendingApproval.toolCallId);
          if (tool && tool.status === "awaiting_approval") {
            tool.status = "requested";
          }
          pendingApproval = undefined;
        }
        break;
      }
      case "approval/expired": {
        const approvalId = String(payload.approval_id ?? "");
        if (pendingApproval?.approvalId === approvalId) {
          const tool = toolIndex.get(pendingApproval.toolCallId);
          if (tool && tool.status === "awaiting_approval") {
            tool.status = "requested";
          }
          pendingApproval = undefined;
        }
        approvalNotice = "审批超时，已按拒绝处理";
        break;
      }
      case "checkpoint/created": {
        diffs.push({
          checkpointId: String(payload.checkpoint_id ?? ""),
          turnId: String(payload.turn_id ?? ""),
          filesChanged: Number(payload.files_changed ?? 0),
          seq: event.seq,
          rolledBack: false,
        });
        break;
      }
      case "checkpoint/rolled_back": {
        const group =
          diffs.find((item) => item.checkpointId === String(payload.checkpoint_id ?? "")) ??
          [...diffs]
            .reverse()
            .find((item) => item.turnId === String(payload.turn_id ?? ""));
        if (group) {
          group.rolledBack = true;
          group.restoredFiles = Number(payload.restored_files ?? 0);
        }
        break;
      }
      case "review/decided": {
        const group =
          diffs.find((item) => item.checkpointId === String(payload.checkpoint_id ?? "")) ??
          [...diffs]
            .reverse()
            .find((item) => item.turnId === String(payload.turn_id ?? ""));
        if (group) {
          group.review = payload.decision === "accept" ? "accepted" : "rejected";
        }
        break;
      }
      case "todo/updated": {
        const items = Array.isArray(payload.items) ? payload.items : [];
        todos = items.map((item) => {
          const raw = item as Record<string, unknown>;
          const status = String(raw.status ?? "pending");
          return {
            id: String(raw.id ?? ""),
            content: String(raw.content ?? ""),
            status: (
              ["pending", "in_progress", "completed", "cancelled"].includes(status)
                ? status
                : "pending"
            ) as TodoStatus,
          };
        });
        break;
      }
      case "context/trimmed": {
        cost.trims += 1;
        const strategies = String(payload.strategy ?? "")
          .split("+")
          .filter(Boolean);
        if (strategies.includes("loop")) {
          pushAlert({
            kind: "loop",
            seq: event.seq,
            level: "warn",
            message: "检测到同一工具重复调用（死循环征兆），已注入提醒",
          });
        }
        if (strategies.some((item) => item !== "loop")) {
          pushAlert({
            kind: "trim",
            seq: event.seq,
            level: "info",
            message: `上下文已规则裁剪（${strategies.join(" + ")}）`,
          });
        }
        break;
      }
      case "context/summarized": {
        const passed = Boolean(payload.self_check_passed ?? true);
        const before = Number(payload.before_tokens ?? 0);
        const after = Number(payload.after_tokens ?? 0);
        pushAlert({
          kind: "summary",
          seq: event.seq,
          level: passed ? "info" : "warn",
          message: passed
            ? `上下文已摘要压缩（${before} → ${after} tokens）`
            : "上下文摘要未通过自检，已保留原上下文",
        });
        break;
      }
      case "context/skill_loaded":
        cost.skills += 1;
        break;
      case "budget/updated":
        cost.sessionUsd = Number(payload.session_total_usd ?? 0);
        cost.turnUsd = Number(payload.turn_usd ?? 0);
        cost.budgetUsd = Number(payload.budget_usd ?? 0);
        cost.remainingUsd = Number(payload.remaining_usd ?? 0);
        cost.updated = true;
        break;
      case "budget/exceeded": {
        const action = String(payload.action ?? "");
        const unit = String(payload.unit ?? "");
        const limit = Number(payload.limit ?? 0);
        const actual = Number(payload.actual ?? 0);
        pushAlert({
          kind: "budget",
          seq: event.seq,
          level: action === "stop" ? "error" : "warn",
          message:
            action === "stop"
              ? `预算超限，已停止（实际 ${formatBudget(unit, actual)} / 上限 ${formatBudget(unit, limit)}）`
              : `预算预警：已接近上限（实际 ${formatBudget(unit, actual)} / 上限 ${formatBudget(unit, limit)}）`,
        });
        break;
      }
      case "sandbox/error":
        pushAlert({
          kind: "sandbox",
          seq: event.seq,
          level: "error",
          message: `沙箱异常（${String(payload.kind ?? "")}）：${String(payload.message ?? "")}`,
        });
        break;
      case "turn/started":
        turn = "running";
        break;
      case "turn/finished":
        turn = "finished";
        stopReason = String(payload.stop_reason ?? "");
        break;
      case "turn/interrupted":
        // 保留已渲染内容，只改状态（docs/07-frontend.md 第 4 节）
        turn = "interrupted";
        stopReason = "interrupted";
        break;
      case "turn/failed":
        turn = "failed";
        items.push({
          kind: "error",
          seq: event.seq,
          code: String(payload.error_code ?? ""),
          message: String(payload.message ?? ""),
        });
        break;
      default:
        break;
    }
  }

  return {
    items,
    turn,
    stopReason,
    lastSeq,
    sandboxMode,
    pendingApproval,
    approvalNotice,
    diffs,
    todos,
    cost,
    alerts,
  };
}
