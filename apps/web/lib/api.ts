export const BROWSER_API_URL =
  process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
const API_URL =
  process.env.API_URL ??
  BROWSER_API_URL;


export async function getApiHealth() {
  const response = await fetch(`${API_URL}/health`, {
    cache: "no-store",
  });

  if (!response.ok) {
    throw new Error("API health check failed");
  }

  return response.json() as Promise<{
    status: string;
  }>;
}

export type Product = {
  id: string; // uuid
  sku: string;
  name: string;
  description: string | null;
  // The backend serializes Decimal as a 2-decimal string (e.g. "790.00").
  price: string;
  currency?: string;
  stock: number;
  category: string | null;
  created_at: string; // ISO datetime
  updated_at: string; // ISO datetime
};

export type ProductList = {
  items: Product[];
  total: number;
  limit: number;
  offset: number;
};

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, readonly detail?: string, readonly payload?: unknown) {
    super(`API error ${status}`);
    this.name = "ApiError";
    this.status = status;
  }
}

export async function getProducts(params: {
  limit?: number;
  offset?: number;
  category?: string;
}): Promise<ProductList> {
  const search = new URLSearchParams();
  if (params.limit !== undefined) {
    search.set("limit", String(params.limit));
  }
  if (params.offset !== undefined && params.offset > 0) {
    search.set("offset", String(params.offset));
  }
  if (params.category) {
    search.set("category", params.category);
  }

  const query = search.toString();
  const response = await fetch(`${API_URL}/products${query ? `?${query}` : ""}`, {
    cache: "no-store",
  });

  if (!response.ok) {
    throw new ApiError(response.status);
  }

  return response.json() as Promise<ProductList>;
}

export async function getProduct(id: string): Promise<Product> {
  const response = await fetch(`${API_URL}/products/${encodeURIComponent(id)}`, {
    cache: "no-store",
  });

  if (!response.ok) {
    throw new ApiError(response.status);
  }

  return response.json() as Promise<Product>;
}

export type Me = {
  id: string;
  role: "customer" | "admin";
};

export async function getMe(token: string): Promise<Me> {
  return authenticatedJson("/me", token, {}, typeof window !== "undefined");
}

export async function authenticatedRequest(
  path: string,
  token: string,
  init: RequestInit = {},
  browser = false,
): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${token}`);
  return fetch(`${browser ? BROWSER_API_URL : API_URL}${path}`, {
    ...init,
    headers,
    cache: "no-store",
  });
}

export async function authenticatedJson<T>(
  path: string,
  token: string,
  init: RequestInit = {},
  browser = false,
  readErrorDetail = false,
): Promise<T> {
  const response = await authenticatedRequest(path, token, init, browser);

  if (!response.ok) {
    const body = readErrorDetail && response.status < 500
      ? await response.json().catch(() => null) : null;
    const rawDetail = body?.detail;
    const detail =
      typeof rawDetail === "string"
        ? rawDetail
        : rawDetail && typeof rawDetail === "object" && typeof rawDetail.message === "string"
          ? rawDetail.message
          : undefined;
    throw new ApiError(response.status, detail, rawDetail);
  }

  return response.json() as Promise<T>;
}
