import { eq } from 'drizzle-orm';
import { describe, expect, test } from 'vitest';
import { files, jobInputs } from '../src/db/schema.js';
import { parseJobReference } from '../src/domain/jobs.js';
import { announce, issueToken, uploadFile, useTestApp } from './helpers.js';
import { bearerHeader, callJson, callTool, useMcp } from './mcp-helpers.js';

// Spec 17 § 3: an input may name an output of the caller's own succeeded job as job:<job_id>:<output name>.
const t = useTestApp({ limits: { maxUploadBytes: 1024 * 1024, maxOutputBytes: 4 * 1024 * 1024, maxQueuedPerToken: 50 } });
const mcp = useMcp(() => t.app);

const echoContract = {
  name: 'echo',
  version: 1,
  description: 'Echo an audio file.',
  inputs: { audio: { extensions: ['.wav'], max_mb: 1 } },
  params: { type: 'object', additionalProperties: false, properties: {} },
  max_runtime_s: 600,
};
const mixContract = {
  name: 'mix',
  version: 1,
  description: 'Mix two audio files.',
  inputs: { left: { extensions: ['.wav'], max_mb: 1 }, right: { extensions: ['.wav'], max_mb: 1 } },
  params: { type: 'object', additionalProperties: false, properties: {} },
  max_runtime_s: 600,
};

const SPEECH = Buffer.from('RIFF speech');
const SEGMENT = Buffer.from('RIFF segment 01');
const h = (token: string) => ({ authorization: `Bearer ${token}` });
const submit = (token: string, payload: object) => t.app.inject({ method: 'POST', url: '/api/jobs', headers: h(token), payload });

async function setup() {
  announce(t.db, [echoContract, mixContract], t.clock.now);
  const worker = issueToken(t.db, 'pc', 'worker');
  const alice = issueToken(t.db, 'alice');
  const bob = issueToken(t.db, 'bob');
  const claim = async () => (await t.app.inject({ method: 'POST', url: '/api/worker/jobs/claim', headers: h(worker), payload: { wait: 0 } })).json() as { id: string; lease: string };
  const put = (id: string, lease: string, name: string, body: string | Buffer) =>
    t.app.inject({
      method: 'PUT', url: `/api/worker/jobs/${id}/outputs/${name}?kind=output`,
      headers: { ...h(worker), 'x-fornax-worker': 'gpu-pc', 'content-type': 'application/octet-stream', 'x-fornax-lease': lease }, payload: body,
    });
  /** A queued echo job of alice's over a fresh upload. */
  const queued = async (): Promise<string> => {
    const audio = await uploadFile(t.app, alice, 'in.wav', 'RIFF in');
    const res = await submit(alice, { type: 'echo', inputs: { audio } });
    expect(res.statusCode).toBe(201);
    return res.json().id as string;
  };
  /** Alice's succeeded echo job with outputs speech.wav, segments/01.wav, speech.mp3 and big.wav (over 1 MB). */
  const succeeded = async (): Promise<string> => {
    const id = await queued();
    const { lease } = await claim();
    for (const [name, body] of [['speech.wav', SPEECH], ['segments/01.wav', SEGMENT], ['speech.mp3', 'ID3'], ['big.wav', Buffer.alloc(1024 * 1024 + 1, 1)]] as const) {
      expect((await put(id, lease, name, body)).statusCode).toBe(201);
    }
    const done = await t.app.inject({ method: 'POST', url: `/api/worker/jobs/${id}/complete`, headers: h(worker), payload: { lease, outputs: {} } });
    expect(done.statusCode).toBe(200);
    return id;
  };
  const outputId = (job: string, name: string) =>
    t.db.select().from(files).where(eq(files.jobId, job)).all().find((f) => f.kind === 'output' && f.name === name)!.id;
  return { worker, alice, bob, claim, queued, succeeded, outputId };
}

describe('parseJobReference', () => {
  test('job:<id>:<output>; the output name keeps its own colons and slashes; anything else is no reference', () => {
    expect(parseJobReference('job:01ABC:speech.wav')).toEqual({ jobId: '01ABC', output: 'speech.wav' });
    expect(parseJobReference('job:01ABC:segments/01.wav')).toEqual({ jobId: '01ABC', output: 'segments/01.wav' });
    expect(parseJobReference('job:01ABC:a:b.wav')).toEqual({ jobId: '01ABC', output: 'a:b.wav' });
    expect(parseJobReference('01KABCDEF')).toBeNull();
    expect(parseJobReference('Job:01ABC:speech.wav')).toBeNull();
  });
});

describe('an output of your own succeeded job as an input', () => {
  test('REST: the new job holds the output file, and the worker downloads its bytes', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const res = await submit(s.alice, { type: 'echo', inputs: { audio: `job:${a}:speech.wav` } });
    expect(res.statusCode).toBe(201);
    const b = res.json().id as string;
    const speech = s.outputId(a, 'speech.wav');
    expect(res.json().inputs).toEqual({ audio: speech });
    expect(t.db.select().from(jobInputs).where(eq(jobInputs.jobId, b)).all()).toEqual([{ jobId: b, fileId: speech }]);
    const claimed = await s.claim();
    expect(claimed.id).toBe(b);
    const dl = await t.app.inject({ method: 'GET', url: `/api/worker/jobs/${b}/inputs/audio`, headers: { ...h(s.worker), 'x-fornax-worker': 'gpu-pc', 'x-fornax-lease': claimed.lease } });
    expect(dl.statusCode).toBe(200);
    expect(dl.rawPayload.equals(SPEECH)).toBe(true);
  });

  test('MCP submit_job takes the reference too', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const client = await mcp.connect('/mcp', bearerHeader(s.alice));
    const said = 'or to an output of your own succeeded job as job:<job_id>:<output name> (no download and upload needed)';
    const tool = (await client.listTools()).tools.find((x) => x.name === 'submit_job')!;
    expect(tool.description).toContain(said);
    expect(tool.description).toContain('To reuse an output again, pass the same job:<job_id>:<output name> reference, not the file id shown in inputs.');
    expect(JSON.stringify(tool.inputSchema.properties?.inputs)).toContain(said);
    expect(client.getInstructions()).toContain('"job:<tts job_id>:speech.wav"');
    expect(client.getInstructions()).toContain('inputs (input name to file_id or job:<job_id>:<output name>)');
    const { job_id } = await callJson(client, 'submit_job', { type: 'echo', inputs: { audio: `job:${a}:speech.wav` } });
    expect((await callJson(client, 'get_job', { job_id })).inputs).toEqual({ audio: s.outputId(a, 'speech.wav') });
    const err = await callTool(client, 'submit_job', { type: 'echo', inputs: { audio: `job:${a}:nope.wav` } });
    expect(err).toMatchObject({ isError: true, text: `422: job ${a} has no output nope.wav` });
  });

  test('an output name with a folder is resolved', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const res = await submit(s.alice, { type: 'echo', inputs: { audio: `job:${a}:segments/01.wav` } });
    expect(res.statusCode).toBe(201);
    expect(res.json().inputs).toEqual({ audio: s.outputId(a, 'segments/01.wav') });
  });

  test('a value of 240 characters passes the schema, 241 is refused (REST and MCP)', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const prefix = `job:${a}:`;
    const of = (n: number) => `${prefix}${'x'.repeat(n - prefix.length - 4)}.wav`;
    expect(of(240)).toHaveLength(240);
    const ok = await submit(s.alice, { type: 'echo', inputs: { audio: of(240) } });
    expect(ok.statusCode).toBe(422);
    expect(ok.json().message).toBe(`job ${a} has no output ${of(240).slice(prefix.length)}`);
    expect((await submit(s.alice, { type: 'echo', inputs: { audio: of(241) } })).statusCode).toBe(400);
    const client = await mcp.connect('/mcp', bearerHeader(s.alice));
    expect((await callTool(client, 'submit_job', { type: 'echo', inputs: { audio: of(240) } })).text).toMatch(/^422: job .* has no output /);
    const long = await callTool(client, 'submit_job', { type: 'echo', inputs: { audio: of(241) } });
    expect(long.isError).toBe(true);
    expect(long.text).not.toMatch(/^4\d\d: /);
    expect(long.text).toContain('inputs.audio: Too big: expected string to have <=240 characters');
  });

  test('a job that has not succeeded is 422 with its state', async () => {
    const s = await setup();
    const failed = await s.queued();
    const queued = await s.queued();
    const canceled = await s.queued();
    const claimed = await s.claim(); // the oldest one
    expect(claimed.id).toBe(failed);
    await t.app.inject({ method: 'POST', url: `/api/worker/jobs/${failed}/fail`, headers: h(s.worker), payload: { lease: claimed.lease, error: 'boom', permanent: true } });
    expect((await t.app.inject({ method: 'POST', url: `/api/jobs/${canceled}/cancel`, headers: h(s.alice) })).statusCode).toBe(200);
    for (const [id, state] of [[queued, 'queued'], [failed, 'failed'], [canceled, 'canceled']] as const) {
      const res = await submit(s.alice, { type: 'echo', inputs: { audio: `job:${id}:speech.wav` } });
      expect(res.statusCode).toBe(422);
      expect(res.json().message).toBe(`job ${id} has not succeeded (state ${state})`);
    }
  });

  test("another client's job and an unknown job are both 404 job <id> not found", async () => {
    const s = await setup();
    const a = await s.succeeded();
    const theirs = await submit(s.bob, { type: 'echo', inputs: { audio: `job:${a}:speech.wav` } });
    expect(theirs.statusCode).toBe(404);
    expect(theirs.json().message).toBe(`job ${a} not found`);
    const unknown = await submit(s.alice, { type: 'echo', inputs: { audio: 'job:01JZZZZZZZZZZZZZZZZZZZZZZZ:speech.wav' } });
    expect(unknown.statusCode).toBe(404);
    expect(unknown.json().message).toBe('job 01JZZZZZZZZZZZZZZZZZZZZZZZ not found');
  });

  test('a missing output is 422', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const res = await submit(s.alice, { type: 'echo', inputs: { audio: `job:${a}:nope.wav` } });
    expect(res.statusCode).toBe(422);
    expect(res.json().message).toBe(`job ${a} has no output nope.wav`);
  });

  test('the extension and size checks of an uploaded file apply to an output', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const mp3 = await submit(s.alice, { type: 'echo', inputs: { audio: `job:${a}:speech.mp3` } });
    expect(mp3.statusCode).toBe(422);
    expect(mp3.json().message).toBe('input audio must be one of .wav');
    const big = await submit(s.alice, { type: 'echo', inputs: { audio: `job:${a}:big.wav` } });
    expect(big.statusCode).toBe(422);
    expect(big.json().message).toBe('input audio is larger than 1 MB');
  });

  test('the same reference for two inputs is one file as two inputs', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const ref = `job:${a}:speech.wav`;
    const res = await submit(s.alice, { type: 'mix', inputs: { left: ref, right: ref } });
    expect(res.statusCode).toBe(422);
    expect(res.json().message).toBe('one file cannot be two inputs');
    expect(t.db.select().from(jobInputs).all().filter((r) => r.fileId === s.outputId(a, 'speech.wav'))).toEqual([]);
  });

  test('a plain file_id still works; an output file_id given directly is still no input', async () => {
    const s = await setup();
    const a = await s.succeeded();
    const audio = await uploadFile(t.app, s.alice, 'plain.wav', 'RIFF plain');
    const res = await submit(s.alice, { type: 'echo', inputs: { audio } });
    expect(res.statusCode).toBe(201);
    expect(res.json().inputs).toEqual({ audio });
    const direct = await submit(s.alice, { type: 'echo', inputs: { audio: s.outputId(a, 'speech.wav') } });
    expect(direct.statusCode).toBe(404);
    expect(direct.json().message).toBe(`file ${s.outputId(a, 'speech.wav')} not found`);
  });
});
