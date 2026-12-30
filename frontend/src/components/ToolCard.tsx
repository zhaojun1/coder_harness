import type { ToolStatus, ToolView } from "../projection";

const STATUS_LABEL: Record<ToolStatus, string> = {
  requested: "等待中",
  awaiting_approval: "等待审批",
  running: "执行中",
  ok: "成功",
  failed: "失败",
  blocked: "被拦截",
};

/** 工具卡片：名称、参数、耗时、结果摘要、被拦截原因（docs/07-frontend.md 第 3 节）。 */
export default function ToolCard({ tool }: { tool: ToolView }) {
  return (
    <div className={`tool-card ${tool.status}`}>
      <div className="tool-head">
        <span className="tool-name">{tool.name}</span>
        <span className={`tool-status ${tool.status}`}>
          {tool.cancelled ? "已取消" : STATUS_LABEL[tool.status]}
        </span>
        {tool.durationMs !== undefined && (
          <span className="tool-duration">{tool.durationMs} ms</span>
        )}
        {tool.truncated && <span className="tool-truncated">输出已截断</span>}
      </div>
      <pre className="tool-args">{JSON.stringify(tool.args, null, 2)}</pre>
      {tool.status === "blocked" && (
        <p className="tool-blocked">
          拦截类型：{tool.blocker} · 原因：{tool.reason}
        </p>
      )}
      {tool.summary && <pre className="tool-summary">{tool.summary}</pre>}
    </div>
  );
}
