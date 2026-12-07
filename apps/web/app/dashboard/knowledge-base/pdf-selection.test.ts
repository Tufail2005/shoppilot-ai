import { expect, it } from "vitest";
import { maxPdfBytes, pdfSelectionError } from "./pdf-selection";

it("accepts one nonempty PDF up to the limit, including files without a browser MIME type", () => {
  const pdf = { name: "Policy.PDF", type: "", size: maxPdfBytes } as File;
  expect(pdfSelectionError([pdf])).toBeNull();
  expect(pdfSelectionError([pdf, pdf])).toMatch(/one PDF/);
  expect(pdfSelectionError([{ ...pdf, name: "policy.txt" }])).toMatch(/Choose a PDF/);
  expect(pdfSelectionError([{ ...pdf, size: 0 }])).toMatch(/empty/);
  expect(pdfSelectionError([{ ...pdf, size: maxPdfBytes + 1 }])).toMatch(/20 MiB/);
});
