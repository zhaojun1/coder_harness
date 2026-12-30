import { useEffect, useState } from "react";

import { ApiError, getDiff, reviewTurn, rollbackCheckpoint } from "../api/client";
import type { DiffGroupView } from "../projection";
import type { DiffFile, DiffResponse } from "../types/api";

function describe(exc: unknown, fallback: string): string {
  return exc instanceof ApiError ? `${exc.code}: ${exc.message}` : fallback;
}

const CHANGE_LABEL: Record<DiffFile["change"], string> = {
  added: "新增",
  modified: "修改",
  deleted: "删除",
  renamed: "重命名",
};

/** F-23 / F-25 Diff 审阅面板：按轮次展示改动，支持接受 / 拒绝（回滚）与手动回滚。 */
export default function DiffPanel({
  sessionId,
  groups,
  disabled,
}: {
  sessionId: string;
  groups: DiffGroupView[];
  disabled: boolean;
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const [diff, setDiff] = useState<DiffResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  const [confirm, setConfirm] = useState<{
    kind: "reject" | "rollback";
    group: DiffGroupView;
  } | null>(null);

  const activeGroup =
    groups.find((item) => item.checkpointId === selected) ??
    groups[groups.length - 1];
  const activeTurnId = activeGroup?.turnId;
  const activeCheckpointId = activeGroup?.checkpointId;

  useEffect(() => {
    if (!activeTurnId) {
      setDiff(null);
      return;
    }
    let cancelled = false;
    setError(null);
    getDiff(sessionId, activeTurnId)
      .then((data) => {
        if (!cancelled) {
          setDiff(data);
        }
      })
      .catch((exc: unknown) => {
        if (!cancelled) {
          setError(describe(exc, "加载 Diff 失败"));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, activeTurnId, activeCheckpointId, reloadKey]);

  async function run(action: () => Promise<string | null>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const message = await action();
      if (message) {
        setNotice(message);
      }
      setReloadKey((value) => value + 1);
    } catch (exc) {
      setError(describe(exc, "操作失败"));
    } finally {
      setBusy(false);
      setConfirm(null);
    }
  }

  function handleAccept(group: DiffGroupView) {
    void run(async () => {
      await reviewTurn(sessionId, group.turnId, "accept");
      return "已接受本轮改动";
    });
  }

  function handleReject(group: DiffGroupView) {
    void run(async () => {
      const result = await reviewTurn(sessionId, group.turnId, "reject");
      return `已回滚 ${result.restored_files ?? 0} 个文件`;
    });
  }

  function handleRollback(group: DiffGroupView) {
    void run(async () => {
      const result = await rollbackCheckpoint(sessionId, group.checkpointId);
      return `已回滚到检查点，恢复 ${result.restored_files} 个文件`;
    });
  }

  const locked = disabled || busy;

  return (
    <aside className="diff-panel">
      <h3>Diff 审阅</h3>
      {groups.length === 0 && (
        <p className="hint">
          还没有检查点：本轮没有文件改动，或工作区不是 git 仓库。
        </p>
      )}
      {groups.length > 0 && (
        <ul className="diff-groups">
          {groups.map((group) => {
            const active = group.checkpointId === activeGroup?.checkpointId;
            return (
              <li key={group.checkpointId}>
                <button
                  type="button"
                  className={active ? "diff-group active" : "diff-group"}
                  onClick={() => {
                    setSelected(group.checkpointId);
                    setNotice(null);
                  }}
                >
                  <span className="diff-group-title">
                    轮次 {group.turnId.slice(0, 8)}
                  </span>
                  <span className="diff-group-meta">
                    {group.filesChanged} 个文件
                    {group.review === "accepted" && " · 已接受"}
                    {group.review === "rejected" && " · 已拒绝"}
                    {group.rolledBack &&
                      ` · 已回滚 ${group.restoredFiles ?? 0} 个文件`}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}

      {error && <p className="error">{error}</p>}
      {notice && <p className="hint">{notice}</p>}

      {activeGroup && (
        <div className="diff-detail">
          {confirm ? (
            <div className="diff-confirm">
              <p>
                {confirm.kind === "reject"
                  ? "拒绝将撤销本轮全部改动，工作区回到该轮之前。确定吗？"
                  : "回滚会把工作区恢复到这个检查点的状态，之后的改动会被撤销。确定吗？"}
              </p>
              <div className="confirm-actions">
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => setConfirm(null)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="danger"
                  disabled={locked}
                  onClick={() =>
                    confirm.kind === "reject"
                      ? handleReject(confirm.group)
                      : handleRollback(confirm.group)
                  }
                >
                  确认回滚
                </button>
              </div>
            </div>
          ) : (
            <div className="diff-actions">
              <button
                type="button"
                disabled={locked}
                onClick={() => handleAccept(activeGroup)}
              >
                接受
              </button>
              <button
                type="button"
                className="danger"
                disabled={locked}
                onClick={() =>
                  setConfirm({ kind: "reject", group: activeGroup })
                }
              >
                拒绝并回滚
              </button>
              <button
                type="button"
                disabled={locked}
                onClick={() =>
                  setConfirm({ kind: "rollback", group: activeGroup })
                }
              >
                回滚到此检查点
              </button>
            </div>
          )}

          {diff && diff.files.length === 0 && (
            <p className="hint">该检查点没有可显示的改动。</p>
          )}
          {diff?.files.map((file) => (
            <div className="diff-file" key={file.path}>
              <div className="diff-file-head">
                <span className="diff-path">{file.path}</span>
                <span className="diff-change">{CHANGE_LABEL[file.change]}</span>
                <span className="diff-stat">
                  <span className="diff-add">+{file.additions}</span>{" "}
                  <span className="diff-del">-{file.deletions}</span>
                </span>
              </div>
              {file.hunks.map((hunk, hunkIndex) => (
                <div className="diff-hunk" key={hunkIndex}>
                  <div className="diff-hunk-head">{hunk.header}</div>
                  {hunk.lines.map((line, lineIndex) => (
                    <div
                      className={`diff-line ${line.type}`}
                      key={lineIndex}
                    >
                      {line.type === "add"
                        ? "+"
                        : line.type === "del"
                          ? "-"
                          : " "}
                      {line.text}
                    </div>
                  ))}
                </div>
              ))}
            </div>
          ))}
        </div>
      )}
    </aside>
  );
}
