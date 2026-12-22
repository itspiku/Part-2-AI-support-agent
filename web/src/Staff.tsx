import { type FormEvent, useState } from "react";
import {
  ApiError, type Chat, type Handover, type Inbox, type InboxRefund, type LogEntry,
  api, items, money, time, words,
} from "./api";
import { Message, usePolling } from "./parts";

const describe = (detail: Record<string, unknown>) =>
  Object.entries(detail)
    .filter(([, value]) => value !== null && value !== "" && JSON.stringify(value) !== "{}")
    .map(([key, value]) => `${words(key)}: ${typeof value === "object" ? JSON.stringify(value) : String(value)}`)
    .join(" · ");

function Decide({ refund, canApprove, act }: {
  refund: InboxRefund; canApprove: boolean; act: (work: () => Promise<unknown>) => Promise<void>;
}) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const decide = (step: "approve" | "reject") => async () => {
    setBusy(true);
    await act(() => api(`/api/staff/refunds/${refund.id}/${step}`, "POST", { note }));
    setBusy(false);
  };
  return (
    <section className="decide">
      <strong className="amount">{money(refund.amount_cents, refund.currency)}</strong>
      <dl>
        <dt>Order</dt><dd>{refund.order_number}, {items(refund.lines)}</dd>
        <dt>Reason</dt><dd>{words(refund.reason)}</dd>
        {refund.customer_note && <><dt>Assistant's note</dt><dd>{refund.customer_note}</dd></>}
        <dt>Rules</dt><dd>Passed. They are checked again when you approve.</dd>
        {refund.status !== "awaiting_approval" && <><dt>Status</dt><dd><span className={`status ${refund.status}`}>{words(refund.status)}</span></dd></>}
        {refund.decided_by && <><dt>Decided by</dt><dd>{refund.decided_by}{refund.decision_note && `: ${refund.decision_note}`}</dd></>}
        {refund.provider_refund_id && <><dt>Payment reference</dt><dd>{refund.provider_refund_id}</dd></>}
        {refund.failure && <><dt>Problem</dt><dd>{words(refund.failure)}. Arrange the refund another way.</dd></>}
      </dl>
      {refund.status === "awaiting_approval" && (canApprove ? (
        <>
          <label htmlFor="note">Note to the customer (needed to reject)</label>
          <input id="note" value={note} maxLength={500} onChange={(event) => setNote(event.target.value)} />
          <div className="row">
            <button className="primary" disabled={busy} onClick={decide("approve")}>
              Approve {money(refund.amount_cents, refund.currency)}
            </button>
            <button disabled={busy || !note.trim()} onClick={decide("reject")}>Reject</button>
          </div>
        </>
      ) : <p className="hint">An owner or manager decides refunds.</p>)}
    </section>
  );
}

export function Staff() {
  const [inbox, setInbox] = useState<Inbox | null>(null);
  const [selected, setSelected] = useState<{ chat: string; refund?: string } | null>(null);
  const [chat, setChat] = useState<Chat | null>(null);
  const [log, setLog] = useState<LogEntry[]>([]);
  const [tab, setTab] = useState<"chat" | "log">("chat");
  const [reply, setReply] = useState("");
  const [error, setError] = useState("");

  const refresh = async () => {
    setInbox(await api<Inbox>("/api/staff/inbox"));
    if (!selected) return;
    const [nextChat, nextLog] = await Promise.all([
      api<Chat>(`/api/staff/conversations/${selected.chat}`),
      api<LogEntry[]>(`/api/staff/audit?conversation_id=${selected.chat}`),
    ]);
    setChat(nextChat);
    setLog(nextLog.reverse());
  };
  usePolling(refresh, selected ? selected.chat : "inbox");

  const act = async (work: () => Promise<unknown>) => {
    setError("");
    try {
      await work();
    } catch (problem) {
      setError(problem instanceof ApiError ? problem.message : "Something went wrong.");
    }
    await refresh().catch(() => undefined);
  };
  const open = (chatId: string, refund?: string) => {
    if (chatId !== selected?.chat) setChat(null);
    setSelected({ chat: chatId, refund });
    setError("");
  };

  const waiting = inbox?.refunds.filter((r) => r.status === "awaiting_approval") ?? [];
  const decided = inbox?.refunds.filter((r) => r.status !== "awaiting_approval") ?? [];
  const refund = inbox?.refunds.find((r) => r.id === selected?.refund);
  const handover = inbox?.handovers.find((h) => h.conversation_id === selected?.chat);

  const refundItem = (r: InboxRefund) => (
    <li key={r.id}>
      <button className="item" aria-current={selected?.refund === r.id} onClick={() => open(r.conversation_id, r.id)}>
        <strong>{r.customer_name}</strong><span className="figure">{money(r.amount_cents, r.currency)}</span>
        <span>Order {r.order_number}</span>
        <span className={`status ${r.status}`}>{r.status === "awaiting_approval" ? time(r.confirmed_at) : words(r.status)}</span>
      </button>
    </li>
  );
  const handoverItem = (h: Handover) => (
    <li key={h.id}>
      <button className="item" aria-current={!selected?.refund && selected?.chat === h.conversation_id} onClick={() => open(h.conversation_id)}>
        <strong>{h.customer_name}</strong><span>{time(h.created_at)}</span>
        <span>{words(h.reason)}</span>
        <span>{h.claimed_by ? `with ${h.claimed_by}` : "unclaimed"}</span>
      </button>
    </li>
  );

  return (
    <main className="staff">
      <nav aria-label="Inbox">
        <h2>Refunds to decide <b>{waiting.length}</b></h2>
        {waiting.length ? <ul>{waiting.map(refundItem)}</ul> : <p className="hint">Nothing waiting.</p>}
        <h2>Chats for staff <b>{inbox?.handovers.length ?? 0}</b></h2>
        {inbox?.handovers.length ? <ul>{inbox.handovers.map(handoverItem)}</ul> : <p className="hint">Nobody waiting.</p>}
        {!!decided.length && <><h2>Decided</h2><ul>{decided.map(refundItem)}</ul></>}
      </nav>
      <div className="detail">
        {error && <p className="error" role="alert">{error}</p>}
        {!selected && <p className="empty">Choose a refund or chat to see what the customer said and everything the assistant did.</p>}
        {refund && <Decide key={refund.id} refund={refund} canApprove={!!inbox?.can_approve} act={act} />}
        {handover && (
          <section className="decide">
            <p><strong>Why it was handed over:</strong> {handover.summary}</p>
            <div className="row">
              {!handover.claimed_by && <button className="primary" onClick={() => act(() => api(`/api/staff/handovers/${handover.id}/claim`, "POST"))}>Take this chat</button>}
              <button onClick={() => act(() => api(`/api/staff/handovers/${handover.id}/close`, "POST"))}>Close chat</button>
            </div>
          </section>
        )}
        {chat && (
          <>
            <div className="tabs" role="tablist">
              <button role="tab" aria-selected={tab === "chat"} onClick={() => setTab("chat")}>Conversation</button>
              <button role="tab" aria-selected={tab === "log"} onClick={() => setTab("log")}>Action log</button>
            </div>
            {tab === "chat" ? (
              <>
                <div className="log">{chat.messages.map((message) => <Message key={message.id} message={message} own="staff" />)}</div>
                {chat.status === "with_staff" && (
                  <form className="compose" onSubmit={(event: FormEvent) => {
                    event.preventDefault();
                    if (!reply.trim()) return;
                    void act(async () => { await api(`/api/staff/conversations/${chat.id}/messages`, "POST", { text: reply }); setReply(""); });
                  }}>
                    <input id="reply" aria-label="Reply to the customer" placeholder={`Reply to ${chat.customer_name}`} value={reply} maxLength={2000} onChange={(event) => setReply(event.target.value)} autoComplete="off" />
                    <button className="primary" disabled={!reply.trim()}>Send</button>
                  </form>
                )}
              </>
            ) : (
              <ol className="actions">
                {log.map((entry) => (
                  <li key={entry.id}>
                    <time dateTime={entry.created_at}>{new Date(entry.created_at).toLocaleTimeString()}</time>
                    <strong>{words(entry.action.replace(".", " "))}</strong>
                    <span>{entry.actor_type === "assistant" ? "assistant" : `${entry.actor_type} ${entry.actor_id}`}</span>
                    <small>{describe(entry.detail)}</small>
                  </li>
                ))}
              </ol>
            )}
          </>
        )}
      </div>
    </main>
  );
}
