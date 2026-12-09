import Link from "next/link";
import { notFound, redirect } from "next/navigation";

import { ApiError } from "@/lib/api";
import { pageHref, statusLabel, type Page } from "@/lib/commerce";
import { safeRedirect } from "@/lib/login-redirect";
import { CustomerAccessNotice } from "./customer-access-notice";

const timestamp = new Intl.DateTimeFormat("en", {
  dateStyle: "medium", timeStyle: "short", timeZone: "UTC",
});

export function Timestamp({ value }: { value: string }) {
  return <time dateTime={value}>{timestamp.format(new Date(value))} UTC</time>;
}

export function CommerceFailure({ error, href, resource, detail = false }: {
  error: unknown; href: string; resource: string; detail?: boolean;
}) {
  if (error instanceof ApiError) {
    if (detail && error.status === 404) notFound();
    if (error.status === 401) redirect(`/login?${new URLSearchParams({ redirectTo: safeRedirect(href) })}`);
    if (error.status === 403) return <CustomerAccessNotice kind="denied" />;
  }
  return (
    <section role="alert" className="space-y-2 rounded-xl border border-black/10 bg-white p-5">
      <p>Could not load {resource}.</p>
      <Link href={href} prefetch={false} className="underline">Try again</Link>
    </section>
  );
}

export function Pagination({ page, path, param, filters }: {
  page: Page<unknown>; path: string; param?: string; filters?: Record<string, string | undefined>;
}) {
  const { items, offset, limit, total } = page;
  if (total === 0) return null;
  return (
    <nav aria-label="Pagination" className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--line)] px-3 py-3 text-sm">
      {offset > 0 && (
        <Link href={pageHref(path, Math.max(0, Math.min(offset - limit, Math.floor((total - 1) / limit) * limit)), param, filters)}
          prefetch={false} className="sp-button">Previous</Link>
      )}
      <span>{items.length ? `${offset + 1}–${offset + items.length} of ${total}` : "No results on this page"}</span>
      {offset + limit < total && (
        <Link href={pageHref(path, offset + limit, param, filters)} prefetch={false} className="sp-button">Next</Link>
      )}
    </nav>
  );
}

export function CommerceLoading() {
  return <main className={commerceMain}><p role="status">Loading…</p><div className="sp-skeleton" aria-hidden /></main>;
}

export function StatusBadge({ value }: { value: string }) {
  return <span className="sp-badge" data-status={value}>{statusLabel(value)}</span>;
}

export const commerceMain = "sp-main";
export const commerceCard = "sp-card space-y-2";
