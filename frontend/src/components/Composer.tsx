import { useState, type FormEvent, type KeyboardEvent } from "react";

interface Props {
  disabled: boolean;
  onSend: (content: string) => void;
  /** F-06：中断当前轮次；不传就不渲染按钮 */
  onInterrupt?: () => void;
  canInterrupt?: boolean;
}

export default function Composer({
  disabled,
  onSend,
  onInterrupt,
  canInterrupt = false,
}: Props) {
  const [text, setText] = useState("");

  function submit() {
    const content = text.trim();
    if (!content || disabled) {
      return;
    }
    onSend(content);
    setText("");
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    submit();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      submit();
    }
  }

  return (
    <form className="composer" onSubmit={handleSubmit}>
      <textarea
        value={text}
        onChange={(event) => setText(event.target.value)}
        onKeyDown={handleKeyDown}
        placeholder="说你要做什么（Enter 发送，Shift+Enter 换行）"
        rows={3}
      />
      <button type="submit" disabled={disabled || !text.trim()}>
        发送
      </button>
      {onInterrupt && (
        <button type="button" onClick={onInterrupt} disabled={!canInterrupt}>
          中断
        </button>
      )}
    </form>
  );
}
