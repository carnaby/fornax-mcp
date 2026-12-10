#!/usr/bin/env python3
"""The tts pack's job (spec 10 § 4). argv: --params <params.json> --text-file <path, or empty when not given>
--ffmpeg <ffmpeg> --out <dir> --work <dir>. Exit 0 done, 1 failed (retried), 2 the request or the text cannot be
spoken, 3 the environment is broken (a model, a voice, CUDA or ffmpeg is missing)."""
import argparse
import json
import os
import time
from pathlib import Path

import common
import tts_lib as lib
from common import ENVIRONMENT, FAILED, INVALID, OK, progress, say, setup_streams
from encode import EncodeError, Encoder, ToolError


def fail(code, message):
    say(message)
    return code


def remove_quietly(*paths):
    """Removes files that a failed job must not leave behind; a path that cannot be removed is left as it is."""
    for path in paths:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


def broken_environment(e):
    return fail(ENVIRONMENT, f"the pack's Python environment is broken ({lib.one_line(f'{type(e).__name__}: {e}')}): run fornax types setup tts")


def read_params(params_path):
    """params.json as an object; anything else is rejected (exit 2)."""
    data = Path(params_path).read_bytes()
    try:
        params = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as e:  # not UTF-8, not JSON, or nested deeper than json reads
        raise lib.Rejected(f"params.json does not hold valid parameters ({lib.one_line(f'{type(e).__name__}: {e}')})") from None
    if not isinstance(params, dict):
        raise lib.Rejected(f"params.json does not hold valid parameters (an object is expected, not {type(params).__name__})")
    return params


def remove_segments(out_dir, files):
    """Removes the segment files a failed job delivered and their folder once it is empty."""
    remove_quietly(*files)
    try:
        (Path(out_dir) / "segments").rmdir()
    except OSError:
        pass  # not made, or something else is in it


def read_request(params_path, text_file):
    """The request, its text as one Prepared (for segments: all of them, for the meta) and, for segments, each
    segment's own Prepared (else None)."""
    request = lib.resolve(read_params(params_path), text_file)
    if request.segments is not None:
        parts = []
        for n, segment in enumerate(request.segments, 1):
            try:
                parts.append(lib.prepare(segment.text, markdown=False))
            except lib.Rejected as e:
                raise lib.Rejected(f"segment {n}: {e}") from None
        whole = lib.Prepared([p for part in parts for p in part.paragraphs], sum(part.characters for part in parts))
        return request, whole, parts
    if request.text_file:
        path = Path(request.text_file)
        return request, lib.prepare(lib.decode_text(path.read_bytes()), markdown=path.suffix.lower() == ".md"), None
    return request, lib.prepare(request.text, markdown=False), None


def speak_text(engine, request, prepared, encoder):
    plan = lib.speech_plan(prepared, engine.per_paragraph)
    unit = "paragraph" if engine.per_paragraph else "chunk"
    for i, (text, pause) in enumerate(plan, 1):
        if pause:
            encoder.write(lib.silence(pause, engine.sample_rate))
        for block in engine.speak(text, request.speed):
            encoder.write(block)
        progress(0.98 * i / len(plan), f"{unit} {i}/{len(plan)}")


def speak_segments(engine, request, parts, encoder, ffmpeg, out_dir, encoders, delivered):
    """Speaks each segment after its pause into `encoder` and, with segment_files, into a file of its own as well
    (finished before the next segment starts; no pause before it). Every encoder made is added to `encoders` (for
    abort on a failure); each finished segment file is added to `delivered` as (name, path, meta)."""
    n = len(request.segments)
    for i, (segment, part) in enumerate(zip(request.segments, parts), 1):
        if segment.pause_s:
            encoder.write(lib.silence(segment.pause_s, engine.sample_rate))
        own = None
        if request.segment_files:
            name = lib.segment_file_name(i, n, request.format)
            own = Encoder(ffmpeg, engine.sample_rate, request.format, out_dir, name)
            encoders.append(own)
        targets = (encoder, own) if own is not None else (encoder,)
        for text, pause in lib.speech_plan(part, engine.per_paragraph):
            if pause:  # a pause inside the segment belongs to its file too
                for target in targets:
                    target.write(lib.silence(pause, engine.sample_rate))
            for block in engine.speak(text, request.speed, segment.voice):
                for target in targets:
                    target.write(block)
        if own is not None:
            meta = lib.segment_meta(i, segment.voice, own.seconds, part.characters)
            delivered.append((name, own.finish(), meta))
        progress(0.98 * i / n, f"segment {i}/{n}")


def main(argv=None):
    setup_streams()
    # Before synth imports the model libraries: their caches stay in env/, and they never go online.
    os.environ.update(common.library_env())
    p = argparse.ArgumentParser(prog="run.py")
    p.add_argument("--params", required=True)
    p.add_argument("--text-file", default="")
    p.add_argument("--ffmpeg", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--work", required=True)
    a = p.parse_args(argv)
    started = time.monotonic()
    try:
        request, prepared, parts = read_request(a.params, a.text_file or None)
    except lib.Rejected as e:
        return fail(INVALID, str(e))
    except OSError as e:
        return fail(FAILED, f"the job's files cannot be read ({lib.one_line(e)})")
    except Exception as e:  # a fault of the pack, not of the request: retried like any other failure
        return fail(FAILED, lib.failure_text(e, "the text could not be prepared"))
    if request.segments is None:
        say(f"{request.model}, voice {request.voice}, {request.format}, speed {request.speed}: {prepared.characters} characters in "
            f"{lib.counted(len(prepared.paragraphs), 'paragraph')}, {lib.counted(prepared.chunks, 'chunk')}")
        voices = [request.voice]
    else:
        voices = list(dict.fromkeys(segment.voice for segment in request.segments))
        say(f"{request.model}, {lib.counted(len(request.segments), 'segment')} in {lib.counted(len(voices), 'voice')}, "
            f"{request.format}, speed {request.speed}: {prepared.characters} characters")

    try:
        import synth
    except ImportError as e:
        return broken_environment(e)
    try:
        engine = synth.load(request.model, voices[0])
    except ImportError as e:
        return broken_environment(e)
    except synth.Unavailable as e:
        return fail(ENVIRONMENT, str(e))
    except Exception as e:  # a model that does not load is retried (exit 1)
        return fail(FAILED, lib.failure_text(e, f"the {request.model} model did not load"))
    if request.segments is not None:
        # Every voice before anything is spoken: a missing clip fails the job now, not after minutes of speech.
        for voice in voices:
            try:
                engine.prepare_voice(voice)
            except synth.Unavailable as e:
                return fail(ENVIRONMENT, str(e))
            except Exception as e:
                return fail(FAILED, lib.failure_text(e, f"the voice {voice} could not be prepared"))
    say(f"the model is ready after {time.monotonic() - started:.1f} s")
    try:
        encoder = Encoder(a.ffmpeg, engine.sample_rate, request.format, a.out)
    except ToolError as e:
        return fail(ENVIRONMENT, str(e))
    encoders, delivered = [encoder], []

    def undo():
        for each in encoders:
            each.abort()  # a finished encoder is left as it is
        remove_segments(a.out, [entry[1] for entry in delivered])

    try:
        if request.segments is None:
            speak_text(engine, request, prepared, encoder)
        else:
            speak_segments(engine, request, parts, encoder, a.ffmpeg, a.out, encoders, delivered)
        duration = encoder.seconds
        make_meta = lib.output_meta if request.segments is None else lib.segments_meta
        meta = make_meta(request, prepared, engine.sample_rate, duration, time.monotonic() - started, engine.meta())
        path = encoder.finish()
    except (ToolError, EncodeError) as e:  # ToolError: a segment file's ffmpeg did not start after the job's own did
        undo()
        return fail(FAILED, str(e))
    except Exception as e:  # out of memory or any other failure while speaking: retried
        undo()
        return fail(FAILED, lib.failure_text(e))
    except BaseException:
        undo()
        raise
    outputs = Path(a.out) / "outputs.json"
    listed = {path.name: {"meta": meta}}
    listed.update((name, {"meta": segment}) for name, _, segment in delivered)
    try:
        outputs.write_text(json.dumps(listed, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        remove_quietly(path, outputs)
        remove_segments(a.out, [entry[1] for entry in delivered])
        return fail(FAILED, f"outputs.json could not be written ({lib.one_line(e)})")
    progress(1.0, "done")
    say(f"{path.name}: {duration:.1f} s of speech in {meta['seconds']} s")
    return OK

if __name__ == "__main__":
    raise SystemExit(main())
