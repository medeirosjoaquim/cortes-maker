"""Clip selection with desert-ant-labs/clips (LiteRT artifacts).

The model ships no Python SDK, only two .tflite graphs (selector + scorer) and a
custom "RDTK" tokenizer container. This is a port of the reference Swift
pipeline, adapted from the `Whalestale/clips-demo` Space (`clips_runtime.py`).

The one change from the reference: clips carry *sentence indices*; real
timestamps come from the transcript, not from a words-per-second estimate.

Stages:
  1. selector - one saliency score per sentence (batch 16, 128-token window)
  2. scorer   - one quality score per candidate span (batch 16, 256-token window)
  3. ranking  - candidate enumeration, weighted interval scheduling, dedupe
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import numpy as np

MODEL_REPO = "desert-ant-labs/clips"
MODEL_REVISION = "v0.1.0"
MODEL_FILES = ("clip_tokenizer.bin", "clips-selector.tflite", "clips-scorer.tflite")

BATCH = 16
SENTENCE_TOKENS = 64  # per-sentence cap the saliency heads were trained at
MIN_SENTENCES = 3
MAX_SENTENCES = 10
LOOKBACK = 8
LOOKAHEAD = 14
JACCARD_MAX = 0.5
WORDS_PER_SECOND = 2.5
SPACE = "▁"


def ensure_model(model_dir: Path) -> Path:
    """Download the model files into `model_dir` if they are missing."""
    missing = [f for f in MODEL_FILES if not (model_dir / f).exists()]
    if missing:
        from huggingface_hub import hf_hub_download

        print(f"[model] downloading {', '.join(missing)} (~570 MB first time)...", file=sys.stderr)
        for f in missing:
            hf_hub_download(MODEL_REPO, f, revision=MODEL_REVISION, local_dir=str(model_dir))
    return model_dir


# --------------------------------------------------------------------------
# Tokenizer: XLM-R SentencePiece unigram in the "RDTK" container
#   "RDTK" | 1 byte | i32 unk | i32 bos | i32 eos | i32 count
#   | f32 score * count | u16 length * count | piece bytes back to back
# --------------------------------------------------------------------------


class Tokenizer:
    def __init__(self, data: bytes):
        if len(data) < 21 or data[:4] != b"RDTK":
            raise ValueError("not an RDTK tokenizer container")
        self.unk_id, self.bos_id, self.eos_id, count = np.frombuffer(data, "<i4", 4, 5).tolist()
        offset = 21
        self.scores = np.frombuffer(data, "<f4", count, offset).astype(np.float64)
        offset += 4 * count
        lengths = np.frombuffer(data, "<u2", count, offset)
        offset += 2 * count

        self.pieces: dict[bytes, int] = {}
        max_chars = 1
        for piece_id, length in enumerate(lengths.tolist()):
            chunk = data[offset : offset + length]
            offset += length
            self.pieces.setdefault(chunk, piece_id)
            max_chars = max(max_chars, len(chunk.decode("utf-8", "replace")))
        if offset != len(data):
            raise ValueError("trailing bytes in RDTK container")
        self.max_len = min(max_chars, 32)
        self.unk_penalty = float(self.scores.min()) - 10.0

    @classmethod
    def load(cls, path: Path) -> "Tokenizer":
        return cls(Path(path).read_bytes())

    @staticmethod
    def _normalize(text: str) -> str:
        text = re.sub(r" +", " ", unicodedata.normalize("NFKC", text)).strip(" ")
        return SPACE + text.replace(" ", SPACE)

    def tokenize(self, text: str) -> list[int]:
        """Viterbi-optimal unigram segmentation (content ids, no bos/eos)."""
        norm = self._normalize(text)
        n = len(norm)
        utf8 = norm.encode("utf-8")
        span = [0] * (n + 1)
        for i, ch in enumerate(norm):
            span[i + 1] = span[i] + len(ch.encode("utf-8"))

        best = [-1e18] * (n + 1)
        best[0] = 0.0
        back_pos = [-1] * (n + 1)
        back_id = [-1] * (n + 1)
        for i in range(1, n + 1):
            for j in range(max(0, i - self.max_len), i):
                pid = self.pieces.get(utf8[span[j] : span[i]])
                if pid is not None:
                    s = best[j] + self.scores[pid]
                    if s > best[i]:
                        best[i], back_pos[i], back_id[i] = s, j, pid
            s = best[i - 1] + self.unk_penalty
            if s > best[i]:
                best[i], back_pos[i], back_id[i] = s, i - 1, self.unk_id

        ids: list[int] = []
        i = n
        while i > 0:
            ids.append(back_id[i])
            i = back_pos[i]
        ids.reverse()
        return ids

    def encode(self, text: str, max_length: int) -> list[int]:
        ids = [self.bos_id] + self.tokenize(text) + [self.eos_id]
        return ids if len(ids) <= max_length else ids[: max_length - 1] + [self.eos_id]


# --------------------------------------------------------------------------
# Discourse features: exact port of the training features (English cues).
# Kept as trained; changing them would feed the heads off-distribution.
# --------------------------------------------------------------------------

_HOOK_RE = [re.compile(p, re.I) for p in (
    r"\bhere'?s\b", r"nobody", r"most people", r"the (mistake|secret|truth|problem|reason)",
    r"\bwhat if\b", r"\bwhy\b", r"\bhow (to|i|we|you)\b", r"\?",
    r"\b(never|always|everyone|no one|nobody)\b", r"\b(biggest|worst|best|craziest|first|only|most)\b",
)]
_PAYOFF_RE = [re.compile(p, re.I) for p in (
    r"\bso\b", r"that'?s why", r"the point", r"which means", r"turns out", r"the result",
)]


def discourse_features(sentence: str, position: float) -> list[float]:
    text = sentence.lower()
    hooks = float(sum(1 for p in _HOOK_RE if p.search(text)))
    payoffs = float(sum(1 for p in _PAYOFF_RE if p.search(text)))
    ends_q = 1.0 if text.rstrip().endswith("?") else 0.0
    digit_ratio = sum(1 for ch in text if ch.isnumeric()) / (len(text) + 1)
    return [position, hooks, payoffs, ends_q, digit_ratio]


# --------------------------------------------------------------------------
# LiteRT graphs. Inputs are positional: args_0=ids, args_1=mask, (args_2=disc)
# --------------------------------------------------------------------------


class _Graph:
    def __init__(self, path: Path, threads: int):
        from ai_edge_litert.interpreter import Interpreter

        self.it = Interpreter(model_path=str(path), num_threads=threads)
        self.runner = self.it.get_signature_runner("serving_default")
        ins = self.runner.get_input_details()
        self.input_names = sorted(ins, key=lambda n: int(n.rsplit("_", 1)[1]))  # args_0, args_1, ...
        self.dtypes = {n: np.dtype(ins[n]["dtype"]) for n in ins}
        self.width = int(ins[self.input_names[0]]["shape"][1])
        self.output_names = list(self.runner.get_output_details())

    def run(self, feeds: list[np.ndarray]) -> dict[str, np.ndarray]:
        return self.runner(**{n: v.astype(self.dtypes[n]) for n, v in zip(self.input_names, feeds)})


class ClipsModel:
    def __init__(self, model_dir: Path, threads: int | None = None):
        threads = threads or os.cpu_count() or 4
        self.tok = Tokenizer.load(model_dir / "clip_tokenizer.bin")
        self.selector = _Graph(model_dir / "clips-selector.tflite", threads)
        self.scorer = _Graph(model_dir / "clips-scorer.tflite", threads)
        names = self.selector.output_names
        self._sal = next((n for n in names if "saliency" in n), sorted(names)[0])
        self._score = self.scorer.output_names[0]
        self._check_ids_order()

    def _check_ids_order(self) -> None:
        """A scorer with ids/mask swapped gives every input the same score."""
        a, b = self.score_spans([
            "The single biggest mistake most people make is waiting for permission.",
            "Um, I mean, it's like, you know, the usual kind of thing people say.",
        ])
        if a == b:
            raise RuntimeError(f"scorer is degenerate ({a:.4f} for both probes): ids/mask order is wrong")

    def _batch(self, texts: Sequence[str], width: int, cap: int) -> tuple[np.ndarray, np.ndarray]:
        ids = np.zeros((BATCH, width), np.int64)
        mask = np.zeros((BATCH, width), np.int64)
        for r, text in enumerate(texts):
            toks = self.tok.encode(text, min(cap, width))
            ids[r, : len(toks)] = toks
            mask[r, : len(toks)] = 1
        return ids, mask

    def saliency(self, sentences: Sequence[str]) -> np.ndarray:
        n = len(sentences)
        out = np.zeros(n)
        for start in range(0, n, BATCH):
            rows = sentences[start : start + BATCH]
            ids, mask = self._batch(rows, self.selector.width, SENTENCE_TOKENS)
            disc = np.zeros((BATCH, 5), np.float32)
            for r, s in enumerate(rows):
                disc[r] = discourse_features(s, (start + r) / max(n, 1))
            res = self.selector.run([ids, mask, disc])[self._sal]
            out[start : start + len(rows)] = np.asarray(res, np.float64).reshape(BATCH, -1)[: len(rows), 0]
        return out

    def score_spans(self, texts: Sequence[str], progress: bool = False) -> np.ndarray:
        n = len(texts)
        out = np.zeros(n)
        for start in range(0, n, BATCH):
            rows = texts[start : start + BATCH]
            ids, mask = self._batch(rows, self.scorer.width, self.scorer.width)
            res = self.scorer.run([ids, mask])[self._score]
            out[start : start + len(rows)] = np.asarray(res, np.float64).reshape(-1)[: len(rows)]
            if progress:
                print(f"\r[clips] scoring candidates {min(start + BATCH, n)}/{n}", end="", file=sys.stderr)
        if progress:
            print(file=sys.stderr)
        return out


# --------------------------------------------------------------------------
# Ranking: port of Pipeline.swift
# --------------------------------------------------------------------------


def budget_for(sentences: Sequence[str]) -> int:
    minutes = sum(max(1, len(s.split())) for s in sentences) / WORDS_PER_SECOND / 60
    return 8 if minutes < 5 else 11 if minutes < 10 else 13 if minutes < 30 else 14


def enumerate_candidates(count: int, saliency: np.ndarray, budget: int) -> list[tuple[int, int]]:
    order = sorted(range(count), key=lambda i: (-float(saliency[i]), i))
    seen: set[tuple[int, int]] = set()
    for anchor in order[: max(budget * 4, 12)]:
        for lo in range(max(0, anchor - LOOKBACK), anchor + 1):
            for hi in range(anchor, min(count, anchor + LOOKAHEAD + 1)):
                if MIN_SENTENCES <= hi - lo + 1 <= MAX_SENTENCES:
                    seen.add((lo, hi))
    return sorted(seen)


def select_non_overlapping(spans: Sequence[tuple[int, int, float]], budget: int) -> list[tuple[int, int, float]]:
    """Weighted interval scheduling with at most `budget` clips."""
    if not spans or budget <= 0:
        return []
    ordered = sorted(spans, key=lambda s: (s[1], s[0]))
    n, eps = len(ordered), 1e-6
    prev = []
    for i in range(n):
        j = i - 1
        while j >= 0 and ordered[j][1] >= ordered[i][0]:
            j -= 1
        prev.append(j)

    dp = np.full((n + 1, budget + 1), -np.inf)
    take = np.zeros((n + 1, budget + 1), bool)
    dp[0, :] = 0.0
    for i in range(1, n + 1):
        p = prev[i - 1] + 1
        for k in range(budget + 1):
            skip = dp[i - 1, k]
            use = dp[p, k - 1] + ordered[i - 1][2] if k >= 1 and np.isfinite(dp[p, k - 1]) else -np.inf
            if use > skip + eps:
                dp[i, k], take[i, k] = use, True
            else:
                dp[i, k] = skip

    totals = dp[n]
    best = float(np.max(totals))
    k = next(k for k in range(budget + 1) if totals[k] >= best - eps)
    chosen, i = [], n
    while i > 0 and k > 0:
        if take[i, k]:
            chosen.append(ordered[i - 1])
            k -= 1
            i = prev[i - 1] + 1
        else:
            i -= 1
    return chosen[::-1]


def dedupe(spans: Sequence[tuple[int, int, float]], sentences: Sequence[str]) -> list[tuple[int, int, float]]:
    kept, kept_words = [], []
    for lo, hi, score in spans:
        words = {w for i in range(lo, hi + 1) for w in sentences[i].split()}
        if all(len(words & o) / max(1, len(words | o)) <= JACCARD_MAX for o in kept_words):
            kept.append((lo, hi, score))
            kept_words.append(words)
    return kept


@dataclass
class RankedSpan:
    rank: int
    lo: int  # first sentence index (inclusive)
    hi: int  # last sentence index (inclusive)
    score: float  # 1..5, not calibrated across videos
    percentile: float  # rank-based, 1.0 = best clip of this video


class Clips:
    def __init__(self, model_dir: Path, threads: int | None = None):
        self.model = ClipsModel(ensure_model(model_dir), threads)

    def select(self, sentences: Sequence[str], limit: int | None = 10) -> list[RankedSpan]:
        if len(sentences) < MIN_SENTENCES:
            return []
        print(f"[clips] saliency over {len(sentences)} sentences...", file=sys.stderr)
        saliency = self.model.saliency(sentences)
        budget = budget_for(sentences) if limit is None else max(1, limit)
        candidates = enumerate_candidates(len(sentences), saliency, budget)
        if not candidates:
            return []
        texts = [" ".join(sentences[lo : hi + 1]) for lo, hi in candidates]
        scores = self.model.score_spans(texts, progress=True)
        spans = [(lo, hi, float(s)) for (lo, hi), s in zip(candidates, scores)]
        chosen = dedupe(select_non_overlapping(spans, budget), sentences)
        chosen.sort(key=lambda s: -s[2])
        m = len(chosen)
        return [
            RankedSpan(i + 1, lo, hi, score, 1.0 - i / (m - 1) if m > 1 else 1.0)
            for i, (lo, hi, score) in enumerate(chosen)
        ]
