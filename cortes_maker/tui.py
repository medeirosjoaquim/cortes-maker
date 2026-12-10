"""Interactive menu for cortes-maker. Launch with `./cortes` or `python -m cortes_maker` (no arguments)."""

from __future__ import annotations

import json
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

import questionary
from questionary import Choice, Separator, Style

from .cli import ROOT, parse_run_args, run, ts

OUT = ROOT / "output"

STYLE = Style([
    ("qmark", "fg:#ffd600 bold"),
    ("question", "bold"),
    ("pointer", "fg:#ffd600 bold"),
    ("highlighted", "fg:#ffd600 bold"),
    ("selected", "fg:#ffd600"),
    ("answer", "fg:#5fd7ff bold"),
    ("instruction", "fg:#808080 italic"),
])

BACK = "__back__"
QUIT = "__quit__"


# --------------------------------------------------------------------------
# Data helpers
# --------------------------------------------------------------------------


@dataclass
class Video:
    path: Path
    data: dict

    @property
    def title(self) -> str:
        return self.data.get("source", {}).get("title") or self.path.name

    @property
    def clips(self) -> list[dict]:
        return self.data.get("clips", [])

    def label(self) -> str:
        n = len(self.clips)
        thumbs = sum(1 for c in self.clips if (self.path / c["dir"] / "thumbnail.jpg").exists())
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime((self.path / "clips.json").stat().st_mtime))
        return f"{_short(self.title, 60):60}  {n:2d} clips  {thumbs:2d} thumbs  {when}"


def _short(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def list_videos(out: Path = OUT) -> list[Video]:
    vids = []
    for f in out.glob("*/clips.json"):
        try:
            vids.append(Video(f.parent, json.loads(f.read_text(encoding="utf-8"))))
        except (OSError, json.JSONDecodeError):
            continue
    return sorted(vids, key=lambda v: (v.path / "clips.json").stat().st_mtime, reverse=True)


def clip_label(c: dict) -> str:
    dur = c["end"] - c["start"]
    head = (c.get("thumbnail") or {}).get("text") or c.get("hook", "")
    return f"{c['dir']}  {dur:4.0f}s  @{ts(c['start'])[:8]}  {_short(head, 60)!r}"


def print_clips(video: Video) -> None:
    print(f"\n  {video.title}\n  {video.path}\n")
    for c in video.clips:
        print("   ", clip_label(c))
    print()


# --------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------


def _ask(q):
    """Run a questionary prompt; None means the user cancelled (Ctrl+C / Esc)."""
    return q.ask()


def action_full_cycle() -> None:
    url = _ask(questionary.text(
        "Video URL:", style=STYLE,
        validate=lambda s: s.strip().startswith(("http://", "https://")) or "paste a full http(s) URL",
    ))
    if not url:
        return
    lang = _ask(questionary.text("Transcript language (empty = video's own):", default="pt", style=STYLE))
    if lang is None:
        return
    limit = _ask(questionary.text(
        "Max clips (0 = decide from video length):", default="10", style=STYLE,
        validate=lambda s: s.strip().isdigit() or "a whole number",
    ))
    if limit is None:
        return
    quality = _ask(questionary.select(
        "Download quality (max; an earlier download of this video is reused as-is):",
        choices=[
            Choice("1080p", "1080"),
            Choice("720p   (smaller, faster download)", "720"),
            Choice("480p", "480"),
            Choice("360p", "360"),
            Choice("Best available (1440p / 4K if there is one)", "4320"),
        ],
        default="1080", style=STYLE,
    ))
    if quality is None:
        return
    use_llm = _ask(questionary.confirm("Use the LLM (edge check + clickbait thumbnails)?", default=True,
                                       style=STYLE))
    if use_llm is None:
        return

    tweet = None
    from .tweetcard import is_x_url

    if is_x_url(url):
        tweet = _ask_layout("X post: also make a version with the original tweet?", allow_none=True)
        if tweet is BACK:
            return

    argv = [url.strip(), "--limit", limit.strip(), "--max-height", quality]
    if tweet:
        argv += ["--tweet-card", tweet]
    if lang.strip():
        argv += ["--lang", lang.strip()]
    if not use_llm:
        argv.append("--no-llm")
    print(f"\n$ cortes-maker {' '.join(argv)}\n")
    code = run(parse_run_args(argv))
    if code == 0:
        vids = list_videos()
        if vids:
            print_clips(vids[0])  # the one just written is the most recent
    else:
        print(f"\n  stopped with exit code {code} (2 = no timestamped transcript, 3 = no clips found)\n")


def _pick_video(message: str) -> Video | None:
    vids = list_videos()
    if not vids:
        print(f"\n  No processed videos in {OUT} yet. Run a full cycle first.\n")
        return None
    choices = [Choice(v.label(), value=i) for i, v in enumerate(vids)] + [Separator(), Choice("← back", BACK)]
    i = _ask(questionary.select(message, choices=choices, style=STYLE))
    return None if i in (None, BACK) else vids[i]


def _ask_llm() -> bool | None:
    return _ask(questionary.confirm("Clickbait headlines with the LLM (Qwen)? (no = extract a line from the clip)",
                                    default=True, style=STYLE))


def action_thumbs_video() -> None:
    v = _pick_video("Redo thumbnails for which video?")
    if not v:
        return
    use_llm = _ask_llm()
    if use_llm is None:
        return
    from .thumbnail import regenerate

    regenerate({v.path: None}, use_llm=use_llm)
    print_clips(next(x for x in list_videos() if x.path == v.path))


def action_thumbs_clip() -> None:
    v = _pick_video("Which video is the clip from?")
    if not v:
        return
    choices = [Choice(clip_label(c), value=c["dir"]) for c in v.clips]
    picked = _ask(questionary.checkbox(
        "Which clip(s)? (space = select, enter = confirm)", choices=choices, style=STYLE,
        validate=lambda xs: bool(xs) or "select at least one clip with space",
    ))
    if not picked:
        return
    use_llm = _ask_llm()
    if use_llm is None:
        return
    from .thumbnail import regenerate

    regenerate({v.path: set(picked)}, use_llm=use_llm)
    fresh = next(x for x in list_videos() if x.path == v.path)
    for c in fresh.clips:
        if c["dir"] in picked:
            print("   ", clip_label(c), "->", v.path / c["dir"] / "thumbnail.jpg")
    print()


def _ask_layout(message: str, allow_none: bool = False):
    """'bottom' | 'top' | 'both', None for no tweet version, BACK if cancelled."""
    choices = [
        Choice("Tweet at the bottom   (video fills the top, tweet below)", "bottom"),
        Choice("Tweet on top          (tweet above, video below)", "top"),
        Choice("Both versions", "both"),
    ]
    if allow_none:
        choices.append(Choice("No tweet version", "none"))
    a = _ask(questionary.select(message, choices=choices, style=STYLE))
    if a is None:
        return BACK
    return None if a == "none" else a


def _is_x_video(v: Video) -> bool:
    from .tweetcard import is_x_url

    src = v.data.get("source", {})
    return is_x_url(src.get("input_url") or src.get("url") or "")


def action_tweet_versions() -> None:
    vids = [v for v in list_videos() if _is_x_video(v)]
    if not vids:
        print("\n  No processed X/Twitter videos yet. Run a full cycle with an x.com link first.\n")
        return
    choices = [Choice(v.label(), value=i) for i, v in enumerate(vids)] + [Separator(), Choice("← back", BACK)]
    i = _ask(questionary.select("Tweet versions for which X video?", choices=choices, style=STYLE))
    if i in (None, BACK):
        return
    v = vids[i]
    picked = _ask(questionary.checkbox(
        "Which clip(s)? (space = select, a = all, enter = confirm)",
        choices=[Choice(clip_label(c), value=c["dir"], checked=True) for c in v.clips], style=STYLE,
        validate=lambda xs: bool(xs) or "select at least one clip",
    ))
    if not picked:
        return
    layout = _ask_layout("Where should the tweet go?")
    if layout in (None, BACK):
        return
    from .cli import tweet_versions
    from .tweetcard import expand_layouts, video_name

    layouts = expand_layouts(layout)
    n = tweet_versions({v.path: set(picked)}, layouts)
    for c in v.clips:
        for lay in layouts:
            f = v.path / c["dir"] / video_name(lay)
            if c["dir"] in picked and f.exists():
                print("   ", f)
    print(f"\n  {n} tweet video(s) made.\n")


def action_browse() -> None:
    v = _pick_video("Show clips of which video?")
    if v:
        print_clips(v)


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

MENU = [
    Choice("Full cycle for a URL          (transcript → clips → cut → thumbnails)", action_full_cycle),
    Choice("Thumbnails for a whole video  (all clips of a processed video)", action_thumbs_video),
    Choice("Thumbnails for clip(s)        (pick a video, then clips)", action_thumbs_clip),
    Choice("Tweet versions (X videos)     (clip + original tweet, 1080x1920)", action_tweet_versions),
    Choice("Browse clips                  (list a video's clips and headlines)", action_browse),
    Separator(),
    Choice("Quit", QUIT),  # not None: questionary falls back to the title when value is None
]


def main() -> int:
    print("\n  cortes-maker  ·  ↑/↓ to move, enter to choose, Ctrl+C to cancel a step\n")
    while True:
        try:
            action = questionary.select("What do you want to do?", choices=MENU, style=STYLE).unsafe_ask()
        except KeyboardInterrupt:
            print()
            return 0
        if action in (None, QUIT):
            return 0
        try:
            action()
        except KeyboardInterrupt:
            print("\n  cancelled.\n")
        except SystemExit as e:  # argparse errors inside a task
            print(f"\n  stopped (exit {e.code}).\n")
        except Exception as e:  # keep the menu alive; show what broke
            traceback.print_exc()
            print(f"\n  error: {e}\n")
