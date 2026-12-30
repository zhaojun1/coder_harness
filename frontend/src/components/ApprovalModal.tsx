import { useEffect, useState } from "react";

import type { ApprovalView } from "../projection";

/** F-18 审批弹窗：突出风险原因、命令全文、影响范围（docs/07-frontend.md 6.2）。 */
export default function ApprovalModal({
  approval,
  onDecide,
}: {
  approval: ApprovalView;
  onDecide: (
    decision: "approve" | "reject",
    options: { scope?: "once" | "pattern"; note?: string },
  ) => Promise<void>;
}) {
  const [note, setNote] = useState("");
  const [confirmPattern, setConfirmPattern] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [remaining, setRemaining] = useState(() => secondsLeft(approval.expiresAt));

  useEffect(() => {
    setRemaining(secondsLeft(approval.expiresAt));
    const timer = window.setInterval(() => {
      setRemaining(secondsLeft(approval.expiresAt));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [approval.expiresAt]);

  const expired = remaining <= 0;

  async function submit(
    decision: "approve" | "reject",
    options: { scope?: "once" | "pattern"; note?: string },
  ) {
    setSubmitting(true);
    try {
      await onDecide(decision, options);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="approval-backdrop" role="dialog" aria-modal="true">
      <div className="approval-modal">
        <h3>高危操作需要审批</h3>
        <p className="approval-reason">{approval.reason}</p>
        <p className="approval-impact">
          影响范围：{approval.kind === "command" ? "工作区文件与进程（沙箱默认禁网络）" : approval.kind}
          {" · "}剩余时间：{expired ? "已超时" : `${remaining}s`}
        </p>
        <pre className="approval-target">{approval.target}</pre>

        {confirmPattern ? (
          <div className="approval-confirm">
            <p>同类命令本会话不再询问，确定要始终允许吗？</p>
            <div className="confirm-actions">
              <button type="button" onClick={() => setConfirmPattern(false)} disabled={submitting}>
                取消
              </button>
              <button
                type="button"
                className="danger"
                disabled={submitting || expired}
                onClick={() => void submit("approve", { scope: "pattern" })}
              >
                确认始终允许
              </button>
            </div>
          </div>
        ) : (
          <div className="confirm-actions">
            <button
              type="button"
              disabled={submitting || expired}
              onClick={() => void submit("approve", { scope: "once" })}
            >
              本次允许
            </button>
            <button
              type="button"
              disabled={submitting || expired}
              onClick={() => setConfirmPattern(true)}
            >
              始终允许该模式
            </button>
          </div>
        )}

        <div className="approval-reject">
          <label htmlFor="approval-note">拒绝理由（会回给模型）</label>
          <textarea
            id="approval-note"
            value={note}
            onChange={(event) => setNote(event.target.value)}
            rows={2}
            disabled={submitting || expired}
          />
          <div className="confirm-actions">
            <button
              type="button"
              className="danger"
              disabled={submitting || expired || !note.trim()}
              onClick={() => void submit("reject", { note: note.trim() })}
            >
              拒绝
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function secondsLeft(expiresAt: string): number {
  const target = Date.parse(expiresAt);
  if (Number.isNaN(target)) {
    return 0;
  }
  return Math.max(0, Math.ceil((target - Date.now()) / 1000));
}
