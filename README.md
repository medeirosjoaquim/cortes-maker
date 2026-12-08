# cortes-maker

Turn a long video (podcast, interview, live) into short highlight clips ("cortes"). Each clip comes with a description file, burn-in captions and a catchy thumbnail. Everything runs locally.

```bash
.venv/bin/python -m cortes_maker "https://www.youtube.com/watch?v=..." --lang pt
```

## Pipeline

1. **Transcript.** `yt-dlp` fetches a timestamped subtitle track: manual subtitles first, then the video's original-language auto captions. **If there is no timestamped transcript, it aborts (exit code 2) before downloading any video.**
2. **Sentences.** The timed words are grouped into sentences, using punctuation, pauses and speaker changes (`>>` in YouTube captions). Sound tags like `(Risos)` / `[Música]` are dropped.
3. **Clip selection.** [`desert-ant-labs/clips`](https://huggingface.co/desert-ant-labs/clips) scores the sentences and picks the best non-overlapping spans. It uses the LiteRT selector and scorer, on CPU.
4. **Edge fix.** The model picks spans by quality, not completeness, so the edges are adjusted:
   - the end extends past unfinished sentences and over connectives ("mesmo assim", "então", "mas"…);
   - if a clip would end mid-sentence because the speaker was interrupted, it backs up to the last finished sentence;
   - the start pulls in the setup sentence and never crosses a speaker change;
   - a small local LLM can also check where the thought starts and ends.
5. **Cut.** The video is downloaded once and kept (`output/<video>/source.mp4`), so re-runs never download it again. `ffmpeg` cuts each clip with frame-accurate re-encoding.
6. **Thumbnail.**
   - Frame: the sharpest frames are sampled, and the one with the biggest sharp face wins (OpenCV face detector).
   - Headline: the small LLM writes several candidates, and the one best grounded in what was actually said is kept.
   - Layout: Pillow composes a 1280×720 image with bold outlined text (Anton font) and one highlighted word.

## Setup

Requires Python 3.12, [uv](https://github.com/astral-sh/uv) and `ffmpeg` on PATH. An NVIDIA GPU is optional: it is used for the LLM if present.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv -r requirements.txt
```

Models are downloaded on first use:
- clip selector: `models/clips/`, ~570 MB;
- `LiquidAI/LFM2.5-350M`: Hugging Face cache, ~680 MB;
- Anton font: `assets/fonts/`.

## Usage

```bash
.venv/bin/python -m cortes_maker URL [options]
```

| option | default | |
|---|---|---|
| `--lang` | video's language | transcript language, e.g. `pt`, `pt-BR`, `en` |
| `--limit N` | 10 | max clips (`0` = decide from video length) |
| `--min-percentile` | 0 | drop lower-ranked clips (0–1) |
| `--max-height` | 1080 | download resolution cap |
| `--no-llm` | off | skip the LLM: rule-based edges only, no thumbnails |
| `--llm-model` | `LiquidAI/LFM2.5-350M` | any Hugging Face chat model that runs with transformers |
| `--delete-source` | off | delete the full video after cutting (kept by default) |
| `--out` | `output/` | output folder |

## Output

```
output/<videoid>-<title-slug>/
  source.mp4             full video (kept; re-runs reuse it)
  transcript.json        timed sentences
  clips.json             all clips: times in source, score, sentence range, hook, text, thumbnail text
  clip_01/               ranked best first
    clip.mp4
    clip.txt             source, timestamps, score, thumbnail text, hook, transcript, per-sentence timeline
    clip.srt             short caption cues relative to the clip start
    thumbnail.jpg        1280x720
```

Burn the captions in:
```bash
ffmpeg -i clip.mp4 -vf subtitles=clip.srt -c:a copy clip_captioned.mp4
```

## Code

| file | what |
|---|---|
| `cortes_maker/cli.py` | CLI and orchestration, ffmpeg cutting, `clip.txt` / `clip.srt` |
| `cortes_maker/transcript.py` | yt-dlp subtitle selection, json3/srv3/vtt/srt parsing, sentence building, video download |
| `cortes_maker/clips_model.py` | Python port of the Clips pipeline: RDTK tokenizer, LiteRT graphs, candidate ranking |
| `cortes_maker/boundaries.py` | clip edge refinement (rules plus optional LLM) |
| `cortes_maker/llm.py` | small local LLM wrapper (transformers) |
| `cortes_maker/thumbnail.py` | frame picking, headline generation, thumbnail layout |

## Caveats

- **Clip-selection model.**
  - It ships no Python SDK; `clips_model.py` ports the reference pipeline (adapted from the `Whalestale/clips-demo` HF Space).
  - Its LiteRT build has no published quality evaluation, and it was evaluated mostly on English. Its hook/payoff features are English regexes, kept as trained.
- **Scores.** `score` is a raw model score, comparable only within one video. `percentile` is rank-based.
- **Headlines.** Thumbnail headlines from a 350M model are hit or miss: they can have grammar slips or be vague.
- **Licenses.**
  - Clips model: Desert Ant Labs Source-Available (a commercial license is required at scale).
  - LFM2.5: LFM Open License 1.0.
  - Anton font: SIL OFL.
- Torch is installed from plain PyPI. The PyPI Linux wheels are CUDA builds that support RTX 50-series GPUs.
