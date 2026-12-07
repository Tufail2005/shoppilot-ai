export const maxPdfBytes = 20 * 1024 * 1024;

export function pdfSelectionError(files: FileList | readonly File[]) {
  if (files.length !== 1) return "Choose one PDF file at a time.";
  const file = files[0];
  if (file.type !== "application/pdf" && !/\.pdf$/i.test(file.name)) return "Choose a PDF file.";
  if (file.size === 0) return "The PDF is empty.";
  if (file.size > maxPdfBytes) return "The PDF exceeds the 20 MiB limit.";
  return null;
}
