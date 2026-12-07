"""Stand-ins for the tts pack's run.py tests: a fake synth module (a 440 Hz tone of 10 ms per character instead of
speech) and a pack folder with the real scripts; wrap_run.py runs run.py with the fake in place of synth."""
import json
import shutil
from pathlib import Path

PACK_SRC = Path(__file__).resolve().parent.parent
SECONDS_PER_CHAR = 0.01

# behavior.json next to it: mode ok | unavailable | load-error | load-oom | import-error; fail_at (the n-th speak raises
# error); prepare_bug (tts_lib.prepare raises TypeError); block_outputs (a folder in place of outputs.json);
# missing_voice (prepare_voice of that voice raises Unavailable, as a missing clip does); segment_encoder_tool_error
# (the n-th segment file's encoder raises ToolError, as an ffmpeg that no longer starts does).
FAKE_SYNTH = '''import array, json, math, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
B = json.load(open(os.path.join(HERE, "behavior.json"), encoding="utf-8"))


class Unavailable(Exception):
    pass


if B.get("prepare_bug"):  # a bug in tts_lib: run.py must not report it as invalid params
    import tts_lib

    def broken_prepare(*args, **kwargs):
        raise TypeError("unsupported operand type(s) for +: 'int' and 'str'")

    tts_lib.prepare = broken_prepare


if B.get("segment_encoder_tool_error"):  # the job's own encoder starts; the n-th segment file's does not
    import encode

    class FlakyEncoder(encode.Encoder):
        made = 0

        def __init__(self, ffmpeg, sample_rate, fmt, out_dir, dest_name=None):
            if dest_name:
                FlakyEncoder.made += 1
                if FlakyEncoder.made == B["segment_encoder_tool_error"]:
                    raise encode.ToolError(f"{ffmpeg} does not run (Too many open files): check tools.ffmpeg in worker.yaml")
            super().__init__(ffmpeg, sample_rate, fmt, out_dir, dest_name)

    encode.Encoder = FlakyEncoder


class OutOfMemoryError(RuntimeError):
    pass


class Engine:
    def __init__(self, model, voice):
        self.model, self.voice = model, voice
        self.sample_rate = 22050 if model == "piper" else 24000
        self.per_paragraph = model == "piper"
        self.calls = 0
        with open(os.path.join(HERE, "loads.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"model": model, "voice": voice}) + chr(10))

    def prepare_voice(self, voice):
        with open(os.path.join(HERE, "prepared.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"voice": voice}) + chr(10))
        if B.get("missing_voice") == voice:
            raise Unavailable(f"the voice {voice} has no {voice}.wav in voices: run fornax types setup tts")

    def speak(self, text, speed, voice=None):
        self.calls += 1
        with open(os.path.join(HERE, "calls.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"model": self.model, "voice": voice or self.voice, "text": text, "speed": speed}, ensure_ascii=False) + chr(10))
        if B.get("fail_at") == self.calls:
            raise OutOfMemoryError("CUDA out of memory. Tried to allocate 2.00 GiB")
        n = round(len(text) * 0.01 * self.sample_rate)
        a = array.array("f", (0.3 * math.sin(2 * math.pi * 440 * i / self.sample_rate) for i in range(n)))
        if sys.byteorder == "big":
            a.byteswap()
        data = a.tobytes()
        half = n // 2 * 4
        yield data[:half]  # the real engines hand over a text in blocks too
        yield data[half:]

    def meta(self):
        if B.get("block_outputs"):
            os.makedirs(B["block_outputs"], exist_ok=True)
        return {"model_repo": "fake/" + self.model, "revision": "0" * 40}


def load(model, voice):
    mode = B.get("mode", "ok")
    if mode == "unavailable":
        raise Unavailable("model.safetensors is missing in env/models/omnivoice: run fornax types setup tts")
    if mode == "load-oom":
        raise OutOfMemoryError("CUDA out of memory. Tried to allocate 2.00 GiB")
    if mode == "load-error":
        raise RuntimeError("the weights are broken")
    if mode == "import-error":
        raise ImportError("No module named 'torch'")
    return Engine(model, voice)
'''

WRAPPER = '''import sys
sys.path.insert(0, {scripts!r})
sys.path.insert(0, {fakes!r})
import fake_synth
sys.modules["synth"] = fake_synth
import run
sys.exit(run.main(sys.argv[1:]))
'''


def make_pack(root, behavior=None):
    """The real scripts and voices under root/pack, the fake synth in root/fakes, root/wrap_run.py; made afresh on
    each call (a test may run several jobs)."""
    root = Path(root)
    pack = root / "pack"
    fakes = root / "fakes"
    shutil.rmtree(pack, ignore_errors=True)
    shutil.rmtree(fakes, ignore_errors=True)
    shutil.copytree(PACK_SRC / "scripts", pack / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(PACK_SRC / "voices", pack / "voices")
    fakes.mkdir()
    (fakes / "fake_synth.py").write_text(FAKE_SYNTH, encoding="utf-8")
    (fakes / "behavior.json").write_text(json.dumps(behavior or {}), encoding="utf-8")
    (root / "wrap_run.py").write_text(WRAPPER.format(scripts=str(pack / "scripts"), fakes=str(fakes)), encoding="utf-8")
    return pack


def calls(root):
    path = Path(root) / "fakes" / "calls.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def loads(root):
    path = Path(root) / "fakes" / "loads.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def prepared(root):
    path = Path(root) / "fakes" / "prepared.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
