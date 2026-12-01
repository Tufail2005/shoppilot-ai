import type { ReactNode } from "react";

import { AccountBoundary } from "@/app/components/account-boundary";
import { Navbar } from "@/app/components/home/navbar";
import { requireAdmin } from "@/lib/admin-session";
import { AdminAccessNotice } from "./notice";

export default async function DashboardLayout({ children }: { children: ReactNode }) {
  const access = await requireAdmin("/dashboard");
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  return (
    <AccountBoundary key={access.me.id} accountId={access.me.id}>
      <div className="min-h-screen bg-[#f7f5f0] text-[#171717]">
        <Navbar me={access.me} />
        {children}
      </div>
    </AccountBoundary>
  );
}
