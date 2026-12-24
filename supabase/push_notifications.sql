-- Configure these in Vercel before enabling the cron job:
-- VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT, PUSH_CRON_SECRET.
-- Keep VAPID_PRIVATE_KEY and PUSH_CRON_SECRET server-side; never put them in public HTML.
-- VAPID_PRIVATE_KEY may be the PEM contents or a base64url-encoded DER key.
create extension if not exists pg_cron;
create extension if not exists pg_net with schema "extensions";

create table if not exists public.boss_push_subscriptions (
    chat_id text not null,
    endpoint_hash text not null,
    endpoint text not null,
    subscription jsonb not null,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    primary key (chat_id, endpoint_hash)
);

create table if not exists public.boss_push_deliveries (
    chat_id text not null,
    boss_name text not null,
    next_spawn_time timestamptz not null,
    endpoint_hash text not null,
    sent_at timestamptz not null default now(),
    primary key (chat_id, boss_name, next_spawn_time, endpoint_hash)
);

create index if not exists boss_records_next_spawn_time_idx
    on public.boss_records (next_spawn_time);

alter table public.boss_push_subscriptions enable row level security;
alter table public.boss_push_deliveries enable row level security;
revoke all on public.boss_push_subscriptions, public.boss_push_deliveries from public, anon, authenticated;
grant all on public.boss_push_subscriptions, public.boss_push_deliveries to service_role;

-- After setting PUSH_CRON_SECRET in Vercel, run these two statements separately
-- in the SQL editor, replacing the second value with that exact secret:
-- select vault.create_secret(
--     'https://linebotforhit.vercel.app/api/push/dispatch',
--     'boss_push_dispatch_url'
-- );
-- select vault.create_secret('<same value as Vercel PUSH_CRON_SECRET>', 'boss_push_cron_secret');

do $schedule$
begin
    if not exists (
        select 1 from vault.decrypted_secrets where name = 'boss_push_dispatch_url'
    ) or not exists (
        select 1 from vault.decrypted_secrets where name = 'boss_push_cron_secret'
    ) then
        raise exception 'Create the two boss push secrets in Vault before scheduling.';
    end if;

    perform cron.unschedule(jobid)
    from cron.job
    where jobname = 'boss-push-dispatch';

    perform cron.schedule(
        'boss-push-dispatch',
        '* * * * *',
        $job$
        select net.http_post(
            url := (select decrypted_secret
                    from vault.decrypted_secrets
                    where name = 'boss_push_dispatch_url'),
            headers := jsonb_build_object(
                'Content-Type', 'application/json',
                'Authorization', 'Bearer ' || (
                    select decrypted_secret
                    from vault.decrypted_secrets
                    where name = 'boss_push_cron_secret'
                )
            ),
            body := '{}'::jsonb,
            timeout_milliseconds := 10000
        ) as request_id;
        $job$
    );
end;
$schedule$;
