import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import tts_lib as lib  # noqa: E402
from tts_lib import Rejected  # noqa: E402


def seg_params(segments, **extra):
    return {"segments": segments, **extra}


class SegmentResolveTest(unittest.TestCase):
    def test_segment_voices_and_pauses(self):
        r = lib.resolve(seg_params([{"text": " Ahoj. ", "voice": "peter", "pause_ms": 900}, {"text": "Svet."}],
                                   model="omnivoice"), None)
        self.assertEqual([s.voice for s in r.segments], ["peter", "klara"])
        self.assertEqual([s.pause_s for s in r.segments], [0, 0.5])
        self.assertEqual([s.text for s in r.segments], ["Ahoj.", "Svet."])
        self.assertEqual(r.voice, "klara")
        self.assertIsNone(r.text)
        self.assertFalse(r.segment_files)

    def test_job_voice_is_the_default_of_a_segment(self):
        r = lib.resolve(seg_params([{"text": "A."}, {"text": "B.", "voice": "klara"}], model="omnivoice", voice="peter"), None)
        self.assertEqual([s.voice for s in r.segments], ["peter", "klara"])

    def test_pause_ms(self):
        r = lib.resolve(seg_params([{"text": "A."}, {"text": "B.", "pause_ms": 1200}, {"text": "C.", "pause_ms": 0}],
                                   segment_files=True), None)
        self.assertEqual([s.pause_s for s in r.segments], [0, 1.2, 0])
        self.assertTrue(r.segment_files)

    def test_old_construction_works(self):
        r = lib.Request("piper", "lili", "mp3", 1.0, "A.", None)
        self.assertIsNone(r.segments)
        self.assertFalse(r.segment_files)

    def test_refusals(self):
        ok = [{"text": "A."}]
        for params, text_file, sentence in (
                (seg_params(ok, text="A."), None, r"^give the text, a text_file or segments, only one of them$"),
                (seg_params(ok), "/in/a.txt", r"^give the text, a text_file or segments, only one of them$"),
                ({"text": "A.", "segment_files": True}, None, r"^segment_files needs segments$"),
                (seg_params([]), None, r"^segments is empty: give at least one segment$"),
                (seg_params([{"text": "A."}] * 201), None, r"^segments has 201 items and one job takes at most 200$"),
                (seg_params([{"text": "A."}, {"text": "B.", "voice": "klara"}]), None,
                 r"^segment 2: piper has no voice klara; its voices: lili$"),
                (seg_params([{"text": ""}]), None, r"^segment 1: text is empty$"),
                (seg_params([{"text": "A."}, {"text": "   "}]), None, r"^segment 2: text is empty$"),
                (seg_params([{"text": "A.", "pause_ms": -1}]), None, r"^segment 1: pause_ms must be an integer from 0 to 10000$"),
                (seg_params([{"text": "A."}, {"text": "B.", "pause_ms": 10001}]), None,
                 r"^segment 2: pause_ms must be an integer from 0 to 10000$"),
                (seg_params([{"text": "A.", "pause_ms": 1.5}]), None, r"^segment 1: pause_ms must be an integer from 0 to 10000$"),
                (seg_params([{"text": "A."}, "B."]), None, r"^segment 2 must be an object with a text$"),
                (seg_params([{"text": 5}]), None, r"^segment 1: text must be a string$"),
                (seg_params([{"text": "x" * 2001}]), None, r"^segment 1 has 2001 characters and a segment takes at most 2000$"),
                (seg_params([{"text": "x" * 2000}] * 26), None,
                 r"^the segments have 52000 characters and one job speaks at most 50000: split the text into several jobs$"),
                (seg_params("A."), None, r"^segments must be a list, not 'A\.'$"),
                (seg_params(ok, segment_files="yes"), None, r"^segment_files must be true or false, not 'yes'$"),
                (seg_params([{"text": "A.", "voice": 5}]), None, r"^segment 1: voice must be a string$"),
                (seg_params([{"text": "A."}, {"text": "B.", "pause_ms": True}]), None,
                 r"^segment 2: pause_ms must be an integer from 0 to 10000$"),
                (seg_params([{"text": "A."}, {"voice": "lili"}]), None, r"^segment 2 must be an object with a text$"),
                (seg_params([{"text": "A.", "voice": "lili"}], model="omnivoice"), None,
                 r"^segment 1: omnivoice has no voice lili; its voices: klara, peter$"),
        ):
            with self.subTest(params=params), self.assertRaisesRegex(Rejected, sentence):
                lib.resolve(params, text_file)

    def test_limits_are_accepted(self):
        r = lib.resolve(seg_params([{"text": "x" * 2000}] * 25), None)
        self.assertEqual(len(r.segments), 25)
        self.assertEqual(len(lib.resolve(seg_params([{"text": "A."}] * 200), None).segments), 200)

    def test_text_job_messages_unchanged(self):
        with self.assertRaisesRegex(Rejected, r"^give the text parameter or a text_file, not both$"):
            lib.resolve({"text": "A."}, "/in/a.txt")


class SegmentOutputTest(unittest.TestCase):
    def test_segment_file_name(self):
        self.assertEqual(lib.segment_file_name(1, 8, "mp3"), "segments/01.mp3")
        self.assertEqual(lib.segment_file_name(200, 200, "opus"), "segments/200" + Path(lib.output_name("opus")).suffix)
        self.assertEqual(lib.segment_file_name(7, 100, "wav"), "segments/007.wav")

    def test_segment_meta(self):
        self.assertEqual(lib.segment_meta(2, "peter", 1.234, 40),
                         {"segment": 2, "voice": "peter", "duration_s": 1.23, "characters": 40})

    def test_segments_meta(self):
        r = lib.resolve(seg_params([{"text": "A.", "voice": "peter"}, {"text": "B."}, {"text": "C.", "voice": "peter"}],
                                   model="omnivoice"), None)
        prepared = lib.Prepared([["A."], ["B."], ["C."]], 6)
        meta = lib.segments_meta(r, prepared, 24000, 3.0, 1.0, {})
        self.assertEqual(meta["segments"], 3)
        self.assertEqual(meta["voices"], "peter, klara")
        self.assertEqual(meta["voice"], "klara")
        self.assertEqual(meta["characters"], 6)

    def test_segments_meta_names_the_voices_spoken_not_an_unused_job_voice(self):
        r = lib.resolve(seg_params([{"text": "A.", "voice": "klara"}], model="omnivoice", voice="peter"), None)
        meta = lib.segments_meta(r, lib.Prepared([["A."]], 2), 24000, 1.0, 1.0, {})
        self.assertEqual((meta["voice"], meta["voices"]), ("peter", "klara"))


if __name__ == "__main__":
    unittest.main()
