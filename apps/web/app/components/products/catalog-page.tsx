import type { ReactNode } from "react";

import type { Me } from "@/lib/api";
import { CustomerPage } from "../customer-page";
import { Navbar } from "../home/navbar";

export function CatalogPage({ me, children }: { me: Me | null; children: ReactNode }) {
  const content = <main className="sp-main">{children}</main>;

  return me?.role === "customer" ? (
    <CustomerPage me={me}>{content}</CustomerPage>
  ) : (
    <div className="min-h-screen bg-[var(--canvas)]">
      <Navbar me={me} publicPage />
      {content}
    </div>
  );
}
