"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { dashboardCurrent } from "@/lib/dashboard-navigation";

const destinations = [
  ["/dashboard", "Overview"],
  ["/dashboard/tickets", "Tickets"],
  ["/dashboard/escalations", "Escalations"],
  ["/dashboard/knowledge-base", "Knowledge base"],
  ["/dashboard/ai-operations", "AI operations"],
  ["/dashboard/analytics", "Analytics"],
] as const;

export function DashboardNavigation() {
  const pathname = usePathname();
  return (
    <nav aria-label="Administrator workspace" className="flex flex-wrap gap-1 text-sm">
      {destinations.map(([href, label]) => {
        const current = dashboardCurrent(pathname, href);
        return (
          <Link key={href} href={href} prefetch={false} aria-current={current}
            className={`rounded px-3 py-2 focus-visible:outline-2 focus-visible:outline-offset-2 ${
              current ? "bg-black/10 font-semibold underline" : "hover:bg-black/5"
            }`}>
            {label}
          </Link>
        );
      })}
    </nav>
  );
}
