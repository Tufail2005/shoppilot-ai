import { CircleUserRound, MessageSquare } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";

import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { requireCustomer } from "@/lib/customer-session";

export const metadata: Metadata = { title: "Account settings" };

export default async function AccountPage() {
  const access = await requireCustomer("/account");
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;

  const { me } = access;
  return (
    <CustomerPage me={me}>
      <main className="sp-main">
        <header>
          <h1>Account settings</h1>
          <p className="sp-muted mt-1 text-sm">View the identity you’re signed in with.</p>
        </header>

        <section aria-labelledby="profile-heading" className="sp-card max-w-3xl">
          <div className="flex items-center gap-3">
            <span className="grid size-12 shrink-0 place-items-center rounded-full bg-[var(--accent-soft)] text-[var(--accent)]">
              <CircleUserRound size={24} aria-hidden />
            </span>
            <div>
              <h2 id="profile-heading" className="font-semibold">Profile information</h2>
              <p className="sp-muted text-sm">These details are read-only.</p>
            </div>
          </div>
          <dl className="mt-5 grid gap-4 border-t border-[var(--line)] pt-5 sm:grid-cols-[2fr_1fr]">
            <div className="min-w-0">
              <dt className="sp-muted text-sm">Account ID</dt>
              <dd className="mt-1 font-mono text-sm [overflow-wrap:anywhere]">{me.id}</dd>
            </div>
            <div>
              <dt className="sp-muted text-sm">Account type</dt>
              <dd className="sp-badge mt-1 capitalize">{me.role}</dd>
            </div>
          </dl>
        </section>

        <section aria-labelledby="workspace-heading" className="sp-card max-w-3xl">
          <h2 id="workspace-heading" className="font-semibold">Customer workspace</h2>
          <p className="sp-muted mt-1 text-sm">Return to support or use Sign out in the workspace menu to end your session.</p>
          <div className="sp-actions mt-4">
            <Link href="/chat" prefetch={false} className="sp-button"><MessageSquare size={16} aria-hidden /> Open support chat</Link>
            <Link href="/orders" prefetch={false} className="sp-button">View my orders</Link>
            <Link href="/tickets" prefetch={false} className="sp-button">View my tickets</Link>
          </div>
        </section>
      </main>
    </CustomerPage>
  );
}
