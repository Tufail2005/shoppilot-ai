"use client";

export default function DashboardError({ reset }: { reset: () => void }) {
  return (
    <main className="sp-main">
      <section className="sp-card space-y-3" role="alert">
        <h1>Administrator workspace unavailable</h1>
        <button type="button" onClick={reset} className="sp-button sp-primary">Retry rendering</button>
      </section>
    </main>
  );
}
