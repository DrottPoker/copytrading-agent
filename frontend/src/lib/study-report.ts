/** Read only the published comparison fields from local CLI reports. */
export const STUDIES = {
  A: { name: "Ranking", question: "Do the top ten outperform the next ten and random portfolios?" },
  B: { name: "Minimum orders", question: "How does waiting for the order minimum affect returns?" },
  C: { name: "Retained positions", question: "Does a time limit reduce losses after a source leaves the selection?" },
  D: { name: "Diversification", question: "Does capping correlated groups improve the worst week?" },
  E: { name: "Selection", question: "How do costs and short trading histories affect wallet selection?" },
};

type Study = keyof typeof STUDIES;
type Comparison = { name: string; value: number | null; coverage: string; reject?: boolean };
export type StudyReport = { study: Study; metric: string; rows: Comparison[]; issues: string[] };

function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Missing report fields");
  return value as Record<string, unknown>;
}

function decimal(value: unknown) {
  if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) throw new Error("Missing delta");
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) throw new Error("Invalid delta");
  return parsed;
}

function weekly(name: string, value: unknown, paired: unknown, weeks: number): Comparison {
  if (typeof paired !== "number" || !Number.isInteger(paired) || paired < 0 || paired > weeks) {
    throw new Error("Invalid coverage");
  }
  if ((paired === weeks) !== (value !== null)) throw new Error("Inconsistent comparison");
  return { name, coverage: `${paired} / ${weeks} weeks`, value: value === null ? null : decimal(value) };
}

export function parseStudyReport(input: unknown): StudyReport {
  const data = object(input);
  if ("waitingMinusControl" in data || "timeoutMinusControl" in data) {
    const timeout = "timeoutMinusControl" in data;
    const result = timeout ? data.timeoutMinusControl : data.waitingMinusControl;
    const issues = data.issues;
    if (!Array.isArray(issues) || !issues.every((issue) => typeof issue === "string") ||
        (issues.length > 0) !== (result === null) || typeof data.protocolHash !== "string") {
      throw new Error("Invalid paired report");
    }
    const name = timeout ? `${decimal(data.timeoutHours)}h timeout vs control` : "Wait for minimum vs control";
    return {
      study: timeout ? "C" : "B",
      metric: "Net return difference",
      issues,
      rows: [{ name, coverage: issues.length ? "Unavailable" : "One pair",
        value: result === null ? null : decimal(object(result).netReturn) }],
    };
  }

  const version = object(data.protocol).version;
  if (!Array.isArray(data.weeks) || !data.weeks.length) throw new Error("Missing weeks");
  const weeks = data.weeks.length;
  const metric = "Mean weekly net return difference";
  const comparisons = data.comparisons;
  if (version === "ranking-v1") {
    const values = object(comparisons);
    const rows = [["topMinusNext", "Top ten vs next ten"], ["topMinusRandom", "Top ten vs random"]].map(([key, name]) => {
      const pair = object(values[key]);
      return weekly(name, pair.mean === null ? null : object(pair.mean).return, pair.pairedWeeks, weeks);
    });
    return { study: "A", metric, rows, issues: [] };
  }
  if (version === "diversification-v1") {
    const rows = [
      ["cappedMinusEqual", "Capped vs equal weights"],
      ["cappedMinusCashMatched", "Capped vs equal cash"],
    ].map(([key, name]) => weekly(name,
      comparisons === null ? null : object(object(comparisons)[key]).worstWeek, data.pairedWeeks, weeks));
    return { study: "D", metric: "Worst weekly return difference", rows, issues: [] };
  }
  if (version === "selection-v1") {
    const rows = ["1000", "250", "10000"].flatMap((tier) => {
      const values = object(comparisons)[tier];
      return [
        ["shrunk_minus_cost", "Adjusted return vs cost"],
        ["cost_minus_score", "Cost vs score"],
        ["shrunk_minus_score", "Adjusted return vs score"],
      ].map(([key, name]) => {
        const pair = values === null ? null : object(object(values)[key]);
        const row = weekly(`$${tier} · ${name}`, pair ? object(pair.mean).return : null, object(data.pairedWeeks)[tier], weeks);
        return { ...row, reject: pair?.reject === true };
      });
    });
    return { study: "E", metric, rows, issues: [] };
  }
  throw new Error("Unsupported study");
}
