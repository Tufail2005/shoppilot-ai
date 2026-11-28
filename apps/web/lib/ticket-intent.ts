const explicitRequest = /^(?:(?:please|can you(?: please)?|could you(?: please)?|would you(?: please)?|help me|i (?:want|need|would like) to) )?(?:create|open|file|submit|raise) (?:a |an |new |a new )?(?:support ticket|ticket)(?:[.!?]*|(?::|\s+(?:about|because)\b)\s+([\s\S]+))$/i;

export function ticketIntent(text: string): { subject: string; description: string } | null {
  const match = explicitRequest.exec(text.trim());
  if (!match) return null;
  const issue = match[1]?.trim() ?? "";
  const length = [...issue].length;
  return {
    subject: length >= 3 && length <= 200 && !/[\r\n]/.test(issue) ? issue : "",
    description: issue,
  };
}
