import { expect, test } from 'vitest';
import { endsInS } from '../src/domain/jobs.js';
import { leaseContract } from './fixtures.js';
import { announce, issueToken, useTestApp } from './helpers.js';

const t = useTestApp();
const as = (token: string) => ({ authorization: `Bearer ${token}` });
const at = (secondsAgo: number) => new Date(t.clock.now.getTime() - secondsAgo * 1000);

test('the remaining seconds follow the pace so far (spec 19 § 3)', () => {
  expect(endsInS({ state: 'running', progress: 0.25, startedAt: at(60) }, t.clock.now)).toBe(180);
  expect(endsInS({ state: 'running', progress: 0.05, startedAt: at(10) }, t.clock.now)).toBe(190);
  expect(endsInS({ state: 'running', progress: 1, startedAt: at(10) }, t.clock.now)).toBe(0);
});

test('no estimate before 5 %, without progress or a start, or when the job does not run', () => {
  expect(endsInS({ state: 'running', progress: 0.049, startedAt: at(10) }, t.clock.now)).toBeNull();
  expect(endsInS({ state: 'running', progress: null, startedAt: at(10) }, t.clock.now)).toBeNull();
  expect(endsInS({ state: 'running', progress: 0.5, startedAt: null }, t.clock.now)).toBeNull();
  expect(endsInS({ state: 'queued', progress: 0.5, startedAt: at(10) }, t.clock.now)).toBeNull();
  expect(endsInS({ state: 'succeeded', progress: 1, startedAt: at(10) }, t.clock.now)).toBeNull();
});

test('a running job shows ends_in_s, and time passing does not change its change', async () => {
  announce(t.db, [leaseContract], t.clock.now);
  const worker = issueToken(t.db, 'pc', 'worker');
  const alice = issueToken(t.db, 'alice');
  const job = (await t.app.inject({ method: 'POST', url: '/api/jobs', headers: as(alice), payload: { type: 'lease', params: { minutes: 5 } } })).json();
  const get = async () => (await t.app.inject({ method: 'GET', url: `/api/jobs/${job.id}`, headers: as(alice) })).json();
  expect((await get()).ends_in_s).toBeNull();
  const { lease } = (await t.app.inject({ method: 'POST', url: '/api/worker/jobs/claim', headers: as(worker), payload: { wait: 0 } })).json();
  await t.app.inject({ method: 'POST', url: `/api/worker/jobs/${job.id}/heartbeat`, headers: as(worker), payload: { lease, progress: 0.25 } });
  const before = await get();
  t.clock.advance(60_000);
  const after = await get();
  expect(after.ends_in_s).toBe(180);
  expect(after.change).toBe(before.change);
});
