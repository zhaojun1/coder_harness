interface Props {
  role: "user" | "assistant";
  text: string;
}

export default function MessageBubble({ role, text }: Props) {
  return (
    <div className={`bubble ${role}`}>
      <span className="bubble-role">{role === "user" ? "你" : "Agent"}</span>
      <p className="bubble-text">{text}</p>
    </div>
  );
}
