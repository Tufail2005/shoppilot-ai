import { createServerClient } from "@supabase/ssr";
import { cookies } from "next/headers";

import { getSupabaseServerConfig } from "./env";

export async function createClient() {
  const { url, anonKey, cookieName } = getSupabaseServerConfig();
  const cookieStore = await cookies();

  return createServerClient(url, anonKey, {
    cookieOptions: { name: cookieName },
    cookies: {
      getAll() {
        return cookieStore.getAll();
      },
      setAll(cookiesToSet) {
        try {
          for (const { name, value, options } of cookiesToSet) {
            cookieStore.set(name, value, options);
          }
        } catch {
          // Server Components cannot write cookies.
          // Session refresh is handled by middleware.
        }
      },
    },
  });
}
