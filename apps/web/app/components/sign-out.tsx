"use client";

import { useState } from "react";
import { createClient } from "@/lib/supabase/browser";

export function SignOut() {
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);
  return (
    <div>
      <button type="button" disabled={pending} className="underline" onClick={async () => {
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
      }}>Sign out</button>
      {failed && <p role="alert">Sign-out failed. Try again.</p>}
    </div>
  );
}
