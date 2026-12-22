export type Role = "customer" | "owner" | "manager" | "support";
export interface Person { id: string; name: string; role: Role }
export interface DemoStore { id: string; name: string; people: Person[] }
export interface User { token: string; name: string; role: Role; store: string }

export interface Source { source: string; title: string; text: string }
export interface ChatMessage {
  id: number;
  from: "customer" | "assistant" | "event" | "staff";
  text: string;
  at: string;
  author?: string | null;
  sources: Source[];
}
export type RefundStatus =
  | "awaiting_customer" | "awaiting_approval" | "executing" | "processing"
  | "succeeded" | "failed" | "rejected" | "cancelled";
export interface RefundLine { line_id: string; name: string; quantity: number; amount_cents: number }
export interface Refund {
  id: string;
  order_number: string;
  amount_cents: number;
  currency: string;
  lines: RefundLine[];
  status: RefundStatus;
  created_at: string;
  reason: string;
  decision_note: string | null;
}
export interface Chat {
  id: string;
  status: "active" | "with_staff" | "closed";
  customer_name: string;
  messages: ChatMessage[];
  refunds: Refund[];
}
export interface InboxRefund extends Omit<Refund, "created_at"> {
  conversation_id: string;
  customer_name: string;
  customer_note: string;
  confirmed_at: string;
  updated_at: string;
  decided_by: string | null;
  failure: string | null;
  provider_refund_id: string | null;
}
export interface Handover {
  id: string;
  conversation_id: string;
  customer_name: string;
  reason: string;
  summary: string;
  status: "open" | "claimed";
  claimed_by: string | null;
  created_at: string;
}
export interface Inbox { refunds: InboxRefund[]; handovers: Handover[]; can_approve: boolean }
export interface LogEntry {
  id: number;
  created_at: string;
  actor_type: string;
  actor_id: string;
  action: string;
  detail: Record<string, unknown>;
}
export interface Health { assistant: string; payments: string }

export class ApiError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

const KEY = "store-support-user";

// Per tab, so a customer and a staff member can be open side by side.
export const savedUser = (): User | null => {
  const saved = sessionStorage.getItem(KEY);
  return saved ? (JSON.parse(saved) as User) : null;
};
export const saveUser = (user: User | null) =>
  user ? sessionStorage.setItem(KEY, JSON.stringify(user)) : sessionStorage.removeItem(KEY);

async function request(path: string, method: string, body?: unknown): Promise<Response> {
  const user = savedUser();
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers: {
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        ...(user ? { Authorization: `Bearer ${user.token}` } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "Can't reach the server. Check your connection and try again.");
  }
  if (!response.ok) {
    const problem = await response.json().catch(() => null) as { detail?: unknown } | null;
    const detail = problem?.detail;
    throw new ApiError(response.status, typeof detail === "string" ? detail : "Something went wrong.");
  }
  return response;
}

export async function api<T = void>(path: string, method = "GET", body?: unknown): Promise<T> {
  const response = await request(path, method, body);
  return (response.status === 204 ? undefined : await response.json()) as T;
}

export type TurnEvent =
  | { type: "text"; text: string }
  | { type: "tool"; name: string }
  | { type: "discard" | "with_staff" | "done" };

export async function sendMessage(chat: string, text: string, onEvent: (event: TurnEvent) => void) {
  const response = await request(`/api/conversations/${chat}/messages`, "POST", { text });
  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    buffer += value;
    const parts = buffer.split("\n\n");
    buffer = parts.pop() ?? "";
    for (const part of parts) onEvent(JSON.parse(part.replace(/^data: /, "")) as TurnEvent);
  }
}

export const money = (cents: number, currency: string) =>
  new Intl.NumberFormat(undefined, { style: "currency", currency }).format(cents / 100);
export const time = (iso: string) =>
  new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
export const words = (code: string) => code.replaceAll("_", " ");
export const items = (lines: RefundLine[]) => lines.map((l) => `${l.quantity} × ${l.name}`).join(", ");
