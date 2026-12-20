import { ChartNoAxesCombined, ClipboardList, Files, FlaskConical, Gauge, Timer } from "lucide-react";
import Link from "next/link";

import { cx } from "@/lib/cx";

export function ResearchNav({ active }: { active: "accounts" | "quality" | "timing" | "studies" | "trials" }) {
  const links = [
    { href: "/research", key: "accounts", label: "Accounts", icon: FlaskConical },
    { href: "/research/quality", key: "quality", label: "Data quality", icon: Gauge },
    { href: "/research/timing", key: "timing", label: "Copy timing", icon: Timer },
    { href: "/research/trials", key: "trials", label: "Controlled trials", icon: ClipboardList },
    { href: "/research/studies", key: "studies", label: "Study reports", icon: Files },
    { href: "/analytics", key: "analytics", label: "Analytics", icon: ChartNoAxesCombined },
  ];
  return (
    <nav aria-label="Forskning" className="grid grid-cols-2 gap-1 rounded-xl border border-line bg-surface p-1 shadow-card sm:flex sm:flex-wrap">
      {links.map(({ href, key, label, icon: Icon }) => (
        <Link
          key={key}
          href={href}
          aria-current={active === key ? "page" : undefined}
          className={cx(
            "inline-flex grow items-center justify-center gap-1.5 rounded-lg px-2 py-2 text-xs font-medium transition-colors sm:text-sm",
            active === key ? "bg-info/10 text-info" : "text-fg-3 hover:bg-surface-2 hover:text-fg",
          )}
        >
          <Icon className="size-4" aria-hidden="true" />
          {label}
        </Link>
      ))}
    </nav>
  );
}
