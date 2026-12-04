-- 005_schema_alignment.sql
-- Brings the repo schema in line with what the code reads and writes, and
-- hardens it. Idempotent: safe to run on the live database (where several of
-- these columns were added by hand in the SQL editor) and on a fresh one.
--
-- Audit items: D1 D2 D3 D4 D5 D6 D9 D10 D11 D12 D13 B12 B16 M9 M16 E18 O10 S9
--
-- Run order: supabase_setup.sql -> 001 -> 002 -> 003 -> 004 -> 005
-- Deploy the backend from branch fix/audit-checklist only after this has run.

begin;

-- ─────────────────────────────────────────────────────────────────────────────
-- D1 / D6 / M16 / B12  traffic_junctions
-- ─────────────────────────────────────────────────────────────────────────────
alter table public.traffic_junctions
    add column if not exists min_time              integer not null default 15,
    add column if not exists max_time              integer not null default 90,
    add column if not exists base_cycle_time       integer not null default 120,
    add column if not exists yellow_light_duration integer not null default 5,
    add column if not exists static_green_time     integer not null default 25,
    add column if not exists description           text;

-- D6: create_junction used to overwrite algorithm_config with a description string
update public.traffic_junctions
   set description      = coalesce(description, algorithm_config #>> '{}'),
       algorithm_config = jsonb_build_object('min_time', min_time, 'max_time', max_time,
                                             'base_cycle_time', base_cycle_time)
 where jsonb_typeof(algorithm_config) is distinct from 'object';

update public.traffic_junctions
   set static_green_time = least(greatest(static_green_time, min_time), max_time)
 where static_green_time not between min_time and max_time;

-- A base cycle shorter than 4 x min_time cannot be honoured (e.g. min 69 s, base 120 s)
update public.traffic_junctions
   set base_cycle_time = 4 * min_time
 where base_cycle_time < 4 * min_time;

do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'chk_min_time') then
        alter table public.traffic_junctions add constraint chk_min_time check (min_time > 0);
    end if;
    if not exists (select 1 from pg_constraint where conname = 'chk_max_time') then
        alter table public.traffic_junctions add constraint chk_max_time check (max_time >= min_time);
    end if;
    if not exists (select 1 from pg_constraint where conname = 'chk_junction_timing') then
        alter table public.traffic_junctions add constraint chk_junction_timing check (
            min_time between 5 and 120 and max_time between 10 and 180
            and base_cycle_time >= 4 * min_time and base_cycle_time <= 600
            and yellow_light_duration between 3 and 10
            and static_green_time between min_time and max_time);
    end if;
    if not exists (select 1 from pg_constraint where conname = 'chk_junction_coords') then
        alter table public.traffic_junctions add constraint chk_junction_coords check (
            (latitude is null or latitude between -90 and 90)
            and (longitude is null or longitude between -180 and 180));
    end if;
    if not exists (select 1 from pg_constraint where conname = 'chk_junction_status') then
        alter table public.traffic_junctions add constraint chk_junction_status
            check (status in ('active', 'maintenance', 'inactive', 'decommissioned'));
    end if;
end $$;

-- D10: the same junction name may exist in different cities
alter table public.traffic_junctions drop constraint if exists traffic_junctions_junction_name_key;
create unique index if not exists uq_traffic_junctions_location_name
    on public.traffic_junctions (lower(coalesce(location, '')), lower(junction_name));

-- ─────────────────────────────────────────────────────────────────────────────
-- D2 / M9  manual_signal_configs
-- ─────────────────────────────────────────────────────────────────────────────
create table if not exists public.manual_signal_configs (
    id                bigint primary key generated always as identity,
    junction_id       bigint not null unique references public.traffic_junctions(id) on delete cascade,
    is_manual_mode    boolean default false,
    lane_1_green_time integer default 30,
    lane_2_green_time integer default 30,
    lane_3_green_time integer default 30,
    lane_4_green_time integer default 30,
    yellow_time       integer default 5,
    updated_by        bigint references public.users(id) on delete set null,
    updated_at        timestamptz default now()
);
alter table public.manual_signal_configs
    add column if not exists expires_at timestamptz;

do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'manual_signal_configs_junction_id_key') then
        alter table public.manual_signal_configs
            add constraint manual_signal_configs_junction_id_key unique (junction_id);
    end if;
    if not exists (select 1 from pg_constraint where conname = 'chk_manual_bounds') then
        alter table public.manual_signal_configs add constraint chk_manual_bounds check (
            lane_1_green_time between 5 and 180 and lane_2_green_time between 5 and 180
            and lane_3_green_time between 5 and 180 and lane_4_green_time between 5 and 180
            and yellow_time between 3 and 10);
    end if;
end $$;

-- D9: deleting an admin must not fail because they once changed a setting
alter table public.manual_signal_configs drop constraint if exists manual_signal_configs_updated_by_fkey;
alter table public.manual_signal_configs
    add constraint manual_signal_configs_updated_by_fkey
    foreign key (updated_by) references public.users(id) on delete set null;
alter table public.manual_signal_configs enable row level security;

-- ─────────────────────────────────────────────────────────────────────────────
-- D3 / S10 / S12  users
-- ─────────────────────────────────────────────────────────────────────────────
alter table public.users
    add column if not exists is_2fa_enabled       boolean not null default false,
    add column if not exists totp_secret          text,
    add column if not exists totp_temp_secret     text,
    add column if not exists backup_codes         text[],
    add column if not exists last_totp_ts         bigint,
    add column if not exists must_change_password boolean not null default false;

-- B16: usernames are case-insensitive; empty emails would collide on UNIQUE
update public.users set username = lower(trim(username)) where username <> lower(trim(username));
update public.users set email = null where email = '';
create unique index if not exists uq_users_username_lower on public.users (lower(username));
do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'chk_users_username_format') then
        alter table public.users add constraint chk_users_username_format
            check (username ~ '^[a-z0-9][a-z0-9_.-]{2,49}$') not valid;
    end if;
end $$;

-- D9: redundant indexes (UNIQUE already creates one)
drop index if exists public.idx_users_username;
drop index if exists public.idx_user_sessions_refresh_token;

-- D9: deleting an admin who granted access must not fail
alter table public.user_junctions drop constraint if exists user_junctions_granted_by_fkey;
alter table public.user_junctions
    add constraint user_junctions_granted_by_fkey
    foreign key (granted_by) references public.users(id) on delete set null;

-- S9: refresh/session tokens are now stored as SHA-256 hashes. Old plaintext
-- rows can never match again, so drop them (everyone signs in once more).
delete from public.user_sessions where length(refresh_token) <> 64;
create index if not exists idx_user_sessions_expires_at on public.user_sessions (expires_at);

-- ─────────────────────────────────────────────────────────────────────────────
-- D9  updated_at triggers (idempotent)
-- ─────────────────────────────────────────────────────────────────────────────
drop trigger if exists update_users_updated_at on public.users;
create trigger update_users_updated_at before update on public.users
    for each row execute function public.update_updated_at_column();
drop trigger if exists update_traffic_junctions_updated_at on public.traffic_junctions;
create trigger update_traffic_junctions_updated_at before update on public.traffic_junctions
    for each row execute function public.update_updated_at_column();
drop trigger if exists update_manual_signal_configs_updated_at on public.manual_signal_configs;
create trigger update_manual_signal_configs_updated_at before update on public.manual_signal_configs
    for each row execute function public.update_updated_at_column();

-- ─────────────────────────────────────────────────────────────────────────────
-- D4  traffic_cycles
-- ─────────────────────────────────────────────────────────────────────────────
alter table public.traffic_cycles
    add column if not exists lane_1_yellow_time integer default 5,
    add column if not exists lane_2_yellow_time integer default 5,
    add column if not exists lane_3_yellow_time integer default 5,
    add column if not exists lane_4_yellow_time integer default 5,
    add column if not exists min_lane_time      integer default 15,
    add column if not exists max_lane_time      integer default 90,
    add column if not exists request_id         text;
alter table public.traffic_cycles alter column algorithm_version set default 'v2.1';
do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'chk_traffic_cycles_status') then
        -- active = adaptive plan, manual = operator override, fallback = fixed plan
        alter table public.traffic_cycles add constraint chk_traffic_cycles_status
            check (status in ('active', 'manual', 'fallback')) not valid;
    end if;
end $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- D5 / A5 / I4  lane_readings: the one source of truth for live counts
-- ─────────────────────────────────────────────────────────────────────────────
create table if not exists public.lane_readings (
    id            bigint primary key generated always as identity,
    junction_id   bigint not null references public.traffic_junctions(id),
    cycle_id      bigint references public.traffic_cycles(id) on delete set null,
    request_id    text,
    lane_number   smallint not null check (lane_number between 1 and 4),
    vehicle_count integer check (vehicle_count between 0 and 1000),  -- null = sensor down
    sensor_ok     boolean not null default true,
    reading_ts    timestamptz not null default now()
);
create index if not exists idx_lane_readings_junction_ts on public.lane_readings (junction_id, reading_ts desc);
alter table public.lane_readings enable row level security;

-- Migration 002 stored logs in the device-config table; nothing reads them
drop index if exists public.idx_rfid_scanners_cycle_id;
drop index if exists public.idx_rfid_scanners_log_timestamp;
alter table public.rfid_scanners
    drop column if exists lane_car_count,
    drop column if exists cycle_id,
    drop column if exists log_timestamp;

-- ─────────────────────────────────────────────────────────────────────────────
-- E18 / M14  edge_devices: last heartbeat of each junction controller
-- ─────────────────────────────────────────────────────────────────────────────
create table if not exists public.edge_devices (
    junction_id      bigint primary key references public.traffic_junctions(id) on delete cascade,
    device_id        text not null,
    firmware_version text,
    online           boolean not null default false,
    controller_state text,
    readers_ok       integer,
    lamp_fault       boolean not null default false,
    last_seen        timestamptz,
    last_status      jsonb
);
alter table public.edge_devices enable row level security;

-- ─────────────────────────────────────────────────────────────────────────────
-- D11  system_logs
-- ─────────────────────────────────────────────────────────────────────────────
do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'chk_system_logs_level') then
        alter table public.system_logs add constraint chk_system_logs_level
            check (log_level in ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')) not valid;
    end if;
end $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- D12 / O12  vehicle_detections: no raw FASTag ids, dedupe-friendly index
-- ─────────────────────────────────────────────────────────────────────────────
update public.vehicle_detections
   set fastag_id = 'h:' || encode(sha256(convert_to(fastag_id, 'UTF8')), 'hex')
 where fastag_id not like 'h:%';
create index if not exists idx_vehicle_detections_dedupe
    on public.vehicle_detections (junction_id, lane_number, fastag_id, detection_timestamp desc);
do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'chk_vehicle_detections_lane') then
        alter table public.vehicle_detections add constraint chk_vehicle_detections_lane
            check (lane_number between 1 and 4);
    end if;
end $$;

-- ─────────────────────────────────────────────────────────────────────────────
-- O10  audit log is append-only (FK "on delete set null" is still allowed)
-- ─────────────────────────────────────────────────────────────────────────────
create or replace function public.protect_audit_log()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    if tg_op = 'DELETE' then
        raise exception 'user_audit_logs is append-only';
    end if;
    if new.action    is distinct from old.action
       or new.resource  is distinct from old.resource
       or new.details   is distinct from old.details
       or new.timestamp is distinct from old.timestamp
       or (new.user_id is distinct from old.user_id and new.user_id is not null)
       or (new.junction_id is distinct from old.junction_id and new.junction_id is not null) then
        raise exception 'user_audit_logs is append-only';
    end if;
    return new;
end $$;
drop trigger if exists trg_protect_audit_log on public.user_audit_logs;
create trigger trg_protect_audit_log before update or delete on public.user_audit_logs
    for each row execute function public.protect_audit_log();

-- ─────────────────────────────────────────────────────────────────────────────
-- A4 / A11 / D11  server-side aggregates and retention
-- ─────────────────────────────────────────────────────────────────────────────
create or replace function public.lane_reading_totals(p_junction_ids bigint[], p_since timestamptz)
returns table (junction_id bigint, lane_number smallint, vehicles bigint, readings bigint)
language sql stable
set search_path = ''
as $$
    select r.junction_id, r.lane_number, coalesce(sum(r.vehicle_count), 0)::bigint, count(*)::bigint
      from public.lane_readings r
     where r.reading_ts >= p_since
       and (p_junction_ids is null or r.junction_id = any (p_junction_ids))
     group by r.junction_id, r.lane_number;
$$;

create or replace function public.daily_vehicle_totals(p_day date, p_tz text, p_junction_ids bigint[])
returns table (junction_id bigint, vehicles bigint)
language sql stable
set search_path = ''
as $$
    select r.junction_id, coalesce(sum(r.vehicle_count), 0)::bigint
      from public.lane_readings r
     where r.reading_ts >= (p_day::timestamp at time zone p_tz)
       and r.reading_ts <  ((p_day + 1)::timestamp at time zone p_tz)
       and (p_junction_ids is null or r.junction_id = any (p_junction_ids))
     group by r.junction_id;
$$;

create or replace function public.purge_old_data(p_log_days integer, p_reading_days integer)
returns jsonb
language plpgsql
set search_path = ''
as $$
declare
    n_logs bigint; n_readings bigint; n_detections bigint;
begin
    delete from public.system_logs where "timestamp" < now() - make_interval(days => p_log_days);
    get diagnostics n_logs = row_count;
    delete from public.lane_readings where reading_ts < now() - make_interval(days => p_reading_days);
    get diagnostics n_readings = row_count;
    delete from public.vehicle_detections where detection_timestamp < now() - make_interval(days => p_reading_days);
    get diagnostics n_detections = row_count;
    return jsonb_build_object('system_logs', n_logs, 'lane_readings', n_readings,
                              'vehicle_detections', n_detections);
end $$;

revoke all on function public.lane_reading_totals(bigint[], timestamptz) from public, anon, authenticated;
revoke all on function public.daily_vehicle_totals(date, text, bigint[]) from public, anon, authenticated;
revoke all on function public.purge_old_data(integer, integer) from public, anon, authenticated;

-- ─────────────────────────────────────────────────────────────────────────────
-- D13  demo scenarios: expected cycle = sum(green) + 4 x 5 s yellow (v2.1 model)
-- ─────────────────────────────────────────────────────────────────────────────
-- Values produced by TrafficCalculator() with default junction settings
update public.demo_scenarios set expected_cycle_time = 200, expected_green_times = array[46, 39, 53, 42]
 where scenario_name = 'Rush Hour Peak';
update public.demo_scenarios set expected_cycle_time = 140, expected_green_times = array[30, 27, 34, 29]
 where scenario_name = 'Normal Traffic';
update public.demo_scenarios set expected_cycle_time = 80,  expected_green_times = array[15, 15, 15, 15]
 where scenario_name = 'Light Traffic';
update public.demo_scenarios set expected_cycle_time = 150, expected_green_times = array[77, 15, 23, 15]
 where scenario_name = 'Uneven Distribution';
update public.demo_scenarios set expected_cycle_time = 170, expected_green_times = array[35, 40, 46, 29]
 where scenario_name = 'Emergency Scenario';

commit;
