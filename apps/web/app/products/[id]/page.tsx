import { ArrowLeft, MessageSquare } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { CatalogPage } from "@/app/components/products/catalog-page";
import { ProductImage } from "@/app/components/products/product-image";
import { ProductPurchaseControls } from "@/app/components/purchase/product-purchase-controls";
import { ApiError, getProduct } from "@/lib/api";
import { chatHref } from "@/lib/chat-location";
import { uuidParam } from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { navigationAccount } from "@/lib/customer-session";
import { getProductImage } from "@/lib/products/images";

export const metadata: Metadata = { title: "Product details" };

export default async function ProductDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const id = uuidParam((await params).id);
  if (!id) notFound();

  const [me, result] = await Promise.all([
    navigationAccount(),
    getProduct(id).then((product) => ({ product }), (error: unknown) => ({ error })),
  ]);

  if ("error" in result && result.error instanceof ApiError && result.error.status === 404) notFound();

  return (
    <CatalogPage me={me}>
      <Link href="/products" prefetch={false} className="sp-button"><ArrowLeft size={16} aria-hidden /> Back to products</Link>
      {"product" in result ? (
        <article className="sp-card grid items-start gap-6 md:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
          <div className="relative aspect-[4/3] overflow-hidden rounded-lg bg-[var(--canvas)]">
            <ProductImage key={result.product.sku} src={getProductImage(result.product.sku)}
              alt={result.product.name} sizes="(max-width: 768px) 100vw, 50vw" />
          </div>
          <div className="min-w-0 space-y-4 [overflow-wrap:anywhere]">
            <header className="space-y-2">
              {result.product.category && <p className="sp-muted text-sm">{result.product.category}</p>}
              <h1>{result.product.name}</h1>
              <p className="sp-badge">SKU: {result.product.sku}</p>
            </header>
            {result.product.description && <p className="sp-muted whitespace-pre-line">{result.product.description}</p>}
            <dl className="flex flex-wrap gap-x-8 gap-y-2 border-t border-[var(--line)] pt-4">
              <div><dt className="sp-muted text-sm">Unit price</dt><dd className="text-xl font-semibold tabular-nums">{formatMoney(result.product.price, result.product.currency ?? "INR")}</dd></div>
              <div><dt className="sp-muted text-sm">Availability</dt><dd className="font-semibold">{result.product.stock > 0 ? `${result.product.stock} in stock` : "Out of stock"}</dd></div>
            </dl>
            <ProductPurchaseControls product={result.product} me={me} />
            {me?.role !== "admin" && (
              <section aria-labelledby="product-help" className="space-y-3 rounded-lg bg-[var(--canvas)] p-4">
                <h2 id="product-help" className="font-semibold">Questions before you buy?</h2>
                <p className="sp-muted text-sm">Ask support chat about shipping or return policies. Mention SKU {result.product.sku} for context.</p>
                <Link href={chatHref(null, null, result.product.id)} prefetch={false} className="sp-primary">
                  <MessageSquare size={16} aria-hidden /> {me ? "Open support chat" : "Sign in to chat"}
                </Link>
              </section>
            )}
          </div>
        </article>
      ) : (
        <section className="sp-card" role="alert">
          <h1>Product details</h1>
          <p className="sp-muted mt-2 text-sm">Failed to load this product. Please try again.</p>
          <Link href={`/products/${id}`} prefetch={false} className="sp-button mt-4">Try again</Link>
        </section>
      )}
    </CatalogPage>
  );
}
