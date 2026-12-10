"""Original tweet on top, clip below: a 1080x1920 "tweet card" version of a clip from an X post.

The card is drawn from the tweet's real data (author, @handle, avatar, text, date), fetched from
X's public embed endpoint (the one embedded tweets on websites use): no login, no browser.
The text is shown exactly as posted; only the trailing link to the video itself is dropped.
"""

from __future__ import annotations

import html
import io
import json
import math
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

CANVAS = (1080, 1920)
MAX_CARD_H = 860  # the clip keeps at least ~55% of the height
_STATUS_RE = re.compile(r"(?:x|twitter)\.com/[^/?#]+/status(?:es)?/(\d+)", re.I)

FONT_REG = "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"
FONT_EMOJI = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"
_FALLBACK_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_FALLBACK_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

BG = (0, 0, 0)
FG = (231, 233, 234)
GRAY = (113, 118, 123)
LINE = (47, 51, 54)
BLUE = (29, 155, 240)

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF☀-➿⬀-⯿️‍\U0001F1E6-\U0001F1FF]+"
)
_MONTHS = ["jan.", "fev.", "mar.", "abr.", "mai.", "jun.", "jul.", "ago.", "set.", "out.", "nov.", "dez."]


@dataclass
class Tweet:
    id: str
    name: str
    handle: str
    avatar_url: str
    text: str
    created_at: str  # ISO 8601, UTC
    likes: int
    replies: int
    verified: bool


def tweet_id_from_url(url: str) -> str | None:
    m = _STATUS_RE.search(url or "")
    return m.group(1) if m else None


def is_x_url(url: str) -> bool:
    return tweet_id_from_url(url) is not None


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------


def _token(tid: str) -> str:
    """The token X's embed widget computes: ((id / 1e15) * pi) in base 36, without zeros and dot."""
    n = (int(tid) / 1e15) * math.pi
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    ip, fp = int(n), n - int(n)
    s = ""
    while ip:
        s = digits[ip % 36] + s
        ip //= 36
    s = (s or "0") + "."
    for _ in range(12):
        fp *= 36
        s += digits[int(fp)]
        fp -= int(fp)
    return re.sub(r"(0+|\.)", "", s)


def _get(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_tweet(tid: str) -> Tweet:
    d = json.loads(_get(f"https://cdn.syndication.twimg.com/tweet-result?id={tid}&token={_token(tid)}&lang=pt"))
    if not d or "user" not in d:
        raise RuntimeError(f"tweet {tid} not available from the public embed endpoint (deleted or protected?)")
    raw = d.get("text", "")
    lo, hi = (d.get("display_text_range") or [0, len(raw)])[:2]
    shown = raw[lo:hi]  # drops the trailing link to the attached media
    for u in (d.get("entities") or {}).get("urls", []):  # show links the way X displays them
        if u.get("url") and u.get("display_url"):
            shown = shown.replace(u["url"], u["display_url"])
    shown = re.sub(r"\s*https://t\.co/\w+\s*$", "", shown)
    u = d["user"]
    return Tweet(
        id=tid,
        name=u.get("name", ""),
        handle=u.get("screen_name", ""),
        avatar_url=(u.get("profile_image_url_https") or "").replace("_normal.", "_400x400."),
        text=html.unescape(shown).strip(),
        created_at=d.get("created_at", ""),
        likes=int(d.get("favorite_count") or 0),
        replies=int(d.get("conversation_count") or 0),
        verified=bool(u.get("is_blue_verified") or u.get("verified")),
    )


# --------------------------------------------------------------------------
# Card
# --------------------------------------------------------------------------


def _font(path: str, fallback: str, size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.truetype(fallback, size)


def _runs(text: str) -> list[tuple[str, bool]]:
    """Split into (text, is_emoji) runs."""
    out, pos = [], 0
    for m in _EMOJI_RE.finditer(text):
        if m.start() > pos:
            out.append((text[pos:m.start()], False))
        out.append((m.group(), True))
        pos = m.end()
    if pos < len(text):
        out.append((text[pos:], False))
    return out


class _Writer:
    """Draws text with color-emoji fallback (Noto Color Emoji only renders at size 109, so it is scaled)."""

    def __init__(self, font: ImageFont.FreeTypeFont):
        self.font = font
        self.size = font.size
        try:
            self.emoji = ImageFont.truetype(FONT_EMOJI, 109)
        except OSError:
            self.emoji = None

    def width(self, text: str) -> float:
        w = 0.0
        for run, is_emoji in _runs(text):
            if is_emoji and self.emoji:
                w += len(re.findall(r"[\U0001F1E6-\U0001F1FF]{2}|[^\ufe0f\u200d]", run)) * self.size * 1.15
            elif not is_emoji:
                w += self.font.getlength(run)
        return w

    def draw(self, img: Image.Image, xy: tuple[float, float], text: str, fill) -> None:
        d = ImageDraw.Draw(img)
        x, y = xy
        for run, is_emoji in _runs(text):
            if is_emoji:
                if not self.emoji:
                    continue
                # flags are PAIRS of regional-indicator letters and must be drawn together
                for ch in re.findall(r"[\U0001F1E6-\U0001F1FF]{2}|.\ufe0f?", run.replace("\u200d", "")):
                    if ch == "\ufe0f":
                        continue
                    tile = Image.new("RGBA", (140, 140), (0, 0, 0, 0))
                    ImageDraw.Draw(tile).text((0, 0), ch, font=self.emoji, embedded_color=True)
                    bbox = tile.getbbox()
                    if bbox:
                        tile = tile.crop(bbox)
                        s = int(self.size * 1.05)
                        tile = tile.resize((s, max(1, int(tile.height * s / tile.width))), Image.LANCZOS)
                        img.paste(tile, (int(x), int(y + self.size * 0.12)), tile)
                    x += self.size * 1.15
            else:
                d.text((x, y), run, font=self.font, fill=fill)
                x += self.font.getlength(run)


def _wrap(writer: _Writer, text: str, max_w: int) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        cur = ""
        for word in para.split(" "):
            cand = f"{cur} {word}" if cur else word
            if cur and writer.width(cand) > max_w:
                lines.append(cur)
                cur = word
            else:
                cur = cand
        lines.append(cur)
    return lines


def _date_pt(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    return f"{dt:%H:%M} · {dt.day} de {_MONTHS[dt.month - 1]} de {dt.year}"


def _avatar(url: str, size: int) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(_get(url))).convert("RGB").resize((size, size), Image.LANCZOS)
    except Exception:
        img = Image.new("RGB", (size, size), (60, 64, 68))
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask.resize((size, size), Image.LANCZOS))
    return out


def _check_badge(size: int) -> Image.Image:
    s = size * 4
    b = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(b)
    d.ellipse((0, 0, s - 1, s - 1), fill=BLUE)
    d.line([(s * 0.27, s * 0.52), (s * 0.44, s * 0.68), (s * 0.74, s * 0.34)], fill=(255, 255, 255),
           width=int(s * 0.11), joint="curve")
    return b.resize((size, size), Image.LANCZOS)


LAYOUTS = ("bottom", "top")  # bottom: video on top, tweet below (default); top: tweet above the video

# Card styles. "bottom" is compact and lets a long tweet run off the bottom with a fade (like X/Reels reposts);
# "top" uses bigger text and ends a long tweet with "…".
_STYLE = {
    "top":    dict(pad=56, av=116, name=44, handle=38, text=52, min_text=34, meta=34, max_h=MAX_CARD_H, overflow="ellipsis"),
    "bottom": dict(pad=44, av=92, name=38, handle=32, text=40, min_text=34, meta=30, max_h=700, overflow="fade"),
}


def render_card(t: Tweet, width: int = CANVAS[0], style: str = "top") -> Image.Image:
    st = _STYLE[style]
    pad, av, max_h = st["pad"], st["av"], st["max_h"]
    name_f = _font(FONT_BOLD, _FALLBACK_BOLD, st["name"])
    handle_f = _font(FONT_REG, _FALLBACK_REG, st["handle"])
    meta_f = _font(FONT_REG, _FALLBACK_REG, st["meta"])
    header_h = pad + av + int(pad * 0.6)
    meta_h = st["meta"] + st["meta"] + pad

    # Fit the text by shrinking the font; if it still doesn't fit, cut it ("…") or fade it out.
    overflow = False
    for size in range(st["text"], st["min_text"] - 1, -2):
        w = _Writer(_font(FONT_REG, _FALLBACK_REG, size))
        lines = _wrap(w, t.text, width - 2 * pad)
        line_h = int(size * 1.32)
        if header_h + line_h * len(lines) + meta_h <= max_h:
            break
    else:
        overflow = True
        if st["overflow"] == "ellipsis":
            keep = max(1, (max_h - header_h - meta_h) // line_h)
            lines = lines[:keep]
            while lines and w.width(lines[-1] + " …") > width - 2 * pad:
                lines[-1] = lines[-1].rsplit(" ", 1)[0]
            lines[-1] = lines[-1] + " …"
            overflow = False

    h = max_h if overflow else header_h + line_h * len(lines) + meta_h
    h += h % 2  # even height for video encoding
    img = Image.new("RGB", (width, h), BG)
    d = ImageDraw.Draw(img)

    img.paste(av_img := _avatar(t.avatar_url, av), (pad, pad), av_img)
    tx = pad + av + int(av * 0.24)
    name_w = _Writer(name_f)
    name_y = pad + int(av * 0.08)
    name_w.draw(img, (tx, name_y), t.name, FG)
    if t.verified:
        bs = int(st["name"] * 0.9)
        img.paste(badge := _check_badge(bs), (int(tx + name_w.width(t.name) + 12), name_y + int(st["name"] * 0.2)), badge)
    d.text((tx, name_y + int(st["name"] * 1.35)), f"@{t.handle}", font=handle_f, fill=GRAY)

    y = header_h
    for line in lines:
        if y > h:
            break
        w.draw(img, (pad, y), line, FG)
        y += line_h

    if overflow:  # fade the cut-off text into the background
        fade = int(line_h * 2.2)
        grad = Image.new("L", (1, h), 0)
        for yy in range(h - fade, h):
            grad.putpixel((0, yy), int(255 * ((yy - (h - fade)) / fade) ** 1.2))
        img = Image.composite(Image.new("RGB", (width, h), BG), img, grad.resize((width, h)))
    else:
        y += st["meta"]
        d = ImageDraw.Draw(img)
        d.text((pad, y), _date_pt(t.created_at), font=meta_f, fill=GRAY)
        if t.likes:
            likes = f"{t.likes:,}".replace(",", ".") + " curtidas"
            d.text((width - pad - meta_f.getlength(likes), y), likes, font=meta_f, fill=GRAY)
    ImageDraw.Draw(img).line([(0, 0), (width, 0)] if style == "bottom" else [(0, h - 2), (width, h - 2)],
                             fill=LINE, width=2)
    return img


# --------------------------------------------------------------------------
# Video
# --------------------------------------------------------------------------


def _face_crop(clip: Path, scaled_w: int, scaled_h: int, box_w: int, box_h: int) -> tuple[int, int]:
    """Crop offset (x, y) that keeps the speaker's face in a box_w x box_h window of the scaled video."""
    import tempfile

    from .thumbnail import _faces

    x, y = (scaled_w - box_w) // 2, (scaled_h - box_h) // 2
    with tempfile.TemporaryDirectory() as tmp:
        faces_all = []
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    str(clip)], capture_output=True, text=True).stdout.strip() or 0)
        for k, frac in enumerate((0.25, 0.5, 0.75)):  # a few frames, so one bad frame doesn't decide
            f = Path(tmp) / f"f{k}.png"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{dur * frac:.2f}", "-i", str(clip),
                            "-frames:v", "1", "-update", "1", str(f)], capture_output=True)
            if f.exists():
                img = Image.open(f).convert("RGB")
                faces, _, _ = _faces(img)
                if faces:
                    fx, fy, fw, fh = max(faces, key=lambda b: b[2] * b[3])
                    sx, sy = scaled_w / img.width, scaled_h / img.height
                    faces_all.append(((fx + fw / 2) * sx, (fy + fh / 2) * sy))
    if faces_all:
        cx = sorted(p[0] for p in faces_all)[len(faces_all) // 2]
        cy = sorted(p[1] for p in faces_all)[len(faces_all) // 2]
        x = int(min(max(cx - box_w / 2, 0), scaled_w - box_w))
        y = int(min(max(cy - box_h * 0.42, 0), scaled_h - box_h))  # face a bit above the middle
    return x - x % 2, y - y % 2


def make_tweet_video(clip: Path, card_png: Path, out: Path, layout: str = "bottom") -> None:
    """1080x1920 with the tweet card.

    bottom: the clip fills the top area (scaled to cover, cropped around the face), card below.
    top:    card on top, clip below, fitted over a blurred copy of itself.
    """
    cw, ch = CANVAS
    card_h = Image.open(card_png).height
    vh = ch - card_h
    vh -= vh % 2
    if layout == "bottom":
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width,height", "-of", "csv=p=0", str(clip)], capture_output=True, text=True)
        w0, h0 = (int(v) for v in probe.stdout.strip().split(",")[:2])
        scale = max(cw / w0, vh / h0)
        sw, sh = int(round(w0 * scale / 2) * 2), int(round(h0 * scale / 2) * 2)
        sw, sh = max(sw, cw), max(sh, vh)
        cx, cy = _face_crop(clip, sw, sh, cw, vh)
        graph = (
            f"[0:v]scale={sw}:{sh},crop={cw}:{vh}:{cx}:{cy}[vid];"
            f"[vid]pad={cw}:{ch}:0:0:black[p];"
            f"[p][1:v]overlay=0:{vh},format=yuv420p,setsar=1[v]"
        )
    else:
        graph = (
            f"[0:v]split[a][b];"
            f"[a]scale={cw}:{vh}:force_original_aspect_ratio=increase,crop={cw}:{vh},gblur=sigma=28,"
            f"eq=brightness=-0.18[bg];"
            f"[b]scale={cw}:{vh}:force_original_aspect_ratio=decrease:force_divisible_by=2[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2[vid];"
            f"[vid]pad={cw}:{ch}:0:{ch - vh}:black[p];"
            f"[p][1:v]overlay=0:0,format=yuv420p,setsar=1[v]"
        )
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(clip), "-i", str(card_png),
        "-filter_complex", graph, "-map", "[v]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "copy", "-movflags", "+faststart",
        str(out),
    ]
    subprocess.run(cmd, check=True)


def video_name(layout: str) -> str:
    return f"clip_tweet_{layout}.mp4"


def expand_layouts(choice: str | None) -> list[str]:
    """'bottom' | 'top' | 'both' -> list of layouts."""
    if not choice:
        return []
    return list(LAYOUTS) if choice == "both" else [choice]


def prepare(url: str, out_dir: Path, layouts: list[str]) -> dict[str, Path]:
    """Fetch the tweet for an X URL; save tweet.json and one card PNG per layout. {} if not an X post."""
    tid = tweet_id_from_url(url)
    if not tid or not layouts:
        return {}
    t = fetch_tweet(tid)
    (out_dir / "tweet.json").write_text(json.dumps(asdict(t), ensure_ascii=False, indent=1), encoding="utf-8")
    cards = {}
    for layout in layouts:
        cards[layout] = out_dir / f"tweet_card_{layout}.png"
        render_card(t, style=layout).save(cards[layout])
    print(f"[tweet] @{t.handle}: {t.text[:70]!r}", file=sys.stderr)
    return cards
