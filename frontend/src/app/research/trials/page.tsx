import type { Metadata } from "next";

import { ResearchNav } from "@/components/research/ResearchNav";
import { Trials } from "@/components/research/Trials";
import { PageHeader } from "@/components/ui/primitives";

export const metadata: Metadata = { title: "Controlled trials | Forskning" };

export default function TrialsPage() {
  return (
    <>
      <PageHeader title="Forskning" description="Freeze one comparison before collecting new data. Each run remains in the trial register." />
      <ResearchNav active="trials" />
      <Trials />
    </>
  );
}
