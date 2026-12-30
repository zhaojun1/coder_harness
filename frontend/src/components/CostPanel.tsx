import type { CostView } from "../projection";

function usd(value: number): string {
  if (value === 0) {
    return "$0";
  }
  return `$${value.toFixed(Math.abs(value) < 0.01 ? 6 : 4)}`;
}

/** F-37：token / 费用 / 步数 / 预算剩余，数据全部来自事件投影（预算未到时用 /cost 兜底）。 */
export default function CostPanel({
  cost,
  hasBudget,
}: {
  cost: CostView;
  hasBudget: boolean;
}) {
  return (
    <section className="cost-panel">
      <h3>成本</h3>
      <dl className="cost-list">
        <dt>Token</dt>
        <dd>
          输入 {cost.inputTokens}（缓存 {cost.cachedTokens}）· 输出 {cost.outputTokens}
        </dd>
        <dt>费用</dt>
        <dd>
          累计 {usd(cost.sessionUsd)} · 本轮 {usd(cost.turnUsd)}
        </dd>
        <dt>步数</dt>
        <dd>{cost.steps}</dd>
        <dt>压缩次数</dt>
        <dd>{cost.trims}</dd>
        <dt>已加载技能</dt>
        <dd>{cost.skills}</dd>
        <dt>预算剩余</dt>
        <dd>
          {hasBudget
            ? `${usd(cost.remainingUsd)} / ${usd(cost.budgetUsd)}`
            : "—"}
        </dd>
      </dl>
    </section>
  );
}
