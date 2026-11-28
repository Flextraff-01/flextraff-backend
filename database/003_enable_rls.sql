-- 003_enable_rls.sql
-- Lock every public table to the backend's service_role key.
--
-- RUN ONLY AFTER both of these are live:
--   * backend with app/api/data_api.py  (GET /api/v1/data/junctions returns 401/403, not 404)
--   * admin panel build without supabaseClient.js (no "supabase.co" in the JS bundle)
--
-- No policies are created on purpose: with RLS on and no policies, the anon and
-- authenticated roles see zero rows and cannot write; service_role bypasses RLS.

alter table public.users                 enable row level security;
alter table public.user_sessions         enable row level security;
alter table public.user_junctions        enable row level security;
alter table public.user_audit_logs       enable row level security;
alter table public.traffic_junctions     enable row level security;
alter table public.traffic_cycles        enable row level security;
alter table public.vehicle_detections    enable row level security;
alter table public.rfid_scanners         enable row level security;
alter table public.system_logs           enable row level security;
alter table public.manual_signal_configs enable row level security;
alter table public.demo_scenarios        enable row level security;

-- Rollback (re-opens every table to the anon key; avoid):
-- alter table public.<table> disable row level security;
