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
VERTICAL = (1080, 1920)  # Shorts / Reels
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
    candidates: list[str]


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

# --- Headline: extract phrases the speaker actually said, let the LLM only pick one ---

_FILLER_START = re.compile(
    r"^(veja|olha|então|entao|e aí|e ai|aí|ai|e|mas|né|tipo|assim|bom|bem|enfim|inclusive|porque|"
    r"so|and|but|well|now|you know)[,]?\s+", re.I)
# Tag questions ("..., né?") are not real questions: drop the tag AND its "?".
_FILLER_END = re.compile(r"[,]?\s*\b(né|viu|sabe|entendeu|certo|beleza|tá|ta|right|you know)\s*[?!.]*$", re.I)
_BAD_START = re.compile(r"^(?!o que\b)(de|do|da|dos|das|no|na|nos|nas|que|se|com|para|pra|por|pelo|pela|como|"
                        r"ou|sem|em|ao|à|of|to|in|on|with|for|if|or)\b", re.I)
_BAD_END = re.compile(r"\b(de|do|da|que|para|pra|com|o|a|os|as|um|uma|e|ou|em|no|na|se|por|mas|the|of|to|and|or)$",
                      re.I)
_STRONG = re.compile(
    r"\b(mais|maior|maiores|pior|piores|melhor|melhores|nunca|ninguém|todo mundo|sempre|genia\w*|"
    r"verdade\w*|mentira\w*|segredo\w*|erro|problema\w*|crise|fim|morte|ódio|medo|dinheiro|milh(ão|ões)|"
    r"bilh(ão|ões)|histór\w*|absurd\w*|ridícul\w*|impossível|únic\w*|tragédia\w*|desastre\w*|"
    r"escândalo\w*|mito\w*|nobody|never|always|best|worst|biggest|secret|truth|mistake)\b", re.I)
_WEAK = re.compile(r"\b(eh|ah|hum|tipo assim|sei lá|não sei|coisa|negócio)\b", re.I)
_PRONOUN_START = re.compile(r"^(isso|isto|essa|esse|ele|ela|eles|elas|lá|it|this|that|they)\b", re.I)

_GENERIC_Q = re.compile(r"^(não é verdade|não é|né|certo|beleza|entendeu|sabe|concorda|tá|é isso|o que mais|"
                        r"isn't it|right|you know)\??$", re.I)

MIN_HEADLINE_WORDS, MAX_HEADLINE_WORDS = 3, 9


def headline_candidates(text: str, n: int = 6) -> list[str]:
    """Short, punchy phrases from the clip itself: sentences, or clauses of long sentences."""
    pieces: list[tuple[str, bool]] = []  # (text, is_full_sentence)
    for sent in re.split(r"(?<=[.!?])\s+", text):
        pieces.append((sent, True))
        clauses = re.split(r"(?<=[,;:])\s+", sent)
        if len(clauses) > 1:
            pieces += [(c, False) for c in clauses[:-1]]
            # last clause keeps the sentence's ending; for a question it is the real question
            # ("Fulano, o que você aprendeu?" -> "o que você aprendeu?"), so count it as full.
            pieces.append((clauses[-1], sent.endswith("?")))
    seen, scored = set(), []
    for p, full in pieces:
        p = p.strip(" ,;:-")
        for _ in range(3):
            p = _FILLER_START.sub("", p).strip()
        p = _FILLER_END.sub("", p).strip(" ,;:-")
        if p.endswith(","):
            p = p[:-1]
        words = p.split()
        if not MIN_HEADLINE_WORDS <= len(words) <= MAX_HEADLINE_WORDS:
            continue
        if _BAD_START.match(p) or _BAD_END.search(p.rstrip("?!.")) or _GENERIC_Q.match(p.rstrip(". ")):
            continue
        key = p.lower()
        if key in seen:
            continue
        seen.add(key)
        score = (2.0 * p.endswith("?") + 1.0 * len(_STRONG.findall(p)) + 1.0 * bool(re.search(r"\d", p))
                 - 1.5 * len(_WEAK.findall(p)) - 1.0 * bool(_PRONOUN_START.match(p))
                 - 0.1 * abs(len(words) - 6) - 0.75 * (not full))
        scored.append((score, p[0].upper() + p[1:]))
    scored.sort(key=lambda x: -x[0])
    return [p for _, p in scored[:n]]


# --- Headline workflow: understand -> write -> check -> pick (extraction is the fallback) ---

_SYSTEM = ("Você é editor de cortes virais do YouTube no Brasil, especialista em títulos clickbait de "
           "thumbnail: curtos, chocantes, emocionais, que criam curiosidade irresistível. Escreve em português "
           "do Brasil. Pode exagerar o tom, mas nunca inventa fatos, nomes, números ou falas.")

_SUMMARY_PROMPT = """Vídeo: {title}

Trecho do corte (transcrição automática, pode ter erros):
\"\"\"{text}\"\"\"

Em UMA frase curta, qual é a ideia central que o falante defende neste trecho? Responda só a frase."""

_WRITE_PROMPT = """Vídeo: {title}
Ideia central do corte: {summary}

Trecho do corte:
\"\"\"{text}\"\"\"

Escreva 8 títulos CLICKBAIT de thumbnail para este corte, um por linha, sem numeração, sem aspas, sem emoji.
Cada título deve:
- ter de 3 a 7 palavras, em português correto;
- usar uma destas técnicas: lacuna de curiosidade ("ninguém esperava essa resposta"), choque ou polêmica,
  exagero emocional ("destruiu", "humilhou", "expôs", "chocou"), segredo revelado ("a verdade sobre..."),
  falar direto com quem assiste ("você não sabia disso");
- ser sobre o ponto principal que o falante defende no trecho, sem inventar fatos, nomes ou números;
- usar uma estrutura diferente em cada linha (não comece vários títulos com as mesmas palavras).
Escreva apenas os títulos, nada mais.

Exemplos de títulos clickbait de outros vídeos (só o estilo; não copie as palavras):
Ele expôs o jogo dos bancos
Ninguém esperava essa resposta sobre o Lula
O mercado não quer que você saiba disso
Essa frase deixou o estúdio calado
10 anos de lucro e o salário parado"""

_RATE_PROMPT = """Trecho do corte:
\"\"\"{text}\"\"\"

Título proposto para a thumbnail: {cand}

Dê uma nota de 0 a 10 para o poder de clique deste título: ele é chocante ou cria curiosidade
irresistível, está em português correto e tem a ver com o assunto do trecho? Responda só o número."""

_LIST_PREFIX = re.compile(r"^\s*(\d+[.)\-:]|[-*•])\s*")


def _content_ok(cand: str, text: str) -> bool:
    """Reject invented names/numbers: every number and capitalized word (except the first) must be in the clip."""
    src = text.lower()
    words = re.findall(r"\w+", cand)
    for i, w in enumerate(words):
        if re.search(r"\d", w) and w not in text:
            return False
        if i > 0 and w[:1].isupper() and not w.isupper() and w.lower() not in src:
            return False
    return True


def _clean(line: str) -> str:
    line = _LIST_PREFIX.sub("", line).strip()
    line = re.sub(r"^(título|titulo|title)\s*\d*\s*[:\-]\s*", "", line, flags=re.I)
    return re.sub(r"[\"“”*#_]", "", line).strip(" .")


def write_headlines(llm: LocalLLM, title: str, text: str) -> tuple[str, list[str]]:
    """Steps 1-3: summarize, write candidates, filter. Returns (summary, valid candidates)."""
    clip = text[:1800]
    summary = llm.ask(_SUMMARY_PROMPT.format(title=title, text=clip), max_new_tokens=60, system=_SYSTEM)
    summary = summary.split("\n")[0].strip()
    seen, out = set(), []
    for temp in (0.7, 1.0):  # two passes for variety
        raw = llm.ask(_WRITE_PROMPT.format(title=title, summary=summary, text=clip), max_new_tokens=160,
                      sample=True, temperature=temp, system=_SYSTEM)
        for line in raw.split("\n"):
            c = _clean(line)
            n = len(c.split())
            if not 3 <= n <= 8 or c.lower() in seen or c.endswith(":"):
                continue
            if _BAD_END.search(c.rstrip("?!.")) or not _content_ok(c, text):
                continue
            seen.add(c.lower())
            out.append(c)
    return summary, out


def make_headline(llm: LocalLLM | None, title: str, text: str) -> tuple[str, str, list[str]]:
    """Generated headline when an LLM is available, else the best extracted phrase.

    Candidates are rated one at a time (0-10), which avoids the position bias of
    "pick a number from this list" that small models show.
    """
    extracted = headline_candidates(text) or [" ".join(text.split()[:6])]
    if llm is None:
        return extracted[0], _pick_highlight(extracted[0], ""), extracted
    _, written = write_headlines(llm, title, text)
    pool = written + extracted[:1]
    scored = []
    for c in pool:
        m = re.search(r"\d+", llm.ask(_RATE_PROMPT.format(text=text[:1500], cand=c), max_new_tokens=4,
                                       system=_SYSTEM))
        r = min(int(m.group()), 10) if m else 0
        scored.append((r + 0.1 * bool(re.search(r"\d", c)) - 0.3 * max(0, len(c.split()) - 7)
                       - 0.5 * (len(c.split()) < 3), c))
    scored.sort(key=lambda x: -x[0])
    best = scored[0][1] if scored else extracted[0]
    return best, _pick_highlight(best, ""), [c for _, c in scored]


def _pick_highlight(headline: str, wanted: str) -> str:
    words = [w.strip(".,!?:;") for w in headline.split()]
    if wanted and wanted.upper() in (w.upper() for w in words):
        return wanted
    nums = [w for w in words if re.search(r"\d", w)]
    if nums:
        return nums[0]
    names = [w for w in words[1:] if w[:1].isupper() and len(w) > 2]  # proper nouns grab attention
    if names:
        return names[0]
    strong = [w for w in words if _STRONG.fullmatch(w)]
    return strong[0] if strong else max(words, key=len, default="")


_CASCADE = None


def _faces(img: Image.Image, long_side: int = 640) -> tuple[list[tuple[int, int, int, int]], float, "object"]:
    """Faces as (x, y, w, h) in the ORIGINAL image's pixels, plus the scale used and the gray image.

    The frame is downscaled keeping its aspect ratio (vertical video must not be squashed)."""
    import cv2
    import numpy as np

    global _CASCADE
    if _CASCADE is None:
        _CASCADE = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    scale = long_side / max(img.size)
    small = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))))
    gray = cv2.cvtColor(np.asarray(small), cv2.COLOR_RGB2GRAY)
    found = _CASCADE.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6, minSize=(40, 40))
    faces = [tuple(int(v / scale) for v in f) for f in found]
    return faces, scale, gray


def pick_frame(frames: list[tuple[float, Image.Image]]) -> int:
    """Prefer frames with a large, sharp face; fall back to overall sharpness."""
    import cv2

    def score(img: Image.Image) -> float:
        faces, scale, gray = _faces(img)
        sharp = cv2.Laplacian(gray, cv2.CV_64F).var()
        if not faces:
            return sharp / 1000.0
        x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
        sx, sy, sw, sh = (int(v * scale) for v in (x, y, w, h))
        face_sharp = cv2.Laplacian(gray[sy : sy + sh, sx : sx + sw], cv2.CV_64F).var()
        return 10.0 + (w * h) / (img.width * img.height) * 100 + face_sharp / 200.0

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


def thumb_size(frame: Image.Image) -> tuple[int, int]:
    """Vertical sources get a vertical (Shorts) thumbnail; everything else 16:9."""
    return VERTICAL if frame.height > frame.width else (W, H)


def _cover(img: Image.Image, size: tuple[int, int]) -> tuple[Image.Image, tuple[int, int, int, int] | None]:
    """Scale to fill `size`, crop around the biggest face (centered crop if none).

    Returns the crop and the face box (x, y, w, h) in the crop's pixels, or None."""
    tw, th = size
    scale = max(tw / img.width, th / img.height)
    faces, _, _ = _faces(img)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    face = max(faces, key=lambda f: f[2] * f[3]) if faces else None
    if face:
        x, y, w, h = (v * scale for v in face)
        cx, cy = x + w / 2, y + h / 2
        # face horizontally centered; vertically in the upper part so the text below doesn't cover it
        left = cx - tw / 2
        top = cy - th * (0.30 if th > tw else 0.38)
    else:
        left, top = (img.width - tw) / 2, (img.height - th) / 2
    left = int(min(max(left, 0), img.width - tw))
    top = int(min(max(top, 0), img.height - th))
    box = None
    if face:
        box = (int(x - left), int(y - top), int(w), int(h))
    return img.crop((left, top, left + tw, top + th)), box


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


def _layout_text(words: list[str], max_w: int, max_lines: int, size: int, min_size: int = 40):
    path = _font_path()
    while True:
        font = ImageFont.truetype(path, size)
        lines = _wrap(words, font, max_w)
        if len(lines) <= max_lines or size <= min_size:
            return font, lines, size
        size -= 4


def compose(frame: Image.Image, headline: str, highlight: str, out: Path) -> None:
    tw, th = thumb_size(frame)
    vertical = th > tw
    img, face = _cover(frame, (tw, th))
    img = ImageEnhance.Contrast(img).enhance(1.15)
    img = ImageEnhance.Color(img).enhance(1.25)

    words = headline.upper().split()
    hl = highlight.upper()
    margin = int(tw * 0.06)
    font, lines, size = _layout_text(words, tw - 2 * margin, 3, int(tw * (0.10 if vertical else 0.094)))
    line_h = int(size * 1.1)
    block_h = line_h * len(lines)
    stroke = max(4, size // 14)

    if vertical:
        # Under the face, but above the bottom ~20% that the Shorts UI covers.
        # As low as the Shorts UI allows (bottom ~20%): keeps clear of the face and covers captions
        # burned into the source, which usually sit at 70-80% of the height. If that would hit the chin,
        # move up to just below it.
        top = int(th * 0.80) - block_h
        if face:
            chin = int(face[1] + face[3] * 1.15)
            if top < chin:
                top = min(chin, int(th * 0.86) - block_h)
        # Band only around the text block, with soft fades (also hides burned-in captions right there).
        pad, fade = int(size * 0.45), int(size * 0.9)
        b0, b1 = top - pad, top + block_h + pad
        b1 = max(b1, int(th * 0.86))  # cover the zone where uploaders burn captions (~70-86% height)
        grad = Image.new("L", (1, th))
        for y in range(th):
            if b0 <= y <= b1:
                f = 1.0
            elif b0 - fade <= y < b0:
                f = (y - (b0 - fade)) / fade
            elif b1 < y <= b1 + fade:
                f = 1.0 - (y - b1) / fade
            else:
                f = 0.0
            grad.putpixel((0, y), int(248 * f ** 1.3))
    else:
        top = th - 50 - block_h
        grad = Image.new("L", (1, th))
        for y in range(th):
            grad.putpixel((0, y), int(230 * max(0.0, (y / th - 0.35) / 0.65) ** 1.4))
    img = Image.composite(Image.new("RGB", (tw, th), (0, 0, 0)), img, grad.resize((tw, th)))

    draw = ImageDraw.Draw(img)
    y = top
    for line in lines:
        line_w = font.getlength(" ".join(line))
        x = (tw - line_w) / 2 if vertical else margin  # vertical: centered text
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
    headline, highlight, cands = make_headline(llm, title, text)
    k = pick_frame(frames)
    t, frame = frames[k]
    compose(frame, headline, highlight, out)
    for f in (out.parent / ".frames").glob("*.jpg"):
        f.unlink()
    (out.parent / ".frames").rmdir()
    return Thumb(headline, highlight, t, out, cands)


def regenerate(targets: dict[Path, set[str] | None], use_llm: bool = True, llm_model: str | None = None) -> None:
    """Redo thumbnails without re-downloading or re-cutting.

    `targets` maps an output/<video> folder to the clip folder names to redo (None = all its clips).
    The LLM is loaded once for everything.
    """
    llm = None
    if use_llm:
        from .llm import DEFAULT_MODEL, LocalLLM as _LLM

        llm = _LLM(llm_model or DEFAULT_MODEL)
    for out_dir, only in targets.items():
        data = json.loads((out_dir / "clips.json").read_text(encoding="utf-8"))
        known = {c["dir"] for c in data["clips"]}
        missing = (only or set()) - known
        if missing:
            print(f"[thumb] {out_dir.name}: not in clips.json, skipped: {', '.join(sorted(missing))}", file=sys.stderr)
        for c in data["clips"]:
            if only is not None and c["dir"] not in only:
                continue
            d = out_dir / c["dir"]
            th = make_thumbnail(llm, d / "clip.mp4", c["end"] - c["start"], data["source"].get("title", ""),
                                c["text"], d / "thumbnail.jpg")
            c["thumbnail"] = {"text": th.headline, "highlight": th.highlight, "frame_sec": th.frame_time,
                              "candidates": th.candidates}
            _update_clip_txt(d / "clip.txt", th)
            print(f"[thumb] {out_dir.name}/{c['dir']}: {th.headline!r}", file=sys.stderr)
        (out_dir / "clips.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _update_clip_txt(txt: Path, th: Thumb) -> None:
    """Replace the thumbnail_* block in clip.txt (just before the hook section)."""
    lines = [l for l in txt.read_text(encoding="utf-8").split("\n") if not l.startswith("thumbnail_")]
    i = lines.index("hook (first sentence):") if "hook (first sentence):" in lines else len(lines)
    while i > 0 and lines[i - 1] == "" and (i < 2 or lines[i - 2] == ""):  # drop blanks left by older blocks
        del lines[i - 1]
        i -= 1
    lines[i:i] = _thumb_lines(th)
    txt.write_text("\n".join(lines), encoding="utf-8")


def _thumb_lines(th: Thumb) -> list[str]:
    return [f"thumbnail_text: {th.headline}", f"thumbnail_highlight: {th.highlight}",
            f"thumbnail_frame_sec: {th.frame_time:.2f}",
            *[f"thumbnail_candidate_{i}: {c}" for i, c in enumerate(th.candidates, 1)], ""]
