"""Fix clip edges so a corte starts at the beginning of a thought and ends when
the speaker finishes it.

The Clips model picks 3-10 sentence spans by quality, not by completeness, so
an edge often lands mid-argument. Two passes:

1. Heuristics (always): extend past incomplete sentences and over sentences
   that open with a connective ("mesmo assim", "então", "but", ...); never
   cross a speaker change backwards.
2. LLM (optional): ask a local model which following sentence closes the
   thought, and extend to it.
"""

from __future__ import annotations

import re
from typing import Callable, Sequence

from .transcript import Sentence

MAX_CLIP_SEC = 90.0
MAX_EXTEND_END = 6  # sentences
MAX_EXTEND_START = 3
LLM_LOOKAHEAD = 6

# Sentence openers that continue the previous sentence (pt + en).
_CONTINUATION = re.compile(
    r"^(e|mas|porém|porem|entretanto|contudo|todavia|então|entao|aí|ai|daí|dai|porque|pois|"
    r"pelo contrário|pelo contrario|mesmo assim|ainda assim|ou seja|isto é|inclusive|logo|portanto|"
    r"por isso|só que|so que|tanto que|até porque|ate porque|senão|senao|enquanto|que|o que|"
    r"isso|essa|esse|ele|ela|eles|elas|também|tambem|aliás|alias|"
    r"and|but|so|because|which|that|then|or|also|however|this|it)\b[ ,]",
    re.I,
)


def continues(s: Sentence) -> bool:
    return bool(_CONTINUATION.match(s.text.strip(" ,-–—\"'").lower() + " "))


def _dur(sents: Sequence[Sentence], lo: int, hi: int) -> float:
    return sents[hi].end - sents[lo].start


def extend_heuristic(sents: Sequence[Sentence], lo: int, hi: int) -> tuple[int, int]:
    # Start: pull in the setup when the first sentence leans on the previous one.
    for _ in range(MAX_EXTEND_START):
        if lo == 0 or sents[lo].turn:
            break
        if (continues(sents[lo]) or not sents[lo - 1].complete) and _dur(sents, lo - 1, hi) <= MAX_CLIP_SEC:
            lo -= 1
        else:
            break
    # Don't open on a one/two-word filler ("Não.", "Sim.", "Show.").
    while hi - lo >= 3 and len(sents[lo].words) <= 2:
        lo += 1
    # End: keep going while the speaker is mid-sentence or the next one is a continuation.
    for _ in range(MAX_EXTEND_END):
        nxt = hi + 1
        if nxt >= len(sents) or sents[nxt].turn:
            break
        if (not sents[hi].complete or continues(sents[nxt])) and _dur(sents, lo, nxt) <= MAX_CLIP_SEC:
            hi = nxt
        else:
            break
    # Still ending mid-sentence (interrupted, or hit the cap): back up to the last finished sentence.
    back = hi
    while back - lo >= 3 and not sents[back].complete:
        back -= 1
    if sents[back].complete:
        hi = back
    return lo, hi


AskFn = Callable[[str], str]

_PROMPT = """Você está editando um corte (clipe curto) de um vídeo. O corte precisa terminar quando o \
falante CONCLUI o raciocínio, nunca no meio de uma ideia.

Trecho do corte (já incluído):
{clip}

Frases que vêm logo depois, numeradas:
{after}

Pergunta: o raciocínio já está concluído ao fim do trecho? Se sim, responda 0. Se não, responda o \
número da frase seguinte em que o falante conclui a ideia (a menor possível).
Responda apenas com um número."""


def extend_llm(sents: Sequence[Sentence], lo: int, hi: int, ask: AskFn) -> tuple[int, int]:
    after = []
    for k in range(1, LLM_LOOKAHEAD + 1):
        j = hi + k
        if j >= len(sents) or sents[j].turn or _dur(sents, lo, j) > MAX_CLIP_SEC:
            break
        after.append(f"{k}. {sents[j].text}")
    if not after:
        return lo, hi
    clip = " ".join(s.text for s in sents[lo : hi + 1])
    answer = ask(_PROMPT.format(clip=clip, after="\n".join(after)))
    m = re.search(r"\d+", answer)
    k = int(m.group()) if m else 0
    if 0 < k <= len(after):
        hi += k
    return lo, hi


_START_PROMPT = """Você está editando um corte (clipe curto) de um vídeo. O corte precisa COMEÇAR \
onde o falante inicia o raciocínio, para quem assiste entender sem contexto.

Frases que vêm logo antes, numeradas (1 é a mais próxima do início do corte):
{before}

Início atual do corte:
{clip}

Pergunta: o corte já começa no início do raciocínio? Se sim, responda 0. Se não, responda o número \
da frase anterior em que o raciocínio começa (a menor possível).
Responda apenas com um número."""


def extend_llm_start(sents: Sequence[Sentence], lo: int, hi: int, ask: AskFn) -> tuple[int, int]:
    if sents[lo].turn:
        return lo, hi
    before = []
    for k in range(1, MAX_EXTEND_START + 1):
        j = lo - k
        if j < 0 or _dur(sents, j, hi) > MAX_CLIP_SEC:
            break
        before.append(f"{k}. {sents[j].text}")
        if sents[j].turn:
            break
    if not before:
        return lo, hi
    clip = " ".join(s.text for s in sents[lo : min(hi, lo + 3) + 1])
    m = re.search(r"\d+", ask(_START_PROMPT.format(before="\n".join(before), clip=clip)))
    k = int(m.group()) if m else 0
    return (lo - k if 0 < k <= len(before) else lo), hi


def refine(sents: Sequence[Sentence], lo: int, hi: int, ask: AskFn | None = None) -> tuple[int, int]:
    lo, hi = extend_heuristic(sents, lo, hi)
    if ask is not None:
        lo, hi = extend_llm_start(sents, lo, hi, ask)
        lo, hi = extend_llm(sents, lo, hi, ask)
        lo, hi = extend_heuristic(sents, lo, hi)  # the LLM's end may itself be mid-sentence
    return lo, hi
