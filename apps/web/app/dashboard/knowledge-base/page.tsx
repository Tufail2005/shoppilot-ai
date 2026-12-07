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
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1>Knowledge base</h1>
          <p className="sp-muted">Manage the documents available to the AI assistant.</p>
        </div>
        <a className="sp-button sp-primary" href="#upload-document">Upload document</a>
      </header>
      <WorkspaceRefresh resource="the document list" hasSnapshot={!("error" in result)}>
        <section className={commerceCard}>
          <h2 className="font-semibold">Documents</h2>
          <form key={`${filters.status}:${filters.visibility}`} method="get" action={path} aria-label="Document filters"
            className="flex flex-wrap items-end gap-3">
            <label className="grid gap-1 text-sm">Status
              <select className="sp-input" name="status" defaultValue={filters.status ?? ""}>
                <option value="">Any status</option>
                <option value="processing">Processing</option>
                <option value="ready">Ready</option>
                <option value="failed">Failed</option>
              </select>
            </label>
            <label className="grid gap-1 text-sm">Visibility
              <select className="sp-input" name="visibility" defaultValue={filters.visibility ?? ""}>
                <option value="">Any visibility</option>
                <option value="internal">Internal</option>
                <option value="public">Public</option>
              </select>
            </label>
            <button type="submit" className="sp-button sp-primary">Apply filters</button>
          </form>
          <p className="sp-muted text-sm">Filters match exactly. Their combined result is shown.</p>
        </section>
        {"error" in result ? <AdminReadFailure resource="documents" href={href} /> : <>
          <section className="sp-card !p-0">
            <p className="sp-muted p-4 text-sm">Database snapshot: <Timestamp value={result.as_of} />; {result.total} matching document(s).</p>
            {result.total === 0 ? <p className="px-4 pb-4">No documents found.</p>
              : result.items.length === 0 ? <p className="px-4 pb-4">No documents on this page.</p>
              : <div className="overflow-x-auto" role="region" aria-label="Document results" tabIndex={0}>
                <table className="sp-table min-w-[46rem]">
                  <thead><tr>{["Document", "Visibility", "Version", "Status", "Dates", "Actions"].map((label) =>
                    <th key={label} scope="col">{label}</th>)}</tr></thead>
                  <tbody>{result.items.map((document) => (
                    <DocumentRow key={`${access.me.id}:${document.id}`} accountId={access.me.id} document={document} snapshot={result.as_of} />
                  ))}</tbody>
                </table>
              </div>}
            {(result.total > 0 || offset > 0) && <nav aria-label="Pagination"
              className="sp-actions border-t border-[var(--line)] px-4 py-3 text-sm">
              {offset > 0 && <Link prefetch={false} className="sp-button"
                href={documentsHref(path,
                  Math.max(0, Math.min(offset - result.limit, Math.floor((result.total - 1) / result.limit) * result.limit)),
                  filters)}>Previous</Link>}
              <span>{result.items.length
                ? `${offset + 1}–${offset + result.items.length} of ${result.total}`
                : "No results on this page"}</span>
              {offset + result.limit < result.total && offset + result.limit <= maxDocumentOffset &&
                <Link prefetch={false} className="sp-button"
                  href={documentsHref(path, offset + result.limit, filters)}>Next</Link>}
            </nav>}
          </section>
        </>}
        <DocumentUpload key={access.me.id} accountId={access.me.id} />
      </WorkspaceRefresh>
    </main>
  );
}
