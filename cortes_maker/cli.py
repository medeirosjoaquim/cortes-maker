"""cortes-maker: video URL -> highlight clips (cortes) + description files."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import unicodedata
import uuid
from pathlib import Path

from .thumbnail import _thumb_lines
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


def slug(text: str, n: int = 80) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()  # "inteligência" -> "inteligencia"
    return re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()[:n].strip("-") or "video"


ID_FILE = ".video_id"  # marks which video a folder belongs to, so re-runs reuse it (and its download)


def _folder_video_id(d: Path) -> str | None:
    f = d / ID_FILE
    if f.exists():
        return f.read_text(encoding="utf-8").strip()
    try:
        return json.loads((d / "clips.json").read_text(encoding="utf-8"))["source"]["id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def video_dir(root: Path, info: dict) -> Path:
    """Folder named after the title; the same video gets its old folder back, a different video
    with the same title gets the title plus a short random suffix."""
    vid = str(info.get("id") or "")
    base = slug(info.get("title") or vid or "video")
    for d in [root / base, *sorted(root.glob(f"{base}-????????"))]:
        if d.is_dir() and vid and _folder_video_id(d) == vid:
            return d
    out = root / base
    while out.exists():
        out = root / f"{base}-{uuid.uuid4().hex[:8]}"
    out.mkdir(parents=True)
    if vid:
        (out / ID_FILE).write_text(vid, encoding="utf-8")
    return out


MAX_OVERLAP = 0.4  # a clip sharing more than this share of the shorter clip's time with a kept one is dropped


def _overlap(sents: list[Sentence], lo: int, hi: int, klo: int, khi: int) -> float:
    """Shared time between two sentence ranges, as a fraction of the shorter one."""
    a0, a1 = sents[lo].start, sents[hi].end
    b0, b1 = sents[klo].start, sents[khi].end
    shared = max(0.0, min(a1, b1) - max(a0, b0))
    return shared / max(1e-6, min(a1 - a0, b1 - b0))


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
        *(_thumb_lines(thumb) if thumb else []),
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

    out = video_dir(Path(args.out), info)
    from .tweetcard import expand_layouts

    tweet_cards = _prepare_tweet_card(args.url, out, expand_layouts(args.tweet_card))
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
        # Extending edges can make clips run into each other (common in short videos):
        # drop a clip that mostly repeats a better-ranked one already kept.
        dup = next((k for k, (_, klo, khi) in enumerate(spans, 1) if _overlap(sentences, lo, hi, klo, khi) > MAX_OVERLAP),
                   None)
        if dup:
            print(f"[edges] {lo}-{hi} dropped: overlaps clip {dup:02d} by >{MAX_OVERLAP:.0%}", file=sys.stderr)
            continue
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
        tweet_video = {}
        for layout, card in tweet_cards.items():
            from .tweetcard import make_tweet_video, video_name

            make_tweet_video(d / "clip.mp4", card, d / video_name(layout), layout)
            tweet_video[layout] = video_name(layout)
            print(f"[tweet] clip_{n:02d}/{video_name(layout)}", file=sys.stderr)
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
                                       "frame_sec": thumb.frame_time, "candidates": thumb.candidates}
                         if thumb else None, "tweet_video": tweet_video or None})

    (out / "clips.json").write_text(json.dumps(
        {"source": {"id": info.get("id"), "title": info.get("title"), "url": info.get("webpage_url"),
                    "input_url": args.url},
         "transcript_track": track, "clips": manifest}, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.delete_source:
        Path(src).unlink(missing_ok=True)
    print(f"done: {out}", file=sys.stderr)
    return 0


def _prepare_tweet_card(url: str, out: Path, layouts: list[str]) -> dict[str, Path]:
    """Fetch the original tweet and render its card(s); {} (with a message) if not possible."""
    if not layouts:
        return {}
    from .tweetcard import is_x_url, prepare

    if not is_x_url(url):
        print(f"[tweet] not an X/Twitter post URL, no tweet card: {url}", file=sys.stderr)
        return {}
    try:
        return prepare(url, out, layouts)
    except Exception as e:  # the clips are still fine without the card version
        print(f"[tweet] could not fetch the tweet ({e}); skipping the tweet-card versions", file=sys.stderr)
        return {}


def _target_args(prog: str, description: str, examples: str) -> argparse.ArgumentParser:
    t = argparse.ArgumentParser(prog=prog, description=description, epilog="examples:\n" + examples,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    g = t.add_mutually_exclusive_group(required=True)
    g.add_argument("--clip", action="append", metavar="CLIP_DIR", help="a clip folder (repeatable)")
    g.add_argument("--all", nargs="*", metavar="VIDEO_DIR",
                   help="all clips of these output/<video> folders; none given = every video in --out")
    t.add_argument("--out", default=str(ROOT / "output"), help="output root used by --all without folders")
    return t


def _resolve_targets(a: argparse.Namespace) -> dict[Path, set[str] | None] | None:
    """--clip/--all -> {video folder: clip folder names, or None for all}. None on error (message printed)."""
    targets: dict[Path, set[str] | None] = {}
    if a.clip:
        for c in a.clip:
            d = Path(c).resolve()
            if not (d / "clip.mp4").exists() or not (d.parent / "clips.json").exists():
                print(f"not a clip folder (needs clip.mp4 and ../clips.json): {c}", file=sys.stderr)
                return None
            s = targets.setdefault(d.parent, set())
            if s is not None:
                s.add(d.name)
        return targets
    dirs = [Path(v) for v in a.all] if a.all else sorted(p.parent for p in Path(a.out).glob("*/clips.json"))
    for v in dirs:
        if not (v / "clips.json").exists():
            print(f"not a video output folder (no clips.json): {v}", file=sys.stderr)
            return None
        targets[v.resolve()] = None
    if not targets:
        print(f"no video output folders found in {a.out}", file=sys.stderr)
        return None
    return targets


def thumbs_main(argv: list[str]) -> int:
    """`cortes-maker thumbs`: redo thumbnails for existing clips (no download, no re-cut)."""
    t = _target_args("cortes-maker thumbs", "Redo thumbnails for clips from an earlier run.",
                     "  thumbs --clip output/<video>/clip_05\n"
                     "  thumbs --clip output/<video>/clip_02 --clip output/<video>/clip_07\n"
                     "  thumbs --all output/<video>        every clip of one video\n"
                     "  thumbs --all                       every clip of every video in --out")
    t.add_argument("--no-llm", action="store_true", help="rule-based headline only (no LLM)")
    t.add_argument("--llm-model", default=None, help="HF model id (default: the pipeline's default LLM)")
    a = t.parse_args(argv)
    targets = _resolve_targets(a)
    if targets is None:
        return 2
    from .thumbnail import regenerate

    regenerate(targets, use_llm=not a.no_llm, llm_model=a.llm_model)
    return 0


def tweet_versions(targets: dict[Path, set[str] | None], layouts: list[str]) -> int:
    """Make clip_tweet_<layout>.mp4 for clips of X videos. Returns how many videos were made."""
    from .tweetcard import make_tweet_video, video_name

    made = 0
    for out_dir, only in targets.items():
        data = json.loads((out_dir / "clips.json").read_text(encoding="utf-8"))
        src = data.get("source", {})
        cards = _prepare_tweet_card(src.get("input_url") or src.get("url") or "", out_dir, layouts)
        if not cards:
            continue
        for c in data["clips"]:
            if only is not None and c["dir"] not in only:
                continue
            d = out_dir / c["dir"]
            tv = c.get("tweet_video")
            tv = tv if isinstance(tv, dict) else {}
            for layout, card in cards.items():
                make_tweet_video(d / "clip.mp4", card, d / video_name(layout), layout)
                tv[layout] = video_name(layout)
                made += 1
                print(f"[tweet] {out_dir.name}/{c['dir']}/{video_name(layout)}", file=sys.stderr)
            c["tweet_video"] = tv
        (out_dir / "clips.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return made


def tweetcard_main(argv: list[str]) -> int:
    """`cortes-maker tweetcard`: the original tweet + the clip in one 1080x1920 video, for clips of X posts."""
    t = _target_args("cortes-maker tweetcard",
                     "Make clip_tweet_<layout>.mp4 (1080x1920) for clips of X posts: "
                     "bottom = video on top, tweet below; top = tweet above the video.",
                     "  tweetcard --clip output/<video>/clip_02\n"
                     "  tweetcard --all output/<video> --layout both\n"
                     "  tweetcard --all                    every X video in --out (others are skipped)")
    t.add_argument("--layout", choices=["bottom", "top", "both"], default="bottom",
                   help="where the tweet goes (default: bottom)")
    a = t.parse_args(argv)
    targets = _resolve_targets(a)
    if targets is None:
        return 2
    from .tweetcard import expand_layouts

    return 0 if tweet_versions(targets, expand_layouts(a.layout)) else 3


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cortes-maker", description=__doc__,
                                epilog="Run with no arguments for the interactive menu (TUI).")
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
    p.add_argument("--tweet-card", nargs="?", const="bottom", choices=["bottom", "top", "both"], default=None,
                   help="X posts: also make a 1080x1920 version with the original tweet: "
                        "bottom (default) = video on top, tweet below; top = tweet above; both")
    p.add_argument("--no-llm", action="store_true", help="skip the local LLM (edge check + thumbnails)")
    p.add_argument("--llm-model", default="unsloth/Qwen3-4B-Instruct-2507-bnb-4bit",
                   help="HF model id for edge check + thumbnails")
    return p


def parse_run_args(argv: list[str]) -> argparse.Namespace:
    args = build_parser().parse_args(argv)
    if args.limit == 0:
        args.limit = None
    return args


def main() -> None:
    if len(sys.argv) == 1:
        from .tui import main as tui_main

        sys.exit(tui_main())
    if sys.argv[1] == "thumbs":
        sys.exit(thumbs_main(sys.argv[2:]))
    if sys.argv[1] == "tweetcard":
        sys.exit(tweetcard_main(sys.argv[2:]))
    sys.exit(run(parse_run_args(sys.argv[1:])))


if __name__ == "__main__":
    main()
