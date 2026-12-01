/**
 * Only same-origin paths are accepted. Protocol-relative, absolute,
 * backslash and control-character targets fall back to the home page, and
 * percent-encoded separators/controls are rejected rather than decoded.
 */
export function safeRedirect(value: string | string[] | undefined): string {
  if (
    typeof value !== "string" ||
    !value.startsWith("/") ||
    value.startsWith("//") ||
    value.includes("\\") ||
    /[\u0000-\u001f]/.test(value) ||
    /%(?:2f|5c|00|0[0-9a-f]|1[0-9a-f])/i.test(value)
  ) {
    return "/";
  }

  let target: URL;

  try {
    target = new URL(value, "https://shoppilot.invalid");
  } catch {
    return "/";
  }

  if (target.origin !== "https://shoppilot.invalid") {
    return "/";
  }

  return target.pathname.startsWith("//")
    ? "/"
    : `${target.pathname}${target.search}${target.hash}`;
}

/**
 * Administrators can return to a dashboard deep link; customer-only
 * destinations still fall back to the public home for administrators.
 */
export function postLoginDestination(role: string, redirectTo: string): string {
  const target = safeRedirect(redirectTo);
  switch (role) {
    case "customer":
      return target;
    case "admin":
      return /^\/dashboard(?:[/#?]|$)/.test(target) ? target : "/";
    default:
      return "/";
  }
}
