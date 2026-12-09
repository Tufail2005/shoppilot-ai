const wholeInrFormatter = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 0,
  maximumFractionDigits: 0,
});

const fractionalInrFormatter = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

/** Format a decimal monetary string in the specified currency (defaults to INR). */
export function formatMoney(amount: string, currency = "INR"): string {
  const trimmed = amount.trim();
  const match = /^(-?\d+)(?:\.(\d{1,2}))?$/.exec(trimmed);
  if (!match) return currency === "INR" ? `₹${trimmed}` : `${currency} ${trimmed}`;

  if (currency !== "INR") {
    return `${currency} ${trimmed}`;
  }

  const numeric = Number(trimmed);
  if (!Number.isFinite(numeric)) return `₹${trimmed}`;
  const fraction = (match[2] ?? "").padEnd(2, "0");
  return fraction === "00"
    ? wholeInrFormatter.format(numeric)
    : fractionalInrFormatter.format(numeric);
}

/** Format a decimal monetary string as Indian Rupees (en-IN). */
export function formatInr(amount: string): string {
  return formatMoney(amount, "INR");
}
