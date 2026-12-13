import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { CopyHealthPanel } from "./CopyHealthPanel";

it("keeps delayed recovery separate from realtime and shows missing clocks", () => {
  render(<CopyHealthPanel health={{
    realtime: { samples: 20, invalid: 0, p95Ms: 120 },
    recovery: { samples: 7, invalid: 1, p95Ms: 900 },
    retries: { samples: 0, invalid: 1, p95Ms: null },
    unclassified: 3, pendingExits: 1, oldestExitSeconds: 11,
    stalledSources: 0, oldestPageSeconds: null,
    desiredSources: 3, connectedSources: 2, polledSources: 1, uncoveredSources: 0,
    subscriptionStatus: "connecting", subscriptionAgeSeconds: 2,
    reconnectReason: "heartbeat_timeout", recoverySeconds: 4, outageSeconds: 1,
    lockWaiters: 0, notes: [],
  }} />);
  expect(screen.getByText("120 ms")).toBeInTheDocument();
  expect(screen.getByText("900 ms")).toBeInTheDocument();
  expect(screen.getByText("No samples")).toBeInTheDocument();
  expect(screen.getByText("Oldest 11s")).toBeInTheDocument();
  expect(screen.getByText(/3 without a known path/)).toBeInTheDocument();
});
