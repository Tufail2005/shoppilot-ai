import Link from "next/link";
import { notFound, redirect } from "next/navigation";
import { commerceCard } from "@/app/components/commerce";
import { ApiError } from "@/lib/api";

export function AdminAccessNotice({ kind }: { kind: "denied" | "unavailable" }) {
  return (
    <main className="mx-auto max-w-xl space-y-4 p-8">
      <h1 className="text-2xl font-semibold">
        {kind === "denied" ? "Administrator accounts only" : "Account check unavailable"}
      </h1>
      {kind === "unavailable" && <p role="alert">Refresh the page to check access again.</p>}
      <Link href="/" className="underline">Back to home</Link>
    </main>
  );
}

export function adminReadDenied(error: unknown, href: string, detail = false) {
  if (error instanceof ApiError) {
    if (detail && error.status === 404) notFound();
    if (error.status === 401) redirect(`/login?${new URLSearchParams({ redirectTo: href })}`);
    return error.status === 403;
  }
  return false;
}

export function AdminReadFailure({ resource, href }: { resource: string; href: string }) {
  return <section className={commerceCard} role="alert">
    <p>Could not load {resource}.</p>
    <Link href={href} prefetch={false} className="underline">Try again</Link>
  </section>;
}
