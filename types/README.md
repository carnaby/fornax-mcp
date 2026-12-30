# Fornax type packs

A type pack teaches the Fornax worker one kind of job. It lives on the worker PC in `<data>/types/<name>/`
(Windows `%LOCALAPPDATA%\fornax\types\`, Linux `~/.local/share/fornax/types/`) and has two halves:

- the **contract**, which the worker announces to the server: what clients may submit;
- the **implementation**, which never leaves the PC: which program runs, and how.

## Layout

```
<name>/
  type.yaml     contract + implementation
  setup.md      what to install and where, for people and for Claude
  scripts/      helper scripts
  env/          venv, models, downloads: made by setup on this PC, never copied, never committed
```

## type.yaml

```yaml
name: render                 # a-z, 0-9 and "-"; the same as the directory name
version: 1                   # a whole number; a changed contract is a new version (default_priority aside, see below)
description: Render one frame or a frame range of a .blend scene with Cycles.
inputs:
  scene: { extensions: [.blend], max_mb: 2048 }     # required: true unless set to false
params:                      # a strict subset of JSON Schema, see below
  type: object
  additionalProperties: false
  required: [frame_start]
  properties:
    frame_start: { type: integer, minimum: 0 }
    frame_end:   { type: integer, minimum: 0 }
    samples:     { type: integer, minimum: 1, maximum: 4096, default: 128 }
    format:      { enum: [png, jpg], default: png }
max_runtime: 6h              # 30s, 10m, 6h or 2d; at most 7 days
# default_priority: idle     # optional: high, normal (the default) or idle
tools: [blender]             # their paths come from worker.yaml on this PC
# secrets: [HF_TOKEN]       # optional: secrets the setup gets as environment variables
# setup: [...]               # optional: installs into {pack}/env
check: ["{tool.blender}", "-b", "--factory-startup", "--python-exit-code", "1", "--python", "{pack}/scripts/check.py"]
# --disable-autoexec: scripts inside the scene never run; render.py opens the scene itself, so it is not positional.
run: ["{tool.blender}", "-b", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1",
      "--python", "{pack}/scripts/render.py", "--", "--params", "{params_json}", "--scene", "{input.scene}", "--out", "{out}"]
```

The **contract** is `name`, `version`, `description`, `inputs`, `params`, `max_runtime` and the optional
`default_priority`. The **implementation** is
`tools`, `secrets`, `setup`, `check` and `run`. Any other key is an error.

The tools live in the worker's `worker.yaml` (`%APPDATA%\fornax\worker.yaml` or `~/.config/fornax/worker.yaml`):

```yaml
server: https://fornax.example.com
tools:
  blender: C:\Program Files\Blender Foundation\Blender 5.0\blender.exe
  python: python
```

A tool is an executable file or a command on `PATH`; `.cmd` and `.bat` files cannot be run (there is no shell).

## Parameters

`params` is a JSON Schema with root `type: object` and `additionalProperties: false`. Properties may be `string`,
`integer`, `number`, `boolean`, `enum`, or `array` with `maxItems`. An array's items are scalars or a one-level
object: `type: object`, `additionalProperties: false`, optional `required`, and `properties` that are all scalars (a
list of objects has no `default`). Allowed keywords: `minimum`, `maximum`, `minLength`, `maxLength`, `pattern` (always
anchored), `default`, `description`, `required`. Anything else is an error when the pack loads, and so are
`minimum > maximum`, `minLength > maxLength`, and enum members that start with `-` or hold control characters.

Always, for every value: a string must not start with `-` and must not contain control characters (C0, C1, U+2028,
U+2029). Strings inside object items never become arguments, so they may start with `-`; control characters are still
refused there. The server checks params when a job is submitted, and the worker checks them again against its own
`type.yaml` before running; a job whose params no longer fit the installed version fails.

## Placeholders

| Placeholder | Value |
|---|---|
| `{params.<name>}` | the checked value; a list of scalars becomes several arguments, but only as a whole element; not for a list of objects |
| `{params_json}` | path of `{work}/params.json` with all checked params, defaults included |
| `{input.<name>}` | absolute path of the downloaded input (the worker names the file); an empty argument when an optional input was not given |
| `{out}` | directory for the outputs |
| `{work}` | the job's working directory |
| `{pack}` | the pack directory |
| `{tool.<name>}` | the tool's path from `worker.yaml`; the tool must be listed in `tools` |
| `{python}` | Python of `{pack}/env` (`Scripts\python.exe` on Windows, `bin/python` on Linux) |
| `{node}` | the Node.js the worker itself runs on: a pack of Node scripts needs no tool in `worker.yaml` |

Rules, checked when the pack loads:

- Every element of `run` becomes exactly one argument. Placeholders may sit inside text (`--samples={params.samples}`).
- Every `{…}` is a placeholder; there is no escape for literal braces. Put such text into a script instead.
- `{params.<name>}` needs a required parameter or one with a `default`. Optional parameters without a default reach the
  tool only through `{params_json}`.
- `{params.<name>}` cannot name an array of objects: it reaches the tool only through `{params_json}`.
- A number that may be negative (no `minimum: 0`) cannot be a whole element, because `-1` would read as an option;
  embed it instead (`--offset={params.offset}`).
- `setup` and `check` run without a job: only `{pack}`, `{tool.<name>}`, `{python}` and `{node}` work there.
- Input names must not be Windows device names (`con`, `nul`, `com1`, …).

## The tool's process

- No shell. The working directory is `{work}`.
- The environment is the worker's, without any `FORNAX_*` variable (the worker token never reaches a tool) and without
  any variable named like a secret (a stored one, or one an installed pack asks for, in any letter case), plus
  `FORNAX_JOB_ID`, `FORNAX_OUT` and `FORNAX_WORK`. Setup, check and run all get `PYTHONPYCACHEPREFIX=<pack>/env/pycache`:
  Python keeps its bytecode caches there (also of the processes a script starts), never in `scripts/`.
- A stdout line `{"progress": 0.4, "message": "frame 3/10"}` is progress (0 to 1, the message optional). Every other
  stdout line and all of stderr go to the job log; the last 1 MiB is kept and uploaded as `log.txt`.
- Every file in `{out}`, recursively, is an output; its path relative to `{out}`, with `/`, is its name. Names are
  ASCII letters, digits, `.`, `_` and `-`, no leading dot, no Windows device names, at most 8 levels. Links are refused, and
  so are two names that differ only in letter case, and an output named `log.txt`.
- An optional `{out}/outputs.json` adds metadata and previews:
  `{"frame_0001.png": {"meta": {"width": 1920}, "preview": "previews/frame_0001.jpg"}}`. A file named as a preview is
  not listed as an output of its own. Clients see the outputs in the order of its keys, then the files it does not list
  by name: list the main output first (the render pack lists `video.mp4` before the frames). A name of digits alone (`7`)
  always comes before the other listed ones, so give outputs an extension.
- `max_runtime` is enforced: the whole process tree is killed and the job fails (and may be retried).
- `default_priority` is the priority of a job submitted without one: `high`, `normal` (the default) or `idle`. An idle
  job never starts by itself: the worker's operator starts it (tray, `fornax queue start-idle`) or its client changes
  its priority. The built-in `upscale` pack is `idle`: its batches wait until someone starts them. Changing it needs
  no new version: it only sets the priority of new jobs, and a new version would run the pack's setup again (if it has one).
- The built-in `lease` pack is an example of a tool that only holds the card: it waits for files that `fornax lease`
  writes in `<data>/leases/<FORNAX_JOB_ID>/` and ends with 0 when the program is done, with 4 otherwise.

## Exit codes

| Code | Meaning | What happens |
|---|---|---|
| 0 | done | outputs and log are uploaded, the job succeeds |
| 1 | the job failed (also out of memory) | the log is uploaded; the server retries up to 3 attempts |
| 2 | invalid input | the log is uploaded; the job fails at once |
| 3 | broken environment (no GPU, missing model) | the job goes back to the queue without losing an attempt the first time; if the same job reports 3 a second time, that counts as a failed attempt (retried later, failed after the last). The worker stops offering the type until it restarts with a passing check |
| 4 | a failure a retry would not change (the tool's own time limit, out of memory after all of the type's own attempts) | the log is uploaded; the job fails at once, the attempt counts |
| other, killed | as 1 | |

## check and setup

- `check` runs when the worker starts and in `fornax doctor`. Exit code 0 means ready; it may take at most 120 s.
- A passing `check` may print one stdout line `fornax-environment: <text>`: what the type runs with (the main tool's
  version, key libraries, the GPU), e.g. `fornax-environment: Blender 5.2.2 LTS, Cycles on OPTIX (NVIDIA GeForce RTX
  5060 Ti)`. The last such line counts (at most 200 characters, one line); clients see it as `environment` in
  `list_job_types`, so that an agent can match its inputs (a `.blend` saved by the same Blender). Every client of the
  server sees it: no paths, user or host names, tokens. The worker reads it whenever it checks the packs (at start and
  when a pack changes): a tool updated while the worker runs shows after a restart.
- `setup` runs once in `fornax types install`, with the pack directory as working directory. It installs into
  `{pack}/env` only; it may take at most 2 hours. If it fails, nothing stays installed.
- `secrets` lists secrets the setup gets as environment variables (names `A-Z`, `0-9`, `_`; at most 16), only when
  the worker's owner stored them with `fornax secrets set <NAME>`; `check` and `run` never get them. The setup runs
  without a missing one: say in its output what it needs and how to set it. Every value is replaced with `***` in the
  setup's output. `fornax types setup <name>` runs the setup of an installed pack again (with the worker stopped).

## Tools

`tools` names the programs a pack needs; their paths come from `worker.yaml` on the PC. Give the program itself, not
a launcher that starts it and exits (on Windows e.g. `blender.exe`, not `blender-launcher.exe`): the worker follows,
times and stops the process it started, and a launcher would end at once while the real work goes on unwatched.

## Safety rules for every pack

- Never run a tool in a mode that executes the content of an input file (Blender: always `--disable-autoexec`; no
  macros, no "load and run").
- Keep parameter schemas strict: enums, bounded numbers, patterns and `maxLength`.
- Inputs reach the tool only through `{input.<name>}`; never build a file path from a parameter.
- Install only into `{pack}/env`; change nothing outside the pack directory.
- Never print a secret, and never write it into `{pack}` except into the cache of the library that needs it.

## Built-in packs

`fornax types install <name>` copies one of these from the worker bundle and runs its setup:

| Pack | Does | Needs |
|---|---|---|
| `transcribe` | speech to text with faster-whisper, optional speaker labels with pyannote | NVIDIA GPU, Python 3.10+, ffmpeg |
| `upscale` | short clips to 1080p or 1440p with SeedVR2; BT.601 colour only; guards around the GPU (memory cap, VRAM watchdog, time limit) | one NVIDIA GPU with 16 GB, Python 3.10+ (for the setup), ffmpeg and ffprobe, about 13 GB of disk |
| `tts` | Slovak text to speech: Piper on the CPU or OmniVoice on the GPU; voices shipped in the pack | an NVIDIA GPU, Python 3.10+ (for the setup), ffmpeg, about 11 GB of disk |
| `document-parse` | Markdown and Docling JSON from PDFs, Office files and images (OCR with PaddleOCR-VL); optionally blocks.json with the words OCR was unsure of marked | an NVIDIA GPU with CUDA 12.8, Python 3.10+ (for the setup), about 10 GB of disk |
| `render` | frames of a Blender scene with Cycles or Eevee, with JPEG previews; optionally an H.264 video of them | Blender 4.2+, a GPU Cycles supports, ffmpeg with libx264, a self-contained .blend (packed resources) |
| `lease` | holds the GPU for a program that `fornax lease` runs on the worker PC (see the README); renders nothing | nothing: it runs on the worker's own Node.js |

Their `setup.md` files say what is installed and how to check it. They are good examples for a new pack: `transcribe`
for a Python tool in its own environment, `upscale` for one with its own pinned Python (uv) and guards around the GPU, `tts` for one with an optional input and data files of its own (`voices/`),
`render` for an installed application, `lease` for a pack of Node scripts without any tool (`{node}`).
