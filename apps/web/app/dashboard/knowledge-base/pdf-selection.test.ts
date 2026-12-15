import { expect, it } from "vitest";
import { formatPdfLimit, maxPdfBytes, pdfSelectionError, resolveMaxPdfBytes } from "./pdf-selection";

it("accepts one nonempty PDF up to the limit, including files without a browser MIME type", () => {
  const pdf = { name: "Policy.PDF", type: "", size: maxPdfBytes } as File;
  expect(pdfSelectionError([pdf])).toBeNull();
  expect(pdfSelectionError([pdf, pdf])).toMatch(/one PDF/);
  expect(pdfSelectionError([{ ...pdf, name: "policy.txt" }])).toMatch(/Choose a PDF/);
  expect(pdfSelectionError([{ ...pdf, size: 0 }])).toMatch(/empty/);
  expect(pdfSelectionError([{ ...pdf, size: maxPdfBytes + 1 }])).toMatch(/20 MiB/);
});

it("resolves and enforces configured 5 MiB production limit", () => {
  const fiveMib = resolveMaxPdfBytes("5242880");
  expect(fiveMib).toBe(5 * 1024 * 1024);
  expect(formatPdfLimit(fiveMib)).toBe("5 MiB");
  const okPdf = { name: "Policy.pdf", type: "application/pdf", size: fiveMib } as File;
  expect(pdfSelectionError([okPdf], fiveMib)).toBeNull();
  expect(pdfSelectionError([{ ...okPdf, size: fiveMib + 1 }], fiveMib)).toMatch(/5 MiB/);
  expect(resolveMaxPdfBytes("invalid")).toBe(20 * 1024 * 1024);
});
