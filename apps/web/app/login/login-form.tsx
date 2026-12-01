"use client";

import { isAuthError, type Session } from "@supabase/supabase-js";
import { useRouter } from "next/navigation";
import { useState, useSyncExternalStore, type FormEvent } from "react";

import { ApiError, getMe } from "@/lib/api";
import { postLoginDestination } from "@/lib/login-redirect";
import { createClient } from "@/lib/supabase/browser";

const subscribeToHydration = () => () => {};

export function LoginForm({ redirectTo }: { redirectTo: string }) {
  const router = useRouter();
  const hydrated = useSyncExternalStore(subscribeToHydration, () => true, () => false);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [retrySession, setRetrySession] = useState<Session | null>(null);

  async function completeSignIn(session: Session) {
    setLoading(true);
    setError(null);
    setRetrySession(null);

    try {
      const me = await getMe(session.access_token);
      router.replace(postLoginDestination(me.role, redirectTo));
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 401) {
        setError("Your session could not be verified. Please sign in again.");
        return;
      }

      if (cause instanceof ApiError && cause.status === 403) {
        setError("This account is not authorized to use ShopPilot.");
        return;
      }

      // A temporary backend or network failure must not discard the valid
      // Supabase session; the user can retry the verification.
      setRetrySession(session);
      setError("We could not verify your account. Please try again.");
    } finally {
      setLoading(false);
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();

    if (loading) {
      return;
    }

    setLoading(true);
    setError(null);
    setRetrySession(null);

    try {
      const supabase = createClient();
      const { data, error: authError } =
        await supabase.auth.signInWithPassword({
          email,
          password,
        });

      if (authError) {
        if (isAuthError(authError)) {
          setError(authError.message);
        } else {
          setError("Something went wrong. Please try again.");
        }
        return;
      }

      if (data.session) {
        await completeSignIn(data.session);
        return;
      }

      setError("Something went wrong. Please try again.");
    } catch {
      setError("Something went wrong. Please try again.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <form method="post" onSubmit={handleSubmit} className="space-y-5">
      {/* Error */}
      {error && (
        <div
          role="alert"
          className="rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm leading-5 text-red-700"
        >
          <p>{error}</p>

          {retrySession && (
            <button
              type="button"
              onClick={() => void completeSignIn(retrySession)}
              disabled={loading}
              className="mt-2 font-medium underline underline-offset-4 disabled:opacity-60"
            >
              Try again
            </button>
          )}
        </div>
      )}

      {/* Email */}
      <div>
        <label
          htmlFor="email"
          className="mb-2 block text-sm font-medium text-slate-700"
        >
          Email
        </label>

        <input
          id="email"
          name="email"
          type="email"
          autoComplete="email"
          placeholder="you@example.com"
          value={email}
          onChange={(event) => setEmail(event.target.value)}
          required
          disabled={loading || !hydrated}
          className="h-12 w-full rounded-xl border border-slate-200 bg-white px-4 text-sm text-slate-950 outline-none transition placeholder:text-slate-400 focus:border-slate-400 focus:ring-4 focus:ring-slate-100 disabled:cursor-not-allowed disabled:bg-slate-50"
        />
      </div>

      {/* Password */}
      <div>
        <div className="mb-2 flex items-center justify-between">
          <label
            htmlFor="password"
            className="block text-sm font-medium text-slate-700"
          >
            Password
          </label>

          <button
            type="button"
            className="text-xs font-medium text-slate-500 hover:text-slate-950"
            disabled
          >
            Forgot password?
          </button>
        </div>

        <input
          id="password"
          name="password"
          type="password"
          autoComplete="current-password"
          placeholder="Enter your password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          required
          disabled={loading || !hydrated}
          className="h-12 w-full rounded-xl border border-slate-200 bg-white px-4 text-sm text-slate-950 outline-none transition placeholder:text-slate-400 focus:border-slate-400 focus:ring-4 focus:ring-slate-100 disabled:cursor-not-allowed disabled:bg-slate-50"
        />
      </div>

      {/* Submit */}
      <button
        type="submit"
        disabled={loading || !hydrated}
        className="flex h-12 w-full items-center justify-center rounded-xl bg-slate-950 px-4 text-sm font-medium text-white transition hover:bg-slate-800 focus:outline-none focus:ring-4 focus:ring-slate-200 disabled:cursor-not-allowed disabled:opacity-60"
      >
        {loading ? (
          <>
            <span className="mr-2 h-4 w-4 animate-spin rounded-full border-2 border-white/30 border-t-white" />
            Signing in...
          </>
        ) : (
          "Sign in"
        )}
      </button>
    </form>
  );
}
