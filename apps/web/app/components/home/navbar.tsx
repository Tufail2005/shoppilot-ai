import Link from "next/link";
import type { Me } from "@/lib/api";
import { AccountBoundary } from "../account-boundary";
import { SignOut } from "../sign-out";

function LogoMark() {
  return (
    <div className="relative flex size-9 shrink-0 items-center justify-center">
      <div className="absolute size-7 rotate-45 rounded-[7px] bg-[#171717]" />
      <div className="absolute size-3.5 rounded-[3px] bg-[#f7f5f0]" />
      <div className="absolute left-[7px] top-[7px] size-2 rounded-full bg-[#171717]" />
    </div>
  );
}

export function ShopPilotBrand({ name = "ShopPilot" }: { name?: string }) {
  return (
    <Link href="/" className="flex items-center gap-2.5">
      <LogoMark />
      <span className="text-[18px] font-semibold tracking-[-0.03em]">{name}</span>
    </Link>
  );
}

export function Navbar({ me = null, publicPage = false }: { me?: Me | null; publicPage?: boolean }) {
  const header = (
    <header className="border-b border-black/10 bg-[#f7f5f0]">
      <div className="mx-auto flex min-h-[76px] max-w-[1440px] flex-wrap items-center justify-between gap-4 px-5 py-3 sm:px-8 lg:px-12">
        <ShopPilotBrand />

        <nav aria-label="Main" className="flex flex-wrap items-center gap-4 text-sm">
          <Link
            href="/products"
            className="text-sm text-black/60 transition hover:text-black"
          >
            Products
          </Link>

          {me?.role === "customer" ? (
            <>
              <Link href="/chat" prefetch={false}>Chat</Link>
              <Link href="/orders" prefetch={false}>Orders</Link>
              <Link href="/tickets" prefetch={false}>Tickets</Link>
            </>
          ) : me?.role === "admin" ? (
            <>
              <Link href="/dashboard" prefetch={false}>Overview</Link>
              <Link href="/dashboard/escalations" prefetch={false}>Escalations</Link>
              <Link href="/dashboard/tickets" prefetch={false}>Tickets</Link>
            </>
          ) : (
            <span className="hidden items-center gap-6 text-black/60 md:flex">
              <Link href="/#product" className="hover:text-black">Product</Link>
              <Link href="/#workflow" className="hover:text-black">How it works</Link>
              <Link href="/#architecture" className="hover:text-black">Architecture</Link>
            </span>
          )}
        </nav>

        {me ? <SignOut /> : <div className="flex items-center gap-2 sm:gap-3">
          <Link
            href="/login"
            className="rounded-lg px-3.5 py-2.5 text-sm font-medium text-black/70 transition hover:bg-black/5 hover:text-black"
          >
            Log in
          </Link>

          <Link
            href="/signup"
            className="inline-flex items-center gap-2 rounded-lg bg-[#171717] px-4 py-2.5 text-sm font-medium text-white transition hover:bg-black/80"
          >
            Get started
            <span>→</span>
          </Link>
        </div>}
      </div>
    </header>
  );
  return me && publicPage
    ? <AccountBoundary accountId={me.id} redirectOnSignOut={false}>{header}</AccountBoundary>
    : header;
}
