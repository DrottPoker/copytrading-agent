import type { Metadata } from "next";
import { redirect } from "next/navigation";

import { TradingWorkspace } from "@/components/trading/TradingWorkspace";
import { getPaperTradingSummary, getTradingAccounts } from "@/lib/api";

export const metadata: Metadata = { title: "Trading" };
export const dynamic = "force-dynamic";

export default async function TradingPage({
  searchParams,
}: {
  searchParams?: Promise<{ account?: string | string[]; create?: string | string[] }>;
}) {
  const params = await searchParams;
  const account = firstParam(params?.account);
  if (firstParam(params?.create) === "paper") redirect("/research?create=paper");
  const [summary, tradingAccounts] = await Promise.all([
    getPaperTradingSummary({ includeMarketPrices: false, recentFillLimit: 1 }),
    getTradingAccounts(),
  ]);
  if (account && summary.accounts.some((item) => item.key === account)) {
    redirect(`/research?account=${encodeURIComponent(account)}`);
  }
  return (
    <TradingWorkspace
      key={account}
      accountType="live"
      initialAccountKey={account}
      initialCreate={false}
      initialSummary={summary}
      initialTradingAccounts={tradingAccounts}
    />
  );
}

function firstParam(value: string | string[] | undefined) {
  const resolved = Array.isArray(value) ? value[0] : value;
  return resolved?.trim() || null;
}
