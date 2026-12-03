import type { CopyParity } from "@/types/trading";

/** The live start dialog: what starting does, and every difference from paper that starting accepts. */
export function LiveStartConfirmation({ parity }: { parity: CopyParity }) {
  return (
    <div className="space-y-2">
      <p>
        The account starts sending real orders for new copy trades as soon as reconciliation is complete. If a loss
        limit stopped this account, starting it measures the loss limits from now.
      </p>
      {parity.inSync ? null : (
        <>
          <p className="font-medium text-negative">
            Live trading is not in sync with paper trading. Paper results do not predict live results while these
            differences remain:
          </p>
          {parity.gaps.length > 0 ? (
            <ul className="list-disc space-y-1 pl-5">
              {parity.gaps.map((gap) => (
                <li key={gap.key}>
                  <span className="font-medium text-fg">{gap.title}.</span> {gap.detail}
                </li>
              ))}
            </ul>
          ) : (
            <p>The server has not reported how live differs from paper.</p>
          )}
          <p>Starting accepts every difference listed.</p>
        </>
      )}
    </div>
  );
}
