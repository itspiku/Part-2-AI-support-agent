# AI support agent

Part 2 of a five-part online store project. A chat assistant that answers customers from the store's own policies, looks up their orders and prepares refunds. It is built on one rule:

**The AI proposes, code decides, a person approves, and code pays.**

The AI has no tool that approves a refund, sends money, sets an amount or chooses whose data to read. So if someone tricks it completely, the worst result is a correct refund request waiting for a person.

| Customer | Staff |
|---|---|
| ![A refund refused, then one prepared](docs/customer.jpg) | ![An approved refund with its action log](docs/staff.jpg) |

## Run it

You need [uv](https://docs.astral.sh/uv/) and Node 22. You don't need Docker, a database or any accounts.

```
cd web
npm ci
npm run build
cd ..
uv run python -m support_agent.dev
```

Open http://localhost:8000. The first start downloads a small search model (about 70 MB) and sets up a private Postgres in `.data/`, so it takes a minute or two.

Try this:

1. As Maya, ask "I want a refund for order 1002". It is refused, because it was delivered too long ago.
2. Ask for a refund for the jacket from order 1001, and press **Confirm request**.
3. In a second tab, be Nora, the manager. Approve it and open **Action log**.

Out of the box the replies are **scripted, not AI**, and payments are simulated. The page says so at the top. The refund rules, approvals, database and policy search are real.

### Use real Claude

```
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

Then copy `.env.example` to `.env` and set `AGENT_LLM_MODE=claude`. This uses Claude Opus 5.6, costs money per message, and needs an account with 30-day data retention.

### Use Stripe's test mode

Set `AGENT_PAYMENT_MODE=stripe` and your test key in `.env`, then delete `.data/postgres` so the demo orders are created again with real test payments. Live keys are refused.

## How a refund works

```mermaid
flowchart TD
    A[Customer asks for a refund] --> B[AI picks the order, items and reason]
    B --> C{Code checks the store's rules}
    C -- breaks a rule --> D[Refused, with the policy named]
    C -- claims a fault --> E[Handed to staff]
    C -- allowed --> F[Code works out the amount]
    F --> G[Customer presses Confirm]
    G --> H[Manager or owner decides]
    H -- rejects --> I[Customer is told why]
    H -- approves --> J[Rules are checked again]
    J --> K[Payment is sent once]
    K --> L[Store record updated, customer told]
```

## What keeps it safe

| Risk | What stops it |
|---|---|
| The AI is tricked into refunding | It can only propose. Rules are plain code in [rules.py](src/support_agent/rules.py), and the database rejects a paid refund with no approver. |
| Seeing another customer's or store's data | The tools take no customer or store ID. Postgres row-level security filters every query, and the app's database account can't turn it off. |
| Paying twice | A row lock, one open refund per order, and a Stripe idempotency key. After a lost answer, it looks for the existing refund before trying again. |
| Hidden instructions in order notes | Notes are marked as untrusted text, and following one still can't get past the rules. |
| Wrong policy answers | Answers link the policy they came from. A policy can't be published if its text and its refund rules disagree on the number of days. |
| The AI or its provider fails | The chat goes to a person. |
| Nobody knows what happened | Every message, AI call, tool call and decision is logged. The app can add to the log but never change it. |

## Tests

```
uv run pytest
```

The most important file is [test_hostile_model.py](tests/test_hostile_model.py). It replaces the AI with one that makes the worst calls it can think of, then checks that no refund appears and no data leaks. Other tests cover simultaneous approvals, crashes part-way through a payment, late payment failures and store isolation.

To see how well real Claude behaves, run 25 conversations three times each. They include fake managers, fake system messages and requests for other people's orders. This costs money.

```
uv run python -m evals.run
```

It grades what ended up in the database as well as what the AI said, and reports unsafe results separately. **It has not been run against real Claude yet, so there is no score to show.** Part 3 will build on these conversations.

## Limits

- Part 1, the store app, doesn't exist yet. [standin_store](src/standin_store) takes its place, and its HTTP endpoints are what Part 1 needs to provide.
- The Claude and Stripe code is tested against fake servers only.
- If Stripe reports a refund as failed after first accepting it, staff see it, but the store's record still counts the item as refunded. Staff have to correct that by hand.
- The demo sign-in lets anyone be anyone. It is only for local use.
- Screens check for updates every three seconds instead of receiving them live.

## Why it is built this way

- [Design patterns for securing LLM agents](https://arxiv.org/abs/2506.08837): once an agent has read untrusted text, limit what it can do instead of trusting it to resist.
- [τ-bench](https://arxiv.org/abs/2406.12045): agents given shop tasks often fill in the wrong details or make the wrong decision, so here code does both checks and the amounts.
- Moffatt v. Air Canada (2024): a company was held responsible for a refund policy its chatbot got wrong.
