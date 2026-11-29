begin;

create schema shoppilot_checkpoint;
revoke all on schema shoppilot_checkpoint from public, anon, authenticated, service_role;
grant usage on schema shoppilot_checkpoint to shoppilot_api;

create table shoppilot_checkpoint.threads (
    thread_id text primary key default gen_random_uuid()::text,
    conversation_id uuid not null unique references public.conversations(id) on delete cascade
);

-- Final AsyncPostgresSaver 3.2.1 schema (stock migration versions 0–9).
create table shoppilot_checkpoint.checkpoint_migrations (v integer primary key);
insert into shoppilot_checkpoint.checkpoint_migrations select generate_series(0, 9);

create table shoppilot_checkpoint.checkpoints (
    thread_id text not null references shoppilot_checkpoint.threads on delete cascade,
    checkpoint_ns text not null default '',
    checkpoint_id text not null,
    parent_checkpoint_id text,
    type text,
    checkpoint jsonb not null,
    metadata jsonb not null default '{}',
    primary key (thread_id, checkpoint_ns, checkpoint_id)
);

create table shoppilot_checkpoint.checkpoint_blobs (
    thread_id text not null references shoppilot_checkpoint.threads on delete cascade,
    checkpoint_ns text not null default '',
    channel text not null,
    version text not null,
    type text not null,
    blob bytea,
    primary key (thread_id, checkpoint_ns, channel, version)
);

create table shoppilot_checkpoint.checkpoint_writes (
    thread_id text not null references shoppilot_checkpoint.threads on delete cascade,
    checkpoint_ns text not null default '',
    checkpoint_id text not null,
    task_id text not null,
    idx integer not null,
    channel text not null,
    type text,
    blob bytea not null,
    task_path text not null default '',
    primary key (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

create index checkpoints_thread_id_idx on shoppilot_checkpoint.checkpoints(thread_id);
create index checkpoint_blobs_thread_id_idx on shoppilot_checkpoint.checkpoint_blobs(thread_id);
create index checkpoint_writes_thread_id_idx on shoppilot_checkpoint.checkpoint_writes(thread_id);

alter table shoppilot_checkpoint.threads enable row level security;
alter table shoppilot_checkpoint.checkpoint_migrations enable row level security;
alter table shoppilot_checkpoint.checkpoints enable row level security;
alter table shoppilot_checkpoint.checkpoint_blobs enable row level security;
alter table shoppilot_checkpoint.checkpoint_writes enable row level security;

revoke all on all tables in schema shoppilot_checkpoint from public, anon, authenticated, service_role;
grant select on shoppilot_checkpoint.checkpoint_migrations, shoppilot_checkpoint.threads to shoppilot_api;
grant insert (conversation_id) on shoppilot_checkpoint.threads to shoppilot_api;
grant select, insert, delete on shoppilot_checkpoint.checkpoints,
    shoppilot_checkpoint.checkpoint_blobs, shoppilot_checkpoint.checkpoint_writes to shoppilot_api;
grant update (checkpoint, metadata, parent_checkpoint_id) on shoppilot_checkpoint.checkpoints to shoppilot_api;
grant update (channel, type, blob) on shoppilot_checkpoint.checkpoint_writes to shoppilot_api;

commit;
