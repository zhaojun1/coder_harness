import type { ConnectionState } from "../api/client";
import type { TurnState } from "../projection";
import type { SandboxMode } from "../types/api";
import SandboxBadge from "./SandboxBadge";

const CONNECTION_LABEL: Record<ConnectionState, string> = {
  connecting: "连接中",
  connected: "已连接",
  reconnecting: "重连中",
  disconnected: "已断开",
};

const TURN_LABEL: Record<TurnState, string> = {
  idle: "空闲",
  running: "执行中",
  finished: "已完成",
  failed: "失败",
  interrupted: "已中断",
};

function usd(value: number): string {
  if (value === 0) {
    return "$0";
  }
  return `$${value.toFixed(Math.abs(value) < 0.01 ? 6 : 4)}`;
}

/** 顶部状态条：沙箱模式常驻、连接状态、轮次状态、预算余量（docs/07-frontend.md 第 2 节）。 */
export default function StatusBar({
  sandboxMode,
  connection,
  turn,
  switchDisabled,
  interrupting,
  budgetUsd,
  remainingUsd,
  onSwitchMode,
}: {
  sandboxMode: SandboxMode;
  connection: ConnectionState;
  turn: TurnState;
  switchDisabled?: boolean;
  interrupting?: boolean;
  budgetUsd?: number;
  remainingUsd?: number;
  onSwitchMode: (mode: SandboxMode, reason: string) => Promise<void>;
}) {
  return (
    <div className="status-bar">
      <SandboxBadge
        mode={sandboxMode}
        disabled={switchDisabled}
        onSwitch={onSwitchMode}
      />
      <span className={`conn ${connection}`}>{CONNECTION_LABEL[connection]}</span>
      <span className={`turn ${turn}`}>
        {interrupting ? "中断中" : TURN_LABEL[turn]}
      </span>
      {budgetUsd !== undefined && remainingUsd !== undefined && (
        <span className={`budget ${remainingUsd < 0 ? "over" : ""}`}>
          预算剩余 {usd(remainingUsd)} / {usd(budgetUsd)}
        </span>
      )}
    </div>
  );
}
