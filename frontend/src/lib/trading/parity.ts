import { pluralize } from "@/lib/format";
import type { CopyParity } from "@/types/trading";

import type { AccountNotice } from "./types";

/** Warns on every live account while live trading differs from the paper simulation. */
export function buildParityNotice(parity: CopyParity): AccountNotice | null {
  if (parity.inSync) {
    return null;
  }
  const differences =
    parity.gaps.length > 0
      ? `Live differs from paper in ${pluralize(parity.gaps.length, "way")}: ${parity.gaps.map((gap) => gap.title).join("; ")}.`
      : "The server has not reported how live differs from paper.";
  return {
    detail: `${differences} Paper results do not predict live results until live catches up, so do not use live trading yet. Starting a live account asks you to accept each difference.`,
    title: "Live trading is not in sync with paper trading",
    tone: "negative",
  };
}

/** The keys a live start sends to accept every difference the operator was shown. */
export function parityAcknowledgement(parity: CopyParity): string[] {
  return parity.gaps.map((gap) => gap.key);
}
