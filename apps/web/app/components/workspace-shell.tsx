"use client";

import {
  BookOpen, Bot, CircleUserRound, Gauge, LayoutDashboard, LifeBuoy, Menu, MessageSquare,
  Package, PanelLeftClose, PanelLeftOpen, ShieldAlert, ShoppingBag, ShoppingCart, X, type LucideIcon,
} from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import type { Me } from "@/lib/api";
import { CART_UPDATED_EVENT, getCart } from "@/lib/cart";
import { dashboardCurrent } from "@/lib/dashboard-navigation";
import { createClient } from "@/lib/supabase/browser";
import { SignOut } from "./sign-out";

type Destination = readonly [string, string, LucideIcon];

const customer: Destination[] = [
  ["/chat", "Chat", MessageSquare], ["/products", "Products", Package],
  ["/cart", "Cart", ShoppingCart], ["/orders", "My Orders", ShoppingBag],
  ["/tickets", "My Tickets", LifeBuoy], ["/account", "Account Settings", CircleUserRound],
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
  const drawerId = useId();
  const open = useRef<HTMLButtonElement>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [cartCount, setCartCount] = useState<number>(0);
  const admin = me.role === "admin";
  const navLabel = admin ? "Administrator workspace" : "Customer workspace";

  useEffect(() => {
    const media = window.matchMedia("(min-width: 768px)");
    const close = () => { if (media.matches) drawer.current?.close(); };
    media.addEventListener("change", close);
    return () => media.removeEventListener("change", close);
  }, []);

  useEffect(() => {
    if (admin) return;
    let active = true;
    async function loadCartCount() {
      const {
        data: { session },
      } = await createClient().auth.getSession().catch(() => ({ data: { session: null } }));
      if (!active || !session?.access_token) return;
      const cart = await getCart(session.access_token, true).catch(() => null);
      if (active && cart) setCartCount(cart.item_count);
    }
    loadCartCount();
    function onCartUpdated(event: Event) {
      const count = (event as CustomEvent<{ itemCount?: number }>).detail?.itemCount;
      if (typeof count === "number") {
        setCartCount(count);
      } else {
        loadCartCount();
      }
    }
    window.addEventListener(CART_UPDATED_EVENT, onCartUpdated);
    return () => {
      active = false;
      window.removeEventListener(CART_UPDATED_EVENT, onCartUpdated);
    };
  }, [admin]);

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
          {(admin ? administrator : customer).map(([href, label, Icon]) => {
            const showCartCount = href === "/cart" && cartCount > 0;
            const accessibleLabel = showCartCount ? `${label} (${cartCount})` : label;
            return (
              <Link href={href} key={href} prefetch={false} aria-current={dashboardCurrent(pathname, href)}
                title={iconOnly ? accessibleLabel : undefined} aria-label={accessibleLabel} onClick={() => drawer.current?.close()}>
                <Icon size={17} className="shrink-0" aria-hidden />
                {!iconOnly && <span>{label}</span>}
                {!iconOnly && showCartCount && (
                  <span className="ml-auto rounded-full bg-[var(--accent)] px-1.5 py-0.5 text-[11px] font-semibold leading-none text-white tabular-nums">
                    {cartCount}
                  </span>
                )}
              </Link>
            );
          })}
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
            aria-expanded={drawerOpen} aria-controls={drawerId}
            className="grid size-11 place-items-center rounded hover:bg-white/10" onClick={() => {
              drawer.current?.showModal();
              setDrawerOpen(true);
            }}>
            <Menu size={22} aria-hidden />
          </button>
          <Link href="/" className="font-bold">ShopPilot AI</Link>
        </header>
        <div id="workspace-content" tabIndex={-1}>{children}</div>
      </div>
      <dialog ref={drawer} id={drawerId} aria-label={navLabel} className="sp-sidebar sp-drawer md:hidden"
        onClose={() => { setDrawerOpen(false); open.current?.focus(); }}
        onClick={(event) => { if (event.target === event.currentTarget) event.currentTarget.close(); }}>
        {rail(false, true)}
      </dialog>
    </div>
  );
}
