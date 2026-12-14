import type { Metadata } from "next";
import { cookies } from "next/headers";

import { TradingWorkspace } from "@/components/trading/TradingWorkspace";
import { emptyTradingAccounts, getPaperTradingSummary } from "@/lib/api";
import { accountFromCookie, SELECTED_ACCOUNT_COOKIE } from "@/lib/selected-account";

export const metadata: Metadata = { title: "Forskning" };
export const dynamic = "force-dynamic";

export default async function ResearchPage({
  searchParams,
}: {
  searchParams?: Promise<{ account?: string | string[]; create?: string | string[] }>;
}) {
  const params = await searchParams;
  const account = firstParam(params?.account);
  const preferred = account ?? accountFromCookie((await cookies()).get(SELECTED_ACCOUNT_COOKIE)?.value);
  const summary = await getPaperTradingSummary({
    view: "research", account: preferred, includeMarketPrices: false, recentFillLimit: 250,
  });
  return (
    <TradingWorkspace
      key={account}
      accountType="paper"
      initialAccountKey={account}
      initialCreate={firstParam(params?.create) === "paper"}
      initialSummary={summary}
      initialTradingAccounts={emptyTradingAccounts()}
    />
  );
}

function firstParam(value: string | string[] | undefined) {
  const resolved = Array.isArray(value) ? value[0] : value;
  return resolved?.trim() || null;
}
