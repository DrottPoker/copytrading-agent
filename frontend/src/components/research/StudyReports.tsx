"use client";

import { FileJson } from "lucide-react";
import { useRef, useState } from "react";

import { Badge, buttonClass, Callout, Panel } from "@/components/ui/primitives";
import { parseStudyReport, STUDIES, type StudyReport } from "@/lib/study-report";

export function StudyReports() {
  const input = useRef<HTMLInputElement>(null);
  const [report, setReport] = useState<StudyReport | null>(null);
  const [error, setError] = useState(false);
  const [reading, setReading] = useState(false);

  async function open(file: File) {
    setError(false);
    setReport(null);
    setReading(true);
    try {
      if (file.size > 32 * 1024 * 1024) throw new Error("File too large");
      setReport(parseStudyReport(JSON.parse(await file.text())));
    } catch {
      setError(true);
    } finally {
      setReading(false);
    }
  }

  return (
    <>
      <Panel
        title="Study reports"
        description="Open a JSON report up to 32 MB. The file stays in this browser tab."
        actions={
          <>
            <input ref={input} hidden type="file" accept=".json,application/json" aria-label="Study report file"
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) void open(file);
              }}
            />
            <button type="button" className={buttonClass({ size: "sm", variant: "primary" })}
              disabled={reading} onClick={() => input.current?.click()}>
              <FileJson className="size-4" aria-hidden="true" />
              {reading ? "Reading…" : "Open report"}
            </button>
          </>
        }
      >
        {error ? (
          <Callout tone="negative" title="Cannot read this report">
            Choose the JSON output of a study report command. Raw observations and account exports are unsupported.
          </Callout>
        ) : null}
        {report ? (
          <div className="p-3.5" aria-live="polite">
            <h3 className="text-sm font-semibold">Study {report.study} · {STUDIES[report.study].name}</h3>
            <p className="mt-1 text-xs text-fg-3">{report.metric} in percentage points. Positive values favor the first method.</p>
            <div className="mt-3 overflow-x-auto">
              <table className="data-table">
                <thead><tr><th>Comparison</th><th>Coverage</th><th className="num">Difference</th></tr></thead>
                <tbody>
                  {report.rows.map((row) => (
                    <tr key={row.name}>
                      <td>{row.name} {row.reject ? <Badge tone="warning">Rejection flag</Badge> : null}</td>
                      <td>{row.coverage}</td>
                      <td className="num">{row.value === null ? "Unavailable" : `${(row.value * 100).toFixed(3)} pp`}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {report.issues.length ? <p className="mt-2 break-words text-xs text-fg-2">{report.issues.join(", ")}</p> : null}
            <button type="button" className={buttonClass({ size: "sm", className: "mt-3" })} onClick={() => setReport(null)}>
              Close report
            </button>
          </div>
        ) : (
          <p className="p-3.5 text-sm text-fg-2">Use the JSON output of the report command for any study below.</p>
        )}
      </Panel>
      <Panel title="Studies" description="Collection and paired runs start separately from the command line.">
        <ul className="divide-y divide-line">
          {Object.entries(STUDIES).map(([id, study]) => (
            <li className="flex items-start gap-3 px-3.5 py-3" key={id}>
              <Badge>{id}</Badge>
              <div>
                <h3 className="text-sm font-medium">{study.name}</h3>
                <p className="text-sm text-fg-3">{study.question}</p>
              </div>
            </li>
          ))}
        </ul>
      </Panel>
    </>
  );
}
