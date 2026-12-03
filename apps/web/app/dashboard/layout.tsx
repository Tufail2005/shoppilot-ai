import type { ReactNode } from "react";

import { AccountBoundary } from "@/app/components/account-boundary";
import { ShopPilotBrand } from "@/app/components/home/navbar";
import { SignOut } from "@/app/components/sign-out";
import { requireAdmin } from "@/lib/admin-session";
import { DashboardNavigation } from "./navigation";
import { AdminAccessNotice } from "./notice";

export default async function DashboardLayout({ children }: { children: ReactNode }) {
  const access = await requireAdmin("/dashboard");
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  return (
    <AccountBoundary key={access.me.id} accountId={access.me.id}>
      <div className="min-h-screen bg-[#f7f5f0] text-[#171717]">
        <header className="border-b border-black/10">
          <div className="mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-4 px-5 py-4 sm:px-8">
            <div>
              <ShopPilotBrand name="ShopPilot AI" />
              <p className="text-sm text-black/70">Administrator workspace</p>
            </div>
            <DashboardNavigation />
            <SignOut />
          </div>
        </header>
        {children}
      </div>
    </AccountBoundary>
  );
}
