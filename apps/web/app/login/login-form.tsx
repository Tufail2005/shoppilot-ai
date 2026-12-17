"use client";

import { isAuthError, type Session } from "@supabase/supabase-js";
import { Check, Copy } from "lucide-react";
import { useRouter } from "next/navigation";
import { useEffect, useState, useSyncExternalStore, type FormEvent } from "react";

import { ApiError, getMe } from "@/lib/api";
import { postLoginDestination } from "@/lib/login-redirect";
import { createClient } from "@/lib/supabase/browser";
import styles from "./auth-form.module.css";
import { PasswordInput } from "./password-input";

const subscribeToHydration = () => () => {};

const DEMO_CREDENTIALS = {
  email: "testtufail@gmail.com",
  password: "123456",
} as const;

export function LoginForm({ redirectTo }: { redirectTo: string }) {
  const router = useRouter();
  const hydrated = useSyncExternalStore(subscribeToHydration, () => true, () => false);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [retrySession, setRetrySession] = useState<Session | null>(null);
  const [copiedField, setCopiedField] = useState<"email" | "password" | null>(null);

  useEffect(() => {
    if (!copiedField) {
      return;
    }

    const timer = window.setTimeout(() => setCopiedField(null), 2000);
    return () => window.clearTimeout(timer);
  }, [copiedField]);

  async function copyDemoField(field: "email" | "password", value: string) {
    try {
      await navigator.clipboard.writeText(value);
      setCopiedField(field);
    } catch {
      setCopiedField(null);
    }
  }

  function applyDemoCredentials() {
    setEmail(DEMO_CREDENTIALS.email);
    setPassword(DEMO_CREDENTIALS.password);
    setError(null);
    setRetrySession(null);
  }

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
    <>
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
          className={styles.input}
        />
      </div>

      {/* Password */}
      <div>
        <label htmlFor="password" className="mb-2 block text-sm font-medium text-slate-700">
          Password
        </label>

        <PasswordInput
          autoComplete="current-password"
          placeholder="Enter your password"
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          disabled={loading || !hydrated}
        />
      </div>

      {/* Submit */}
      <button
        type="submit"
        disabled={loading || !hydrated}
        className={styles.submit}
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

    <section
      aria-labelledby="demo-account-heading"
      className="mt-6 rounded-xl border border-slate-200 bg-slate-50 p-4"
    >
      <div className="flex items-center justify-between gap-2">
        <h2 id="demo-account-heading" className="text-sm font-semibold text-slate-950">
          Demo Account
        </h2>
        <span className="rounded-full bg-slate-200/80 px-2 py-0.5 text-xs font-medium text-slate-700">
          Customer
        </span>
      </div>

      <p className="mt-1 text-xs leading-5 text-slate-600">
        Try ShopPilot AI using the demo account without creating a new account.
      </p>

      <div className="mt-3 space-y-2 text-xs">
        {(
          [
            { key: "email", label: "Email", value: DEMO_CREDENTIALS.email },
            { key: "password", label: "Password", value: DEMO_CREDENTIALS.password },
          ] as const
        ).map(({ key, label, value }) => {
          const isCopied = copiedField === key;
          const Icon = isCopied ? Check : Copy;

          return (
            <div
              key={key}
              className="flex items-center justify-between gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2"
            >
              <div className="min-w-0">
                <span className="text-slate-500">{label}: </span>
                <span className="font-mono font-medium text-slate-900 break-all">
                  {value}
                </span>
              </div>

              <button
                type="button"
                onClick={() => void copyDemoField(key, value)}
                aria-label={isCopied ? `Copied demo ${key}` : `Copy demo ${key}`}
                className="inline-flex shrink-0 items-center gap-1 rounded-md border border-slate-200 bg-slate-50 px-2 py-1 text-xs font-medium text-slate-700 transition hover:bg-slate-100 hover:text-slate-950"
              >
                <Icon size={13} aria-hidden />
                <span>{isCopied ? "Copied" : "Copy"}</span>
              </button>
            </div>
          );
        })}
      </div>

      <button
        type="button"
        onClick={applyDemoCredentials}
        disabled={loading || !hydrated}
        className="mt-3 flex h-10 w-full items-center justify-center rounded-xl border border-slate-300 bg-white px-4 text-sm font-medium text-slate-900 transition hover:bg-slate-100 disabled:cursor-not-allowed disabled:opacity-60"
      >
        Use Demo Credentials
      </button>
    </section>
    </>
  );
}
