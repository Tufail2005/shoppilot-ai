import { getAdminAnalytics } from "@/lib/admin-analytics";
import { ApiError } from "@/lib/api";
import { verifiedAccount } from "@/lib/customer-session";

const headers = { "Cache-Control": "private, no-store" };

export async function GET(request: Request) {
  const signal = AbortSignal.any([request.signal, AbortSignal.timeout(20_000)]);
  try {
    const account = await verifiedAccount();
    if (!account) return Response.json({}, { status: 401, headers });
    if (account.me.role !== "admin" || request.headers.get("X-ShopPilot-Account") !== account.me.id) {
      return Response.json({}, { status: 403, headers });
    }
    const data = await getAdminAnalytics(account.token, new URL(request.url).searchParams, signal);
    signal.throwIfAborted();
    return Response.json(data, { headers });
  } catch (error) {
    const status = error instanceof ApiError ? error.status : signal.aborted ? 504 : 503;
    const retryAfter = error instanceof ApiError ? error.retryAfter : undefined;
    return Response.json({}, { status, headers: retryAfter ? { ...headers, "Retry-After": retryAfter } : headers });
  }
}
