import { requireAdmin } from "@/lib/admin-session";
import { analyticsPreset } from "@/lib/admin-analytics";
import { AdminAccessNotice } from "../notice";
import { AnalyticsControls } from "./controls";

export default async function AnalyticsPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const access = await requireAdmin("/dashboard/analytics");
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  // Range selection is restored from the URL; the aggregate runs only after an
  // explicit Generate report or Refresh.
  return <AnalyticsControls key={access.me.id} accountId={access.me.id} initialPreset={analyticsPreset((await searchParams).range)} />;
}
