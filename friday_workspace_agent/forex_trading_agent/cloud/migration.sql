-- Run once on the existing Supabase project as postgres. Deliberately fail on collisions.
begin;
create schema friday_fx;
revoke all on schema friday_fx from public,anon,authenticated;
grant usage on schema friday_fx to service_role,authenticated;
create table friday_fx.owner(singleton boolean primary key check(singleton), uid uuid not null unique references auth.users(id));
alter table friday_fx.owner enable row level security;
revoke all on friday_fx.owner from public,anon,authenticated;
create function friday_fx.can_read() returns boolean language sql stable security definer set search_path='' as $$
 select coalesce(auth.jwt()->>'aal'='aal2',false) and exists(select 1 from friday_fx.owner where uid=auth.uid())
$$;
revoke all on function friday_fx.can_read() from public,anon;
grant execute on function friday_fx.can_read() to authenticated;
create table friday_fx.records (
 kind text not null, id text not null check(length(id) between 1 and 150),
 body jsonb not null check(jsonb_typeof(body)='object'), stamp timestamptz not null,
 synced timestamptz not null default now(), primary key(kind,id)
) partition by list(kind);
create table friday_fx.forex_accounts partition of friday_fx.records for values in ('accounts');
create table friday_fx.forex_messages partition of friday_fx.records for values in ('messages');
create table friday_fx.forex_message_revisions partition of friday_fx.records for values in ('message_revisions');
create table friday_fx.forex_signals partition of friday_fx.records for values in ('signals');
create table friday_fx.forex_positions partition of friday_fx.records for values in ('positions');
create table friday_fx.forex_trades partition of friday_fx.records for values in ('trades');
create table friday_fx.forex_trade_events partition of friday_fx.records for values in ('trade_events');
create table friday_fx.forex_market_candles partition of friday_fx.records for values in ('market_candles');
create table friday_fx.forex_equity_history partition of friday_fx.records for values in ('equity_history');
create table friday_fx.forex_risk_history partition of friday_fx.records for values in ('risk_history');
create table friday_fx.forex_daily_reports partition of friday_fx.records for values in ('daily_reports');
create table friday_fx.forex_system_health partition of friday_fx.records for values in ('system_health');
create table friday_fx.forex_owner_reviews partition of friday_fx.records for values in ('owner_reviews');
create table friday_fx.forex_settings partition of friday_fx.records for values in ('settings');
create table friday_fx.forex_sync_state partition of friday_fx.records for values in ('sync_state');
do $$ declare rel regclass; begin
 for rel in select inhrelid from pg_inherits where inhparent='friday_fx.records'::regclass loop
  execute format('alter table %s enable row level security',rel);
 end loop;
end $$;
revoke all on all tables in schema friday_fx from public,anon,authenticated;
alter table friday_fx.records enable row level security;
create policy owner_only on friday_fx.records for select to authenticated using ((select friday_fx.can_read()));
create role friday_fx_viewer nologin noinherit;
grant usage on schema friday_fx to friday_fx_viewer;
grant select on friday_fx.records to friday_fx_viewer;
create policy report_gateway on friday_fx.records for select to friday_fx_viewer using (true);
grant select on friday_fx.records to authenticated;
grant select,insert,update,delete on friday_fx.records to service_role;
create index on friday_fx.records(kind,stamp desc,id);
create function public.friday_fx_push(batch jsonb) returns int language plpgsql security invoker set search_path='' as $$
declare n int;
begin
 if jsonb_array_length(batch)>200 then raise exception 'oversized batch'; end if;
 insert into friday_fx.records(kind,id,body,stamp)
 select kind,id,body,stamp from jsonb_to_recordset(batch) as t(kind text,id text,body jsonb,stamp timestamptz)
 on conflict(kind,id) do update set body=excluded.body,stamp=excluded.stamp,synced=now()
 where friday_fx.records.stamp<=excluded.stamp;
 get diagnostics n=row_count;
 return n;
end $$;
create function public.friday_fx_read(section text, page_no integer default 0)
returns table(id text,body jsonb,stamp timestamptz,synced timestamptz)
language sql stable security invoker set search_path='' as $$
 select r.id,r.body,r.stamp,r.synced from friday_fx.records r where r.kind=section
 order by r.stamp desc,r.id limit 100 offset (greatest(0,least(page_no,10000))*100)
$$;
create function public.friday_fx_prune() returns void language sql security invoker set search_path='' as $$
 delete from friday_fx.records where (kind='system_health' and stamp<now()-interval '30 days')
 or (kind='market_candles' and stamp<now()-case when body->>'frame'='M1' then interval '6 months' else interval '2 years' end)
$$;
revoke all on function public.friday_fx_push(jsonb), public.friday_fx_prune(), public.friday_fx_read(text,integer) from public,anon,authenticated;
grant execute on function public.friday_fx_push(jsonb), public.friday_fx_prune() to service_role;
grant execute on function public.friday_fx_read(text,integer) to authenticated;
grant execute on function public.friday_fx_read(text,integer) to service_role;
create function public.friday_fx_inventory() returns jsonb language sql stable security invoker set search_path='' as $$
 select coalesce(jsonb_object_agg(kind,n),'{}'::jsonb) from
 (select kind,count(*) n from friday_fx.records group by kind) counts
$$;
revoke all on function public.friday_fx_inventory() from public,anon,authenticated;
grant execute on function public.friday_fx_inventory() to service_role;
notify pgrst,'reload schema';
commit;
