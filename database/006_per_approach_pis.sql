-- ─────────────────────────────────────────────────────────────────────────────
-- 006  One Raspberry Pi per approach (MQTT protocol v2)
--
-- edge_devices held one row per junction controller. Each approach now has its
-- own Pi, so the key becomes (junction_id, approach). Rows written by protocol
-- v1 controllers describe hardware that no longer exists and are removed.
-- Apply on staging first; safe to run twice.
-- ─────────────────────────────────────────────────────────────────────────────
begin;

alter table public.edge_devices add column if not exists approach smallint;
delete from public.edge_devices where approach is null;
alter table public.edge_devices alter column approach set not null;

alter table public.edge_devices drop constraint if exists edge_devices_pkey;
alter table public.edge_devices add primary key (junction_id, approach);

do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'chk_edge_devices_approach') then
        alter table public.edge_devices add constraint chk_edge_devices_approach check (approach between 1 and 4);
    end if;
end $$;

alter table public.edge_devices
    add column if not exists signal           text,
    add column if not exists reader_connected boolean,
    add column if not exists clock_synced     boolean,
    add column if not exists fault            text;

commit;
