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
 * Role-aware post-login destination. Only customers may enter the
 * customer-only chat; every other verified role goes to the public home
 * page until a role-specific UI exists.
 */
export function postLoginDestination(role: string, redirectTo: string): string {
  switch (role) {
    case "customer":
      return redirectTo;
    case "admin":
      return "/";
    default:
      return "/";
  }
}
