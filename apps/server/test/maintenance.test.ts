import { existsSync, utimesSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { generateToken } from '@fornax/protocol';
import { eq } from 'drizzle-orm';
import { describe, expect, test } from 'vitest';
import { files, jobInputs, jobs, tokens } from '../src/db/schema.js';
import { runMaintenance, TYPE_UNAVAILABLE } from '../src/domain/maintenance.js';
import { claimJob } from '../src/domain/queue.js';
import { createInvite, resolveToken } from '../src/domain/tokens.js';
import { FileStore } from '../src/files/store.js';
import { renderContract, TINY_PNG, transcribeContract } from './fixtures.js';
import { announce, issueToken, uploadFile, useTestApp } from './helpers.js';

const t = useTestApp();
const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const deps = () => ({ config: t.config, db: t.db, store: new FileStore(t.config.filesDir), clock: () => t.clock.now });
const submit = async (token: string, file: string) =>
  (await t.app.inject({ method: 'POST', url: '/api/jobs', headers: { authorization: `Bearer ${token}` }, payload: { type: 'render', params: { frame_start: 1 }, inputs: { scene: file } } })).json().id as string;

describe('maintenance', () => {
  test('orphan uploads go after 24 h; inputs of jobs stay', async () => {
    announce(t.db, [renderContract], t.clock.now);
    const alice = issueToken(t.db, 'alice');
    const orphan = await uploadFile(t.app, alice, 'a.blend', 'A');
    const used = await uploadFile(t.app, alice, 'b.blend', 'B');
    await submit(alice, used);
    t.clock.advance(24 * HOUR - 1);
    expect((await runMaintenance(deps())).orphans).toBe(0);
    t.clock.advance(2);
    expect((await runMaintenance(deps())).orphans).toBe(1);
    expect(existsSync(join(t.config.filesDir, orphan))).toBe(false);
    expect(existsSync(join(t.config.filesDir, used))).toBe(true);
  });

  test('finished jobs and their files go after the retention', async () => {
    announce(t.db, [renderContract], t.clock.now);
    const alice = issueToken(t.db, 'alice');
    const file = await uploadFile(t.app, alice, 'a.blend', 'A');
    const id = await submit(alice, file);
    await t.app.inject({ method: 'POST', url: `/api/jobs/${id}/cancel`, headers: { authorization: `Bearer ${alice}` } });
    t.clock.advance(14 * DAY + 1);
    expect((await runMaintenance(deps())).finished).toBe(1);
    expect(t.db.select().from(jobs).all()).toEqual([]);
    expect(t.db.select().from(files).all()).toEqual([]);
    expect(existsSync(join(t.config.filesDir, file))).toBe(false);
  });

  test('a file stays while any job holds it (spec 14 § 2.3)', async () => {
    announce(t.db, [renderContract], t.clock.now);
    const alice = issueToken(t.db, 'alice');
    const file = await uploadFile(t.app, alice, 'a.blend', 'A');
    const first = await submit(alice, file);
    await t.app.inject({ method: 'POST', url: `/api/jobs/${first}/cancel`, headers: { authorization: `Bearer ${alice}` } });
    t.clock.advance(13 * DAY);
    const second = await submit(alice, file);
    await t.app.inject({ method: 'POST', url: `/api/jobs/${second}/cancel`, headers: { authorization: `Bearer ${alice}` } });
    t.clock.advance(DAY + 1);
    // The first job is past its retention; the second still holds the file.
    expect(await runMaintenance(deps())).toMatchObject({ finished: 1, orphans: 0 });
    expect(t.db.select().from(jobInputs).all()).toEqual([{ jobId: second, fileId: file }]);
    expect(existsSync(join(t.config.filesDir, file))).toBe(true);
    t.clock.advance(13 * DAY);
    // The second job goes, and with nothing holding it the file (older than 24 h) goes in the same pass.
    expect(await runMaintenance(deps())).toMatchObject({ finished: 1, orphans: 1 });
    expect(t.db.select().from(files).all()).toEqual([]);
    expect(existsSync(join(t.config.filesDir, file))).toBe(false);
  });

  test('queued jobs of a type withdrawn for 7 days fail', async () => {
    announce(t.db, [renderContract, transcribeContract], t.clock.now);
    const alice = issueToken(t.db, 'alice');
    const id = await submit(alice, await uploadFile(t.app, alice, 'a.blend', 'A'));
    announce(t.db, [transcribeContract], t.clock.now);
    t.clock.advance(7 * DAY - 1);
    expect((await runMaintenance(deps())).unavailable).toBe(0);
    t.clock.advance(2);
    expect((await runMaintenance(deps())).unavailable).toBe(1);
    expect(t.db.select().from(jobs).get()).toMatchObject({ id, state: 'failed', error: TYPE_UNAVAILABLE });
  });

  test('the unavailable period counts from the withdrawal, not from the last announcement', async () => {
    announce(t.db, [renderContract, transcribeContract], t.clock.now);
    const alice = issueToken(t.db, 'alice');
    t.clock.advance(DAY);
    const id = await submit(alice, await uploadFile(t.app, alice, 'a.blend', 'A'));
    t.clock.advance(8 * DAY);
    announce(t.db, [transcribeContract], t.clock.now);
    expect((await runMaintenance(deps())).unavailable).toBe(0);
    expect(t.db.select().from(jobs).get()).toMatchObject({ id, state: 'queued' });
    t.clock.advance(7 * DAY + 1);
    expect((await runMaintenance(deps())).unavailable).toBe(1);
    expect(t.db.select().from(jobs).get()).toMatchObject({ id, state: 'failed' });
  });

  test('a type still offered is never failed, however old the job', async () => {
    announce(t.db, [renderContract], t.clock.now);
    const alice = issueToken(t.db, 'alice');
    await submit(alice, await uploadFile(t.app, alice, 'a.blend', 'A'));
    t.clock.advance(30 * DAY);
    expect((await runMaintenance(deps())).unavailable).toBe(0);
  });

  test('pending tokens go after 7 days; expired leases are released', async () => {
    createInvite(t.db, { name: 'alice', role: 'client' }, t.clock.now);
    resolveToken(t.db, generateToken('alice'), t.clock.now);
    announce(t.db, [renderContract], t.clock.now);
    const eve = issueToken(t.db, 'eve');
    await submit(eve, await uploadFile(t.app, eve, 'a.blend', 'A'));
    claimJob(t.db, t.clock.now);
    t.clock.advance(7 * DAY + 1);
    // The 7-day-old render type is still offered (announce above), so only the lease and the token change.
    const r = await runMaintenance(deps());
    expect(r).toMatchObject({ pendingTokens: 1, leases: 1 });
    expect(t.db.select().from(tokens).all().map((x) => x.name)).toEqual(['eve']);
  });
});

// Spec 17 § 3.2: an output another job holds as its input survives its own job's retention, as an input.
describe('retention of an output another job holds', () => {
  const echoContract = {
    name: 'echo',
    version: 1,
    description: 'Echo an audio file.',
    inputs: { audio: { extensions: ['.wav'], max_mb: 1 } },
    params: { type: 'object', additionalProperties: false, properties: {} },
    max_runtime_s: 600,
  };
  const SPEECH = Buffer.from('RIFF speech');
  const h = (token: string) => ({ authorization: `Bearer ${token}` });
  const post = (token: string, payload: object) => t.app.inject({ method: 'POST', url: '/api/jobs', headers: h(token), payload });
  const onDisk = (id: string) => existsSync(join(t.config.filesDir, id));

  async function setup() {
    announce(t.db, [echoContract], t.clock.now);
    const worker = issueToken(t.db, 'pc', 'worker');
    const alice = issueToken(t.db, 'alice');
    const wh = (lease: string) => ({ ...h(worker), 'x-fornax-worker': 'gpu-pc', 'x-fornax-lease': lease });
    const claim = async () => (await t.app.inject({ method: 'POST', url: '/api/worker/jobs/claim', headers: h(worker), payload: { wait: 0 } })).json() as { id: string; lease: string };
    const complete = async (id: string, lease: string) =>
      expect((await t.app.inject({ method: 'POST', url: `/api/worker/jobs/${id}/complete`, headers: h(worker), payload: { lease, outputs: {} } })).statusCode).toBe(200);
    const echo = async (audio: string): Promise<string> => {
      const res = await post(alice, { type: 'echo', inputs: { audio } });
      expect(res.statusCode).toBe(201);
      return res.json().id as string;
    };
    /** Alice's succeeded echo job with outputs speech.wav, other.wav, cover.png (and its server preview) and a log. */
    const succeeded = async (): Promise<string> => {
      const id = await echo(await uploadFile(t.app, alice, 'in.wav', 'RIFF in'));
      const { lease } = await claim();
      const produced = [['speech.wav', 'output', SPEECH], ['other.wav', 'output', 'RIFF other'], ['cover.png', 'output', TINY_PNG], ['log.txt', 'log', 'done']] as const;
      for (const [name, kind, body] of produced) {
        const res = await t.app.inject({
          method: 'PUT', url: `/api/worker/jobs/${id}/outputs/${name}?kind=${kind}`,
          headers: { ...wh(lease), 'content-type': 'application/octet-stream' }, payload: body,
        });
        expect(res.statusCode).toBe(201);
      }
      await complete(id, lease);
      return id;
    };
    const fileOf = (job: string, name: string) => t.db.select().from(files).where(eq(files.jobId, job)).all().find((f) => f.name === name)!;
    return { alice, wh, claim, complete, echo, succeeded, fileOf };
  }

  test('the held output becomes an input of its owner; the rest of the job goes; the input goes after its last job', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const produced = t.db.select().from(files).where(eq(files.jobId, a)).all();
    expect(produced.map((f) => f.kind).sort()).toEqual(['log', 'output', 'output', 'output', 'preview']);
    const speech = s.fileOf(a, 'speech.wav');
    const b = await s.echo(`job:${a}:speech.wav`);
    t.clock.advance(14 * DAY + 1);
    // A goes; its upload (in.wav), which nothing holds any more, is the one orphan.
    expect(await runMaintenance(deps())).toMatchObject({ finished: 1, orphans: 1, diskErrors: 0 });
    expect((await t.app.inject({ method: 'GET', url: `/api/jobs/${a}`, headers: h(s.alice) })).statusCode).toBe(404);
    for (const f of produced.filter((x) => x.id !== speech.id)) expect(onDisk(f.id)).toBe(false);
    expect(t.db.select().from(files).all()).toEqual([{ ...speech, kind: 'input', jobId: null }]);
    expect(t.db.select().from(jobInputs).all()).toEqual([{ jobId: b, fileId: speech.id }]);
    const claimed = await s.claim();
    expect(claimed.id).toBe(b);
    const dl = await t.app.inject({ method: 'GET', url: `/api/worker/jobs/${b}/inputs/audio`, headers: s.wh(claimed.lease) });
    expect(dl.statusCode).toBe(200);
    expect(dl.rawPayload.equals(SPEECH)).toBe(true);
    await s.complete(b, claimed.lease);
    t.clock.advance(14 * DAY + 1);
    // B goes, and the adopted file (created with A, so older than the orphan period) goes as an orphan in the same pass.
    expect(await runMaintenance(deps())).toMatchObject({ finished: 1, orphans: 1, diskErrors: 0 });
    expect(await runMaintenance(deps())).toMatchObject({ finished: 0, orphans: 0 });
    expect(t.db.select().from(files).all()).toEqual([]);
    expect(onDisk(speech.id)).toBe(false);
  });

  test('an output held only by another aged-out job goes with its job, not adopted', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const speech = s.fileOf(a, 'speech.wav');
    const b = await s.echo(`job:${a}:speech.wav`);
    expect((await t.app.inject({ method: 'POST', url: `/api/jobs/${b}/cancel`, headers: h(s.alice) })).statusCode).toBe(200);
    t.clock.advance(14 * DAY + 1);
    // The one orphan is A's upload; an adopted output would be a second one.
    expect(await runMaintenance(deps())).toMatchObject({ finished: 2, orphans: 1, diskErrors: 0 });
    expect(t.db.select().from(jobs).all()).toEqual([]);
    expect(t.db.select().from(files).all()).toEqual([]);
    expect(onDisk(speech.id)).toBe(false);
  });

  test('a pass over more old jobs than one SQLite statement takes variables (32 766) removes them all', async () => {
    announce(t.db, [renderContract], t.clock.now);
    const alice = issueToken(t.db, 'alice');
    const id = await submit(alice, await uploadFile(t.app, alice, 'a.blend', 'A'));
    await t.app.inject({ method: 'POST', url: `/api/jobs/${id}/cancel`, headers: { authorization: `Bearer ${alice}` } });
    const row = t.db.select().from(jobs).where(eq(jobs.id, id)).get()!;
    const copies = Array.from({ length: 33_000 }, (_, i) => ({ ...row, id: `${id}-${i}` }));
    for (let i = 0; i < copies.length; i += 1000) t.db.insert(jobs).values(copies.slice(i, i + 1000)).run();
    t.clock.advance(14 * DAY + 1);
    expect(await runMaintenance(deps())).toMatchObject({ finished: 33_001, diskErrors: 0 });
    expect(t.db.select().from(jobs).all()).toEqual([]);
  });

  test('a pass that stops during its disk removals leaves no row of the old job; a later sweep removes the files', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const produced = t.db.select().from(files).where(eq(files.jobId, a)).all();
    expect(produced).toHaveLength(5);
    t.clock.advance(14 * DAY + 1);
    class StuckStore extends FileStore {
      override remove(): Promise<void> {
        return new Promise<void>(() => {});
      }
    }
    // The server stops while the pass waits in its first disk removal; the pass never resumes.
    void runMaintenance({ ...deps(), store: new StuckStore(t.config.filesDir) });
    const ids = new Set(produced.map((f) => f.id));
    expect(t.db.select().from(files).all().filter((f) => ids.has(f.id))).toEqual([]);
    for (const f of produced) {
      expect(onDisk(f.id)).toBe(true);
      const when = new Date(t.clock.now.getTime() - 2 * HOUR);
      utimesSync(join(t.config.filesDir, f.id), when, when);
    }
    // The next pass finds no job and no row: its disk sweep removes the files left behind.
    expect(await runMaintenance(deps())).toMatchObject({ finished: 0, swept: 5, diskErrors: 0 });
    for (const f of produced) expect(onDisk(f.id)).toBe(false);
  });

  test('a reference submitted while the pass removes the job files is 404, and no held file goes', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const speech = s.fileOf(a, 'speech.wav');
    const b = await s.echo(`job:${a}:speech.wav`);
    t.clock.advance(14 * DAY + 1);
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    let removals = 0;
    class SlowStore extends FileStore {
      override async remove(id: string): Promise<void> {
        removals++;
        await gate;
        return super.remove(id);
      }
    }
    const pass = runMaintenance({ ...deps(), store: new SlowStore(t.config.filesDir) });
    // The pass waits in its first disk removal.
    expect(removals).toBe(1);
    const late = await post(s.alice, { type: 'echo', inputs: { audio: `job:${a}:other.wav` } });
    expect(late.statusCode).toBe(404);
    expect(late.json().message).toBe(`job ${a} not found`);
    release();
    expect(await pass).toMatchObject({ finished: 1, diskErrors: 0 });
    expect(t.db.select().from(jobs).all().map((j) => j.id)).toEqual([b]);
    expect(t.db.select().from(jobInputs).all()).toEqual([{ jobId: b, fileId: speech.id }]);
    expect(t.db.select().from(files).all().map((f) => f.id)).toEqual([speech.id]);
    expect(onDisk(speech.id)).toBe(true);
  });
});

describe('disk sweep', () => {
  const age = (path: string, ms: number) => {
    const when = new Date(t.clock.now.getTime() - ms);
    utimesSync(path, when, when);
  };

  test('the sweep removes old files without a row and old partial uploads, never young ones or known files', async () => {
    const alice = issueToken(t.db, 'alice');
    const known = await uploadFile(t.app, alice, 'a.blend', 'A');
    const root = t.config.filesDir;
    const tmp = join(root, 'tmp');
    const make = (path: string, ms: number) => {
      writeFileSync(path, 'x');
      age(path, ms);
    };
    make(join(root, '01OLDORPHAN0000000000000000'), 2 * HOUR);
    make(join(root, '01YOUNGORPHAN00000000000000'), 10 * 60_000);
    make(join(tmp, '01OLD0000000000000000000000.part'), 2 * HOUR);
    make(join(tmp, '01YOUNG000000000000000000000.part'), 10 * 60_000);
    age(join(root, known), 2 * HOUR);
    const r = await runMaintenance(deps());
    expect(r.swept).toBe(2);
    expect(existsSync(join(root, '01OLDORPHAN0000000000000000'))).toBe(false);
    expect(existsSync(join(root, '01YOUNGORPHAN00000000000000'))).toBe(true);
    expect(existsSync(join(tmp, '01OLD0000000000000000000000.part'))).toBe(false);
    expect(existsSync(join(tmp, '01YOUNG000000000000000000000.part'))).toBe(true);
    expect(existsSync(join(root, known))).toBe(true);
  });

  test('a file that cannot be removed keeps no row and is swept by a later pass', async () => {
    const alice = issueToken(t.db, 'alice');
    const orphan = await uploadFile(t.app, alice, 'a.blend', 'A');
    t.clock.advance(24 * HOUR + 1);
    // Young on disk: in this pass only the failing removal touches it, not the sweep.
    age(join(t.config.filesDir, orphan), 0);
    class BrokenStore extends FileStore {
      override async remove(): Promise<void> {
        throw new Error('EBUSY');
      }
    }
    const broken = { ...deps(), store: new BrokenStore(t.config.filesDir) };
    const first = await runMaintenance(broken);
    expect(first).toMatchObject({ orphans: 1, diskErrors: 1 });
    expect(t.db.select().from(files).all().map((f) => f.id)).not.toContain(orphan);
    expect(existsSync(join(t.config.filesDir, orphan))).toBe(true);
    age(join(t.config.filesDir, orphan), 2 * HOUR);
    expect((await runMaintenance(deps())).swept).toBe(1);
    expect(existsSync(join(t.config.filesDir, orphan))).toBe(false);
  });
});
