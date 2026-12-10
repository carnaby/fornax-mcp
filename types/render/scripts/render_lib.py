"""The render pack's logic that needs no Blender (unit-tested in CI): arguments, frames, names, outputs.json, progress,
and which nodes and sequencer strips make a scene invalid."""
import argparse
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time

PREVIEW_MAX_PX = 1024
# The worker accepts at most 1000 output files per job and every frame writes two (the frame and its preview):
# 1000 // 2. A longer animation is several jobs.
MAX_FRAMES = 500
EXTENSIONS = {"png": "png", "jpg": "jpg"}
FILE_FORMATS = {"png": "PNG", "jpg": "JPEG"}
# Spec 15: the engines of the engine parameter (the log's names), their samples when the job gives none, and the
# Eevee probe (eevee_probe.py prints EEVEE_PROBE_LINE + the GPU backend).
ENGINES = {"cycles": "Cycles", "eevee": "Eevee"}
DEFAULT_SAMPLES = {"cycles": 128, "eevee": 64}
EEVEE_PROBE_LINE = "fornax-eevee: "
EEVEE_PROBE_TIMEOUT_S = 60
# The stderr part of a failed probe's reason: render.py logs the reason on one line, and the worker takes a job's last
# log line (at most 300 characters) as its reason.
PROBE_STDERR_MAX = 160
# The probe's folder in the temp dir; one older than STALE_PROBE_S was left by a killed caller (sweep_stale_probes).
EEVEE_PROBE_PREFIX = "fornax-eevee-"
STALE_PROBE_S = 3600
EEVEE_REFUSED = 'Eevee does not work on this worker (list_job_types says "Eevee unavailable"); use engine cycles'
BACKEND_LABELS = {"OPENGL": "OpenGL", "VULKAN": "Vulkan", "METAL": "Metal", "UNKNOWN": "an unknown GPU backend"}
# types/README.md: the environment text after "fornax-environment: " is at most 200 characters; the worker cuts the end.
ENVIRONMENT_MAX = 200


# Geometry nodes that read a file by path (OBJ, PLY, STL, CSV, Text, VDB import in recent Blender).
REFUSED_NODE_PREFIXES = ("GeometryNodeImport",)
# Sequencer strip types that read a file (type -> the word used in the message).
FILE_STRIP_TYPES = {"IMAGE": "image", "MOVIE": "movie", "SOUND": "sound"}


class InvalidParams(ValueError):
    pass


def script_args(argv):
    """The arguments after Blender's "--"."""
    rest = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="render.py")
    p.add_argument("--params", required=True)
    p.add_argument("--scene", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--ffmpeg", required=True)
    return p.parse_args(rest)


def frames(params):
    start = params["frame_start"]
    end = params.get("frame_end", start)
    if end < start:
        raise InvalidParams("frame_end must not be smaller than frame_start")
    if end - start + 1 > MAX_FRAMES:
        raise InvalidParams(f"at most {MAX_FRAMES} frames per job; split a longer range into several jobs")
    if params.get("video", False):
        if end == start:
            raise InvalidParams("a video needs at least 2 frames: set frame_end")
        if end - start + 1 > MAX_FRAMES - 1:
            # video.mp4 is one more file: 499 frames and their previews plus the video are 999 of the worker's 1000.
            raise InvalidParams(f"with video, at most {MAX_FRAMES - 1} frames per job; split a longer range into several jobs")
    return list(range(start, end + 1))


def frame_name(frame, fmt):
    return f"frame_{frame:04d}.{EXTENSIONS[fmt]}"


def preview_name(frame):
    return f"previews/frame_{frame:04d}.jpg"


def preview_size(width, height, limit=PREVIEW_MAX_PX):
    """At most `limit` pixels on the longer side, never enlarged, at least 1 pixel."""
    longer = max(width, height)
    if longer <= limit:
        return width, height
    return max(1, round(width * limit / longer)), max(1, round(height * limit / longer))


def outputs_entry(width, height, frame, samples, preview, engine):
    return {"meta": {"frame": frame, "width": width, "height": height, "samples": samples, "engine": engine}, "preview": preview}


def progress_line(done, total, frame):
    return json.dumps({"progress": round(done / total, 4), "message": f"frame {frame} ({done}/{total})"})


def eevee_engine_id(ids):
    """Blender's identifier of Eevee among the render engine ids: BLENDER_EEVEE in 5.x, BLENDER_EEVEE_NEXT in 4.2-4.x;
    None when this Blender has none."""
    return next((i for i in ids if i.startswith("BLENDER_EEVEE")), None)


def eevee_ready(ids, probe):
    """render.py's Eevee gate: (engine id, raw backend, None) when Eevee works, (None, None, reason) otherwise. The
    engine id is checked first: probe() (probe_eevee) costs a Blender of its own."""
    eevee_id = eevee_engine_id(ids)
    if eevee_id is None:
        return None, None, "this Blender has no Eevee"
    backend, reason = probe()
    return (eevee_id, backend, None) if backend else (None, None, reason)


def engine_of(params):
    """The server fills the default (cycles); a job file without it is a v2 job: Cycles. Any other engine is invalid
    (the server's enum refuses it first), never taken for Eevee."""
    engine = params.get("engine", "cycles")
    if engine not in ENGINES:
        raise InvalidParams(f"engine must be {' or '.join(ENGINES)}")
    return engine


def samples_for(params):
    """The job's samples, or the engine's default (spec 15 § 2: the schema has no default)."""
    return params.get("samples", DEFAULT_SAMPLES[engine_of(params)])


def timing_line(engine, frames_count, seconds):
    """The log's last render line: the time of the renders only (no previews, no video)."""
    per = seconds / frames_count if frames_count else 0.0
    return f"render: {frames_count} frame(s) with {ENGINES[engine]} in {seconds:.1f} s ({per:.2f} s per frame)"


def backend_label(raw):
    """gpu.platform.backend_type_get() for people: OPENGL -> OpenGL."""
    return BACKEND_LABELS.get(raw, raw)


def gpu_backend(read):
    """The probe's backend after a render that worked: read() is gpu.platform.backend_type_get. Only Blender 5.2 is
    known to answer it in background mode; a Blender that refuses still rendered with Eevee, so this is UNKNOWN, never
    a failed probe."""
    try:
        return read() or "UNKNOWN"
    except Exception:  # noqa: BLE001 - any refusal of the gpu module
        return "UNKNOWN"


def eevee_text(backend):
    """The environment's Eevee part: the raw backend of a passing probe, or None."""
    return f"Eevee on {backend_label(backend)}" if backend else "Eevee unavailable"


def probe_result(stdout):
    """The raw backend of the last EEVEE_PROBE_LINE line of the probe's stdout, or None."""
    prefix = EEVEE_PROBE_LINE.strip()  # lines are stripped: "fornax-eevee: " alone becomes "fornax-eevee:"
    found = None
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith(prefix):
            found = line[len(prefix):].strip() or None
    return found


def refused_node(bl_idname, mode):
    """What kind of refused node this is (for the message), or None: nodes that run code or read a file by path."""
    if bl_idname == "ShaderNodeScript":
        return "OSL script node"
    if bl_idname == "ShaderNodeTexIES" and mode == "EXTERNAL":
        return "external IES texture node"
    if bl_idname.startswith(REFUSED_NODE_PREFIXES):
        return "geometry Import node"
    return None


def first_refused_node(nodes):
    """The kind of the first refused node among (bl_idname, mode) pairs, or None."""
    for bl_idname, mode in nodes:
        kind = refused_node(bl_idname, mode)
        if kind is not None:
            return kind
    return None


def first_file_strip(strip_types):
    """The kind of the first sequencer strip that reads a file, or None."""
    for strip_type in strip_types:
        if strip_type in FILE_STRIP_TYPES:
            return FILE_STRIP_TYPES[strip_type]
    return None


def environment_line(version_string, kind, names, ffmpeg=None, eevee=None):
    """The check's line for list_job_types (types/README.md): Blender's version, the Cycles device, the GPUs, ffmpeg and
    whether Eevee works (eevee_text). The text stays within ENVIRONMENT_MAX characters: a long GPU list is shortened,
    so that the end (ffmpeg, Eevee) is never the part the worker cuts. "Blender X.Y" stays first (spec 14 § 3.2)."""
    head = f"Blender {version_string}, Cycles on {kind} ("
    tail = ")" + (f"; ffmpeg {ffmpeg}" if ffmpeg else "") + (f"; {eevee}" if eevee else "")
    gpus = ", ".join(names)
    room = ENVIRONMENT_MAX - len(head) - len(tail)
    if len(gpus) > room:
        gpus = gpus[:max(0, room - 3)] + "..."
    return f"fornax-environment: {head}{gpus}{tail}"


def gpu_settings(scene):
    """Cycles settings that keep the work on the card: the denoiser on the GPU (it runs on the CPU otherwise, and
    the CPU of a small PC becomes the bottleneck) and persistent data (the scene is not rebuilt for every frame).
    Returns what the render does, for the log: a scene with denoising off is not denoised at all."""
    done = []
    denoised = getattr(scene.cycles, "use_denoising", True)
    if hasattr(scene.cycles, "denoising_use_gpu"):
        scene.cycles.denoising_use_gpu = True
        if denoised:
            done.append("denoising on the GPU")
    if not denoised:
        done.append("denoising off")
    scene.render.use_persistent_data = True
    done.append("persistent data")
    return done


def check_args(argv):
    """check.py's arguments after Blender's "--"."""
    rest = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="check.py")
    p.add_argument("--ffmpeg", required=True)
    return p.parse_args(rest)


def video_args(ffmpeg, out_dir, frame_start, ext, fps, crf):
    """ffmpeg's command for video.mp4 from the frames (spec 14 § 5.2): H.264 in yuv420p, which every phone plays; the
    sizes padded to even numbers (yuv420p needs them); BT.709 colour, converted and tagged. The tags are set on the
    frames (setparams): ffmpeg's output options -color_primaries and -color_trc left them unknown in the stream. PNG
    frames carry straight alpha: they are premultiplied first, so a transparent background and its soft edges become
    black instead of their colour at full strength. The input is an image2 pattern: a '%' of out_dir is written '%%'."""
    premultiply = "premultiply=inplace=1," if ext == "png" else ""
    pattern = os.path.join(out_dir.replace("%", "%%"), f"frame_%04d.{ext}")
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-framerate", str(fps), "-start_number", str(frame_start), "-i", pattern,
        "-vf", f"{premultiply}pad=ceil(iw/2)*2:ceil(ih/2)*2,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,"
               "setparams=color_primaries=bt709:color_trc=iec61966-2-1:colorspace=bt709:range=tv",
        "-c:v", "libx264", "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", os.path.join(out_dir, "video.mp4"),
    ]


def video_entry(fps, frames_count, crf, width, height):
    """outputs.json entry of video.mp4: no preview; the size as encoded (padded to even numbers)."""
    return {"meta": {"fps": fps, "frames": frames_count, "crf": crf, "width": width + width % 2, "height": height + height % 2}}


def outputs_json(frame_entries, video):
    """The content of outputs.json: video.mp4 first when there is one (the server lists outputs in this order, spec 19
    § 1), then the frames in the order they were rendered."""
    return {"video.mp4": video, **frame_entries} if video is not None else dict(frame_entries)


def encoding_line():
    return json.dumps({"progress": 1.0, "message": "encoding the video"})


def ffmpeg_version(text):
    """"9.0.2" from the first line of `ffmpeg -version`; None when it is not ffmpeg's."""
    first = text.splitlines()[0] if text else ""
    parts = first.split()
    return parts[2] if len(parts) >= 3 and parts[0] == "ffmpeg" and parts[1] == "version" else None


def has_libx264(text):
    """Whether `ffmpeg -encoders` lists the libx264 encoder."""
    return any(len(line.split()) >= 2 and line.split()[1] == "libx264" for line in text.splitlines())


def eevee_probe_args(blender, script, out_dir):
    """The probe's command: Blender without this PC's add-ons and startup file, eevee_probe.py writing into out_dir."""
    return [blender, "-b", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1", "--python", script, "--", out_dir]


def descendants(pid):
    """Linux: every process below pid, from the parent links in /proc; [] without /proc."""
    children = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(entry))
    found, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def kill_tree(p):
    """Ends the process and every process it started (Blender may compile shaders in child processes), then reaps it.
    The probe stays in its caller's process group, so the worker's own kill of a job or check reaches it too; here,
    at the probe's own limit, its tree is found by parent links (Windows taskkill /T, Linux /proc)."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.kill(p.pid, signal.SIGSTOP)  # no new children while the tree is read
        except OSError:
            pass
        for pid in descendants(p.pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    try:
        p.kill()
    except OSError:
        pass
    p.wait()


def remove_tree(path, wait_s=5.0):
    """Removes a folder; Windows keeps a killed process's files locked for a moment, so it retries until wait_s.
    Never raises; False when the folder stayed."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


def last_line(path, folder, temp="", limit=PROBE_STDERR_MAX):
    """The last non-empty line of a file, read from its last 4 kB only: whitespace collapsed, control characters
    dropped, Blender's "Writing: <crash file>" lines skipped (the line before says why), the folder named
    "<probe folder>" and the temp folder "<temp>", the start kept within limit characters. "" without one."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 4096))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [" ".join("".join(c for c in line if c.isprintable() or c.isspace()).split()) for line in text.splitlines()]
    line = next((line for line in reversed(lines) if line and not line.startswith("Writing:")), "")
    line = line.replace(folder, "<probe folder>")
    if temp:
        line = line.replace(temp, "<temp>")
    return line if len(line) <= limit else line[:limit - 3] + "..."


def sweep_stale_probes(root, max_age_s=STALE_PROBE_S):
    """Removes the probe folders a killed caller left behind (its finally never ran): directories directly in root
    named EEVEE_PROBE_PREFIX* whose mtime is more than max_age_s old (a running probe is at most
    EEVEE_PROBE_TIMEOUT_S old). Links are not followed; a folder still in use stays, without waiting. Never raises."""
    now = time.time()
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        try:
            if (entry.name.startswith(EEVEE_PROBE_PREFIX) and entry.is_dir(follow_symlinks=False)
                    and not getattr(entry, "is_junction", lambda: False)()
                    and now - entry.stat(follow_symlinks=False).st_mtime > max_age_s):
                remove_tree(entry.path, wait_s=0)
        except OSError:
            continue


def probe_eevee(blender, script, timeout_s=EEVEE_PROBE_TIMEOUT_S, make_args=eevee_probe_args):
    """Spec 15 § 3.1: an Eevee test render in its own Blender process (a crash there must not end the caller).
    (backend, None) when it worked, (None, reason) otherwise; the reason names no path. A render that failed adds the
    last line of its stderr (last_line), so fornax doctor shows why, e.g. that no GPU context could be made.
    The probe's folder (its frame, stdout and stderr) is removed in every case but a killed caller's, which a later
    probe sweeps (sweep_stale_probes); without one (an unwritable temp folder) Eevee is unavailable, and the check
    still succeeds for Cycles."""
    try:
        root = tempfile.gettempdir()
        sweep_stale_probes(root)
        tmp = tempfile.mkdtemp(prefix=EEVEE_PROBE_PREFIX, dir=root)
    except OSError as e:
        return None, f"no temporary folder for the test render ({type(e).__name__})"
    try:
        stdout = os.path.join(tmp, "stdout.txt")
        stderr = os.path.join(tmp, "stderr.txt")
        # stdout and stderr to files, not pipes: a grandchild that outlives a kill cannot block reading a pipe.
        try:
            with open(stdout, "wb") as out, open(stderr, "wb") as err:
                p = subprocess.Popen(make_args(blender, script, tmp), stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        except OSError as e:
            return None, f"Blender does not run ({type(e).__name__})"
        try:
            code = p.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            kill_tree(p)
            return None, f"the test render did not finish within {timeout_s:g} s"
        if code != 0:
            tail = last_line(stderr, tmp, root)
            return None, f"the test render ended with exit code {code}" + (f": {tail}" if tail else "")
        with open(stdout, encoding="utf-8", errors="replace") as f:
            backend = probe_result(f.read())
        return (backend, None) if backend else (None, "the test render gave no result")
    finally:
        remove_tree(tmp)
