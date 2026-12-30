import { useEffect, useRef, useState } from "react";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";

import { openTerminalStream, type ConnectionState } from "../api/client";

const STATE_LABEL: Record<ConnectionState, string> = {
  connecting: "连接中…",
  connected: "已连接",
  reconnecting: "重连中…",
  disconnected: "已断开",
};

/** F-43：只读终端，实时跟随 bash 输出；输入禁用，刷新不重放历史。 */
export default function TerminalView({ sessionId }: { sessionId: string }) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [state, setState] = useState<ConnectionState>("connecting");

  useEffect(() => {
    const container = containerRef.current;
    if (!container) {
      return;
    }
    const term = new Terminal({
      disableStdin: true,
      cursorBlink: false,
      convertEol: true,
      scrollback: 2000,
      fontSize: 12,
      theme: { background: "#0d1117", foreground: "#e6edf3" },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(container);
    const resize = () => {
      try {
        fit.fit();
      } catch {
        // 容器尚未可见时尺寸为 0，忽略
      }
    };
    resize();
    const observer = new ResizeObserver(resize);
    observer.observe(container);
    const close = openTerminalStream(sessionId, (text) => term.write(text), setState);
    return () => {
      observer.disconnect();
      close();
      term.dispose();
    };
  }, [sessionId]);

  return (
    <div className="terminal-view">
      <p className="terminal-status">只读 · 跟随 bash 输出 · {STATE_LABEL[state]}</p>
      <div ref={containerRef} className="terminal-container" />
    </div>
  );
}
