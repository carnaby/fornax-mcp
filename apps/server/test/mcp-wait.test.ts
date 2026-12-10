import { expect, test } from 'vitest';
import { jobChanges } from '../src/domain/signal.js';
import { leaseContract } from './fixtures.js';
import { announce, issueToken, until, useTestApp } from './helpers.js';
import { bearerHeader, callJson, callTool, useMcp } from './mcp-helpers.js';

const t = useTestApp();
const mcp = useMcp(() => t.app);
const as = (token: string) => ({ authorization: `Bearer ${token}` });

async function setup() {
  announce(t.db, [leaseContract], t.clock.now);
  const worker = issueToken(t.db, 'pc', 'worker');
  const alice = issueToken(t.db, 'alice');
  const client = await mcp.connect('/mcp', bearerHeader(alice));
  const { job_id: id } = await callJson(client, 'submit_job', { type: 'lease', params: { minutes: 5 } });
  const claim = async () => (await t.app.inject({ method: 'POST', url: '/api/worker/jobs/claim', headers: as(worker), payload: { wait: 0 } })).json().lease as string;
  const beat = (lease: string, progress: number) =>
    t.app.inject({ method: 'POST', url: `/api/worker/jobs/${id}/heartbeat`, headers: as(worker), payload: { lease, progress } });
  const cancel = () => t.app.inject({ method: 'POST', url: `/api/jobs/${id}/cancel`, headers: as(alice) });
  return { client, id: id as string, claim, beat, cancel };
}

test('until finished answers at once for a finished job', async () => {
  const s = await setup();
  await s.cancel();
  const t0 = Date.now();
  const job = await callJson(s.client, 'get_job', { job_id: s.id, until: 'finished', wait_seconds: 25 });
  expect(job.state).toBe('canceled');
  expect(Date.now() - t0).toBeLessThan(2000);
});

test('until finished is not woken by progress, only by the end (spec 19 § 2)', async () => {
  const s = await setup();
  const lease = await s.claim();
  const pending = callJson(s.client, 'get_job', { job_id: s.id, until: 'finished', wait_seconds: 10 });
  await until(() => jobChanges.waiting === 1);
  await s.beat(lease, 0.5);
  const early = await Promise.race([pending.then(() => 'answered'), new Promise((r) => setTimeout(() => r('pending'), 300))]);
  expect(early).toBe('pending');
  await s.cancel();
  expect((await pending).state).toBe('canceled');
});

test('until without wait_seconds answers at once', async () => {
  const s = await setup();
  await s.claim();
  expect((await callJson(s.client, 'get_job', { job_id: s.id, until: 'finished' })).state).toBe('running');
});

test('an unknown until is refused', async () => {
  const s = await setup();
  const r = await callTool(s.client, 'get_job', { job_id: s.id, until: 'changed' });
  expect(r.isError).toBe(true);
});
