export default function DashboardLoading() {
  return (
    <main className="sp-main">
      <p role="status" className="sp-muted">Loading administrator workspace…</p>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4" aria-hidden="true">
        {[0, 1, 2, 3].map((key) => <div key={key} className="sp-skeleton" />)}
      </div>
      <div className="sp-skeleton" aria-hidden="true" />
    </main>
  );
}
