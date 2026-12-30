import { useState } from "react";

import type { SandboxMode } from "../types/api";

/** 切到信任模式会失去的隔离（docs/07-frontend.md 6.3）。 */
const HOST_RISKS = [
  "网络：不再默认禁外联，命令可以访问外网",
  "资源限额：不再限制 CPU / 内存 / 进程数",
  "进程隔离：命令直接跑在宿主机上，出错会影响宿主环境",
];

/**
 * 沙箱模式常驻标记 + 切换入口（F-13）。
 * 切信任模式必须二次确认并填理由；切回容器是回到更安全的一侧，直接切。
 */
export default function SandboxBadge({
  mode,
  disabled,
  onSwitch,
}: {
  mode: SandboxMode;
  disabled?: boolean;
  onSwitch: (mode: SandboxMode, reason: string) => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  async function confirmHost() {
    setBusy(true);
    try {
      await onSwitch("host", reason.trim());
      setOpen(false);
      setReason("");
    } catch {
      // 错误由父组件展示；面板保持打开，方便改理由重试
    } finally {
      setBusy(false);
    }
  }

  async function backToContainer() {
    setBusy(true);
    try {
      await onSwitch("container", "");
    } catch {
      // 同上
    } finally {
      setBusy(false);
    }
  }

  return (
    <span className="sandbox-badge">
      <span className={`badge ${mode}`}>
        沙箱：{mode === "host" ? "信任模式" : "容器"}
      </span>
      {mode === "container" ? (
        <button
          type="button"
          className="badge-switch"
          disabled={disabled || busy}
          onClick={() => setOpen(true)}
        >
          切换
        </button>
      ) : (
        <button
          type="button"
          className="badge-switch"
          disabled={disabled || busy}
          onClick={backToContainer}
        >
          切回容器
        </button>
      )}
      {open && (
        <div className="confirm-panel" role="dialog" aria-label="切换到信任模式">
          <p className="confirm-title">切换到信任模式将失去容器隔离：</p>
          <ul>
            {HOST_RISKS.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
          <label className="confirm-reason">
            理由（必填）：
            <input
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              placeholder="为什么需要宿主机执行"
            />
          </label>
          <div className="confirm-actions">
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                setOpen(false);
                setReason("");
              }}
            >
              取消
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy || reason.trim() === ""}
              onClick={confirmHost}
            >
              确认切换
            </button>
          </div>
        </div>
      )}
    </span>
  );
}
