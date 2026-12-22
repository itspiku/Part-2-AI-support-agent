import { useEffect, useRef } from "react";
import type { ChatMessage } from "./api";

export function Message({ message, own }: { message: ChatMessage; own: "customer" | "staff" }) {
  if (message.from === "event") return <p className="event">{message.text}</p>;
  const mine = own === "customer" ? message.from === "customer" : message.from !== "customer";
  return (
    <div className={`message ${mine ? "mine" : ""} from-${message.from}`}>
      <span className="who">
        {message.from === "assistant" ? "Assistant" : message.from === "staff" ? `${message.author}, staff` : "Customer"}
      </span>
      <p>{message.text}</p>
      {message.sources.map((source) => (
        <details key={source.source}>
          <summary>Policy: {source.title}</summary>
          {source.text}
        </details>
      ))}
    </div>
  );
}

/** Repeat a load every few seconds while the page is visible, and right away when `key` changes. */
export function usePolling(load: () => Promise<void>, key: string | null, seconds = 3) {
  const latest = useRef(load);
  latest.current = load;
  useEffect(() => {
    if (key === null) return;
    const run = () => { if (!document.hidden) latest.current().catch(() => undefined); };
    run();
    const timer = setInterval(run, seconds * 1000);
    return () => clearInterval(timer);
  }, [key, seconds]);
}
