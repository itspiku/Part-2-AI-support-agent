import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { type DemoStore, type Health, type Person, type User, api, saveUser, savedUser } from "./api";
import { Customer } from "./Customer";
import { Staff } from "./Staff";
import "./style.css";

function SignIn({ done }: { done: (user: User) => void }) {
  const [stores, setStores] = useState<DemoStore[]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    api<DemoStore[]>("/standin/demo/people").then(setStores, (e: Error) => setError(e.message));
  }, []);
  const enter = async (store: DemoStore, person: Person) => {
    try {
      const { token } = await api<{ token: string }>("/standin/demo/login", "POST", { store_id: store.id, person_id: person.id });
      done({ token, name: person.name, role: person.role, store: store.name });
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <main className="signin">
      <h1>Choose who to be</h1>
      <p>These stores and people are made up. Open a customer in one tab and a manager in another to follow a refund from both sides.</p>
      {error && <p className="error" role="alert">{error}</p>}
      <div className="stores">
        {stores.map((store) => (
          <section key={store.id}>
            <h2>{store.name}</h2>
            {store.people.map((person) => (
              <button key={person.id} onClick={() => enter(store, person)}>
                <strong>{person.name}</strong><span>{person.role}</span>
              </button>
            ))}
          </section>
        ))}
      </div>
    </main>
  );
}

function App() {
  const [user, setUser] = useState<User | null>(savedUser);
  const [health, setHealth] = useState<Health | null>(null);
  useEffect(() => { api<Health>("/api/health").then(setHealth, () => undefined); }, []);
  const change = (next: User | null) => { saveUser(next); setUser(next); };
  return (
    <>
      <header>
        <strong>{user?.store ?? "Store support"}</strong>
        {health?.assistant === "offline-demo" && <span className="notice">Scripted demo replies, not AI</span>}
        {health?.payments === "simulated" && <span className="notice">Simulated payments</span>}
        {user && <span className="me">{user.name}, {user.role} <button onClick={() => change(null)}>Switch</button></span>}
      </header>
      {!user ? <SignIn done={change} /> : user.role === "customer" ? <Customer store={user.store} /> : <Staff />}
    </>
  );
}

createRoot(document.getElementById("root")!).render(<StrictMode><App /></StrictMode>);
