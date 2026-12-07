"use client";

import { useState } from "react";
import { LogOut } from "lucide-react";
import { createClient } from "@/lib/supabase/browser";

export function SignOut({ iconOnly = false }: { iconOnly?: boolean }) {
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);
  return (
    <div>
      <button type="button" disabled={pending} className="inline-flex min-h-10 items-center gap-2 rounded px-2 text-sm hover:bg-current/5"
        aria-label="Sign out" aria-busy={pending} title={iconOnly ? "Sign out" : undefined} onClick={async () => {
        setPending(true);
        setFailed(false);
        try {
          const { error } = await createClient().auth.signOut();
          if (!error) {
            window.location.replace("/login");
            return;
          }
        } catch {
          // Keep the session available so the customer can retry.
        }
        setFailed(true);
        setPending(false);
      }}><LogOut size={16} aria-hidden />{!iconOnly && (pending ? "Signing out…" : "Sign out")}</button>
      {failed && <p role="alert">Sign-out failed. Try again.</p>}
    </div>
  );
}
