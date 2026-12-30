export type SandboxMode = "container" | "host";
export type SessionStatus = "active" | "archived" | "deleted";

/** 会话对象，字段与 docs/03-api.md 第 3 节一致 */
export interface Session {
  id: string;
  title: string;
  workdir: string;
  sandbox_mode: SandboxMode;
  status: SessionStatus;
  created_at: string;
  updated_at: string;
  last_seq: number;
  active_turn_id: string | null;
}

export interface SessionListResponse {
  items: Session[];
  next_cursor: string | null;
}

export interface Approval {
  approval_id: string;
  session_id: string;
  turn_id: string;
  tool_call_id: string;
  kind: string;
  target: string;
  risk: string;
  reason: string;
  status: "pending" | "approved" | "rejected" | "expired";
  scope: "once" | "session" | "pattern" | null;
  decision_note: string | null;
  created_at: string;
  decided_at: string | null;
  expires_at: string;
}

/** 检查点元数据，字段与 docs/02-data-model.md 2.6 一致 */
export interface Checkpoint {
  checkpoint_id: string;
  session_id: string;
  turn_id: string;
  git_ref: string;
  files_changed: number;
  created_at: string;
  rolled_back_at: string | null;
}

export interface DiffLine {
  type: "add" | "del" | "context";
  text: string;
}

export interface DiffHunk {
  header: string;
  lines: DiffLine[];
}

export interface DiffFile {
  path: string;
  change: "added" | "modified" | "deleted" | "renamed";
  additions: number;
  deletions: number;
  hunks: DiffHunk[];
}

/** GET /api/sessions/{id}/diff 的响应（docs/03-api.md 第 5 节） */
export interface DiffResponse {
  turn_id: string | null;
  files: DiffFile[];
  checkpoint_id: string | null;
}

export interface ReviewResponse {
  turn_id: string;
  reviewed: "accepted" | "rejected";
  checkpoint_id?: string;
  rolled_back?: boolean;
  restored_files?: number;
}

export interface RollbackResponse {
  checkpoint_id: string;
  restored_files: number;
}

/** GET /api/sessions/{id}/cost 的响应（docs/03-api.md 第 8 节，F-37） */
export interface CostResponse {
  session_usd: number;
  turn_usd: number;
  budget_usd: number;
  remaining_usd: number;
  input_tokens: number;
  cached_tokens: number;
  output_tokens: number;
}

/** GET /api/files/tree 的节点与响应（F-42） */
export interface FileNode {
  name: string;
  path: string;
  type: "file" | "dir";
  protected: boolean;
  children?: FileNode[];
  truncated?: boolean;
}

export interface FileTreeResponse {
  path: string;
  entries: FileNode[];
  truncated?: boolean;
}

/** GET /api/files/content 的响应（F-42） */
export interface FileContentResponse {
  path: string;
  content: string;
  start_line: number;
  end_line: number;
  total_lines: number;
  truncated: boolean;
}

/** GET /api/sessions/{id}/terminal 的帧（F-43，实时流不入事件库） */
export interface TerminalOutputFrame {
  event_id: string;
  session_id: string;
  seq: number;
  ts: string;
  type: "terminal/output";
  schema_version: number;
  payload: {
    tool_call_id?: string | null;
    text: string;
  };
}

export type TodoStatus = "pending" | "in_progress" | "completed" | "cancelled";

/** trace span（F-38，docs/03-api.md 第 8 节） */
export interface Span {
  span_id: string;
  session_id: string;
  turn_id: string;
  parent_id: string | null;
  name: string;
  start: string;
  duration_ms: number;
  attrs: Record<string, unknown>;
}

export interface TraceResponse {
  spans: Span[];
}

/** 任务清单项（F-31）：由 todo_write 全量覆盖，事件 todo/updated 投影 */
export interface TodoItem {
  id: string;
  content: string;
  status: TodoStatus;
}
