import type {
  Approval,
  Checkpoint,
  CostResponse,
  DiffResponse,
  FileContentResponse,
  FileTreeResponse,
  ReviewResponse,
  RollbackResponse,
  SandboxMode,
  Session,
  SessionListResponse,
  Span,
  TerminalOutputFrame,
  TraceResponse,
} from "../types/api";
import type { Event, EventsResponse, SendMessageResponse } from "../types/events";

export class ApiError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(
      body?.error?.code ?? "INTERNAL_ERROR",
      body?.error?.message ?? `请求失败（HTTP ${response.status}）`,
      response.status,
    );
  }
  return (await response.json()) as T;
}

export async function listSessions(): Promise<Session[]> {
  const data = await request<SessionListResponse>("/api/sessions");
  return data.items;
}

export async function getSession(id: string): Promise<Session> {
  return request<Session>(`/api/sessions/${id}`);
}

export async function createSession(
  workdir: string,
  title: string,
): Promise<Session> {
  return request<Session>("/api/sessions", {
    method: "POST",
    body: JSON.stringify({ workdir, title }),
  });
}

export async function sendMessage(
  sessionId: string,
  content: string,
): Promise<SendMessageResponse> {
  return request<SendMessageResponse>(`/api/sessions/${sessionId}/messages`, {
    method: "POST",
    body: JSON.stringify({ content, attachments: [] }),
  });
}

export async function listEvents(
  sessionId: string,
  afterSeq = 0,
): Promise<EventsResponse> {
  return request<EventsResponse>(
    `/api/sessions/${sessionId}/events?after_seq=${afterSeq}`,
  );
}

/** F-06：中断进行中的轮次；没有进行中的轮次时服务端返回 404 NO_ACTIVE_TURN。 */
export async function interruptTurn(
  sessionId: string,
): Promise<{ turn_id: string; interrupted: boolean }> {
  return request<{ turn_id: string; interrupted: boolean }>(
    `/api/sessions/${sessionId}/interrupt`,
    { method: "POST" },
  );
}

export interface SandboxModeResponse {
  mode: SandboxMode;
  changed_at?: string;
}

export async function getSandboxMode(sessionId: string): Promise<SandboxMode> {
  const data = await request<SandboxModeResponse>(
    `/api/sessions/${sessionId}/sandbox-mode`,
  );
  return data.mode;
}

/** 切到信任模式必须 confirm=true 且带理由，否则服务端返回 400 CONFIRM_REQUIRED。 */
export async function switchSandboxMode(
  sessionId: string,
  mode: SandboxMode,
  options: { confirm?: boolean; reason?: string } = {},
): Promise<SandboxModeResponse> {
  return request<SandboxModeResponse>(
    `/api/sessions/${sessionId}/sandbox-mode`,
    {
      method: "POST",
      body: JSON.stringify({
        mode,
        confirm: options.confirm ?? false,
        reason: options.reason ?? "",
      }),
    },
  );
}

export interface ApprovalDecisionResponse {
  approval_id: string;
  status: string;
  scope?: string | null;
  decided_at?: string | null;
}

export async function listApprovals(
  sessionId: string,
  status = "pending",
): Promise<Approval[]> {
  const data = await request<{ items: Approval[] }>(
    `/api/sessions/${sessionId}/approvals?status=${encodeURIComponent(status)}`,
  );
  return data.items;
}

export async function decideApproval(
  sessionId: string,
  approvalId: string,
  decision: "approve" | "reject",
  options: { scope?: "once" | "pattern"; note?: string } = {},
): Promise<ApprovalDecisionResponse> {
  return request<ApprovalDecisionResponse>(
    `/api/sessions/${sessionId}/approvals/${approvalId}`,
    {
      method: "POST",
      body: JSON.stringify({
        decision,
        scope: decision === "approve" ? options.scope ?? "once" : undefined,
        note: options.note,
      }),
    },
  );
}

/** F-23：读取某轮（或最新检查点）的 Diff。 */
export async function getDiff(
  sessionId: string,
  turnId?: string,
): Promise<DiffResponse> {
  const query = turnId ? `?turn_id=${encodeURIComponent(turnId)}` : "";
  return request<DiffResponse>(`/api/sessions/${sessionId}/diff${query}`);
}

/** F-23：接受或拒绝某轮改动；拒绝会触发回滚。 */
export async function reviewTurn(
  sessionId: string,
  turnId: string,
  decision: "accept" | "reject",
): Promise<ReviewResponse> {
  return request<ReviewResponse>(
    `/api/sessions/${sessionId}/turns/${encodeURIComponent(turnId)}/review`,
    {
      method: "POST",
      body: JSON.stringify({ decision }),
    },
  );
}

/** F-25：列出会话的检查点。 */
export async function listCheckpoints(sessionId: string): Promise<Checkpoint[]> {
  const data = await request<{ items: Checkpoint[] }>(
    `/api/sessions/${sessionId}/checkpoints`,
  );
  return data.items;
}

/** F-25：手动回滚到任一检查点。 */
export async function rollbackCheckpoint(
  sessionId: string,
  checkpointId: string,
): Promise<RollbackResponse> {
  return request<RollbackResponse>(
    `/api/sessions/${sessionId}/checkpoints/${encodeURIComponent(checkpointId)}/rollback`,
    { method: "POST" },
  );
}

/** F-37：读取会话成本汇总（turn_id 缺省取账本里最近一轮）。 */
export async function getCost(
  sessionId: string,
  turnId?: string,
): Promise<CostResponse> {
  const query = turnId ? `?turn_id=${encodeURIComponent(turnId)}` : "";
  return request<CostResponse>(`/api/sessions/${sessionId}/cost${query}`);
}

/** F-38：读取会话的 span 树（turn_id 缺省返回全部轮次）。 */
export async function getTrace(
  sessionId: string,
  turnId?: string,
): Promise<Span[]> {
  const query = turnId ? `?turn_id=${encodeURIComponent(turnId)}` : "";
  const data = await request<TraceResponse>(
    `/api/sessions/${sessionId}/trace${query}`,
  );
  return data.spans;
}

/** F-42：读取会话工作区的只读文件树（path 相对工作区）。 */
export async function getFileTree(
  sessionId: string,
  path = "",
  depth = 1,
): Promise<FileTreeResponse> {
  const params = new URLSearchParams({
    session_id: sessionId,
    path,
    depth: String(depth),
  });
  return request<FileTreeResponse>(`/api/files/tree?${params.toString()}`);
}

/** F-42：读取工作区内文件内容（只读，可按行范围）。 */
export async function getFileContent(
  sessionId: string,
  path: string,
  options: { startLine?: number; endLine?: number } = {},
): Promise<FileContentResponse> {
  const params = new URLSearchParams({ session_id: sessionId, path });
  if (options.startLine !== undefined) {
    params.set("start_line", String(options.startLine));
  }
  if (options.endLine !== undefined) {
    params.set("end_line", String(options.endLine));
  }
  return request<FileContentResponse>(
    `/api/files/content?${params.toString()}`,
  );
}

export type ConnectionState =
  | "connecting"
  | "connected"
  | "reconnecting"
  | "disconnected";

/**
 * 服务端每帧都带 `event: <type>`，EventSource 的 onmessage 收不到，
 * 所以按类型逐个注册；新增事件类型时这里要同步加。
 */
const KNOWN_EVENT_TYPES = [
  "session/created",
  "session/updated",
  "user/message",
  "turn/started",
  "assistant/text_delta",
  "assistant/message",
  "tool/call_requested",
  "tool/call_started",
  "tool/call_finished",
  "tool/call_blocked",
  "approval/requested",
  "approval/decided",
  "approval/expired",
  "checkpoint/created",
  "checkpoint/rolled_back",
  "review/decided",
  "context/trimmed",
  "context/summarized",
  "context/skill_loaded",
  "todo/updated",
  "budget/updated",
  "budget/exceeded",
  "turn/finished",
  "turn/interrupted",
  "turn/failed",
  "error/raised",
  "sandbox/mode_changed",
  "sandbox/error",
  "audit/recorded",
] as const;

/** F-43：只读终端 SSE；实时跟随 bash 输出，不入事件库。 */
export function openTerminalStream(
  sessionId: string,
  onOutput: (text: string) => void,
  onState: (state: ConnectionState) => void,
): () => void {
  const source = new EventSource(`/api/sessions/${sessionId}/terminal`);
  source.onopen = () => onState("connected");
  source.onerror = () => onState("reconnecting");
  const listener = (message: MessageEvent<string>) => {
    try {
      const frame = JSON.parse(message.data) as TerminalOutputFrame;
      if (
        frame.type === "terminal/output" &&
        typeof frame.payload?.text === "string"
      ) {
        onOutput(frame.payload.text);
      }
    } catch {
      // 坏帧忽略，后续输出照常显示
    }
  };
  source.addEventListener("terminal/output", listener as EventListener);
  return () => {
    source.removeEventListener("terminal/output", listener as EventListener);
    source.close();
    onState("disconnected");
  };
}

export function openEventStream(
  sessionId: string,
  onEvent: (event: Event) => void,
  onState: (state: ConnectionState) => void,
): () => void {
  const source = new EventSource(`/api/sessions/${sessionId}/stream`);

  source.onopen = () => onState("connected");
  source.onerror = () => onState("reconnecting");

  const listeners = KNOWN_EVENT_TYPES.map((type) => {
    const listener = (message: MessageEvent<string>) => {
      onEvent(JSON.parse(message.data) as Event);
    };
    source.addEventListener(type, listener as EventListener);
    return { type, listener };
  });

  return () => {
    for (const { type, listener } of listeners) {
      source.removeEventListener(type, listener as EventListener);
    }
    source.close();
    onState("disconnected");
  };
}
