import {PGlite} from '../replay-private/phase24-qa/node_modules/@electric-sql/pglite/dist/index.js'
import fs from 'node:fs'
import assert from 'node:assert/strict'
const pg=new PGlite()
await pg.exec(`create role anon; create role authenticated; create role service_role bypassrls;
create schema auth; create table auth.users(id uuid primary key);
create function auth.uid() returns uuid language sql as $$select null::uuid$$;
create function auth.jwt() returns jsonb language sql as $$select '{}'::jsonb$$;`)
await pg.exec(fs.readFileSync(new URL('./migration.sql',import.meta.url),'utf8'))
const read="select * from public.friday_fx_read('signals',0)"
const push="select public.friday_fx_push('[{\"kind\":\"signals\",\"id\":\"1\",\"stamp\":\"2026-01-01T00:00:00Z\",\"body\":{}}]'::jsonb)"
await pg.exec('set role service_role')
await pg.exec(push)
await pg.exec(push)
assert.equal((await pg.query(read)).rows.length,1)
await pg.exec('select public.friday_fx_prune();select public.friday_fx_inventory();reset role; set role anon')
await assert.rejects(pg.exec(read))
await assert.rejects(pg.exec(push))
await pg.exec('reset role;set role authenticated')
await assert.rejects(pg.exec(push))
assert.equal((await pg.query(read)).rows.length,0)
await pg.exec('reset role;set role friday_fx_viewer')
assert.equal((await pg.query("select * from friday_fx.records")).rows.length,1)
await assert.rejects(pg.exec(push))
await assert.rejects(pg.exec('delete from friday_fx.records'))
await pg.close()
console.log("PostgreSQL migration, upsert, retention RPC and role isolation passed")
