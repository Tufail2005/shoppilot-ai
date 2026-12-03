"use client";

import { useRouter } from "next/navigation";
import { useTransition, type ReactNode } from "react";

export function WorkspaceRefresh({ children, hasSnapshot, resource, label = "Refresh" }: {
  children?: ReactNode;
  hasSnapshot: boolean;
  resource: string;
  label?: string;
}) {
  const router = useRouter();
  const [pending, startTransition] = useTransition();
  return (
    <div className="space-y-4">
      <button type="button" disabled={pending}
        className="rounded border px-3 py-2 focus-visible:outline-2 focus-visible:outline-offset-2"
        onClick={() => {
          if (!pending) startTransition(() => router.refresh());
        }}>
        {hasSnapshot ? label : "Try again"}
      </button>
      <p role="status" className={pending ? undefined : "sr-only"}>
        {pending && (hasSnapshot ? `Showing the previous snapshot while refreshing. Updating ${resource}.` : `Loading ${resource}…`)}
      </p>
      {children && <div aria-busy={pending} className="space-y-6">{children}</div>}
    </div>
  );
}
