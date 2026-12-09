import { ArrowLeft, ArrowRight, Package } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { redirect } from "next/navigation";

import { CatalogPage } from "@/app/components/products/catalog-page";
import { ProductImage } from "@/app/components/products/product-image";
import { ProductPurchaseControls } from "@/app/components/purchase/product-purchase-controls";
import { ApiError, getProducts } from "@/lib/api";
import { formatMoney } from "@/lib/currency";
import { navigationAccount } from "@/lib/customer-session";
import { getProductImage } from "@/lib/products/images";

export const metadata: Metadata = { title: "Products" };

const PAGE_SIZE = 5;
// Category names match the seeded data (supabase/seed.sql).
const CATEGORIES = ["Clothing", "Footwear", "Accessories", "Beauty", "Home"] as const;

type QueryParamValue = string | string[] | undefined;

function parseOffset(raw: QueryParamValue): number {
  if (typeof raw !== "string" || !/^(0|[1-9]\d*)$/.test(raw)) return 0;
  const value = Number(raw);
  return Number.isSafeInteger(value) && value % PAGE_SIZE === 0 ? value : 0;
}

function buildProductsUrl(category?: string, offset = 0): string {
  const params = new URLSearchParams();
  if (category) params.set("category", category);
  if (offset > 0) params.set("offset", String(offset));
  return params.size ? `/products?${params}` : "/products";
}

export default async function ProductsPage({ searchParams }: PageProps<"/products">) {
  const { category, offset } = await searchParams;
  const currentCategory = typeof category === "string" && category ? category : undefined;
  const currentOffset = parseOffset(offset);

  const [me, result] = await Promise.all([
    navigationAccount(),
    getProducts({ limit: PAGE_SIZE, offset: currentOffset, category: currentCategory })
      .then((data) => ({ data }), (error: unknown) => ({ error })),
  ]);
  const data = "data" in result ? result.data : null;

  if (data && data.total > 0 && currentOffset >= data.total) {
    redirect(buildProductsUrl(currentCategory, Math.floor((data.total - 1) / PAGE_SIZE) * PAGE_SIZE));
  }

  return (
    <CatalogPage me={me}>
      <header>
        <h1>Products</h1>
        <p className="sp-muted mt-1 text-sm">Browse the catalog for product details, prices, and availability.</p>
      </header>

      <nav aria-label="Product categories" className="sp-actions">
        {[undefined, ...CATEGORIES].map((name) => {
          const active = name === currentCategory;
          return (
            <Link key={name ?? "all"} href={name && active ? "/products" : buildProductsUrl(name)}
              aria-current={active ? "page" : undefined} prefetch={false}
              className={active ? "sp-primary" : "sp-button"}>{name ?? "All"}</Link>
          );
        })}
      </nav>

      {"error" in result && (
        <section className="sp-card" role="alert">
          <p className="font-semibold">Failed to load products.</p>
          <p className="sp-muted mt-1 text-sm">
            {result.error instanceof ApiError ? `HTTP ${result.error.status}. The API returned an error.` : "The API is unreachable."}
          </p>
          <Link href={buildProductsUrl(currentCategory, currentOffset)} prefetch={false} className="sp-button mt-4">Try again</Link>
        </section>
      )}
      {data?.total === 0 && (
        <section className="sp-card text-center">
          <Package className="mx-auto mb-3 text-[var(--accent)]" size={25} aria-hidden />
          <p className="font-semibold">No products found</p>
          <p className="sp-muted mt-1 text-sm">There are no products in the catalog for this filter.</p>
          <Link href="/products" prefetch={false} className="sp-button mt-4">View all products</Link>
        </section>
      )}
      {data && data.total > 0 && (
        <>
          <p className="sp-muted text-sm">Showing {data.offset + 1}&ndash;{data.offset + data.items.length} of {data.total}</p>
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
            {data.items.map((product) => (
              <article key={product.id} className="sp-card flex flex-col gap-3">
                <div className="relative aspect-[4/3] overflow-hidden rounded-lg bg-[var(--canvas)]">
                  <ProductImage key={product.sku} src={getProductImage(product.sku)} alt={product.name} />
                </div>
                <div className="min-w-0 space-y-1">
                  {product.category && <p className="sp-muted text-xs [overflow-wrap:anywhere]">{product.category}</p>}
                  <h2 className="text-lg font-semibold tracking-tight [overflow-wrap:anywhere]">
                    <Link href={`/products/${product.id}`} prefetch={false} className="hover:text-[var(--accent)] hover:underline">
                      {product.name}
                    </Link>
                  </h2>
                  <span className="sp-badge [overflow-wrap:anywhere]">{product.sku}</span>
                  {product.description && <p className="sp-muted text-sm [overflow-wrap:anywhere]">{product.description}</p>}
                </div>
                <div className="mt-auto space-y-2 border-t border-[var(--line)] pt-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <p className="font-semibold tabular-nums">{formatMoney(product.price, product.currency ?? "INR")}</p>
                    <p className="sp-muted text-sm">{product.stock > 0 ? `${product.stock} in stock` : "Out of stock"}</p>
                  </div>
                  <ProductPurchaseControls product={product} me={me} compact />
                </div>
              </article>
            ))}
          </div>
          {(data.offset > 0 || data.offset + PAGE_SIZE < data.total) && (
            <nav aria-label="Pagination" className="flex flex-wrap justify-between gap-2">
              {data.offset > 0 && (
                <Link href={buildProductsUrl(currentCategory, data.offset - PAGE_SIZE)} prefetch={false} className="sp-button">
                  <ArrowLeft size={16} aria-hidden /> Previous
                </Link>
              )}
              {data.offset + PAGE_SIZE < data.total && (
                <Link href={buildProductsUrl(currentCategory, data.offset + PAGE_SIZE)} prefetch={false} className="sp-button ml-auto">
                  Next <ArrowRight size={16} aria-hidden />
                </Link>
              )}
            </nav>
          )}
        </>
      )}
    </CatalogPage>
  );
}
