import Link from "next/link";

export function CustomerAccessNotice({ kind }: { kind: "denied" | "unavailable" }) {
  return (
    <main className="mx-auto max-w-xl space-y-4 p-8">
      <h1 className="text-2xl font-semibold">
        {kind === "denied" ? "Customer accounts only" : "Account check unavailable"}
      </h1>
      <p>{kind === "denied"
        ? "This page is available to customer accounts."
        : "Your session has not been discarded. Refresh the page to try again."}</p>
      <Link href="/" className="underline">Back to home</Link>
    </main>
  );
}
