import type { ReactNode } from "react";

import type { Me } from "@/lib/api";
import { AccountBoundary } from "./account-boundary";
import { WorkspaceShell } from "./workspace-shell";

export { CustomerAccessNotice } from "./customer-access-notice";

export function CustomerPage({ me, children }: { me: Me; children: ReactNode }) {
  return (
    <AccountBoundary key={me.id} accountId={me.id}>
      <WorkspaceShell me={me}>{children}</WorkspaceShell>
    </AccountBoundary>
  );
}
