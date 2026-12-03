"use client";

export default function DashboardError({ reset }: { reset: () => void }) {
  return (
    <main className="mx-auto max-w-5xl space-y-4 px-5 py-8">
      <h1 className="text-2xl font-semibold">Administrator workspace unavailable</h1>
      <button type="button" onClick={reset} className="underline">Retry rendering</button>
    </main>
  );
}
