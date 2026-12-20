import type { Metadata } from "next";

import { ResearchNav } from "@/components/research/ResearchNav";
import { Timing } from "@/components/research/Timing";
import { PageHeader } from "@/components/ui/primitives";

export const metadata: Metadata = { title: "Copy timing | Forskning" };

export default function TimingPage() {
  return (
    <>
      <PageHeader title="Forskning" description="Compare source holding times with the first recorded paper decisions." />
      <ResearchNav active="timing" />
      <Timing />
    </>
  );
}
