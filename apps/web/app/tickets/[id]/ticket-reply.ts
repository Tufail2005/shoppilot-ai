import type { TicketProcessing, TicketReply } from "../../../lib/commerce";

type ReplyTarget =
  | { id: string; kind: "human"; content: string }
  | { id: string; kind: NonNullable<TicketProcessing["reply_kind"]> };

export function replyTarget(processing: TicketProcessing | null): ReplyTarget | null {
  if (processing?.human_clarification) return { ...processing.human_clarification, kind: "human" };
  if (processing?.clarification_id && processing.reply_kind) {
    return { id: processing.clarification_id, kind: processing.reply_kind };
  }
  return null;
}

export function prepareReply(target: ReplyTarget, text: string, order: string, key: string): TicketReply {
  const confirm = target.kind === "refund_confirmation";
  return {
    client_message_id: key,
    in_reply_to_message_id: target.id,
    content: confirm ? "I confirm the full-order refund request" : text.trim(),
    order_id: target.kind === "order" ? order : null,
    confirm_whole_refund: confirm,
  };
}
