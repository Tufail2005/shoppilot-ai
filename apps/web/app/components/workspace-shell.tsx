"use client";

import {
  BookOpen, Bot, CircleUserRound, Gauge, LayoutDashboard, LifeBuoy, Menu, MessageSquare,
  Package, PanelLeftClose, PanelLeftOpen, ShieldAlert, ShoppingBag, X, type LucideIcon,
} from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useRef, useState, type ReactNode } from "react";
import type { Me } from "@/lib/api";
import { dashboardCurrent } from "@/lib/dashboard-navigation";
import { SignOut } from "./sign-out";

type Destination = readonly [string, string, LucideIcon];

const customer: Destination[] = [
  ["/chat", "Chat", MessageSquare], ["/products", "Products", Package],
  ["/orders", "My Orders", ShoppingBag], ["/tickets", "My Tickets", LifeBuoy],
  ["/account", "Account Settings", CircleUserRound],
];
const administrator: Destination[] = [
  ["/dashboard", "Overview", LayoutDashboard], ["/dashboard/knowledge-assistant", "Knowledge Assistant", Bot],
  ["/dashboard/orders", "Orders", ShoppingBag], ["/dashboard/tickets", "Tickets", LifeBuoy],
  ["/dashboard/knowledge-base", "Knowledge base", BookOpen], ["/dashboard/escalations", "Escalations", ShieldAlert],
  ["/dashboard/ai-operations", "AI operations", Gauge],
];

export function WorkspaceShell({ me, children }: { me: Me; children: ReactNode }) {
  const pathname = usePathname();
  const drawer = useRef<HTMLDialogElement>(null);
  const open = useRef<HTMLButtonElement>(null);
  const [collapsed, setCollapsed] = useState(false);
  const admin = me.role === "admin";
  const navLabel = admin ? "Administrator workspace" : "Customer workspace";

  useEffect(() => {
    const media = window.matchMedia("(min-width: 768px)");
    const close = () => { if (media.matches) drawer.current?.close(); };
    media.addEventListener("change", close);
    return () => media.removeEventListener("change", close);
  }, []);

  function rail(iconOnly: boolean, mobile = false) {
    return (
      <div className="flex h-full min-h-0 flex-col gap-4 p-3">
        <div className="flex items-center justify-between gap-2">
          <Link href="/" prefetch={false} aria-label="ShopPilot AI home" className="flex min-w-0 items-center gap-2" onClick={() => drawer.current?.close()}>
            <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-[var(--accent)]"><ShoppingBag size={17} aria-hidden /></span>
            {!iconOnly && <span className="whitespace-nowrap text-sm font-bold tracking-tight">ShopPilot AI</span>}
          </Link>
          {mobile && (
            <button type="button" aria-label="Close navigation" className="grid size-10 place-items-center" onClick={() => drawer.current?.close()}>
              <X size={20} aria-hidden />
            </button>
          )}
          {!mobile && !iconOnly && (
            <button type="button" aria-label="Collapse sidebar" className="grid size-9 place-items-center" onClick={() => setCollapsed(true)}>
              <PanelLeftClose size={16} aria-hidden />
            </button>
          )}
        </div>
        {iconOnly && <button type="button" aria-label="Expand sidebar" className="grid min-h-10 place-items-center" onClick={() => setCollapsed(false)}>
          <PanelLeftOpen size={17} aria-hidden />
        </button>}
        <nav aria-label={navLabel} className="sp-sidebar-nav overflow-y-auto">
          {(admin ? administrator : customer).map(([href, label, Icon]) => (
            <Link href={href} key={href} prefetch={false} aria-current={dashboardCurrent(pathname, href)}
              title={iconOnly ? label : undefined} aria-label={label} onClick={() => drawer.current?.close()}>
              <Icon size={17} className="shrink-0" aria-hidden />
              {!iconOnly && <span>{label}</span>}
            </Link>
          ))}
        </nav>
        <div className="mt-auto space-y-2 border-t border-white/15 pt-3">
          <div className="flex items-center gap-2" title={me.id}>
            <span className="grid size-8 shrink-0 place-items-center rounded-full bg-[var(--accent-soft)] text-[var(--accent)]"><CircleUserRound size={17} aria-hidden /></span>
            {!iconOnly && <div className="min-w-0"><p className="text-sm font-semibold">{admin ? "Administrator" : "Customer"}</p>
              <p className="truncate text-xs text-slate-300">Account {me.id.slice(0, 8)}</p></div>}
          </div>
          <SignOut iconOnly={iconOnly} />
        </div>
      </div>
    );
  }

  return (
    <div className="sp-workspace md:flex">
      <a href="#workspace-content" className="sp-button sp-skip">Skip to content</a>
      <aside className={`sp-sidebar sticky top-0 hidden h-dvh shrink-0 transition-[width] md:block ${collapsed ? "w-16" : "w-52 lg:w-56"}`}>
        {rail(collapsed)}
      </aside>
      <div className="min-w-0 flex-1">
        <header className="sp-sidebar flex min-h-14 items-center gap-2 px-3 md:hidden">
          <button type="button" ref={open} aria-label="Open navigation" aria-haspopup="dialog"
            className="grid size-11 place-items-center rounded hover:bg-white/10" onClick={() => drawer.current?.showModal()}>
            <Menu size={22} aria-hidden />
          </button>
          <Link href="/" className="font-bold">ShopPilot AI</Link>
        </header>
        <div id="workspace-content" tabIndex={-1}>{children}</div>
      </div>
      <dialog ref={drawer} aria-label={navLabel} className="sp-sidebar sp-drawer md:hidden"
        onClose={() => open.current?.focus()} onClick={(event) => { if (event.target === event.currentTarget) event.currentTarget.close(); }}>
        {rail(false, true)}
      </dialog>
    </div>
  );
}
