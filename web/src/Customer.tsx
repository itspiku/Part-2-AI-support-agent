import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { ApiError, type Chat, type Refund, api, items, money, sendMessage } from "./api";
import { Message, usePolling } from "./parts";

const DOING: Record<string, string> = {
  search_policies: "Checking the store's policies",
  list_my_orders: "Looking up your orders",
  get_order: "Opening your order",
  check_refund: "Checking the refund rules",
  propose_refund: "Preparing a refund request",
  hand_over_to_staff: "Finding a staff member",
};
const STATUS: Partial<Record<Refund["status"], string>> = {
  awaiting_approval: "Waiting for staff to review",
  executing: "Approved, being sent",
  processing: "Approved, being processed",
  succeeded: "Refunded",
  failed: "Staff are looking into a payment problem",
  rejected: "Not approved",
};
const IDEAS = ["What is your refund policy?", "Where are my orders?", "I'd like a refund for order 1001"];

function RefundCard({ refund, act }: { refund: Refund; act: (step: "confirm" | "cancel") => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const press = (step: "confirm" | "cancel") => async () => {
    setBusy(true);
    await act(step);
    setBusy(false);
  };
  return (
    <section className="refund" aria-label={`Refund for order ${refund.order_number}`}>
      <strong className="amount">{money(refund.amount_cents, refund.currency)}</strong>
      <span>Refund for order {refund.order_number}: {items(refund.lines)}</span>
      {refund.status === "awaiting_customer" ? (
        <>
          <span className="hint">After you confirm, a staff member reviews it.</span>
          <div className="row">
            <button className="primary" disabled={busy} onClick={press("confirm")}>Confirm request</button>
            <button disabled={busy} onClick={press("cancel")}>Don't request</button>
          </div>
        </>
      ) : (
        <div className="row">
          <span className={`status ${refund.status}`}>{STATUS[refund.status]}</span>
          {refund.status === "awaiting_approval" && (
            <button disabled={busy} onClick={press("cancel")}>Cancel request</button>
          )}
        </div>
      )}
    </section>
  );
}

export function Customer({ store }: { store: string }) {
  const [chatId, setChatId] = useState<string | null>(null);
  const [chat, setChat] = useState<Chat | null>(null);
  const [draft, setDraft] = useState("");
  const [turn, setTurn] = useState<{ asked: string; reply: string; doing: string } | null>(null);
  const [error, setError] = useState("");
  const end = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);

  const refresh = useCallback(async () => {
    if (chatId) setChat(await api<Chat>(`/api/conversations/${chatId}`));
  }, [chatId]);
  usePolling(refresh, turn ? null : chatId);
  const shown = chat?.messages.length ?? 0;
  useEffect(() => {
    // Braces matter: newer browsers return a promise here, which React would call as a cleanup.
    end.current?.scrollIntoView({ block: "end" });
  }, [shown, turn, chat?.refunds.length]);

  const attempt = async (work: () => Promise<void>) => {
    setError("");
    try {
      await work();
    } catch (problem) {
      setError(problem instanceof ApiError ? problem.message : "Something went wrong.");
    }
  };
  const openChat = async () => {
    if (chatId) return chatId;
    const { id } = await api<{ id: string }>("/api/conversations", "POST");
    setChatId(id);
    return id;
  };

  const send = (text: string) => attempt(async () => {
    if (!text.trim() || turn) return;
    setTurn({ asked: text, reply: "", doing: "Thinking" });
    setDraft("");
    try {
      const id = await openChat();
      await sendMessage(id, text, (event) => setTurn((now) => {
        if (!now) return now;
        if (event.type === "text") return { ...now, reply: now.reply + event.text, doing: "" };
        if (event.type === "tool") return { ...now, reply: now.reply && `${now.reply}\n`, doing: DOING[event.name] ?? "Working" };
        if (event.type === "discard") return { ...now, reply: "", doing: "Thinking" };
        return now;
      }));
      setChat(await api<Chat>(`/api/conversations/${id}`));
    } catch (problem) {
      setDraft(text);
      throw problem;
    } finally {
      setTurn(null);
      input.current?.focus();
    }
  });
  const act = (refund: Refund) => (step: "confirm" | "cancel") =>
    attempt(async () => { await api(`/api/refunds/${refund.id}/${step}`, "POST"); await refresh(); });
  const askForPerson = () => attempt(async () => {
    const id = await openChat();
    await api(`/api/conversations/${id}/handover`, "POST");
    setChat(await api<Chat>(`/api/conversations/${id}`));
  });

  const refunds = (chat?.refunds ?? []).filter((r) => r.status !== "cancelled");
  const closed = chat?.status === "closed";
  return (
    <main className="chat">
      <div className="log" role="log" aria-live="polite">
        {!shown && !turn && (
          <div className="welcome">
            <h1>How can we help?</h1>
            <p>Ask {store} about an order, a refund or a store policy. This is an AI assistant, and staff approve every refund.</p>
            <div className="row">{IDEAS.map((idea) => <button key={idea} onClick={() => send(idea)}>{idea}</button>)}</div>
          </div>
        )}
        {chat?.messages.map((message) => <Message key={message.id} message={message} own="customer" />)}
        {refunds.map((refund) => <RefundCard key={refund.id} refund={refund} act={act(refund)} />)}
        {turn && (
          <>
            <div className="message mine from-customer"><p>{turn.asked}</p></div>
            {turn.reply.trim() && <div className="message from-assistant"><span className="who">Assistant</span><p>{turn.reply}</p></div>}
            {turn.doing && <p className="doing">{turn.doing}…</p>}
          </>
        )}
        <div ref={end} />
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {closed ? (
        <div className="compose"><button className="primary" onClick={() => { setChatId(null); setChat(null); }}>Start a new chat</button></div>
      ) : (
        <form className="compose" onSubmit={(event: FormEvent) => { event.preventDefault(); void send(draft); }}>
          <input ref={input} id="message" aria-label="Your message" placeholder={chat?.status === "with_staff" ? "Message the staff member" : "Type your message"}
            value={draft} maxLength={2000} onChange={(event) => setDraft(event.target.value)} autoComplete="off" />
          <button className="primary" disabled={!draft.trim() || !!turn}>Send</button>
          {chat?.status !== "with_staff" && <button type="button" onClick={askForPerson} disabled={!!turn}>Talk to a person</button>}
        </form>
      )}
    </main>
  );
}
