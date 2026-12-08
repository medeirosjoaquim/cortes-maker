"""cortes-maker: video URL -> highlight clips (cortes) + description files."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .transcript import NoTranscriptError, Sentence, download_video, load_transcript, probe

ROOT = Path(__file__).resolve().parent.parent
PAD_BEFORE = 0.25
PAD_AFTER = 0.5
CAPTION_WORDS = 7  # words per subtitle cue in clip.srt (for burn-in)


def ts(sec: float, sep: str = ".") -> str:
    ms = int(round(max(sec, 0) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def slug(text: str, n: int = 40) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()[:n] or "video"


def cut(src: str, start: float, end: float, dst: Path) -> None:
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-i", src, "-t", f"{end - start:.3f}",
        "-map", "0:v:0?", "-map", "0:a:0?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
        str(dst),
    ]
    subprocess.run(cmd, check=True)


def write_srt(sents: list[Sentence], offset: float, dst: Path) -> None:
    """Short caption cues (<= CAPTION_WORDS, never across sentences), relative to clip start."""
    chunks = [s.words[i : i + CAPTION_WORDS] for s in sents for i in range(0, len(s.words), CAPTION_WORDS)]
    lines = []
    for n, chunk in enumerate(chunks, 1):
        lines += [str(n), f"{ts(chunk[0].start - offset, ',')} --> {ts(chunk[-1].end - offset, ',')}",
                  " ".join(w.text for w in chunk), ""]
    dst.write_text("\n".join(lines), encoding="utf-8")


def describe(n: int, total: int, info: dict, span, lo: int, hi: int, sents: list[Sentence],
             start: float, end: float, thumb=None) -> str:
    text = " ".join(s.text for s in sents)
    lines = [
        f"CLIP {n:02d} of {total:02d}",
        f"source: {info.get('title')} ({info.get('webpage_url')})",
        f"time_in_source: {ts(start)} -> {ts(end)}",
        f"duration_sec: {end - start:.1f}",
        f"score: {span.score:.3f}   (raw model score; compare only within this video)",
        f"percentile: {span.percentile:.2f}",
        f"sentences: {lo}-{hi}   (model picked {span.lo}-{span.hi}; edges extended to complete thoughts)",
        "",
        *([f"thumbnail_text: {thumb.headline}", f"thumbnail_highlight: {thumb.highlight}",
           f"thumbnail_frame_sec: {thumb.frame_time:.2f}", ""] if thumb else []),
        "hook (first sentence):",
        sents[0].text,
        "",
        "transcript:",
        text,
        "",
        "timeline (relative to clip start):",
        *[f"  [{ts(s.start - start)}] {s.text}" for s in sents],
        "",
    ]
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    from .clips_model import Clips  # heavy import, after cheap checks

    print(f"[probe] {args.url}", file=sys.stderr)
    info = probe(args.url)
    try:
        sentences, track = load_transcript(info, args.lang)
    except NoTranscriptError as e:
        print(f"ABORT: {e}", file=sys.stderr)
        return 2

    out = Path(args.out) / f"{info.get('id', 'video')}-{slug(info.get('title', ''))}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "transcript.json").write_text(json.dumps(
        {"track": track, "sentences": [{"i": i, "start": s.start, "end": s.end, "text": s.text}
                                       for i, s in enumerate(sentences)]},
        ensure_ascii=False, indent=1), encoding="utf-8")

    clips = Clips(Path(args.model_dir), args.threads).select([s.text for s in sentences], args.limit)
    if not clips:
        print("ABORT: the model found no clips (transcript too short?)", file=sys.stderr)
        return 3
    clips = [c for c in clips if c.percentile >= args.min_percentile]
    print(f"[clips] selected {len(clips)} clips", file=sys.stderr)

    llm = None
    if not args.no_llm:
        from .llm import LocalLLM

        llm = LocalLLM(args.llm_model)

    from .boundaries import refine

    spans = []
    for span in clips:
        lo, hi = refine(sentences, span.lo, span.hi, llm.ask if llm else None)
        if (lo, hi) != (span.lo, span.hi):
            print(f"[edges] {span.lo}-{span.hi} -> {lo}-{hi}", file=sys.stderr)
        spans.append((span, lo, hi))

    src = download_video(args.url, out, args.max_height)  # yt-dlp reuses/resumes an earlier download
    duration = float(info.get("duration") or 1e9)

    for stale in out.glob("clip_*"):  # leftovers from an earlier run with more clips
        if stale.is_dir() and int(stale.name.split("_")[1]) > len(spans):
            shutil.rmtree(stale)

    manifest = []
    for n, (span, lo, hi) in enumerate(spans, 1):
        sents = sentences[lo : hi + 1]
        start = max(0.0, sents[0].start - PAD_BEFORE)
        end = min(duration, sents[-1].end + PAD_AFTER)
        d = out / f"clip_{n:02d}"
        d.mkdir(exist_ok=True)
        print(f"[cut] clip_{n:02d} {ts(start)} -> {ts(end)} ({end - start:.0f}s) score={span.score:.2f}", file=sys.stderr)
        cut(src, start, end, d / "clip.mp4")
        write_srt(sents, start, d / "clip.srt")
        text = " ".join(s.text for s in sents)
        thumb = None
        if llm:
            from .thumbnail import make_thumbnail

            thumb = make_thumbnail(llm, d / "clip.mp4", end - start, info.get("title", ""), text, d / "thumbnail.jpg")
            print(f"[thumb] clip_{n:02d}: {thumb.headline!r}", file=sys.stderr)
        (d / "clip.txt").write_text(describe(n, len(spans), info, span, lo, hi, sents, start, end, thumb),
                                    encoding="utf-8")
        manifest.append({"clip": n, "dir": d.name, "start": start, "end": end, "score": span.score,
                         "percentile": span.percentile, "sentences": [lo, hi],
                         "model_sentences": [span.lo, span.hi], "hook": sents[0].text, "text": text,
                         "thumbnail": {"text": thumb.headline, "highlight": thumb.highlight,
                                       "frame_sec": thumb.frame_time} if thumb else None})

    (out / "clips.json").write_text(json.dumps(
        {"source": {"id": info.get("id"), "title": info.get("title"), "url": info.get("webpage_url")},
         "transcript_track": track, "clips": manifest}, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.delete_source:
        Path(src).unlink(missing_ok=True)
    print(f"done: {out}", file=sys.stderr)
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="cortes-maker", description=__doc__)
    p.add_argument("url", help="video URL (anything yt-dlp supports)")
    p.add_argument("--lang", help="transcript language, e.g. pt or pt-BR (default: video's language)")
    p.add_argument("--limit", type=int, default=10, help="max clips (0 = let the model decide from duration)")
    p.add_argument("--min-percentile", type=float, default=0.0, help="drop clips ranked below this (0-1)")
    p.add_argument("--out", default=str(ROOT / "output"))
    p.add_argument("--model-dir", default=str(ROOT / "models" / "clips"))
    p.add_argument("--max-height", type=int, default=1080)
    p.add_argument("--threads", type=int, default=None)
    p.add_argument("--delete-source", action="store_true",
                   help="delete the full video after cutting (default: keep it so re-runs don't download again)")
    p.add_argument("--no-llm", action="store_true", help="skip the local LLM (edge check + thumbnails)")
    p.add_argument("--llm-model", default="LiquidAI/LFM2.5-350M", help="HF model id for edge check + thumbnails")
    args = p.parse_args()
    if args.limit == 0:
        args.limit = None
    sys.exit(run(args))


if __name__ == "__main__":
    main()
