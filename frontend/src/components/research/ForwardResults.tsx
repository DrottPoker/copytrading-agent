import { formatNumber, formatPercent, formatSignedUsd, formatUsd } from "@/lib/format";

type Arm = {
  complete: number; replacements: number; transitions: number;
  net: string | null; costUsd: string | null; fundingUsd: string | null;
  inactive: string | null; cash: string | null;
};
type Tier = {
  weeks: number; eligible: number; covered: number; screened: number | null;
  unselected: number; unselectedCovered: number; arms: Record<string, Arm>;
  random: { planned: number; valid: number; net: string | null } | null;
};
export type Diagnostics = Record<"validation" | "holdout", Record<string, Tier> | null>;

const strategies: Record<string, string> = {
  top: "Top ten", next: "Ranks 11 to 20", capped: "Group caps", equal: "Equal weights",
  cashMatched: "Equal with matched cash", shrunk: "Adjusted returns", cost: "Low cost", score: "Current score",
};

function net(value: string | null) {
  return value == null ? "Unavailable" : formatPercent(value, { decimals: 3, signed: true });
}

function CapitalResults({ tier, data }: { tier: string; data: Tier }) {
  const { random } = data;
  return (
    <section className="space-y-1.5 border-t border-line py-2">
      <h5 className="font-semibold text-fg">{formatUsd(tier, { decimals: 0 })} · {data.weeks} weeks</h5>
      <p>Source weeks observed · {data.covered} of {data.eligible} eligible · {data.unselectedCovered} of {data.unselected} outside the top ten
        {data.screened != null && ` · ${data.screened} qualified for the prior-week screen`}</p>
      <div className="overflow-auto">
        <table className="data-table">
          <thead><tr><th>Strategy</th><th>Complete weeks</th><th>Net</th><th>Trading cost</th><th>Funding</th>
            <th>Cash</th><th>Idle slots</th><th>Replacements</th></tr></thead>
          <tbody>{Object.entries(data.arms).map(([key, arm]) => (
            <tr key={key}>
              <td>{strategies[key] ?? key}</td><td>{arm.complete} / {data.weeks}</td>
              <td>{net(arm.net)}</td><td>{formatUsd(arm.costUsd, { decimals: 3 })}</td>
              <td>{formatSignedUsd(arm.fundingUsd, { decimals: 3 })}</td><td>{formatPercent(arm.cash)}</td>
              <td>{formatNumber(arm.inactive)}</td>
              <td>{arm.transitions ? `${arm.replacements} across ${arm.transitions} weekly comparisons` : "Unavailable"}</td>
            </tr>
          ))}</tbody>
        </table>
      </div>
      {random && <p>Seeded random portfolios · {random.valid} of {random.planned} complete · Mean net {net(random.net)}</p>}
    </section>
  );
}

export function ForwardResults({ data }: { data: Diagnostics }) {
  if (!data.validation && !data.holdout) return null;
  return (
    <details className="space-y-2 text-xs text-fg-2">
      <summary className="cursor-pointer font-medium text-fg">Capital, coverage and turnover</summary>
      <p>Weekly averages from the same five-minute replay. Net already includes modeled costs and funding.
        Missing weeks suppress averages. Idle slots had no trades. Replacements count new sources between consecutive weeks within each period.</p>
      {(["validation", "holdout"] as const).map(stage => (
        <div key={stage}>
          <h4 className="mb-1 text-sm font-medium text-fg">{stage === "validation" ? "Validation" : "Final holdout"}</h4>
          {data[stage] ? Object.entries(data[stage]).map(([tier, row]) =>
            <CapitalResults key={tier} tier={tier} data={row} />) : <p>Coverage unavailable</p>}
        </div>
      ))}
      <p>Short histories and sparse activity limit these comparisons. Only the registered primary test determines the review.</p>
    </details>
  );
}
