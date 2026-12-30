/** 事件外层字段与 docs/02-data-model.md 第 3 节一致 */
export interface Event<P = Record<string, unknown>> {
  event_id: string;
  session_id: string;
  seq: number;
  ts: string;
  type: string;
  schema_version: number;
  payload: P;
}

export interface EventsResponse {
  items: Event[];
  next_cursor: string | null;
  last_seq: number;
}

export interface SendMessageResponse {
  turn_id: string;
  user_seq: number;
}
