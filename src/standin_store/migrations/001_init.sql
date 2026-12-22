-- Stand-in for the Part 1 store app: just enough data for the agent to work against.
create schema standin;

create table standin.stores (id text primary key, name text not null);
create table standin.people (
    id text primary key,
    store_id text not null references standin.stores (id),
    name text not null,
    role text not null check (role in ('customer', 'owner', 'manager', 'support'))
);
create table standin.orders (
    id text primary key,
    store_id text not null references standin.stores (id),
    customer_id text not null references standin.people (id),
    number text not null,
    status text not null,
    currency text not null,
    placed_at timestamptz not null,
    delivered_at timestamptz,
    payment_ref text not null,
    delivery_note text not null default '',
    unique (store_id, number),
    unique (store_id, id)
);
create table standin.order_lines (
    store_id text not null,
    order_id text not null,
    id text not null,
    name text not null,
    category text not null,
    quantity int not null check (quantity > 0),
    paid_cents int not null check (paid_cents >= 0),
    refunded_quantity int not null default 0,
    final_sale boolean not null default false,
    primary key (order_id, id),
    foreign key (store_id, order_id) references standin.orders (store_id, id),
    check (refunded_quantity between 0 and quantity)
);
create table standin.refunds (
    id text primary key,
    store_id text not null,
    order_id text not null,
    amount_cents int not null check (amount_cents > 0),
    provider_refund_id text not null,
    created_at timestamptz not null default now(),
    foreign key (store_id, order_id) references standin.orders (store_id, id)
);
-- Pretend payment provider, used when no Stripe test key is configured.
create table standin.simulated_payments (
    refund_id text primary key,
    payment_ref text not null,
    amount_cents int not null,
    provider_refund_id text not null
);

do $$
declare t text;
begin
    foreach t in array array['people', 'orders', 'order_lines', 'refunds'] loop
        execute format('alter table standin.%I enable row level security', t);
        execute format('alter table standin.%I force row level security', t);
        execute format('create policy store_only on standin.%I
            using (store_id = nullif(current_setting(''app.store_id'', true), ''''))', t);
    end loop;
end $$;

grant usage on schema standin to standin_app;
grant select on standin.stores, standin.people, standin.orders to standin_app;
grant select, update on standin.order_lines to standin_app;
grant select, insert on standin.refunds, standin.simulated_payments to standin_app;
