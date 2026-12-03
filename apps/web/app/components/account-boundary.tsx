"use client";

import { useEffect, useRef, type ReactNode } from "react";
import { createClient } from "@/lib/supabase/browser";

export function AccountBoundary({ accountId, children, redirectOnSignOut = true }: {
  accountId: string | null;
  children: ReactNode;
  redirectOnSignOut?: boolean;
}) {
  const view = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const node = view.current;
    if (!node) return;
    let reloading = false;
    const hide = () => {
      for (const dialog of node.querySelectorAll<HTMLDialogElement>("dialog[open]")) dialog.close();
      node.hidden = true;
    };
    const reload = (signedOut = false) => {
      if (reloading) return;
      reloading = true;
      hide();
      if (signedOut && redirectOnSignOut) window.location.replace("/login");
      else window.location.reload();
    };
    const { data } = createClient().auth.onAuthStateChange((_event, session) => {
      if ((session?.user.id ?? null) !== accountId) reload(!session);
    });
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) reload();
    };
    window.addEventListener("pagehide", hide);
    window.addEventListener("pageshow", restore);
    return () => {
      data.subscription.unsubscribe();
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("pageshow", restore);
    };
  }, [accountId, redirectOnSignOut]);

  return <div ref={view}>{children}</div>;
}
