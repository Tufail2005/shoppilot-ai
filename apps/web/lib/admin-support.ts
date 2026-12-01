const validUnicode = (value: string) => !value.includes("\0") && !/[\uD800-\uDFFF]/u.test(value);

export function normalizeReviewReason(value: string) {
  return value.replace(/[ \t\n\r\f\v]+/g, " ").replace(/^ | $/g, "");
}

export function validReviewReason(value: string) {
  const length = [...normalizeReviewReason(value)].length;
  return validUnicode(value) && length >= 3 && length <= 500;
}

export function normalizeAdminMessage(value: string) {
  return value.replace(/^[ \t\n\r\f\v]+|[ \t\n\r\f\v]+$/g, "");
}

export function validAdminMessage(value: string) {
  const length = new TextEncoder().encode(normalizeAdminMessage(value)).length;
  return validUnicode(value) && length >= 1 && length <= 3200;
}

export function prepareAdminAttempt(path: string, fields: Record<string, unknown>, key: string) {
  return Object.freeze({ path, key, body: JSON.stringify({ ...fields, client_request_id: key }) });
}
