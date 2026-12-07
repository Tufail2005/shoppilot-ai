import { commerceMain } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import { AdminAccessNotice } from "../notice";
import { KnowledgeAssistant } from "./assistant";

export default async function KnowledgeAssistantPage() {
  const access = await requireAdmin("/dashboard/knowledge-assistant");
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  return <main className={commerceMain}>
    <header><h1>Knowledge Assistant</h1>
      <p className="sp-muted mt-1 text-sm">Ask a one-off question about public or internal knowledge-base documents. Questions are not saved as a chat history.</p>
    </header>
    <KnowledgeAssistant key={access.me.id} />
  </main>;
}
