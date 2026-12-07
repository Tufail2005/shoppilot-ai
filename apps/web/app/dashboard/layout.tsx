import type { ReactNode } from "react";

import { AccountBoundary } from "@/app/components/account-boundary";
import { WorkspaceShell } from "@/app/components/workspace-shell";
import { requireAdmin } from "@/lib/admin-session";
import { AdminAccessNotice } from "./notice";

export default async function DashboardLayout({ children }: { children: ReactNode }) {
  const access = await requireAdmin("/dashboard");
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  return (
    <AccountBoundary key={access.me.id} accountId={access.me.id}>
      <WorkspaceShell me={access.me}>{children}</WorkspaceShell>
    </AccountBoundary>
  );
}
