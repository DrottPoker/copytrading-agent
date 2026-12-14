import { ChartNoAxesCombined, ClipboardList, Gauge, Files, FlaskConical } from "lucide-react";
import Link from "next/link";

import { cx } from "@/lib/cx";

export function ResearchNav({ active }: { active: "accounts" | "quality" | "studies" | "trials" }) {
  const links = [
    { href: "/research", key: "accounts", label: "Accounts", icon: FlaskConical },
    { href: "/research/quality", key: "quality", label: "Data quality", icon: Gauge },
    { href: "/research/trials", key: "trials", label: "Controlled trials", icon: ClipboardList },
    { href: "/research/studies", key: "studies", label: "Study reports", icon: Files },
    { href: "/analytics", key: "analytics", label: "Analytics", icon: ChartNoAxesCombined },
  ];
  return (
    <nav aria-label="Forskning" className="flex flex-wrap gap-x-5 border-b border-line">
      {links.map(({ href, key, label, icon: Icon }) => (
        <Link
          key={key}
          href={href}
          aria-current={active === key ? "page" : undefined}
          className={cx(
            "inline-flex items-center gap-1.5 border-b-2 py-2 text-sm font-medium hover:text-fg",
            active === key ? "border-fg text-fg" : "border-transparent text-fg-3",
          )}
        >
          <Icon className="size-4" aria-hidden="true" />
          {label}
        </Link>
      ))}
    </nav>
  );
}
