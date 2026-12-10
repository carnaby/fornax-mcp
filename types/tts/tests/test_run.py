import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fakes import SECONDS_PER_CHAR, calls, loads, make_pack, prepared

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
NL = chr(10)


def last_line(log):
    """The worker reports a failed job by the last non-empty line of its log."""
    return [line for line in log.splitlines() if line.strip()][-1]


class RunCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = self.root / "out"
        self.work = self.root / "work"
        self.out.mkdir()
        self.work.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def text_file(self, content, name="text_file.md"):
        folder = self.root / "in"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return path

    def run_job(self, params, text_file=None, behavior=None, ffmpeg=None, raw_params=None, out=None):
        make_pack(self.root, behavior)
        text = raw_params if raw_params is not None else json.dumps(params)
        (self.work / "params.json").write_text(text, encoding="utf-8")
        argv = [sys.executable, str(self.root / "wrap_run.py"), "--params", str(self.work / "params.json"),
                "--text-file", str(text_file) if text_file else "", "--ffmpeg", ffmpeg or FFMPEG or "ffmpeg",
                "--out", str(out or self.out), "--work", str(self.work)]
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run(argv, env=env, capture_output=True, text=True, encoding="utf-8", timeout=180)
        return r.returncode, r.stdout, r.stderr

    def outputs(self):
        return sorted(p.name for p in self.out.iterdir())


class RejectTest(RunCase):
    """Rejections come before ffmpeg starts: they need no ffmpeg."""

    def test_both_texts(self):
        code, _, err = self.run_job({"text": "Ahoj."}, self.text_file("Ahoj."), ffmpeg="no-ffmpeg")
        self.assertEqual(code, 2)
        self.assertEqual(last_line(err), "tts: give the text parameter or a text_file, not both")

    def test_no_text(self):
        code, _, err = self.run_job({}, ffmpeg="no-ffmpeg")
        self.assertEqual(code, 2)
        self.assertTrue(last_line(err).endswith("neither was given"), err)

    def test_a_voice_of_another_model(self):
        code, _, err = self.run_job({"text": "Ahoj.", "model": "piper", "voice": "peter"}, ffmpeg="no-ffmpeg")
        self.assertEqual(code, 2)
        self.assertEqual(last_line(err), "tts: piper has no voice peter; its voices: lili")

    def test_a_file_that_is_not_utf8_and_one_with_only_code(self):
        code, _, err = self.run_job({}, self.text_file("Ďateľ".encode("cp1250"), "text_file.txt"), ffmpeg="no-ffmpeg")
        self.assertEqual((code, last_line(err)), (2, "tts: the text file is not UTF-8; save it as UTF-8"))
        code, _, err = self.run_job({}, self.text_file(NL.join(["```", "x = 1", "```"])), ffmpeg="no-ffmpeg")
        self.assertEqual((code, last_line(err)), (2, "tts: there is nothing to speak: the text is empty without its Markdown marks"))

    def test_over_the_limit(self):
        code, _, err = self.run_job({}, self.text_file("a" * 50_001, "text_file.txt"), ffmpeg="no-ffmpeg")
        self.assertEqual(code, 2)
        self.assertIn("split the text into several jobs", last_line(err))

    def test_a_missing_model_is_exit_3_and_a_broken_one_exit_1(self):
        code, _, err = self.run_job({"text": "Ahoj.", "model": "omnivoice"}, behavior={"mode": "unavailable"}, ffmpeg="no-ffmpeg")
        self.assertEqual((code, last_line(err)), (3, "tts: model.safetensors is missing in env/models/omnivoice: run fornax types setup tts"))
        code, _, err = self.run_job({"text": "Ahoj.", "model": "omnivoice"}, behavior={"mode": "load-error"}, ffmpeg="no-ffmpeg")
        self.assertEqual(code, 1)
        self.assertEqual(last_line(err), "tts: the omnivoice model did not load (RuntimeError: the weights are broken)")

    def test_a_model_that_runs_out_of_memory_while_loading_is_exit_1(self):
        code, _, err = self.run_job({"text": "Ahoj.", "model": "omnivoice"}, behavior={"mode": "load-oom"}, ffmpeg="no-ffmpeg")
        self.assertEqual(code, 1)
        self.assertIn("card ran out of memory", last_line(err))

    def test_a_missing_text_file_is_exit_1(self):
        code, _, err = self.run_job({}, self.root / "in" / "gone.txt", ffmpeg="no-ffmpeg")
        self.assertEqual(code, 1)
        self.assertTrue(last_line(err).startswith("tts: the job's files cannot be read ("), err)

    def test_params_that_are_not_an_object_are_exit_2(self):
        code, _, err = self.run_job({}, raw_params="[1, 2]", ffmpeg="no-ffmpeg")
        self.assertEqual(code, 2)
        self.assertTrue(last_line(err).startswith("tts: params.json does not hold valid parameters ("), err)
        code, _, err = self.run_job({}, raw_params="{text", ffmpeg="no-ffmpeg")
        self.assertEqual(code, 2)
        self.assertTrue(last_line(err).startswith("tts: params.json does not hold valid parameters ("), err)
        code, _, err = self.run_job({}, raw_params="[" * 100_000, ffmpeg="no-ffmpeg")  # nested too deep for json
        self.assertEqual(code, 2)
        self.assertTrue(last_line(err).startswith("tts: params.json does not hold valid parameters ("), err)

    def test_a_speed_that_is_not_a_number_is_exit_2(self):
        code, _, err = self.run_job({"text": "Ahoj.", "speed": "fast"}, ffmpeg="no-ffmpeg")
        self.assertEqual(code, 2)
        self.assertEqual(last_line(err), "tts: speed must be a number, not 'fast'")

    def test_a_bug_in_preparing_the_text_is_exit_1_not_invalid_params(self):
        code, _, err = self.run_job({"text": "Ahoj."}, behavior={"prepare_bug": True}, ffmpeg="no-ffmpeg")
        self.assertEqual(code, 1)
        self.assertEqual(last_line(err), "tts: the text could not be prepared (TypeError: unsupported operand type(s) for +: 'int' and 'str')")

    def test_a_broken_environment_is_exit_3(self):
        code, _, err = self.run_job({"text": "Ahoj."}, behavior={"mode": "import-error"}, ffmpeg="no-ffmpeg")
        self.assertEqual(code, 3)
        self.assertEqual(last_line(err), "tts: the pack's Python environment is broken (ImportError: No module named 'torch'): run fornax types setup tts")

    def test_ffmpeg_that_does_not_run_is_exit_3(self):
        code, _, err = self.run_job({"text": "Ahoj."}, ffmpeg=str(self.root / "no-ffmpeg"))
        self.assertEqual(code, 3)
        self.assertIn("check tools.ffmpeg in worker.yaml", last_line(err))
        self.assertEqual(self.outputs(), [])


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg and ffprobe are not on PATH")
class SpeakTest(RunCase):
    def duration(self, path):
        r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, check=True)
        return float(r.stdout)

    def test_a_text_parameter_becomes_speech_mp3(self):
        code, out, err = self.run_job({"text": "Prepis je hotový. Výsledok nájdeš v schránke."})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.outputs(), ["outputs.json", "speech.mp3"])
        self.assertEqual(err.splitlines()[0], "tts: piper, voice lili, mp3, speed 1.0: 45 characters in 1 paragraph, 1 chunk")
        listed = json.loads((self.out / "outputs.json").read_text(encoding="utf-8"))
        self.assertEqual(list(listed), ["speech.mp3"])
        self.assertEqual(sorted(listed["speech.mp3"]["meta"]), sorted(["model", "voice", "format", "speed", "duration_s", "sample_rate", "characters", "paragraphs", "chunks", "seconds", "model_repo", "revision"]))
        meta = listed["speech.mp3"]["meta"]
        self.assertEqual({k: meta[k] for k in ("model", "voice", "format", "speed", "sample_rate", "characters", "paragraphs", "chunks")},
                         {"model": "piper", "voice": "lili", "format": "mp3", "speed": 1, "sample_rate": 22050, "characters": 45, "paragraphs": 1, "chunks": 1})
        self.assertEqual(meta["model_repo"], "fake/piper")
        self.assertAlmostEqual(meta["duration_s"], 45 * SECONDS_PER_CHAR, delta=0.01)
        progress = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        self.assertEqual(progress[-1]["progress"], 1.0)
        self.assertIn("paragraph 1/1", [p["message"] for p in progress])

    def test_a_markdown_file_is_spoken_chunk_by_chunk_with_pauses(self):
        md = NL.join(["# Ranný prehľad", "", "Prvá veta. Druhá veta.", "", "- jedna", "- dve"])
        code, out, err = self.run_job({"model": "omnivoice", "voice": "peter", "format": "wav", "speed": 1.25}, self.text_file(md))
        self.assertEqual(code, 0, err)
        spoken = calls(self.root)
        self.assertEqual([c["text"] for c in spoken], ["Ranný prehľad", "Prvá veta. Druhá veta.", "jedna", "dve"])
        self.assertEqual({(c["voice"], c["speed"]) for c in spoken}, {("peter", 1.25)})
        chars = sum(len(c["text"]) for c in spoken)
        expected = chars * SECONDS_PER_CHAR + 3 * 0.7
        self.assertAlmostEqual(self.duration(self.out / "speech.wav"), expected, delta=0.02)
        listed = json.loads((self.out / "outputs.json").read_text(encoding="utf-8"))
        self.assertEqual(list(listed), ["speech.wav"])
        meta = listed["speech.wav"]["meta"]
        self.assertEqual((meta["paragraphs"], meta["chunks"], meta["sample_rate"]), (4, 4, 24000))
        self.assertNotIn("segments", meta)
        self.assertEqual(len(loads(self.root)), 1)
        self.assertEqual(err.splitlines()[0], f"tts: omnivoice, voice peter, wav, speed 1.25: {chars} characters in 4 paragraphs, 4 chunks")
        messages = [json.loads(line)["message"] for line in out.splitlines() if line.startswith("{")]
        self.assertIn("chunk 4/4", messages)

    def test_piper_gets_whole_paragraphs(self):
        sentence = "Toto je jedna dlhšia veta s niekoľkými slovami navyše."
        code, _, err = self.run_job({"format": "opus"}, self.text_file(" ".join([sentence] * 10), "text_file.txt"))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls(self.root)), 1)
        self.assertEqual(self.outputs(), ["outputs.json", "speech.opus"])

    def test_a_failed_outputs_json_write_leaves_no_output(self):
        code, _, err = self.run_job({"text": "Ahoj."}, behavior={"block_outputs": str(self.out / "outputs.json")})
        self.assertEqual(code, 1)
        self.assertTrue(last_line(err).startswith("tts: outputs.json could not be written ("), err)
        self.assertEqual([p.name for p in self.out.iterdir() if p.name.startswith("speech")], [])

    def test_an_ffmpeg_that_cannot_write_is_exit_1_and_leaves_no_output(self):
        code, _, err = self.run_job({"text": "Ahoj."}, out=self.root / "missing" / "out")
        self.assertEqual(code, 1)
        self.assertTrue(last_line(err).startswith("tts: ffmpeg "), err)
        self.assertEqual([p for p in self.root.rglob("speech*")], [])

    def test_a_failure_while_speaking_leaves_no_output(self):
        sentence = "Toto je jedna dlhšia veta s niekoľkými slovami navyše."
        text = NL.join([sentence, "", sentence, "", sentence])
        code, _, err = self.run_job({"model": "omnivoice"}, self.text_file(text, "text_file.txt"), behavior={"fail_at": 3})
        self.assertEqual(code, 1)
        self.assertTrue(last_line(err).startswith("tts: the card ran out of memory (OutOfMemoryError: CUDA out of memory."), err)
        self.assertEqual(self.outputs(), [])


# Made-up lines of a dialogue; each is one chunk.
LINES = ["Dobrý deň, tu je Klára.", "Ahoj, tu Peter, počujeme sa?", "Výborne, tak začnime."]


def dialogue(**last):
    return [{"text": LINES[0], "voice": "klara"}, {"text": LINES[1], "voice": "peter"}, {"text": LINES[2], "voice": "klara", **last}]


class SegmentRejectTest(RunCase):
    def test_a_segment_with_nothing_to_speak_is_exit_2_and_named(self):
        segments = [{"text": "Ahoj."}, {"text": chr(0x200B) * 3}]
        code, _, err = self.run_job({"segments": segments}, ffmpeg="no-ffmpeg")
        self.assertEqual((code, last_line(err)), (2, "tts: segment 2: there is nothing to speak: the text is empty"))

    def test_a_missing_voice_clip_fails_before_anything_is_spoken(self):
        code, _, err = self.run_job({"model": "omnivoice", "segments": dialogue()}, behavior={"missing_voice": "peter"}, ffmpeg="no-ffmpeg")
        self.assertEqual((code, last_line(err)), (3, "tts: the voice peter has no peter.wav in voices: run fornax types setup tts"))
        self.assertEqual(calls(self.root), [])
        self.assertEqual(self.outputs(), [])


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg and ffprobe are not on PATH")
class SegmentsTest(RunCase):
    duration = SpeakTest.duration

    def segments_job(self, segment_files=False, behavior=None, **params):
        return self.run_job({"model": "omnivoice", "format": "wav", "segments": dialogue(pause_ms=1000), "segment_files": segment_files, **params}, behavior=behavior)

    def listed(self):
        return json.loads((self.out / "outputs.json").read_text(encoding="utf-8"))

    def test_a_dialogue_is_one_speech_from_one_model(self):
        code, out, err = self.segments_job()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.outputs(), ["outputs.json", "speech.wav"])
        self.assertEqual(len(loads(self.root)), 1)
        self.assertEqual([c["voice"] for c in calls(self.root)], ["klara", "peter", "klara"])
        self.assertEqual([c["text"] for c in calls(self.root)], LINES)
        self.assertEqual(sorted(p["voice"] for p in prepared(self.root)), ["klara", "peter"])
        chars = sum(len(t) for t in LINES)
        self.assertAlmostEqual(self.duration(self.out / "speech.wav"), chars * SECONDS_PER_CHAR + 0.5 + 1.0, delta=1 / 24000 + 1e-6)
        listed = self.listed()
        self.assertEqual(list(listed), ["speech.wav"])
        meta = listed["speech.wav"]["meta"]
        self.assertEqual({k: meta[k] for k in ("model", "voice", "voices", "segments", "characters", "paragraphs", "chunks", "sample_rate")},
                         {"model": "omnivoice", "voice": "klara", "voices": "klara, peter", "segments": 3, "characters": chars, "paragraphs": 3, "chunks": 3, "sample_rate": 24000})
        self.assertEqual(err.splitlines()[0], f"tts: omnivoice, 3 segments in 2 voices, wav, speed 1.0: {chars} characters")
        messages = [json.loads(line)["message"] for line in out.splitlines() if line.startswith("{")]
        self.assertEqual(messages[-4:], ["segment 1/3", "segment 2/3", "segment 3/3", "done"])
        fractions = [json.loads(line)["progress"] for line in out.splitlines() if line.startswith("{")]
        self.assertEqual(fractions[-4:], [round(0.98 / 3, 4), round(0.98 * 2 / 3, 4), 0.98, 1.0])

    def test_segment_files_hold_each_segment_without_the_pause_before_it(self):
        code, _, err = self.segments_job(segment_files=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.outputs(), ["outputs.json", "segments", "speech.wav"])
        self.assertEqual(sorted(p.name for p in (self.out / "segments").iterdir()), ["01.wav", "02.wav", "03.wav"])
        listed = self.listed()
        self.assertEqual(list(listed), ["speech.wav", "segments/01.wav", "segments/02.wav", "segments/03.wav"])
        for i, (text, voice) in enumerate(zip(LINES, ["klara", "peter", "klara"]), 1):
            name = f"segments/{i:02d}.wav"
            self.assertAlmostEqual(self.duration(self.out / name), len(text) * SECONDS_PER_CHAR, delta=1 / 24000 + 1e-6)
            self.assertEqual(listed[name]["meta"], {"segment": i, "voice": voice, "duration_s": round(len(text) * SECONDS_PER_CHAR, 2), "characters": len(text)})
        self.assertEqual(listed["speech.wav"]["meta"]["segments"], 3)

    def test_a_segment_of_several_chunks_has_the_pause_between_them_in_its_file(self):
        first = "Toto je prvá dlhá veta o počasí " + "a o ďalších veciach " * 12 + "na konci dňa."
        second = "Druhá veta je tiež dlhá " + "a hovorí o meste " * 14 + "pri rieke."
        segments = [{"text": LINES[0], "voice": "klara"}, {"text": f"{first} {second}", "voice": "peter"}]
        code, _, err = self.run_job({"model": "omnivoice", "format": "wav", "segments": segments, "segment_files": True})
        self.assertEqual(code, 0, err)
        spoken = [c["text"] for c in calls(self.root) if c["voice"] == "peter"]
        self.assertEqual(spoken, [first, second])
        self.assertAlmostEqual(self.duration(self.out / "segments" / "02.wav"),
                               (len(first) + len(second)) * SECONDS_PER_CHAR + 0.3, delta=1 / 24000 + 1e-6)

    def test_a_segments_folder_that_cannot_be_made_is_exit_1_and_leaves_no_speech(self):
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "segments").write_text("in the way", encoding="utf-8")
        code, _, err = self.segments_job(segment_files=True)
        self.assertEqual(code, 1, err)
        self.assertTrue(last_line(err).startswith("tts: the folder of segments/01.wav cannot be made ("), err)
        self.assertEqual(self.outputs(), ["segments"])  # only the file that was in the way

    def test_piper_speaks_segments_in_its_one_voice(self):
        code, _, err = self.run_job({"segments": [{"text": LINES[0]}, {"text": LINES[1], "pause_ms": 0}]})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.outputs(), ["outputs.json", "speech.mp3"])
        self.assertEqual([c["voice"] for c in calls(self.root)], ["lili", "lili"])
        meta = self.listed()["speech.mp3"]["meta"]
        self.assertEqual((meta["voice"], meta["voices"], meta["segments"]), ("lili", "lili", 2))
        self.assertRegex(err.splitlines()[0], r"^tts: piper, 2 segments in 1 voice, mp3, speed 1\.0: \d+ characters$")

    def test_a_failure_in_the_second_segment_leaves_nothing(self):
        for segment_files in (True, False):
            with self.subTest(segment_files=segment_files):
                code, _, err = self.segments_job(segment_files=segment_files, behavior={"fail_at": 2})
                self.assertEqual(code, 1)
                self.assertTrue(last_line(err).startswith("tts: the card ran out of memory (OutOfMemoryError: CUDA out of memory."), err)
                self.assertEqual(self.outputs(), [])

    def test_a_segment_encoder_that_does_not_start_is_exit_1_and_leaves_nothing(self):
        code, _, err = self.segments_job(segment_files=True, behavior={"segment_encoder_tool_error": 2})
        self.assertEqual(code, 1, err)
        self.assertIn("does not run (Too many open files)", last_line(err))
        self.assertEqual(self.outputs(), [])  # neither speech.* (nor its .part) nor segments/

    def test_a_failed_outputs_json_write_leaves_no_segment_files(self):
        code, _, err = self.segments_job(segment_files=True, behavior={"block_outputs": str(self.out / "outputs.json")})
        self.assertEqual(code, 1)
        self.assertTrue(last_line(err).startswith("tts: outputs.json could not be written ("), err)
        self.assertEqual(self.outputs(), ["outputs.json"])  # the folder that blocked it


if __name__ == "__main__":
    unittest.main()
