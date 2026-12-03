"use client";

import { useRouter } from "next/navigation";
import { useTransition } from "react";

import { Spinner } from "@/components/ui/primitives";
import { ANALYTICS_PERIODS, analyticsHref, parseAnalyticsPeriod } from "@/lib/analytics";
import { rememberSelectedAccount } from "@/lib/selected-account";
import type { AnalyticsPeriod, AnalyticsScopeAccount } from "@/types/analytics";

/** Picks the paper account and period of the paper sections; the account becomes the selected one. */
export function AnalyticsScopeControls({
  accountKey,
  accounts,
  period,
}: {
  accountKey: string | null;
  accounts: AnalyticsScopeAccount[];
  period: AnalyticsPeriod;
}) {
  const router = useRouter();
  const [isPending, startTransition] = useTransition();

  const show = (account: string | null, nextPeriod: AnalyticsPeriod) => {
    startTransition(() => router.push(analyticsHref(account, nextPeriod)));
  };

  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {isPending ? <Spinner /> : null}
      <select
        aria-label="Paper account"
        className="field h-7 text-xs"
        onChange={(event) => {
          rememberSelectedAccount(event.target.value);
          show(event.target.value, period);
        }}
        value={accountKey ?? ""}
      >
        {accounts.map((account) => (
          <option key={account.key} value={account.key}>
            {account.experiment ? `${account.label} (experiment)` : account.label}
          </option>
        ))}
      </select>
      <select
        aria-label="Period"
        className="field h-7 text-xs"
        onChange={(event) => show(accountKey, parseAnalyticsPeriod(event.target.value))}
        value={period}
      >
        {ANALYTICS_PERIODS.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label}
          </option>
        ))}
      </select>
    </div>
  );
}
