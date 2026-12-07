export default function ProductsLoading() {
  return (
    <main className="sp-main" aria-busy="true">
      <p role="status" className="sp-muted text-sm">Loading products…</p>
      <div aria-hidden="true" className="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
        <div className="sp-skeleton" />
        <div className="sp-skeleton" />
        <div className="sp-skeleton" />
      </div>
    </main>
  );
}
