import { expect, test } from 'vitest';
import { jobChanges } from '../src/domain/signal.js';
import { leaseContract } from './fixtures.js';
import { announce, issueToken, until, useTestApp } from './helpers.js';

const t = useTestApp();
const as = (token: string) => ({ authorization: `Bearer ${token}` });

async function setup() {
  announce(t.db, [leaseContract], t.clock.now);
  const worker = issueToken(t.db, 'pc', 'worker');
  const bob = issueToken(t.db, 'bob');
  const alice = issueToken(t.db, 'alice');
  const submit = async (token: string, payload: Record<string, unknown>) =>
    (await t.app.inject({ method: 'POST', url: '/api/jobs', headers: as(token), payload: { type: 'lease', params: { minutes: 5 }, ...payload } })).json();
  const a = await submit(bob, { agent: 'bob-agent' });
  const get = (query = '') => t.app.inject({ method: 'GET', url: `/api/jobs/${a.id}${query}`, headers: as(bob) });
  const claim = async () => (await t.app.inject({ method: 'POST', url: '/api/worker/jobs/claim', headers: as(worker), payload: { wait: 0 } })).json();
  return { alice, worker, a, get, claim, submit };
}

test('a queued job has no high_waiting', async () => {
  const { alice, a, get, submit } = await setup();
  expect(a).toMatchObject({ high_waiting: null, high_waiting_first: null });
  t.clock.advance(1000);
  await submit(alice, { priority: 'high' });
  expect((await get()).json()).toMatchObject({ state: 'queued', high_waiting: null, high_waiting_first: null });
});

test("a running job's view counts the high jobs waiting, with the first one's who and since", async () => {
  const { alice, get, claim, submit } = await setup();
  await claim();
  expect((await get()).json()).toMatchObject({ state: 'running', high_waiting: 0, high_waiting_first: null });

  t.clock.advance(1000);
  await submit(alice, { priority: 'normal' });
  await submit(alice, { priority: 'idle' });
  expect((await get()).json()).toMatchObject({ high_waiting: 0, high_waiting_first: null });

  t.clock.advance(1000);
  const b = await submit(alice, { priority: 'high', agent: 'carol-agent' });
  expect((await get()).json()).toMatchObject({ high_waiting: 1, high_waiting_first: { agent: 'carol-agent', owner: 'alice', since: b.created_at } });

  t.clock.advance(1000);
  await submit(alice, { priority: 'high' });
  expect((await get()).json()).toMatchObject({ high_waiting: 2, high_waiting_first: { agent: 'carol-agent', owner: 'alice', since: b.created_at } });
});

test('a waiting GET on the running job answers when a high job is submitted', async () => {
  const { alice, get, claim, submit } = await setup();
  await claim();
  const before = (await get()).json();
  const t0 = Date.now();
  const pending = get(`?wait=10&change=${before.change}`).then((r) => ({ body: r.json(), ms: Date.now() - t0 }));
  await until(() => jobChanges.waiting === 1);
  t.clock.advance(1000);
  await submit(alice, { priority: 'high', agent: 'carol-agent' });
  const r = await pending;
  expect(r.body.high_waiting).toBe(1);
  expect(r.body.change).not.toBe(before.change);
  expect(r.ms).toBeLessThan(5000);
});

test('the change of a running job stays while the time passes', async () => {
  const { alice, get, claim, submit } = await setup();
  await claim();
  t.clock.advance(1000);
  await submit(alice, { priority: 'high', agent: 'carol-agent' });
  const first = (await get()).json().change;
  t.clock.advance(3_600_000);
  expect((await get()).json().change).toBe(first);
});

test('a high job that started is no longer counted', async () => {
  const { alice, worker, a, claim, submit } = await setup();
  const running = await claim();
  t.clock.advance(1000);
  const b = await submit(alice, { priority: 'high', agent: 'carol-agent' });
  // The first job ends; the high job starts: it is running, not waiting.
  expect((await t.app.inject({ method: 'POST', url: `/api/worker/jobs/${a.id}/complete`, headers: as(worker), payload: { lease: running.lease, outputs: {} } })).statusCode).toBe(200);
  const next = await claim();
  expect(next.id).toBe(b.id);
  const view = (await t.app.inject({ method: 'GET', url: `/api/jobs/${b.id}`, headers: as(alice) })).json();
  expect(view).toMatchObject({ state: 'running', high_waiting: 0, high_waiting_first: null });
});

test('a high job of a type the worker does not offer now is not counted until it is offered again', async () => {
  const { alice, get, claim, submit } = await setup();
  const other = { ...leaseContract, name: 'lease-other' };
  announce(t.db, [leaseContract, other], t.clock.now);
  await claim();
  t.clock.advance(1000);
  const b = await submit(alice, { type: 'lease-other', priority: 'high', agent: 'carol-agent' });
  expect((await get()).json()).toMatchObject({ high_waiting: 1, high_waiting_first: { since: b.created_at } });
  announce(t.db, [leaseContract], t.clock.now);
  expect((await get()).json()).toMatchObject({ high_waiting: 0, high_waiting_first: null });
  announce(t.db, [leaseContract, other], t.clock.now);
  expect((await get()).json()).toMatchObject({ high_waiting: 1, high_waiting_first: { agent: 'carol-agent', owner: 'alice', since: b.created_at } });
});

for (const how of ['canceled', 'set to normal'] as const) {
  test(`when the first high job is ${how}, a waiting GET answers with the next one`, async () => {
    const { alice, get, claim, submit } = await setup();
    await claim();
    t.clock.advance(1000);
    const b = await submit(alice, { priority: 'high', agent: 'carol-agent' });
    t.clock.advance(1000);
    const c = await submit(alice, { priority: 'high', agent: 'alice-agent' });
    const before = (await get()).json();
    expect(before).toMatchObject({ high_waiting: 2, high_waiting_first: { agent: 'carol-agent', since: b.created_at } });
    const t0 = Date.now();
    const pending = get(`?wait=10&change=${before.change}`).then((r) => ({ body: r.json(), ms: Date.now() - t0 }));
    await until(() => jobChanges.waiting === 1);
    const res = how === 'canceled'
      ? await t.app.inject({ method: 'POST', url: `/api/jobs/${b.id}/cancel`, headers: as(alice) })
      : await t.app.inject({ method: 'POST', url: `/api/jobs/${b.id}/priority`, headers: as(alice), payload: { priority: 'normal' } });
    expect(res.statusCode).toBe(200);
    const r = await pending;
    expect(r.body).toMatchObject({ high_waiting: 1, high_waiting_first: { agent: 'alice-agent', owner: 'alice', since: c.created_at } });
    expect(r.ms).toBeLessThan(5000);
  });
}
