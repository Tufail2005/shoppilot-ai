import { afterEach, expect, it, vi } from "vitest";

import {
  documentFilters,
  documentsHref,
  parseDocumentOffset,
  uploadAdminDocument,
} from "./admin-workspaces";

afterEach(() => vi.unstubAllGlobals());

it("keeps only exact filter values and preserves them across pages", () => {
  expect(documentFilters("ready", "public")).toEqual({ status: "ready", visibility: "public" });
  expect(documentFilters("unknown", ["public"])).toEqual({});
  expect(documentFilters(undefined, undefined)).toEqual({});
  expect(documentsHref("/dashboard/knowledge-base", 40, { visibility: "internal" }))
    .toBe("/dashboard/knowledge-base?visibility=internal&offset=40");
  expect(documentsHref("/dashboard/knowledge-base", 0, {}))
    .toBe("/dashboard/knowledge-base");
});

it("accepts the final document page and recovers to the start above the API cap", () => {
  expect(parseDocumentOffset("100000")).toBe(100_000);
  expect(parseDocumentOffset("100020")).toBe(0);
  expect(parseDocumentOffset(["20", "40"])).toBe(0);
});

it("uploads multipart without setting a manual Content-Type", async () => {
  const fetchMock = vi.fn(async (input: string | URL | Request, init: RequestInit) => {
    void input;
    void init;
    return new Response(JSON.stringify({
      id: "4447a78a-8b83-4982-8e1e-18f894115645",
      title: "manual",
      visibility: "public",
      status: "ready",
      version: 1,
      created_at: "2026-12-02T00:00:00Z",
      updated_at: "2026-12-02T00:00:00Z",
      failure_stage: null,
      failure_message: null,
      ingestion_claim: null,
    }), { status: 201, headers: { "Content-Type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetchMock);

  const file = new File(["%PDF-1.4"], "manual.pdf", { type: "application/pdf" });
  await uploadAdminDocument("token", file, "public", new AbortController().signal);

  const init = fetchMock.mock.calls[0][1] as RequestInit;
  expect(new Headers(init.headers).has("Content-Type")).toBe(false);
  const body = init.body as FormData;
  expect(body.get("file")).toBe(file);
  expect(body.get("visibility")).toBe("public");
});
