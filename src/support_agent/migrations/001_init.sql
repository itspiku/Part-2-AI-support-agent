-- Every table carries store_id and is protected by row-level security (RLS).
-- The app connects as support_app, which owns no tables and so cannot bypass it.

create extension if not exists vector;
create schema agent;

create table agent.policy_versions (
    id uuid primary key default gen_random_uuid(),
    store_id text not null,
    version int not null,
    rules jsonb not null,
    embedder text not null,
    active boolean not null,
    published_by text not null,
    published_at timestamptz not null default now(),
    unique (store_id, version),
    unique (store_id, id)
);
create unique index one_active_policy_per_store on agent.policy_versions (store_id) where active;

create table agent.policy_chunks (
    id uuid primary key default gen_random_uuid(),
    store_id text not null,
    policy_version_id uuid not null,
    clause text not null,
    title text not null,
    body text not null,
    embedding vector(384) not null,
    tsv tsvector generated always as (
        setweight(to_tsvector('english', title), 'A') || setweight(to_tsvector('english', body), 'B')
    ) stored,
    foreign key (store_id, policy_version_id) references agent.policy_versions (store_id, id),
    unique (policy_version_id, clause)
);
-- No vector index on purpose: one store has tens of clauses, so an exact scan
-- behind this B-tree is fast and has perfect recall.
create index policy_chunks_lookup on agent.policy_chunks (store_id, policy_version_id);

create table agent.conversations (
    id uuid primary key default gen_random_uuid(),
    store_id text not null,
    customer_id text not null,
    customer_name text not null,
    status text not null default 'active' check (status in ('active', 'with_staff', 'closed')),
    busy_until timestamptz,
    created_at timestamptz not null default now(),
    unique (store_id, id)
);
create index conversations_by_customer on agent.conversations (store_id, customer_id, created_at);

-- Append-only transcript. "event" and "staff" rows are shown to people but never sent to the model.
create table agent.messages (
    id bigint generated always as identity primary key,
    store_id text not null,
    customer_id text not null,
    conversation_id uuid not null,
    kind text not null
        check (kind in ('customer', 'assistant', 'tool_results', 'context', 'event', 'staff')),
    content jsonb not null,
    prompt_hash text,
    author text,
    created_at timestamptz not null default now(),
    foreign key (store_id, conversation_id) references agent.conversations (store_id, id)
);
create index messages_by_conversation on agent.messages (store_id, conversation_id, id);

create table agent.refunds (
    id uuid primary key default gen_random_uuid(),
    store_id text not null,
    customer_id text not null,
    conversation_id uuid not null,
    order_id text not null,
    order_number text not null,
    payment_ref text not null,
    lines jsonb not null,
    amount_cents int not null check (amount_cents > 0),
    currency text not null,
    reason text not null,
    customer_note text not null default '',
    policy_version_id uuid not null,
    decision jsonb not null,
    status text not null check (status in (
        'awaiting_customer', 'awaiting_approval', 'executing', 'processing',
        'succeeded', 'failed', 'rejected', 'cancelled')),
    confirmed_at timestamptz,
    decided_by text,
    decided_at timestamptz,
    decision_note text,
    provider_refund_id text,
    failure text,
    recorded_in_store boolean not null default false,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    foreign key (store_id, conversation_id) references agent.conversations (store_id, id),
    foreign key (store_id, policy_version_id) references agent.policy_versions (store_id, id),
    -- Money can only move after a named person approved a request the customer confirmed.
    check (status not in ('executing', 'processing', 'succeeded', 'failed')
           or (decided_by is not null and confirmed_at is not null)),
    check (status <> 'succeeded' or provider_refund_id is not null)
);
-- One live refund per order, enforced by the database.
create unique index one_live_refund_per_order on agent.refunds (store_id, order_id)
    where status in ('awaiting_customer', 'awaiting_approval', 'executing', 'processing');
create index refunds_by_status on agent.refunds (store_id, status, created_at);

create table agent.handovers (
    id uuid primary key default gen_random_uuid(),
    store_id text not null,
    customer_id text not null,
    conversation_id uuid not null,
    reason text not null,
    summary text not null,
    status text not null default 'open' check (status in ('open', 'claimed', 'closed')),
    claimed_by text,
    created_at timestamptz not null default now(),
    closed_at timestamptz,
    foreign key (store_id, conversation_id) references agent.conversations (store_id, id)
);
create unique index one_open_handover_per_conversation on agent.handovers (store_id, conversation_id)
    where status <> 'closed';

create table agent.audit_log (
    id bigint generated always as identity primary key,
    store_id text not null,
    customer_id text,
    conversation_id uuid,
    refund_id uuid,
    actor_type text not null check (actor_type in ('customer', 'assistant', 'staff', 'system')),
    actor_id text not null,
    action text not null,
    detail jsonb not null default '{}',
    created_at timestamptz not null default now()
);
create index audit_by_store on agent.audit_log (store_id, id);
create index audit_by_conversation on agent.audit_log (store_id, conversation_id, id);

-- Row-level security. Each transaction sets app.store_id and app.actor; if either is missing,
-- nothing is visible. Customer transactions are also limited to that customer's own rows.
create function agent.current_store() returns text language sql stable
    as $$ select nullif(current_setting('app.store_id', true), '') $$;
create function agent.can_see(row_customer text) returns boolean language sql stable
    as $$ select current_setting('app.actor', true) = 'staff'
              or (current_setting('app.actor', true) = 'customer'
                  and row_customer = nullif(current_setting('app.customer_id', true), '')) $$;

do $$
declare t text;
begin
    foreach t in array array['policy_versions', 'policy_chunks'] loop
        execute format('alter table agent.%I enable row level security', t);
        execute format('alter table agent.%I force row level security', t);
        execute format('create policy store_only on agent.%I
            using (store_id = agent.current_store())', t);
    end loop;
    foreach t in array array['conversations', 'messages', 'refunds', 'handovers', 'audit_log'] loop
        execute format('alter table agent.%I enable row level security', t);
        execute format('alter table agent.%I force row level security', t);
        execute format('create policy store_and_customer on agent.%I
            using (store_id = agent.current_store() and agent.can_see(customer_id))', t);
    end loop;
end $$;

-- Background recovery needs to find unfinished refunds across stores. It learns only their ids.
create function agent.unfinished_refunds(older_than interval)
    returns table (store_id text, refund_id uuid)
    language sql security definer set search_path = agent, pg_temp
    as $$ select r.store_id, r.id from agent.refunds r
          where (r.status in ('executing', 'processing')
                 or (r.status = 'succeeded' and not r.recorded_in_store))
            and r.updated_at < now() - older_than $$;
revoke all on function agent.unfinished_refunds(interval) from public;

grant usage on schema agent to support_app;
grant select, insert, update on agent.policy_versions, agent.conversations, agent.refunds,
    agent.handovers to support_app;
grant select, insert on agent.policy_chunks, agent.messages to support_app;
-- The action log is add-only: the app has no right to change or delete entries.
grant select, insert on agent.audit_log to support_app;
grant execute on function agent.unfinished_refunds(interval) to support_app;
