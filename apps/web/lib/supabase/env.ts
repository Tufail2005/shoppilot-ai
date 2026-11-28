/**
 * The auth cookie name Supabase derives by default:
 * `sb-<first hostname label>-auth-token`.
 *
 * Every client pins this name explicitly. The browser always talks to
 * `NEXT_PUBLIC_SUPABASE_URL`; a server-reachable `SUPABASE_SERVER_URL`
 * (Docker) may use a different host, and without the explicit name the
 * server would look for a different cookie and never see the session.
 */
export function authCookieName(publicUrl: string): string {
  return `sb-${new URL(publicUrl).hostname.split(".")[0]}-auth-token`;
}

function publicConfig() {
  const url = process.env.NEXT_PUBLIC_SUPABASE_URL;
  const anonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

  if (!url || !anonKey) {
    throw new Error(
      "Missing Supabase environment variables: NEXT_PUBLIC_SUPABASE_URL and NEXT_PUBLIC_SUPABASE_ANON_KEY must both be set.",
    );
  }

  return { url, anonKey, cookieName: authCookieName(url) };
}

export function getSupabaseClientConfig() {
  return publicConfig();
}

/**
 * Server-side configuration. `SUPABASE_SERVER_URL` may point at a host
 * reachable only from the server (Docker Compose); the cookie name still
 * follows the public URL so browser and server share one session.
 */
export function getSupabaseServerConfig() {
  const { url: publicUrl, anonKey, cookieName } = publicConfig();

  return {
    url: process.env.SUPABASE_SERVER_URL || publicUrl,
    anonKey,
    cookieName,
  };
}
