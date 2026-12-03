import Link from "next/link";

import { Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import {
  documentFilters,
  documentsHref,
  listAdminDocuments,
  maxDocumentOffset,
  parseDocumentOffset,
} from "@/lib/admin-workspaces";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../notice";
import { WorkspaceRefresh } from "../refresh";
import { DocumentRow } from "./document-row";
import { DocumentUpload } from "./upload";

const path = "/dashboard/knowledge-base";

export default async function KnowledgeBasePage({
  searchParams,
}: PageProps<"/dashboard/knowledge-base">) {
  const params = await searchParams;
  const offset = parseDocumentOffset(params.offset);
  const filters = documentFilters(params.status, params.visibility);
  const href = documentsHref(path, offset, filters);
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;

  const result = await listAdminDocuments(access.token, offset, filters)
    .catch((error: unknown) => ({ error }));
  if ("error" in result && adminReadDenied(result.error, href)) {
    return <AdminAccessNotice kind="denied" />;
  }

  return (
    <main className={commerceMain}>
      <h1 className="text-3xl font-semibold">Knowledge base</h1>
      <WorkspaceRefresh resource="the document list" hasSnapshot={!("error" in result)}>
        <DocumentUpload accountId={access.me.id} />
        <section className={commerceCard}>
          <h2 className="font-semibold">Documents</h2>
          <form method="get" action={path} aria-label="Document filters"
            className="flex flex-wrap items-end gap-3">
            <label className="grid gap-1">Status
              <select className="rounded border p-1" name="status" defaultValue={filters.status ?? ""}>
                <option value="">Any status</option>
                <option value="processing">Processing</option>
                <option value="ready">Ready</option>
                <option value="failed">Failed</option>
              </select>
            </label>
            <label className="grid gap-1">Visibility
              <select className="rounded border p-1" name="visibility" defaultValue={filters.visibility ?? ""}>
                <option value="">Any visibility</option>
                <option value="internal">Internal</option>
                <option value="public">Public</option>
              </select>
            </label>
            <button type="submit" className="rounded border px-3 py-1">Apply filters</button>
          </form>
          <p className="text-sm">Filters match exactly. Their combined result is shown.</p>
        </section>
        {"error" in result ? <AdminReadFailure resource="documents" href={href} /> : <>
          <p className="text-sm">Database snapshot: <Timestamp value={result.as_of} />; {result.total} matching document(s).</p>
          {result.total === 0 ? <p>No documents found.</p>
            : result.items.length === 0 ? <p>No documents on this page.</p>
            : <ul className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              {result.items.map((document) => (
                <li key={document.id} className={commerceCard}>
                  <DocumentRow accountId={access.me.id} document={document} snapshot={result.as_of} />
                </li>
              ))}
            </ul>}
          {(result.total > 0 || offset > 0) && <nav aria-label="Pagination"
            className="flex flex-wrap items-center gap-4 border-t border-black/10 py-4">
            {offset > 0 && <Link prefetch={false} className="underline"
              href={documentsHref(path,
                Math.max(0, Math.min(offset - result.limit, Math.floor((result.total - 1) / result.limit) * result.limit)),
                filters)}>Previous</Link>}
            <span>{result.items.length
              ? `${offset + 1}–${offset + result.items.length} of ${result.total}`
              : "No results on this page"}</span>
            {offset + result.limit < result.total && offset + result.limit <= maxDocumentOffset &&
              <Link prefetch={false} className="underline"
                href={documentsHref(path, offset + result.limit, filters)}>Next</Link>}
          </nav>}
        </>}
      </WorkspaceRefresh>
    </main>
  );
}
