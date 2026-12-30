import type { TodoItem, TodoStatus } from "../types/api";

const STATUS_LABEL: Record<TodoStatus, string> = {
  pending: "待办",
  in_progress: "进行中",
  completed: "已完成",
  cancelled: "已取消",
};

/** F-31：todo_write 清单的可视化，由 todo/updated 事件投影。 */
export default function TodoPanel({ items }: { items: TodoItem[] }) {
  if (items.length === 0) {
    return null;
  }
  const completed = items.filter((item) => item.status === "completed").length;
  return (
    <section className="todo-panel">
      <h3>
        任务清单 <span className="todo-count">{completed}/{items.length} 已完成</span>
      </h3>
      <ul>
        {items.map((item) => (
          <li key={item.id} className={`todo-item ${item.status}`}>
            <span className="todo-status">{STATUS_LABEL[item.status]}</span>
            <span className="todo-id">{item.id}</span>
            <span className="todo-content">{item.content}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
