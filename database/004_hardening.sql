-- 004_hardening.sql  (applied to production 2026-11-28)
-- 1. Pin the trigger function's search_path (Supabase linter 0011)
alter function public.update_updated_at_column() set search_path = '';

-- 2. Logs page filters system_logs by junction, newest first (~3M rows)
--    CONCURRENTLY avoids blocking backend inserts; run outside a transaction.
create index concurrently if not exists idx_system_logs_junction_timestamp
    on public.system_logs (junction_id, "timestamp" desc);
