"""Pure functions of the tts pack (spec 10): the request a job makes, the text it speaks and in which pieces, the
pauses, ffmpeg's arguments and the output's meta. No processes and no model libraries: the tests run it with the
standard library only."""
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

LIMIT_CHARS = 50_000
CHUNK_CHARS = 400
PAUSE_CHUNK_S = 0.3
PAUSE_PARAGRAPH_S = 0.7
# The voices of each model; the first is the model's default. type.yaml's voice enum is lili followed by the
# OmniVoice voices of voices.json (tests/test_voices.py keeps them equal).
VOICES = {"piper": ("lili",), "omnivoice": ("klara", "peter")}
# The output file and ffmpeg's output arguments of each format.
FORMATS = {
    "mp3": ("speech.mp3", ("-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3")),
    "opus": ("speech.opus", ("-c:a", "libopus", "-b:a", "48k", "-f", "ogg")),
    "wav": ("speech.wav", ("-c:a", "pcm_s16le", "-f", "wav")),
}
SEGMENT_PAUSE_S = 0.5
MAX_SEGMENTS = 200
SEGMENT_CHARS = 2000
MAX_PAUSE_MS = 10_000
UTF8_BOM = bytes([0xEF, 0xBB, 0xBF])
UTF16_BOMS = (bytes([0xFF, 0xFE]), bytes([0xFE, 0xFF]))


class Rejected(Exception):
    """The job cannot be spoken as asked (exit 2); the message says why in one sentence."""


@dataclass(frozen=True)
class Request:
    model: str
    voice: str
    format: str
    speed: float
    text: str | None
    text_file: str | None
    segments: "tuple[Segment, ...] | None" = None
    segment_files: bool = False


@dataclass(frozen=True)
class Segment:
    text: str  # stripped, not empty
    voice: str  # already resolved: its own, else the job's, else the model's default
    pause_s: float  # the silence before it; 0 for the first segment


@dataclass(frozen=True)
class Prepared:
    paragraphs: list  # each paragraph is a list of chunks (str)
    characters: int

    @property
    def chunks(self):
        return sum(len(p) for p in self.paragraphs)


def resolve(params, text_file):
    """The checked request. `params` is params.json (defaults filled in by the worker, but not relied on);
    `text_file` is the input's path, or None or "" when it was not given. A value of the wrong kind is rejected here,
    so that whatever else fails later is a fault of the pack, not of the request."""
    for key in ("text", "model", "voice", "format"):
        value = params.get(key)
        if value is not None and not isinstance(value, str):
            raise Rejected(f"{key} must be a string, not {value!r}")
    text = params.get("text")
    if text == "":
        text = None
    text_file = text_file or None
    segments = params.get("segments")
    segment_files = params.get("segment_files", False)
    if segments is not None:
        if text is not None or text_file:
            raise Rejected("give the text, a text_file or segments, only one of them")
    elif segment_files:
        raise Rejected("segment_files needs segments")
    elif text is not None and text_file:
        raise Rejected("give the text parameter or a text_file, not both")
    elif text is None and not text_file:
        raise Rejected("give the text to speak: the text parameter (one line) or a text_file (.txt or .md); neither was given")
    if segments is not None and not isinstance(segment_files, bool):
        raise Rejected(f"segment_files must be true or false, not {segment_files!r}")
    model = params.get("model", "piper")
    if model not in VOICES:
        raise Rejected(f"unknown model {model}: use {' or '.join(VOICES)}")
    voices = VOICES[model]
    voice = params.get("voice") or voices[0]
    if voice not in voices:
        raise Rejected(f"{model} has no voice {voice}; its voices: {', '.join(voices)}")
    fmt = params.get("format", "mp3")
    if fmt not in FORMATS:
        raise Rejected(f"unknown format {fmt}: use {', '.join(FORMATS)}")
    speed = params.get("speed", 1)
    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
        raise Rejected(f"speed must be a number, not {speed!r}")
    try:
        speed = float(speed)
    except OverflowError:  # an integer too large for a float
        raise Rejected("speed is outside 0.5 to 2") from None
    if not 0.5 <= speed <= 2:
        raise Rejected(f"speed {speed} is outside 0.5 to 2")
    if segments is not None:
        segments = resolve_segments(segments, model, voice)
    return Request(model, voice, fmt, speed, text, text_file, segments, bool(segment_files))


def resolve_segments(items, model, default_voice):
    """The checked segments (Rejected with the segment's 1-based number in the message); `default_voice` is the job's
    voice or the model's default."""
    if not isinstance(items, list):
        raise Rejected(f"segments must be a list, not {items!r}")
    if not items:
        raise Rejected("segments is empty: give at least one segment")
    if len(items) > MAX_SEGMENTS:
        raise Rejected(f"segments has {len(items)} items and one job takes at most {MAX_SEGMENTS}")
    voices = VOICES[model]
    out, total = [], 0
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict) or "text" not in item:
            raise Rejected(f"segment {n} must be an object with a text")
        text = item["text"]
        if not isinstance(text, str):
            raise Rejected(f"segment {n}: text must be a string")
        text = text.strip()
        if not text:
            raise Rejected(f"segment {n}: text is empty")
        if len(text) > SEGMENT_CHARS:
            raise Rejected(f"segment {n} has {len(text)} characters and a segment takes at most {SEGMENT_CHARS}")
        total += len(text)
        voice = item.get("voice")
        if voice is None:
            voice = default_voice
        elif not isinstance(voice, str):
            raise Rejected(f"segment {n}: voice must be a string")
        if voice not in voices:
            raise Rejected(f"segment {n}: {model} has no voice {voice}; its voices: {', '.join(voices)}")
        pause_ms = item.get("pause_ms")
        if pause_ms is None:
            pause_s = SEGMENT_PAUSE_S
        elif isinstance(pause_ms, bool) or not isinstance(pause_ms, int) or not 0 <= pause_ms <= MAX_PAUSE_MS:
            raise Rejected(f"segment {n}: pause_ms must be an integer from 0 to {MAX_PAUSE_MS}")
        else:
            pause_s = pause_ms / 1000
        out.append(Segment(text, voice, 0 if n == 1 else pause_s))
    if total > LIMIT_CHARS:
        raise Rejected(f"the segments have {total} characters and one job speaks at most {LIMIT_CHARS}: split the text into several jobs")
    return tuple(out)


def decode_text(data):
    """A text file's bytes as text: UTF-8, with or without a BOM."""
    if data.startswith(UTF8_BOM):
        data = data[len(UTF8_BOM):]
    elif data.startswith(UTF16_BOMS):
        raise Rejected("the text file is UTF-16; save it as UTF-8")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Rejected("the text file is not UTF-8; save it as UTF-8") from None


CR, LF, TAB = chr(13), chr(10), chr(9)
CRLF = CR + LF


def normalize(text):
    """NFC (a letter and its combining mark become one), one kind of line end, and no control or format characters
    (categories Cc and Cf, such as NUL or a zero-width space) except newline and tab."""
    text = unicodedata.normalize("NFC", text).replace(CRLF, LF).replace(CR, LF)
    return "".join(c for c in text if c in (LF, TAB) or unicodedata.category(c) not in ("Cc", "Cf"))


FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
RULE = re.compile(r"^ {0,3}([-*_])( *\1){2,} *$")
TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
HEADING = re.compile(r"^ {0,3}#{1,6}(\s+|$)")
CLOSING_HASHES = re.compile(r"\s+#+\s*$")
QUOTE = re.compile(r"^\s*(>\s?)+")
BULLET = re.compile(r"^\s*[-*+]\s+")
ORDERED = re.compile(r"^\s*\d{1,9}[.)]\s+")
IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
STRONG = re.compile(r"\*\*|__")
TASK_BOX = re.compile(r"^\[[ xX]\]\s+")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
FRONT_MATTER = re.compile(r"\A---\n(?:.*?\n)??(?:---|\.\.\.)(?:\n|\Z)", re.DOTALL)
EMPHASIS = re.compile(r"(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w)")


def strip_markdown(text):
    """The text of a Markdown document as it is read aloud (spec 10 § 4.2): code blocks, rules and table separators
    go; headings, bullet items and table rows become paragraphs of their own (plan ruling); inline marks go, link
    texts stay. An ordered item keeps its number, so "5. mája" is read as written: the item is a paragraph of its own
    only when it starts a list (the line before is blank, a list item, or nothing), else it continues its paragraph.
    An indented line after a list item continues that item. YAML front matter, HTML comments and task boxes go."""
    text = HTML_COMMENT.sub("", FRONT_MATTER.sub("", text, count=1))
    lines, fence = [], None
    prev = None  # the previous source line outside code fences: None (the start), "blank", "item" or "other"
    for line in text.split("\n"):
        m = FENCE.match(line)
        if fence is not None:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
                prev = "other"
            continue
        if m:
            fence = m.group(1)
            prev = "other"
            continue
        if RULE.match(line) or ("-" in line and TABLE_SEPARATOR.match(line)):
            lines.append("")
            prev = "other"
            continue
        own = item = False
        stripped = line.strip()
        if prev == "item" and line[:1] in (" ", chr(9)) and stripped and not (
                BULLET.match(line) or ORDERED.match(line) or HEADING.match(line) or stripped.startswith("|")):
            # an indented line after a list item continues the item: it joins its paragraph, the next item starts its own
            line = EMPHASIS.sub("", STRONG.sub("", LINK.sub(r"\1", IMAGE.sub("", QUOTE.sub("", line))))).replace("`", "")
            closed = bool(lines) and lines[-1] == ""
            if closed:
                lines.pop()
            lines.append(line)
            if closed:
                lines.append("")
            continue
        if stripped.startswith("|"):
            line = ", ".join(c.strip() for c in stripped.strip("|").split("|") if c.strip())
            own = True
        if HEADING.match(line):
            line = CLOSING_HASHES.sub("", HEADING.sub("", line))
            own = True
        structural = own  # a heading or a table row: its own paragraph, and not a list item
        line = QUOTE.sub("", line)
        if BULLET.match(line):
            line = TASK_BOX.sub("", BULLET.sub("", line))
            own = item = True
        elif ORDERED.match(line):
            item = not structural
            own = own or prev in (None, "blank", "item")
        line = EMPHASIS.sub("", STRONG.sub("", LINK.sub(r"\1", IMAGE.sub("", line)))).replace("`", "")
        lines.extend(["", line, ""] if own else [line])
        prev = "blank" if not stripped else "item" if item else "other"
    return "\n".join(lines)


BLANK = re.compile(r"\n\s*\n")
SPACES = re.compile(r"\s+")


def paragraphs(text):
    """Blocks between blank lines, each on one line with single spaces; empty ones dropped."""
    out = []
    for block in BLANK.split(text):
        p = SPACES.sub(" ", block).strip()
        if p:
            out.append(p)
    return out


SENTENCE_END = re.compile(r"([.!?…]+[\"'“”’»)\]]*)\s+")


def sentences(paragraph):
    """The paragraph cut after . ! ? … (with a closing quote or bracket) that a space follows. An abbreviation such
    as "napr." may cut too early; that only moves a chunk boundary."""
    parts = SENTENCE_END.split(paragraph)
    out = [parts[i] + parts[i + 1] for i in range(0, len(parts) - 1, 2)]
    if parts[-1]:
        out.append(parts[-1])
    return [s.strip() for s in out if s.strip()]


def split_long(sentence, limit=CHUNK_CHARS):
    """A sentence longer than `limit` cut after its last comma, semicolon or colon that fits, else at its last space,
    else hard at `limit`."""
    pieces = []
    while len(sentence) > limit:
        window = sentence[: limit + 1]
        cut = max(window.rfind(", "), window.rfind("; "), window.rfind(": "))
        if cut > 0:
            cut += 1
        else:
            cut = window.rfind(" ")
            if cut <= 0:
                cut = limit
        pieces.append(sentence[:cut].strip())
        sentence = sentence[cut:].strip()
    if sentence:
        pieces.append(sentence)
    return pieces


def chunks(paragraph, limit=CHUNK_CHARS):
    """Sentences joined into chunks of at most `limit` characters; never across paragraphs (spec 10 § 4.3)."""
    out, current = [], ""
    for sentence in sentences(paragraph):
        for piece in split_long(sentence, limit):
            if current and len(current) + 1 + len(piece) > limit:
                out.append(current)
                current = piece
            else:
                current = f"{current} {piece}" if current else piece
    if current:
        out.append(current)
    return out


def prepare(raw, markdown):
    """The text to speak, in paragraphs of chunks; Rejected when nothing is left or it is over the limit."""
    text = normalize(raw)
    if markdown:
        text = strip_markdown(text)
    paras = paragraphs(text)
    characters = sum(len(p) for p in paras)
    if characters == 0:
        raise Rejected("there is nothing to speak: the text is empty" + (" without its Markdown marks" if markdown else ""))
    if characters > LIMIT_CHARS:
        raise Rejected(f"the text has {characters} characters and one job speaks at most {LIMIT_CHARS}: split the text into several jobs")
    return Prepared([chunks(p) for p in paras], characters)


def speech_plan(prepared, per_paragraph):
    """What the engine speaks, in order, and the pause before each piece: chunk by chunk (0.3 s between chunks,
    0.7 s between paragraphs), or whole paragraphs for an engine that cuts sentences itself (Piper)."""
    plan = []
    for chunk_list in prepared.paragraphs:
        units = [" ".join(chunk_list)] if per_paragraph else chunk_list
        for j, unit in enumerate(units):
            pause = 0.0 if not plan else (PAUSE_PARAGRAPH_S if j == 0 else PAUSE_CHUNK_S)
            plan.append((unit, pause))
    return plan


def silence(seconds, sample_rate):
    """`seconds` of float32 PCM silence (a float 0.0 is four zero bytes)."""
    return bytes(4 * round(seconds * sample_rate))


def output_name(fmt):
    return FORMATS[fmt][0]


def segment_file_name(i, n, fmt):
    """The file of segment `i` (1-based) of `n`: segments/01.mp3, numbered with at least two digits."""
    return f"segments/{i:0{max(2, len(str(n)))}d}{Path(output_name(fmt)).suffix}"


def encode_args(fmt, sample_rate, dest):
    """ffmpeg's arguments: float32 mono PCM at `sample_rate` on stdin, `fmt` into `dest` (spec 10 § 4.7)."""
    return ["-v", "error", "-y", "-f", "f32le", "-ar", str(sample_rate), "-ac", "1", "-i", "-", *FORMATS[fmt][1], str(dest)]


def output_meta(request, prepared, sample_rate, duration_s, seconds, engine_meta):
    """outputs.json's meta of speech.<ext> (spec 10 § 5): scalars only."""
    meta = {
        "model": request.model,
        "voice": request.voice,
        "format": request.format,
        "speed": request.speed,
        "duration_s": round(duration_s, 2),
        "sample_rate": sample_rate,
        "characters": prepared.characters,
        "paragraphs": len(prepared.paragraphs),
        "chunks": prepared.chunks,
        "seconds": round(seconds, 1),
    }
    meta.update(engine_meta)
    return meta


def segments_meta(request, prepared, sample_rate, duration_s, seconds, engine_meta):
    """outputs.json's meta of speech.<ext> of a segments job: the text job's, plus the number of segments and the
    distinct voices in first-use order."""
    meta = output_meta(request, prepared, sample_rate, duration_s, seconds, engine_meta)
    meta["segments"] = len(request.segments)
    meta["voices"] = ", ".join(dict.fromkeys(s.voice for s in request.segments))
    return meta


def segment_meta(i, voice, duration_s, characters):
    """The meta of segment file `i` (1-based)."""
    return {"segment": i, "voice": voice, "duration_s": round(duration_s, 2), "characters": characters}


def counted(n, noun):
    """'1 voice', '2 voices'."""
    return f"{n} {noun}" + ("" if n == 1 else "s")


def one_line(text, limit=300):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def failure_text(error, failed="speaking failed"):
    """The log's last line when the model failed to load or to speak (exit 1); failed names what went wrong unless it ran out of memory."""
    what = one_line(f"{type(error).__name__}: {error}")
    if "OutOfMemoryError" in type(error).__name__ or "out of memory" in str(error).lower():
        return f"the card ran out of memory ({what}): another program may hold it; the job is tried again later"
    return f"{failed} ({what})"
