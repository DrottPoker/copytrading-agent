import type { Metadata } from "next";

import { Quality } from "@/components/research/Quality";
import { ResearchNav } from "@/components/research/ResearchNav";
import { PageHeader } from "@/components/ui/primitives";

export const metadata: Metadata = { title: "Data quality | Forskning" };

export default async function QualityPage({
  searchParams,
}: {
  searchParams: Promise<{ account?: string | string[] }>;
}) {
  const { account } = await searchParams;
  const initialAccount = Array.isArray(account) ? account[0] : account;
  return (
    <>
      <PageHeader title="Forskning" description="Check execution, funding and sample coverage before comparing paper accounts." />
      <ResearchNav active="quality" />
      <Quality key={initialAccount} initialAccount={initialAccount} />
    </>
  );
}
