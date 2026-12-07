import contextlib
import random
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import common  # noqa: E402
import ocr  # noqa: E402
import parse_lib as lib  # noqa: E402


class FakeTensor:
    """A row of numbers standing in for a tensor: a step's probabilities (softmax is the identity in the fake)."""

    def __init__(self, values):
        self.values = list(values)

    def float(self):
        return self

    def max(self, dim):
        return types.SimpleNamespace(values=FakeTensor([max(self.values)]))

    def tolist(self):
        return list(self.values)


def fake_torch(log, cuda=True):
    return types.SimpleNamespace(
        bfloat16="bfloat16",
        inference_mode=contextlib.nullcontext,
        softmax=lambda t, dim: t,
        cat=lambda ts: FakeTensor([v for t in ts for v in t.values]),
        cuda=types.SimpleNamespace(is_available=lambda: cuda, max_memory_allocated=lambda: 2400 * 2**20),
    )


# The scored read of the fake model: the new tokens (bytes, decoded as UTF-8) and each step's probabilities.
SCORED_TOKENS = [b"500 g ", b"\xe2", b"\x84", b"\xae", b"\n"]
SCORED_STEPS = [[0.99, 0.01], [0.95, 0.05], [0.4, 0.3], [0.9, 0.1], [0.97, 0.03]]


def fake_transformers(log):
    class Inputs(dict):
        def to(self, device):
            log.append(("inputs to", device))
            return self

    class Ids:
        def __getitem__(self, key):
            log.append(("slice", key[1].start))
            return "NEW IDS"

    class ScoredIds:
        def __getitem__(self, key):
            log.append(("slice", key[1].start))
            return types.SimpleNamespace(tolist=lambda: list(SCORED_TOKENS))

    class Tokenizer:
        def convert_ids_to_tokens(self, ids):
            return [f"<0x{t[0]:02X}>" if byte_token(t) else t.decode() for t in ids]

        def decode(self, ids, skip_special_tokens):
            assert skip_special_tokens
            return b"".join(ids).decode("utf-8", errors="replace")

    class Processor:
        tokenizer = Tokenizer()

        def apply_chat_template(self, messages, **kwargs):
            content = messages[0]["content"]
            log.append(("template", content[0]["image"], content[1]["text"], kwargs))
            return Inputs(input_ids=types.SimpleNamespace(shape=(1, 7)))

        def batch_decode(self, ids, skip_special_tokens):
            log.append(("decode", ids, skip_special_tokens))
            return ["  Text strany.\n"]

    class Model:
        def to(self, device):
            log.append(("model to", device))
            return self

        def eval(self):
            return self

        def generate(self, **kwargs):
            log.append(("generate", {k: v for k, v in kwargs.items() if k != "input_ids"}))
            if "logits_processor" not in kwargs:
                return Ids()
            for step in SCORED_STEPS:
                for processor in kwargs["logits_processor"]:
                    processor("INPUT IDS", FakeTensor(step))
            return ScoredIds()

    class PaddleOCRVLForConditionalGeneration:
        @staticmethod
        def from_pretrained(path, dtype):
            log.append(("from_pretrained", path, dtype))
            return Model()

    class AutoProcessor:
        @staticmethod
        def from_pretrained(path):
            log.append(("processor", path))
            return Processor()

    return types.SimpleNamespace(PaddleOCRVLForConditionalGeneration=PaddleOCRVLForConditionalGeneration, AutoProcessor=AutoProcessor,
                                 LogitsProcessorList=list)


class GenerateTest(unittest.TestCase):
    def test_the_cache_is_always_on(self):
        self.assertEqual(ocr.generate_kwargs(4096), {"max_new_tokens": 4096, "do_sample": False, "use_cache": True})
        self.assertEqual(ocr.generate_kwargs(33, 1.05), {"max_new_tokens": 33, "do_sample": False, "use_cache": True, "repetition_penalty": 1.05})


def byte_token(token):
    """A byte-fallback token of the fake decoder: one byte of a character outside ASCII."""
    return len(token) == 1 and token[0] >= 0x80


class TokenEndsTest(unittest.TestCase):
    """token_ends with a decoder of UTF-8 bytes, as PaddleOCR-VL's byte fallback decodes: an unfinished character
    decodes to U+FFFD."""

    def setUp(self):
        self.decoded = []

        def decode(ids):
            self.decoded.append(len(ids))
            return b"".join(ids).decode("utf-8", errors="replace")

        self.decode = decode

    def test_ends_of_whole_characters_are_the_prefix_lengths(self):
        ids = [b"Tuk", b" 3", b",5", b"\n", b"so", "ľ".encode()]
        ends, probs = ocr.token_ends(self.decode, ids, [0.9, 0.8, 0.7, 0.99, 0.6, 0.5], byte_token)
        self.assertEqual(ends, [3, 5, 7, 8, 10, 11])
        self.assertEqual(probs, [0.9, 0.8, 0.7, 0.99, 0.6, 0.5])

    def test_the_bytes_of_one_character_end_together_with_their_lowest_probability(self):
        ids = [b"500 g ", b"\xe2", b"\x84", b"\xae", b" net"]  # ℮ in three byte tokens
        ends, probs = ocr.token_ends(self.decode, ids, [0.99, 0.95, 0.4, 0.9, 0.98], byte_token)
        self.assertEqual(ends, [6, 6, 6, 7, 11])
        self.assertEqual(probs, [0.99, 0.95, 0.4, 0.4, 0.98])

    def test_a_four_byte_character_does_not_spill_onto_the_next_word(self):
        ids = [b"ok ", b"\xf0", b"\x9f", b"\x98", b"\x80", b" koniec"]  # an emoji in four byte tokens
        probs = [0.99, 0.3, 0.99, 0.99, 0.99, 0.97]
        ends, folded = ocr.token_ends(self.decode, ids, probs, byte_token)
        text = self.decode(ids)
        words = lib.word_confidences(text, ends, folded)
        self.assertEqual([(text[s:e], c) for s, e, c in words], [("ok", 0.99), ("\U0001F600", 0.3), ("koniec", 0.97)])

    def test_a_read_cut_inside_a_character_ends_at_the_text_end(self):
        ids = [b"ok ", b"\xc5", b"\xc5"]  # first bytes of two characters, never finished
        ends, probs = ocr.token_ends(self.decode, ids, [0.99, 0.5, 0.7], byte_token)
        self.assertEqual(ends[-1], len(self.decode(ids)))
        self.assertEqual(probs[-1], 0.5)

    def test_a_real_replacement_character_is_a_character_of_its_own(self):
        ids = [b"a", "\ufffd".encode(), b" b"]  # U+FFFD read from the page, one token of the vocabulary
        ends, probs = ocr.token_ends(self.decode, ids, [0.9, 0.3, 0.8], byte_token)
        self.assertEqual((ends, probs), ([1, 2, 4], [0.9, 0.3, 0.8]))

    def test_a_long_read_is_decoded_line_by_line_not_prefix_by_prefix(self):
        ids = [b"slovo ", b"druhe ", b"tretie\n"] * 200  # 600 tokens on 200 lines
        ends, _ = ocr.token_ends(self.decode, ids, [0.9] * len(ids), byte_token)
        self.assertEqual(ends, [len(self.decode(ids[: i + 1])) for i in range(len(ids))])
        self.decoded.clear()
        ocr.token_ends(self.decode, ids, [0.9] * len(ids), byte_token)
        # Prefix by prefix decodes 600 * 601 / 2 = 180 300 tokens; line by line at most a line's 3 tokens per token.
        self.assertLess(sum(self.decoded), 60_000)

    def test_a_long_line_without_a_newline_is_decoded_in_linear_time(self):
        def cost(n):
            ids = [b"slovo ", "ľ".encode(), b"\xc5", b"\x95", b" 3,5 "] * (n // 5)
            self.decoded.clear()
            ocr.token_ends(self.decode, ids, [0.9] * len(ids), byte_token)
            return sum(self.decoded)

        small, large = cost(2048), cost(4096)
        # Prefix by prefix: 4096 * 4097 / 2 = 8.4 million tokens, four times the cost of half the line.
        self.assertLess(large, 4096 * 256)
        self.assertLess(large / small, 2.5)

    def test_the_bounded_decode_keeps_the_ends_of_a_whole_line_decode(self):
        rng = random.Random(7)
        for decode in (self.decode, hf_decode):
            for newlines in (False, True):
                ids = made_up_line(rng, 3000, newlines)
                probs = [rng.random() for _ in ids]
                self.assertEqual(ocr.token_ends(decode, ids, probs, byte_token), line_by_line_ends(decode, ids, probs, byte_token))

    def test_a_skipped_special_token_inside_a_character_is_no_place_to_restart(self):
        # U+2030 in three byte tokens with a special token (decoded as nothing) after its first byte, where the line
        # reaches RESTART_TOKENS: restarting there would decode the character's bytes apart.
        ids = [b"a"] * (ocr.RESTART_TOKENS - 1) + [b"\xe2", b"", b"\x80", b"\xb0", b" a"]
        probs = [0.9] * len(ids)
        for decode in (self.decode, hf_decode):
            ends, _ = ocr.token_ends(decode, ids, probs, byte_token)
            self.assertEqual(ends, line_by_line_ends(decode, ids, probs, byte_token)[0])
            self.assertEqual(ends[-1], len(decode(ids)))

    def test_a_byte_token_is_no_place_to_restart(self):
        # A whole character in byte tokens (é) where the line reaches RESTART_TOKENS, then a cut one: the tokenizer
        # decodes the run as a whole, so restarting after the first character's bytes would decode them apart.
        ids = [b"a"] * (ocr.RESTART_TOKENS - 1) + [b"\xc3", b"\xa9", b"\xc5", b"x"]
        probs = [0.9] * len(ids)
        ends, _ = ocr.token_ends(hf_decode, ids, probs, byte_token)
        self.assertEqual(ends, line_by_line_ends(hf_decode, ids, probs, byte_token)[0])
        self.assertEqual(ends[-1], len(hf_decode(ids)))


def hf_decode(ids):
    """Decodes as the tokenizers library's ByteFallback does (checked on PaddleOCR-VL's tokenizer): a run of byte tokens
    is one UTF-8 string, or one U+FFFD per byte when the run is not valid UTF-8 as a whole, so a character cut later in
    the run turns the whole characters before it into U+FFFD too. An empty token is a special token the decode skips
    before the run is made: it does not end the run."""
    out, run = [], b""
    for token in list(ids) + [None]:
        if token == b"":
            continue
        if token is not None and byte_token(token):
            run += token
            continue
        if run:
            try:
                out.append(run.decode("utf-8"))
            except UnicodeDecodeError:
                out.append(REPLACEMENT * len(run))
            run = b""
        if token is not None:
            out.append(token.decode("utf-8"))
    return "".join(out)


REPLACEMENT = chr(0xFFFD)
# Made-up pieces of a read: plain tokens, characters spread over byte tokens (U+212E, U+2030, U+0155, an emoji), a real
# U+FFFD (one token), a character the model left unfinished (its first byte only) and a skipped special token.
PIECES = ([b"slovo"], [b" "], [b""], [b",5"], ["ľ".encode()], [REPLACEMENT.encode()], [b"\xc5"],
          [bytes([b]) for b in "℮".encode()], [bytes([b]) for b in "‰".encode()], [bytes([b]) for b in "ŕ".encode()],
          [bytes([b]) for b in "\U0001F600".encode()])


def made_up_line(rng, n, newlines):
    ids = []
    while len(ids) < n:
        ids += rng.choice(PIECES + (([b"\n"],) if newlines else ()))
    return ids


def line_by_line_ends(decode, ids, probs, is_byte):
    """token_ends as 0.17.1 had it (restarted only after a newline): the reference of the bounded decode."""
    ends, folded = [], []
    line = base = good = 0
    pending, held = 1.0, False
    for i, prob in zip(range(len(ids)), probs):
        piece = decode(ids[line : i + 1])
        pending = min(pending, prob)
        held = piece.endswith(REPLACEMENT) and is_byte(ids[i])
        if not held:
            good = base + len(piece)
            if piece.endswith("\n"):
                line, base = i + 1, good
        ends.append(good)
        folded.append(pending)
        if not held:
            pending = 1.0
    if held:
        ends[-1] = len(decode(ids))
    return ends, folded


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.log = []
        # Small stand-ins for the pinned PaddleOCR-VL files, and the pins pointed at them.
        small = {}
        for rel, (url, _size, sha) in common.MODEL_FILES.items():
            if rel.startswith("paddleocr-vl/"):
                path = self.dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fake")
                small[rel] = (url, 4, sha)
        for name, value in (("MODELS_DIR", self.dir), ("MODEL_FILES", small)):
            patcher = mock.patch.object(common, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def modules(self, cuda=True):
        return mock.patch.dict(sys.modules, {"torch": fake_torch(self.log, cuda), "transformers": fake_transformers(self.log)})

    def test_the_model_loads_once_from_its_folder_in_bfloat16_on_the_card(self):
        with self.modules():
            engine = ocr.PaddleOcr()
        folder = str(self.dir / "paddleocr-vl")
        self.assertEqual(self.log, [("from_pretrained", folder, "bfloat16"), ("model to", "cuda"), ("processor", folder)])

    def test_a_page_is_read_greedily_with_the_cache(self):
        with self.modules():
            engine = ocr.PaddleOcr()
            self.log.clear()
            text = engine.read("PAGE IMAGE", 4096)
        self.assertEqual(text, "Text strany.")
        self.assertEqual(self.log[0], ("template", "PAGE IMAGE", "OCR:", {"tokenize": True, "add_generation_prompt": True, "return_dict": True, "return_tensors": "pt"}))
        self.assertEqual(self.log[1], ("inputs to", "cuda"))
        self.assertEqual(self.log[2], ("generate", {"max_new_tokens": 4096, "do_sample": False, "use_cache": True}))
        self.assertEqual(self.log[3], ("slice", 7))  # only the new tokens are decoded
        self.assertEqual(self.log[4], ("decode", "NEW IDS", True))

    def test_a_region_gets_its_limit_and_the_penalty(self):
        with self.modules():
            engine = ocr.PaddleOcr()
            self.log.clear()
            engine.read("CROP", 33, 1.05)
        self.assertEqual(self.log[2], ("generate", {"max_new_tokens": 33, "do_sample": False, "use_cache": True, "repetition_penalty": 1.05}))

    def test_a_scored_read_keeps_one_probability_per_step_not_the_logits(self):
        with self.modules():
            engine = ocr.PaddleOcr()
            self.log.clear()
            text, ends, probs = engine.read("PAGE IMAGE", 4096, scored=True)
        generate = self.log[2][1]
        self.assertEqual(sorted(generate), ["do_sample", "logits_processor", "max_new_tokens", "use_cache"])
        self.assertEqual((text, ends, probs), ("500 g \u212e\n", [6, 6, 6, 7, 8], [0.99, 0.95, 0.4, 0.4, 0.97]))

    def test_peak_vram(self):
        with self.modules():
            self.assertEqual(ocr.PaddleOcr().peak_vram_mib(), 2400)

    def test_missing_files_and_no_cuda_are_unavailable(self):
        with self.modules(cuda=False), self.assertRaisesRegex(common.Unavailable, r"^PyTorch sees no CUDA device: install or update the NVIDIA driver$"):
            ocr.PaddleOcr()
        (self.dir / "paddleocr-vl" / "model.safetensors").unlink()
        with self.modules(), self.assertRaisesRegex(common.Unavailable, r"paddleocr-vl/model\.safetensors is missing .*: run fornax types setup document-parse$"):
            ocr.PaddleOcr()
        self.assertNotIn("from_pretrained", [entry[0] for entry in self.log])


if __name__ == "__main__":
    unittest.main()
