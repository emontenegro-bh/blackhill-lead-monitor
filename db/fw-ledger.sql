-- FW irrigation shared job record
--
-- Paste into the Supabase SQL editor. Safe to re-run.
--
-- WHY THIS EXISTS
--
-- The FW irrigation work is split across several agents (FW Irrigation City Email,
-- estimates, proposals and POs (one agent), scheduling, completion and billing, and a
-- coordinator that drives the Aspire screens). Each agent owns its own tasks,
-- and they hand work to each other through these three tables. Before this,
-- nothing recorded what had already been sent or decided, so a session could
-- not tell that a proposal had gone out in a combined email and drafted it
-- again (2026-12-21).
--
--   fw_jobs    one row per City job: what we know about it right now.
--   fw_tasks   who owes what on a job, and by when. The deadline lives here.
--              An agent finishing a task creates the next one for whoever
--              owns the next step; that is how agents talk to each other.
--   fw_events  append-only log of what happened (email in, recommendation,
--              PO received, proposal sent, decision). Never updated.
--
-- Every agent reads the job's tasks and events before acting, and writes an
-- event after. Overdue = status 'open' and due_at < now().

create table if not exists fw_jobs (
    id              bigserial primary key,
    opp_number      integer unique,           -- Aspire Opp # (OpportunityID + 1)
    work_order      text,                     -- City WO; reused on return visits
    address         text,
    stage           text,                     -- tracker stage label
    po              text,
    emergency       boolean not null default false,
    status          text not null default 'active',   -- active | closed | canceled
    facts           jsonb not null default '{}'::jsonb,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);
create index if not exists fw_jobs_work_order on fw_jobs (work_order);

create table if not exists fw_tasks (
    id              bigserial primary key,
    job_id          bigint references fw_jobs (id),   -- null for non-job tasks
    owner           text not null,            -- agent name, or a person's short name
    action          text not null,            -- what has to happen, one line
    due_at          timestamptz not null,
    status          text not null default 'open',     -- open | done | blocked | canceled
    created_by      text not null,
    source_ref      text,                     -- e.g. Graph message id that caused it
    note            text,
    created_at      timestamptz not null default now(),
    done_at         timestamptz,
    unique (source_ref, owner, action)
);
create index if not exists fw_tasks_open on fw_tasks (status, due_at);
create index if not exists fw_tasks_job on fw_tasks (job_id);

create table if not exists fw_events (
    id              bigserial primary key,
    job_id          bigint references fw_jobs (id),
    at              timestamptz not null default now(),
    agent           text not null,
    kind            text not null,
    summary         text not null,
    ref             text,
    payload         jsonb not null default '{}'::jsonb
);
create index if not exists fw_events_job on fw_events (job_id, at);

-- Same rule as every other table here (enable-rls-all.sql): RLS on, no
-- policies, so only the service key used by the automation can read or write.
alter table fw_jobs   enable row level security;
alter table fw_tasks  enable row level security;
alter table fw_events enable row level security;
