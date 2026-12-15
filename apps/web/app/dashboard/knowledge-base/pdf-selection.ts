const DEFAULT_MAX_PDF_BYTES = 20 * 1024 * 1024;
const MIN_PDF_BYTES = 1024 * 1024;
const MAX_ALLOWED_PDF_BYTES = 20 * 1024 * 1024;

export function resolveMaxPdfBytes(raw?: string): number {
  if (!raw) return DEFAULT_MAX_PDF_BYTES;
  const parsed = Number(raw.trim());
  if (!Number.isInteger(parsed) || parsed < MIN_PDF_BYTES || parsed > MAX_ALLOWED_PDF_BYTES) {
    return DEFAULT_MAX_PDF_BYTES;
  }
  return parsed;
}

export function formatPdfLimit(bytes: number): string {
  const mib = 1024 * 1024;
  if (bytes % mib === 0) return `${bytes / mib} MiB`;
  return `${(bytes / mib).toFixed(1)} MiB`;
}

export const maxPdfBytes = resolveMaxPdfBytes(process.env.NEXT_PUBLIC_MAX_DOCUMENT_SIZE);
export const maxPdfLabel = formatPdfLimit(maxPdfBytes);

export function pdfSelectionError(
  files: FileList | readonly File[],
  limitBytes: number = maxPdfBytes,
) {
  if (files.length !== 1) return "Choose one PDF file at a time.";
  const file = files[0];
  if (file.type !== "application/pdf" && !/\.pdf$/i.test(file.name)) return "Choose a PDF file.";
  if (file.size === 0) return "The PDF is empty.";
  if (file.size > limitBytes) return `The PDF exceeds the ${formatPdfLimit(limitBytes)} limit.`;
  return null;
}
