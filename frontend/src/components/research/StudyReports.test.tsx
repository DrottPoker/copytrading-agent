import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { StudyReports } from "./StudyReports";

afterEach(() => { vi.unstubAllGlobals(); });

it("reads a local report without a request and clears the result on invalid input", async () => {
  const fetcher = vi.fn();
  vi.stubGlobal("fetch", fetcher);
  render(<StudyReports />);
  const input = screen.getByLabelText("Study report file");
  const file = (text: string) => ({ size: text.length, text: async () => text });
  const result = JSON.stringify({ protocolHash: "hash", issues: [], waitingMinusControl: { netReturn: "-0.012" } });
  fireEvent.change(input, { target: { files: [file(result)] } });
  expect(await screen.findByText("-1.200 pp")).toBeInTheDocument();
  fireEvent.change(input, { target: { files: [file("not JSON")] } });
  expect(await screen.findByText("Cannot read this report")).toBeInTheDocument();
  expect(screen.queryByText("-1.200 pp")).toBeNull();
  expect(fetcher).not.toHaveBeenCalled();
});
