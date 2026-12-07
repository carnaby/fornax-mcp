"""PaddleOCR-VL 1.6 through transformers (spec 11 § 4.3, § 4.4); the only module that imports torch and transformers,
and only when an engine is made."""
import re

import common

PROMPT = "OCR:"
REPLACEMENT = chr(0xFFFD)  # what an unfinished UTF-8 character decodes to
NEWLINE = chr(10)
BYTE_TOKEN = re.compile(r"<0x[0-9A-F]{2}>")  # a byte-fallback token of the vocabulary, as convert_ids_to_tokens names it
RESTART_TOKENS = 128  # token_ends: a line longer than this is decoded in parts of about this many tokens


def generate_kwargs(max_new_tokens, penalty=1.0):
    """Greedy decoding with the cache on. use_cache=True is required: the model's config turns the cache off, and
    without it a page takes 56 s instead of 8.5 s with the same output (spec § 9)."""
    kwargs = {"max_new_tokens": max_new_tokens, "do_sample": False, "use_cache": True}
    if penalty != 1.0:
        kwargs["repetition_penalty"] = penalty
    return kwargs


def token_ends(decode, ids, probs, is_byte):
    """(ends, probs) of the generated tokens `ids` (spec 16 § 5.1): ends[i] is the length of the decoded text of tokens
    0..i. A character the byte fallback spreads over several tokens (U+2030, U+0155, an emoji) decodes as U+FFFD until its
    last byte: after a byte token (`is_byte`) the end stays where the last whole character ended, and the probabilities
    of its tokens go, at their lowest, to the token that completes it. A U+FFFD the model reads as one token is a
    character of its own. The text is decoded line by line from the last token that ended a line, not
    prefix by prefix (quadratic: ~3 s of CPU for 4096 tokens); PaddleOCR-VL's tokenizer decodes the same text that way.
    A long line restarts too, after RESTART_TOKENS tokens, at the next token that is not a byte and has text of its
    own: the tokenizer decodes a run of byte tokens as a whole (one U+FFFD per byte when any of it is cut) and skips a
    special token before it makes the runs, so only such a token ends a run for certain, and the ends stay those of the
    whole line's decode (linear, unless a line is one long run of byte tokens: 0.1 s of CPU for a 4096-token line)."""
    ends, folded = [], []
    line = base = good = 0  # first token of the line, the text's length before it, the end of the last whole character
    pending, held = 1.0, False
    for i, prob in zip(range(len(ids)), probs):
        piece = decode(ids[line : i + 1])
        pending = min(pending, prob)
        held = piece.endswith(REPLACEMENT) and is_byte(ids[i])
        if not held:
            good = base + len(piece)
            if piece.endswith(NEWLINE) or (i + 1 - line >= RESTART_TOKENS and not is_byte(ids[i]) and decode(ids[i : i + 1])):
                line, base = i + 1, good
        ends.append(good)
        folded.append(pending)
        if not held:
            pending = 1.0
    if held:  # the read stopped inside a character: its bytes end with the text
        ends[-1] = len(decode(ids))
    return ends, folded


class TopProbability:
    """A logits processor that keeps each step's highest softmax probability (one number per step, on the card) instead
    of the step's logits (~1.7 GB for 4096 tokens). The scored read is greedy and has no other processor (no repetition
    penalty; the model's generation_config adds none), so the highest probability is that of the chosen token, from the
    raw logits."""

    def __init__(self, torch):
        self.torch = torch
        self.steps = []

    def __call__(self, input_ids, scores):
        self.steps.append(self.torch.softmax(scores.float(), dim=-1).max(dim=-1).values)
        return scores

    def probabilities(self):
        return self.torch.cat(self.steps).tolist() if self.steps else []


class PaddleOcr:
    """The model in bfloat16 on the card, loaded once per job from env/models/paddleocr-vl (no network)."""

    def __init__(self):
        problems = common.model_problems("paddleocr-vl/")
        if problems:
            raise common.Unavailable("; ".join(problems) + ": run fornax types setup document-parse")
        import torch

        if not torch.cuda.is_available():
            raise common.Unavailable("PyTorch sees no CUDA device: install or update the NVIDIA driver")
        from transformers import AutoProcessor, LogitsProcessorList, PaddleOCRVLForConditionalGeneration

        folder = str(common.MODELS_DIR / "paddleocr-vl")
        self.torch = torch
        self.processors = LogitsProcessorList
        self.model = PaddleOCRVLForConditionalGeneration.from_pretrained(folder, dtype=torch.bfloat16).to("cuda").eval()
        self.processor = AutoProcessor.from_pretrained(folder)

    def read(self, image, max_new_tokens, penalty=1.0, scored=False):
        """The text of a page or a crop (a PIL image), stripped. With `scored` (spec 16 § 5.1): (text, token_ends,
        token_probs) instead, the text not stripped so that the offsets fit it: token_ends and token_probs as
        token_ends gives them."""
        messages = [{"role": "user", "content": [{"type": "image", "image": image}, {"type": "text", "text": PROMPT}]}]
        inputs = self.processor.apply_chat_template(messages, tokenize=True, add_generation_prompt=True, return_dict=True,
                                                    return_tensors="pt").to("cuda")
        start = inputs["input_ids"].shape[1]
        with self.torch.inference_mode():
            if not scored:
                ids = self.model.generate(**inputs, **generate_kwargs(max_new_tokens, penalty))
                return self.processor.batch_decode(ids[:, start:], skip_special_tokens=True)[0].strip()
            top = TopProbability(self.torch)
            ids = self.model.generate(**inputs, **generate_kwargs(max_new_tokens, penalty), logits_processor=self.processors([top]))
            new = ids[0, start:].tolist()
            probs = top.probabilities()

        tokenizer = self.processor.tokenizer

        def decode(part):
            return tokenizer.decode(part, skip_special_tokens=True)

        byte_ids = {i for i, name in zip(new, tokenizer.convert_ids_to_tokens(new)) if BYTE_TOKEN.fullmatch(name)}
        ends, probs = token_ends(decode, new, probs, byte_ids.__contains__)
        return decode(new), ends, probs

    def peak_vram_mib(self):
        return round(self.torch.cuda.max_memory_allocated() / 2**20)
