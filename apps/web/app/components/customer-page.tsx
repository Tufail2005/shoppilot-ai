import Link from "next/link";
import type { ReactNode } from "react";

import type { Me } from "@/lib/api";
import { AccountBoundary } from "./account-boundary";
import { WorkspaceShell } from "./workspace-shell";

export function CustomerPage({ me, children }: { me: Me; children: ReactNode }) {
  return (
    <AccountBoundary key={me.id} accountId={me.id}>
      <WorkspaceShell me={me}>{children}</WorkspaceShell>
    </AccountBoundary>
  );
}

export function CustomerAccessNotice({ kind }: { kind: "denied" | "unavailable" }) {
  return (
    <main className="mx-auto max-w-xl space-y-4 p-8">
      <h1 className="text-2xl font-semibold">
        {kind === "denied" ? "Customer accounts only" : "Account check unavailable"}
      </h1>
      <p>{kind === "denied"
        ? "This page is available to customer accounts."
        : "Your session has not been discarded. Refresh the page to try again."}</p>
      <Link href="/" className="underline">Back to home</Link>
    </main>
  );
}
