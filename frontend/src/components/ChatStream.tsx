import type { ChatItem } from "../projection";
import MessageBubble from "./MessageBubble";
import ToolCard from "./ToolCard";

/** 按 seq 渲染消息序列；只请求工具、没有文本的模型回复不占气泡。 */
export default function ChatStream({ items }: { items: ChatItem[] }) {
  if (items.length === 0) {
    return <p className="hint">还没有消息。Agent 可以读文件、查代码、改代码、跑命令。</p>;
  }

  return (
    <div className="chat-stream">
      {items.map((item) => {
        if (item.kind === "tool") {
          return <ToolCard key={`tool-${item.toolCallId}`} tool={item} />;
        }
        if (item.kind === "error") {
          return (
            <div className="error-card" key={`error-${item.seq}`}>
              <strong>{item.code}</strong>
              <p>{item.message}</p>
            </div>
          );
        }
        if (item.kind === "assistant" && !item.text) {
          return null;
        }
        return (
          <MessageBubble key={`${item.kind}-${item.seq}`} role={item.kind} text={item.text} />
        );
      })}
    </div>
  );
}
