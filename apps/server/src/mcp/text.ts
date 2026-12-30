/** What every MCP client is told on initialize (spec 8.1; spec 14 § 6.2: the claude.ai sentence names this server's host). */
export function serverInstructions(publicUrl: string): string {
  const host = new URL(publicUrl).host;
  return [
    'Fornax is a job queue for one GPU worker: you submit jobs of the types the worker offers, it runs them one at a time, and you fetch the results.',
    'Start with list_job_types: each type has a description, a parameter schema, its inputs (allowed extensions, size limit), a max runtime and its environment (what the worker runs it with, e.g. the Blender version: build inputs for that version, e.g. a .blend saved with the same Blender or bpy); it also says whether the worker is online.',
    `Input files never travel through MCP. For each input call create_upload with the file name: it returns a file_id and a curl command with a one-time link valid for 1 hour. Run that command with the local file path in place of <path>; in Windows PowerShell call curl.exe instead of curl (curl there is another command). In claude.ai, run curl in your cloud container: the user adds ${host} under Settings → Capabilities → Additional allowed domains (it applies at once). A shell on the user's own computer may not reach this server: copy the file into your container first. If you cannot run commands at all, give the user the command to run on their computer and wait until they say it finished. If curl reports a connection reset instead of an HTTP status, the file is most likely larger than the upload limit of the server. If curl says --fail-with-body is unknown (curl older than 7.76), use -f instead. One file_id can be the input of several of your jobs. An output of your own succeeded job can be the input of the next one without a download and upload: e.g. after a tts job, submit transcribe with inputs {"audio": "job:<tts job_id>:speech.wav"}.`,
    'Then call submit_job with the type, params and inputs (input name to file_id or job:<job_id>:<output name>) and follow the job with get_job until the state is succeeded, failed or canceled: pass change from the previous answer and wait_seconds (up to 25), and get_job answers as soon as the job changes, instead of you asking again and again; for a long job pass until: "finished" with wait_seconds to be woken only by its end, and ends_in_s says about how long it still runs. While a job waits, note says why in one sentence (e.g. the worker is offline: then asking again changes nothing). Jobs wait while others run; queue_status shows the queue.',
    'Pass agent with submit_job: the name other agents reach you by (e.g. your session name). Every client sees it next to the job, so whoever waits knows whom to ask; queue_status shows who runs and who waits ahead.',
    "get_job lists a finished job's outputs 20 at a time (outputs_offset for the next ones) and gives archive_url, one ZIP of all outputs and the log. get_output returns an image output as a preview image plus a download link, a text or JSON output as text in parts of 45 kB (pass next_offset as offset for the next part; a log starts with its end), and anything else as a download link valid for 24 hours. get_job also gives result_url, a page the user can open in a browser.",
    'You see only your own jobs and files.',
  ].join('\n');
}

export const TOOL_DESCRIPTIONS = {
  list_job_types:
    "The job types the worker offers now: description, parameter schema (a JSON Schema subset), inputs with allowed extensions and size limits, max runtime, default priority (idle jobs wait until the worker's operator starts them), environment (what the worker runs the type with, e.g. the Blender version, or null: match your inputs to it); and whether the worker is online. Call it before submit_job.",
  create_upload:
    'A one-time upload link (valid 1 hour) for one input file. Returns file_id, the link and a ready curl command: run it with the local path in place of <path> (curl.exe in Windows PowerShell; if you cannot run commands, give it to the user), then pass file_id to submit_job.',
  submit_job:
    "Queue a job of an offered type. params must match the type's schema (defaults are filled in); inputs maps each input name to a file_id from create_upload, or to an output of your own succeeded job as job:<job_id>:<output name> (no download and upload needed). To reuse an output again, pass the same job:<job_id>:<output name> reference, not the file id shown in inputs. Returns job_id, the place in the queue, the worker's state, and note: one sentence why the job waits (e.g. the worker is offline). Use high for work someone is waiting for right now (it runs next, in order of submission); idle for batches the operator starts by hand; leave it out for the type's default. An idle job answers with a warning.",
  get_job:
    'One of your jobs: state (queued, running, succeeded, failed, canceled), progress, error, type_unavailable; when finished, its outputs and log. result_url is a page for the user to open in a browser. While the job waits, note says why and worker whether the worker is online. While it runs, high_waiting counts the high-priority jobs waiting for the card and high_waiting_first says who submitted the first of them and since when (both null otherwise); ends_in_s estimates the seconds it still needs at the pace of its progress so far (about, not a promise; null before 5 %). To follow a job, pass `change` from the previous answer and `wait_seconds` to wait for the next change instead of asking again and again, or `until: "finished"` with `wait_seconds` to wait only for its end. Outputs come 20 at a time: outputs_total and outputs_bytes count all of them, outputs_next_offset is where the next page starts (pass it as outputs_offset), and result_url shows them all. archive_url downloads all outputs and the log as one ZIP (null until there are outputs).',
  get_output:
    'One file of a finished job by name (an output, its preview, or the log): an image comes back as a preview image (at most 2000 px per side) plus a download link; text or JSON as text in parts of 45 kB (max_bytes: up to 60 kB): pass next_offset as offset for the next part, and a log without offset starts with its last part; anything else as a download link valid 24 hours.',
  list_jobs: 'Your jobs, newest first; filter by state or group. Each job has outputs_total, outputs_bytes and result_url instead of its output list (get_job lists the outputs); a running job has high_waiting, high_waiting_first and ends_in_s as in get_job.',
  cancel_job: 'Cancel one of your jobs. A queued job is canceled at once; a running one is stopped by the worker at its next heartbeat (within a few seconds).',
  set_job_priority:
    "Change the priority of one of your waiting jobs: high (runs next, after the high jobs already waiting), normal, or idle (waits until the worker's operator starts it, or until you set normal or high again). The job is placed as if it were new; setting the priority it has changes nothing.",
  requeue_job:
    'Stop one of your running jobs and put it back in the queue (with idle: true, back as idle). It stops within a few seconds and later starts again from the beginning; the run does not count as an attempt. Leases cannot go back; cancel them instead.',
  queue_status:
    "The whole queue: how many jobs wait (queued), wait as idle until the worker's operator starts them (idle) and run, whether the worker is online, whether the worker's operator paused the queue (paused: the running job finishes, no other starts), and the running job (current): its type, label, who submitted it (agent, else the token's name in owner), progress, start time and, for a lease, when it ends at the latest (ends_by). ahead lists the waiting jobs in queue order (at most 20) with who submitted them, so you know whom to ask; with job_id, only the jobs before that job of yours, and ahead is null when that job has no place in the queue (it runs, has finished, is idle or its type is not offered). worker.waiting explains why nothing runs while jobs wait (e.g. other programs hold the GPU); its message says it in one sentence.",
} as const;

/** Spec 13 § 3, spec 14 § 2.4: create_upload says that a file serves several jobs and how long an unused one is kept. */
export function createUploadDescription(orphanUploadMs: number): string {
  return `${TOOL_DESCRIPTIONS.create_upload} A file_id can be the input of several of your jobs; a file no job uses is deleted after ${lifetime(orphanUploadMs)}.`;
}

/** Whole hours as hours; anything else (FORNAX_ORPHAN_UPLOAD_HOURS may be 0.25) in minutes, at least one. */
function lifetime(ms: number): string {
  const unit = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;
  if (ms % 3_600_000 === 0) return unit(ms / 3_600_000, 'hour');
  return unit(Math.max(1, Math.round(ms / 60_000)), 'minute');
}

/** Short names clients show for the tools. */
export const TOOL_TITLES = {
  list_job_types: 'List job types',
  create_upload: 'Create upload link',
  submit_job: 'Submit job',
  get_job: 'Get job',
  get_output: 'Get output',
  list_jobs: 'List jobs',
  cancel_job: 'Cancel job',
  set_job_priority: 'Set job priority',
  requeue_job: 'Requeue job',
  queue_status: 'Queue status',
} as const satisfies Record<keyof typeof TOOL_DESCRIPTIONS, string>;
