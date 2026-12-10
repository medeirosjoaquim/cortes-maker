"""Fetch a video's timed transcript with yt-dlp and turn it into timed sentences.

Policy: no subtitles with timestamps -> abort. We never transcribe audio here.
Preference: manual subtitles in the wanted language, then the original-language
auto captions, then any auto captions in the wanted language.
"""

from __future__ import annotations

import html
import json
import re
import sys
from dataclasses import dataclass, field

import yt_dlp


class NoTranscriptError(RuntimeError):
    pass


@dataclass
class Word:
    text: str
    start: float
    end: float


@dataclass
class Sentence:
    text: str
    start: float
    end: float
    words: list[Word] = field(default_factory=list)
    complete: bool = True  # ends on terminal punctuation (not cut by a pause/word cap)
    turn: bool = False  # starts right after a speaker change (">>" in YouTube captions)


# --------------------------------------------------------------------------
# yt-dlp
# --------------------------------------------------------------------------

_FMT_PREF = ("json3", "srv3", "vtt", "srt")


def _ydl(extra: dict | None = None) -> yt_dlp.YoutubeDL:
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
    opts.update(extra or {})
    return yt_dlp.YoutubeDL(opts)


def probe(url: str) -> dict:
    with _ydl() as ydl:
        return ydl.sanitize_info(ydl.extract_info(url, download=False))


def _match(tracks: dict, lang: str) -> str | None:
    """Exact key, then same base language (pt -> pt-BR), skipping translations."""
    if lang in tracks:
        return lang
    base = lang.split("-")[0].lower()
    for key in tracks:
        if key.split("-")[0].lower() == base and "-orig" not in key:
            return key
    return None


def pick_track(info: dict, lang: str | None) -> tuple[str, str, dict]:
    """Return (kind, lang_key, format_entry) or raise NoTranscriptError."""
    subs = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    auto = info.get("automatic_captions") or {}
    lang = lang or info.get("language")

    candidates: list[tuple[str, str | None, dict]] = []
    if lang:
        candidates.append(("manual", _match(subs, lang), subs))
        # YouTube marks the original-language ASR track as "<lang>-orig".
        orig = next((k for k in auto if k.endswith("-orig") and k.split("-")[0] == lang.split("-")[0]), None)
        candidates.append(("auto", orig, auto))
        candidates.append(("auto", _match(auto, lang), auto))
    else:
        if len(subs) == 1:
            candidates.append(("manual", next(iter(subs)), subs))
        orig = next((k for k in auto if k.endswith("-orig")), None)
        candidates.append(("auto", orig, auto))

    for kind, key, tracks in candidates:
        if not key:
            continue
        by_ext = {f.get("ext"): f for f in tracks[key]}
        for ext in _FMT_PREF:
            if ext in by_ext:
                return kind, key, by_ext[ext]

    avail = f"manual={sorted(subs)} auto={len(auto)} langs"
    raise NoTranscriptError(
        f"no timestamped transcript for language {lang!r} ({avail}). "
        "Pass --lang to pick one; aborting because clipping needs timestamps."
    )


def fetch_track(fmt: dict) -> str:
    """Download a subtitle track. Some sites (e.g. X/Twitter) serve subtitles as an HLS
    playlist (.m3u8) of WebVTT segments; those segments are fetched and joined."""
    from urllib.parse import urljoin

    with _ydl() as ydl:
        raw = ydl.urlopen(fmt["url"]).read().decode("utf-8", "replace")
        if not raw.lstrip().startswith("#EXTM3U"):
            return raw
        segments = [l.strip() for l in raw.splitlines() if l.strip() and not l.startswith("#")]
        parts = [ydl.urlopen(urljoin(fmt["url"], s)).read().decode("utf-8", "replace") for s in segments]
    # Keep one WEBVTT header; drop the per-segment ones.
    body = "\n\n".join(re.sub(r"\A﻿?WEBVTT[^\n]*\n(?:[^\n]+\n)*", "", p, count=1) for p in parts)
    return "WEBVTT\n\n" + body


# --------------------------------------------------------------------------
# Parsers -> list[Word]
# --------------------------------------------------------------------------


def _spread(text: str, start: float, end: float) -> list[Word]:
    """Distribute a cue's words evenly over its duration."""
    toks = text.split()
    if not toks:
        return []
    step = max(end - start, 0.01) / len(toks)
    return [Word(t, start + i * step, start + (i + 1) * step) for i, t in enumerate(toks)]


def parse_json3(raw: str) -> list[Word]:
    events = [e for e in json.loads(raw).get("events", []) if e.get("segs")]
    words: list[Word] = []
    for n, ev in enumerate(events):
        t0 = ev.get("tStartMs", 0) / 1000
        t1 = t0 + ev.get("dDurationMs", 0) / 1000
        segs = [s for s in ev["segs"] if s.get("utf8", "").strip()]
        if not segs:
            continue
        if len(segs) > 1 and any("tOffsetMs" in s for s in segs):
            # Auto captions: one seg per word, each with its own offset.
            for i, s in enumerate(segs):
                st = t0 + s.get("tOffsetMs", 0) / 1000
                en = t0 + segs[i + 1].get("tOffsetMs", 0) / 1000 if i + 1 < len(segs) else t1
                words.extend(_spread(s["utf8"], st, max(en, st + 0.05)))
        else:
            words.extend(_spread(" ".join(s["utf8"] for s in segs), t0, t1))
    return words


_TS = r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})"


def _secs(m: tuple) -> float:
    h, mi, s, ms = m
    return int(h or 0) * 3600 + int(mi) * 60 + int(s) + int(ms) / 1000


def parse_vtt_srt(raw: str) -> list[Word]:
    words: list[Word] = []
    last_line = None
    for block in re.split(r"\n\s*\n", raw.replace("\r", "")):
        m = re.search(_TS + r"\s*-->\s*" + _TS, block)
        if not m:
            continue
        g = m.groups()
        start, end = _secs(g[:4]), _secs(g[4:])
        lines = block[m.end():].split("\n")[1:]
        for line in lines:
            line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
            # YouTube rolling captions repeat the previous line; skip repeats.
            if not line or line == last_line:
                continue
            last_line = line
            words.extend(_spread(line, start, end))
    return words


def parse_srv3(raw: str) -> list[Word]:
    words: list[Word] = []
    for m in re.finditer(r'<p t="(\d+)"(?: d="(\d+)")?[^>]*>(.*?)</p>', raw, re.S):
        t0 = int(m.group(1)) / 1000
        t1 = t0 + int(m.group(2) or 0) / 1000
        text = html.unescape(re.sub(r"<[^>]+>", " ", m.group(3)))
        words.extend(_spread(text, t0, t1))
    return words


def parse_track(raw: str, ext: str) -> list[Word]:
    if ext == "json3":
        return parse_json3(raw)
    if ext == "srv3":
        return parse_srv3(raw)
    return parse_vtt_srt(raw)


# --------------------------------------------------------------------------
# Words -> sentences
# --------------------------------------------------------------------------

_ABBREV = {"sr", "sra", "dr", "dra", "prof", "etc", "vs", "mr", "mrs", "ms", "st", "jr", "e.g", "i.e", "p.ex", "av", "nº"}
_END = re.compile(r"[.!?…]+[\"'”’)\]]*$")

MAX_WORDS = 40  # hard cap (selector sees <=64 tokens); auto captions often lack punctuation
MIN_WORDS_FOR_PAUSE = 6
PAUSE_SEC = 0.8


def build_sentences(words: list[Word]) -> list[Sentence]:
    """Split on terminal punctuation and speaker turns; fall back to pauses and a word cap.

    Auto-generated captions usually lack punctuation, so pauses between words
    become sentence boundaries there (those sentences are marked incomplete).
    """
    words = _drop_sound_tags([w for w in words if w.text.strip()])
    # Caption events overlap, so a word's end can run past the next word's start.
    for a, b in zip(words, words[1:]):
        if a.start <= b.start < a.end:
            a.end = max(b.start, a.start + 0.05)

    sentences: list[Sentence] = []
    cur: list[Word] = []
    turn = False

    def flush(upto: int | None = None, complete: bool = True) -> None:
        nonlocal turn
        upto = len(cur) if upto is None else upto
        part = cur[:upto]
        if part:
            sentences.append(Sentence(" ".join(w.text for w in part), part[0].start, part[-1].end, part,
                                      complete=complete, turn=turn))
            turn = False
        del cur[:upto]

    for i, w in enumerate(words):
        if w.text.startswith(">>"):  # speaker change: hard boundary
            flush(complete=bool(cur) and bool(_END.search(cur[-1].text)))
            turn = True
            w.text = w.text[2:].strip()
            if not w.text:
                continue
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        token = w.text.rstrip(".!?…\"'”’)]").lower()
        ends = bool(_END.search(w.text)) and token not in _ABBREV and not re.fullmatch(r"\d+", token)
        gap = (nxt.start - w.end) if nxt else 0.0
        if ends:
            flush()
        elif gap >= PAUSE_SEC and len(cur) >= MIN_WORDS_FOR_PAUSE:
            flush(complete=False)
        elif len(cur) >= MAX_WORDS:
            # Too long: break after the last comma if there is a reasonable one.
            commas = [j for j, x in enumerate(cur) if x.text.endswith((",", ";", ":")) and j >= 7]
            flush(commas[-1] + 1 if commas else None, complete=False)
    flush(complete=bool(cur) and bool(_END.search(cur[-1].text)))
    return sentences


def _drop_sound_tags(words: list[Word]) -> list[Word]:
    """Remove "(Risos)", "(Laughter)", "[Música]", "(Aplausos e risos)" etc."""
    out: list[Word] = []
    i = 0
    while i < len(words):
        t = words[i].text
        if t[0] in "([":
            close = ")" if t[0] == "(" else "]"
            j = next((k for k in range(i, min(i + 6, len(words))) if words[k].text.rstrip(".,!?").endswith(close)), None)
            if j is not None:
                i = j + 1
                continue
        out.append(words[i])
        i += 1
    return out


def load_transcript(info: dict, lang: str | None) -> tuple[list[Sentence], dict]:
    kind, key, fmt = pick_track(info, lang)
    print(f"[transcript] using {kind} subtitles '{key}' ({fmt.get('ext')})", file=sys.stderr)
    words = parse_track(fetch_track(fmt), fmt.get("ext", ""))
    if len(words) < 20 or words[-1].end <= 0:
        raise NoTranscriptError(f"subtitle track '{key}' has no usable timestamps ({len(words)} words)")
    sentences = build_sentences(words)
    print(f"[transcript] {len(words)} words -> {len(sentences)} sentences", file=sys.stderr)
    return sentences, {"kind": kind, "lang": key, "ext": fmt.get("ext")}


def download_video(url: str, out_dir, max_height: int = 1080) -> str:
    opts = {
        # Best video+audio with the SHORT side <= max_height ("res" = smallest dimension in yt-dlp),
        # so vertical videos (e.g. X, Shorts) get 1080x1920 instead of being filtered down to 480p.
        "format": "bv*+ba/b",
        "format_sort": [f"res:{max_height}"],
        # HLS sources (X, some YouTube) come in fragments: retry hard, and never silently skip
        # a missing fragment (that leaves a gap in the video).
        "retries": 10,
        "fragment_retries": 20,
        "skip_unavailable_fragments": False,
        "merge_output_format": "mp4",
        "outtmpl": str(out_dir / "source.%(ext)s"),
        "quiet": False,
        "noprogress": False,
    }
    with _ydl(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = info.get("requested_downloads", [{}])[0].get("filepath") or ydl.prepare_filename(info)
    return path
