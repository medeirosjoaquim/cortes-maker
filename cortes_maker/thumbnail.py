"""Catchy thumbnail for a clip: LLM headline + LLM-picked frame + Pillow layout.

1. Sample frames across the clip with ffmpeg, keep the sharpest ones.
2. LLM (text): short punchy headline in the transcript's language + one word to highlight.
3. Pick the frame with the biggest sharp face (OpenCV Haar cascade, no model download).
4. Compose 1280x720: frame, contrast/saturation boost, dark gradient, big outlined text.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageStat

from .llm import LocalLLM

W, H = 1280, 720
N_SAMPLES = 12
N_CANDIDATES = 6
FONT_URL = "https://github.com/google/fonts/raw/main/ofl/anton/Anton-Regular.ttf"
FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
FALLBACK_FONTS = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
HIGHLIGHT = (255, 214, 0)


@dataclass
class Thumb:
    headline: str
    highlight: str
    frame_time: float
    path: Path


# --------------------------------------------------------------------------
# Frames
# --------------------------------------------------------------------------


def _sharpness(img: Image.Image) -> float:
    return ImageStat.Stat(img.convert("L").resize((320, 180)).filter(ImageFilter.FIND_EDGES)).var[0]


def sample_frames(video: Path, duration: float, workdir: Path) -> list[tuple[float, Image.Image]]:
    workdir.mkdir(parents=True, exist_ok=True)
    frames = []
    for i in range(N_SAMPLES):
        t = duration * (0.05 + 0.9 * i / max(1, N_SAMPLES - 1))
        out = workdir / f"f{i:02d}.jpg"
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(video),
                            "-frames:v", "1", "-update", "1", "-q:v", "2", str(out)], capture_output=True)
        if r.returncode == 0 and out.exists():
            frames.append((t, Image.open(out).convert("RGB")))
    # Keep the sharpest, spread in time (best of each chunk).
    chunk = max(1, len(frames) // N_CANDIDATES)
    groups = [frames[i : i + chunk] for i in range(0, len(frames), chunk)][:N_CANDIDATES]
    if not frames:
        raise RuntimeError(f"could not extract any frame from {video}")
    return [max(g, key=lambda f: _sharpness(f[1])) for g in groups if g]


# --------------------------------------------------------------------------
# LLM prompts
# --------------------------------------------------------------------------

_HEADLINE_SYSTEM = "Você é editor de vídeos virais. Responda em português do Brasil, só com o título pedido, sem explicações."
_HEADLINE_PROMPT = """Trecho de um vídeo:
{text}

Escreva um título curto e chamativo (até 6 palavras) para a thumbnail deste trecho, usando as ideias ditas no trecho."""

def _parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group())
    except json.JSONDecodeError:
        return {}


_STOP = set("a o as os e é de da do das dos que em no na nos nas um uma para por com se não mas the and of to".split())


def _norm_words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _grounding(headline: str, text: str) -> float:
    """Share of the headline's content words that appear in the clip (prefix match handles inflection)."""
    src = set(_norm_words(text))
    words = [w for w in _norm_words(headline) if w not in _STOP]
    if not words:
        return 0.0
    hit = sum(1 for w in words if w in src or any(s.startswith(w[:5]) for s in src if len(w) >= 5))
    return hit / len(words)


def _fallback_headline(text: str) -> str:
    """The clip's punchiest short sentence (question/number/exclamation first), cut to 6 words."""
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if len(s.split()) >= 3]
    best = max(sents or [text], key=lambda s: ("?" in s or "!" in s) * 2 + bool(re.search(r"\d", s)) - len(s.split()) / 20)
    return " ".join(best.split()[:6])


def _pick_highlight(headline: str, wanted: str) -> str:
    words = [w.strip(".,!?:;") for w in headline.split()]
    if wanted and wanted.upper() in (w.upper() for w in words):
        return wanted
    nums = [w for w in words if re.search(r"\d", w)]
    return nums[0] if nums else max(words, key=len, default="")


def make_headline(llm: LocalLLM, title: str, text: str, tries: int = 6) -> tuple[str, str]:
    """Sample several titles from the small LLM, keep the one best grounded in the clip."""
    best, best_score = "", -1.0
    for _ in range(tries):
        cand = llm.ask(_HEADLINE_PROMPT.format(text=text[:1200]), max_new_tokens=30, sample=True,
                       system=_HEADLINE_SYSTEM)
        cand = re.sub(r"[\"“”#*]", "", cand.split("\n")[0]).strip(" .")
        n = len(cand.split())
        if not 2 <= n <= 8:
            continue
        score = _grounding(cand, text) + 0.15 * bool(re.search(r"\d", cand)) - 0.05 * max(0, n - 6)
        if score > best_score:
            best, best_score = cand, score
    if best_score < 0.5:  # tiny model drifted: use the speaker's own words
        best = _fallback_headline(text)
    return best, _pick_highlight(best, "")


def pick_frame(frames: list[tuple[float, Image.Image]]) -> int:
    """Prefer frames with a large, sharp face; fall back to overall sharpness."""
    import cv2
    import numpy as np

    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")

    def score(img: Image.Image) -> float:
        gray = cv2.cvtColor(np.asarray(img.resize((640, 360))), cv2.COLOR_RGB2GRAY)
        faces = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6, minSize=(40, 40))
        sharp = cv2.Laplacian(gray, cv2.CV_64F).var()
        if len(faces) == 0:
            return sharp / 1000.0
        x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
        face_sharp = cv2.Laplacian(gray[y : y + h, x : x + w], cv2.CV_64F).var()
        return 10.0 + (w * h) / (640 * 360) * 100 + face_sharp / 200.0

    return max(range(len(frames)), key=lambda i: score(frames[i][1]))


# --------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------


def _font_path() -> str:
    anton = FONT_DIR / "Anton-Regular.ttf"
    if not anton.exists():
        try:
            FONT_DIR.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(FONT_URL, anton)
        except OSError as e:
            print(f"[thumb] could not fetch Anton font ({e}); using fallback", file=sys.stderr)
    if anton.exists():
        return str(anton)
    return next(p for p in FALLBACK_FONTS if Path(p).exists())


def _cover(img: Image.Image) -> Image.Image:
    scale = max(W / img.width, H / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    x, y = (img.width - W) // 2, (img.height - H) // 2
    return img.crop((x, y, x + W, y + H))


def _wrap(words: list[str], font: ImageFont.FreeTypeFont, max_w: int) -> list[list[str]]:
    lines, cur = [], []
    for w in words:
        if cur and font.getlength(" ".join(cur + [w])) > max_w:
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    return lines


def compose(frame: Image.Image, headline: str, highlight: str, out: Path) -> None:
    img = _cover(frame)
    img = ImageEnhance.Contrast(img).enhance(1.15)
    img = ImageEnhance.Color(img).enhance(1.25)

    # Bottom gradient for legibility.
    grad = Image.new("L", (1, H))
    for y in range(H):
        grad.putpixel((0, y), int(230 * max(0.0, (y - H * 0.35) / (H * 0.65)) ** 1.4))
    black = Image.new("RGB", (W, H), (0, 0, 0))
    img = Image.composite(black, img, grad.resize((W, H)))

    words = headline.upper().split()
    hl = highlight.upper()
    path = _font_path()
    max_w, max_lines = W - 120, 3
    size = 120
    while size > 48:
        font = ImageFont.truetype(path, size)
        lines = _wrap(words, font, max_w)
        if len(lines) <= max_lines:
            break
        size -= 6

    draw = ImageDraw.Draw(img)
    line_h = int(size * 1.08)
    y = H - 50 - line_h * len(lines)
    stroke = max(4, size // 14)
    for line in lines:
        x = 60
        for i, w in enumerate(line):
            token = w + (" " if i < len(line) - 1 else "")
            plain = w.strip(".,!?:;\"'")
            color = HIGHLIGHT if hl and (plain == hl or hl in plain and len(hl) > 3) else (255, 255, 255)
            draw.text((x + 6, y + 6), token, font=font, fill=(0, 0, 0))  # drop shadow
            draw.text((x, y), token, font=font, fill=color, stroke_width=stroke, stroke_fill=(0, 0, 0))
            x += font.getlength(token)
        y += line_h
    img.save(out, quality=92)


def make_thumbnail(llm: LocalLLM, clip_video: Path, duration: float, title: str, text: str, out: Path) -> Thumb:
    frames = sample_frames(clip_video, duration, out.parent / ".frames")
    headline, highlight = make_headline(llm, title, text)
    k = pick_frame(frames)
    t, frame = frames[k]
    compose(frame, headline, highlight, out)
    for f in (out.parent / ".frames").glob("*.jpg"):
        f.unlink()
    (out.parent / ".frames").rmdir()
    return Thumb(headline, highlight, t, out)
