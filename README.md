# cortes-maker

Turn a long video (podcast, interview, live) into short highlight clips ("cortes"). Each clip comes with a description file, burn-in captions and a catchy thumbnail. Everything runs locally.

```bash
./cortes            # interactive menu
```

The menu (↑/↓ to move, enter to choose, space to tick clips, Ctrl+C to cancel a step) offers:
- **Full cycle for a URL**: transcript → clips → cut → thumbnails. It asks for the URL, language, max clips, download quality (360p–1080p or best) and whether to use the LLM.
- **Thumbnails for a whole video**: pick one of your processed videos.
- **Thumbnails for clip(s)**: pick a video, then tick one or more clips.
- **Tweet versions (X videos)**: make 1080×1920 versions of an X post's clips with the original tweet, either at the bottom or on top (see below).
- **Browse clips**: list a video's clips with duration, start time and headline.

For X links, the full cycle also asks which tweet version to make: at the bottom, on top, both, or none.

Everything is also scriptable without the menu:
```bash
./cortes "https://www.youtube.com/watch?v=..." --lang pt      # full cycle
./cortes thumbs --all output/<video>                          # see "Output" below
```

To publish clips on YouTube, see [`youtube-uploader/`](youtube-uploader/README.md): a Node.js CLI that uses Nango for the Google login and uploads each clip with its title, description, thumbnail and captions.

## Pipeline

1. **Transcript.** `yt-dlp` fetches a timestamped subtitle track: manual subtitles first, then the video's original-language auto captions. **If there is no timestamped transcript, it aborts (exit code 2) before downloading any video.** Works with YouTube and X/Twitter posts (X serves its captions as an HLS playlist of WebVTT segments, which are joined), and any other yt-dlp site that has subtitles.
2. **Sentences.** The timed words are grouped into sentences, using punctuation, pauses and speaker changes (`>>` in YouTube captions). Sound tags like `(Risos)` / `[Música]` are dropped.
3. **Clip selection.** [`desert-ant-labs/clips`](https://huggingface.co/desert-ant-labs/clips) scores the sentences and picks the best non-overlapping spans. It uses the LiteRT selector and scorer, on CPU.
4. **Edge fix.** The model picks spans by quality, not completeness, so the edges are adjusted:
   - the end extends past unfinished sentences and over connectives ("mesmo assim", "então", "mas"…);
   - if a clip would end mid-sentence because the speaker was interrupted, it backs up to the last finished sentence;
   - the start pulls in the setup sentence and never crosses a speaker change;
   - a local LLM (Qwen3 4B, 4-bit) can also check where the thought starts and ends.
5. **Cut.** The video is downloaded once and kept (`output/<video>/source.mp4`), so re-runs never download it again. The resolution cap applies to the short side, so vertical videos come in at 1080×1920, and missing HLS fragments are retried, never silently skipped. Clips that overlap a better-ranked clip by more than 40% after the edge fix are dropped. `ffmpeg` cuts each clip with frame-accurate re-encoding.
6. **Thumbnail.**
   - Frame: the sharpest frames are sampled, and the one with the biggest sharp face wins (OpenCV face detector).
   - Headline:
     1. the LLM summarizes the clip's point in one sentence;
     2. it writes ~16 candidates of 4–7 words, each built around a concrete detail from the clip;
     3. code rejects any candidate with a name or number that is not in the transcript;
     4. the LLM rates each candidate 0–10 on its own, and the top score wins.

     The best extracted phrase from the transcript is the fallback (and the only method with `--no-llm`). All candidates go into `clip.txt`.
   - Layout: Pillow composes the image with bold outlined text (Anton font) and one highlighted word. Landscape sources get 1280×720. Vertical sources (X, Shorts, Reels) get 1080×1920, with the text on a dark band above the area the Shorts controls cover, which also hides captions burned into the source. The crop centers on the detected face.

## Setup

Requires Python 3.12, [uv](https://github.com/astral-sh/uv) and `ffmpeg` on PATH. An NVIDIA GPU is optional: it is used for the LLM if present.

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv -r requirements.txt
```

Models are downloaded on first use:
- clip selector: `models/clips/`, ~570 MB;
- `unsloth/Qwen3-4B-Instruct-2507-bnb-4bit` (Qwen3 4B, 4-bit): Hugging Face cache, 2.65 GB, ~3 GB of GPU memory. 4-bit loading needs a CUDA GPU; on CPU, pass a non-quantized model with `--llm-model`;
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
| `--llm-model` | `unsloth/Qwen3-4B-Instruct-2507-bnb-4bit` | any Hugging Face chat model that runs with transformers |
| `--delete-source` | off | delete the full video after cutting (kept by default) |
| `--out` | `output/` | output folder |

## Output

```
output/<title-slug>/        (a different video with the same title gets <title-slug>-<8-char id>)
  .video_id              which video this folder belongs to, so re-runs reuse it
  source.mp4             full video (kept; re-runs reuse it)
  transcript.json        timed sentences
  clips.json             all clips: times in source, score, sentence range, hook, text, thumbnail text
  clip_01/               ranked best first
    clip.mp4
    clip.txt             source, timestamps, score, thumbnail text, hook, transcript, per-sentence timeline
    clip.srt             short caption cues relative to the clip start
    thumbnail.jpg        1280x720, or 1080x1920 for vertical sources (clip.txt lists the headline candidates)
    clip_tweet_bottom.mp4  X posts: clip on top, original tweet below (--tweet-card / tweetcard)
    clip_tweet_top.mp4     X posts: original tweet on top, clip below (--tweet-card top|both)
```

Redo only the thumbnails for an earlier run (no download, no re-cut). The LLM loads once for the whole batch:
```bash
.venv/bin/python -m cortes_maker thumbs --clip output/<video>/clip_05                # one clip
.venv/bin/python -m cortes_maker thumbs --clip output/<video>/clip_02 --clip output/<video>/clip_07
.venv/bin/python -m cortes_maker thumbs --all output/<video>                         # every clip of a video
.venv/bin/python -m cortes_maker thumbs --all                                        # every video in output/
```
Add `--no-llm` for the rule-based headline only, or `--llm-model <hf id>` to try another model.

Tweet versions, for clips of X posts (also `--tweet-card [bottom|top|both]` on a full run):
```bash
./cortes tweetcard --all output/<video>                   # tweet at the bottom (default)
./cortes tweetcard --clip output/<video>/clip_02 --layout top
./cortes tweetcard --all output/<video> --layout both
```
Both layouts are 1080×1920:
- **`clip_tweet_bottom.mp4`:** the clip fills the top of the frame, cropped around the speaker's face, with the tweet below it. A long tweet runs off the bottom with a fade.
- **`clip_tweet_top.mp4`:** the tweet sits at the top, and the clip below it is fitted over a blurred copy of itself. A long tweet ends with "…". The card is drawn from the tweet's real data (author, @handle, avatar, text exactly as posted, date and likes), fetched from X's public embed endpoint. That needs no login and no browser, but X can change or restrict the endpoint; if the fetch fails, the normal clips are unaffected. The data is saved as `tweet.json` and `tweet_card.png` in the video folder.

Burn the captions in:
```bash
ffmpeg -i clip.mp4 -vf subtitles=clip.srt -c:a copy clip_captioned.mp4
```

## Code

| file | what |
|---|---|
| `cortes` | launcher: no arguments = menu, otherwise the CLI |
| `cortes_maker/tui.py` | interactive menu (questionary) |
| `cortes_maker/cli.py` | CLI and orchestration, ffmpeg cutting, `clip.txt` / `clip.srt` |
| `scripts/hf-download-progress.sh` | live progress of a Hugging Face model download |
| `cortes_maker/transcript.py` | yt-dlp subtitle selection, json3/srv3/vtt/srt parsing, sentence building, video download |
| `cortes_maker/clips_model.py` | Python port of the Clips pipeline: RDTK tokenizer, LiteRT graphs, candidate ranking |
| `cortes_maker/boundaries.py` | clip edge refinement (rules plus optional LLM) |
| `cortes_maker/llm.py` | small local LLM wrapper (transformers) |
| `cortes_maker/tweetcard.py` | X posts: fetch the tweet, draw the card (two styles), compose the tweet videos |
| `cortes_maker/thumbnail.py` | frame picking, headline generation, thumbnail layout |

## Caveats

- **Clip-selection model.**
  - It ships no Python SDK; `clips_model.py` ports the reference pipeline (adapted from the `Whalestale/clips-demo` HF Space).
  - Its LiteRT build has no published quality evaluation, and it was evaluated mostly on English. Its hook/payoff features are English regexes, kept as trained.
- **Scores.** `score` is a raw model score, comparable only within one video. `percentile` is rank-based.
- **Headlines.** Qwen3 4B writes correct, on-topic clickbait in Portuguese. Code rejects invented names and numbers, but not exaggerated framing ("eles mentiram…"), so review headlines about real people before publishing. Generation is random, so each run differs; alternatives are in `thumbnail_candidate_*` in `clip.txt`. Smaller models were tried and were not good enough: LFM2.5-350M couldn't write coherent Portuguese, and Gemma 3 1B was coherent but generic.
- **Licenses.**
  - Clips model: Desert Ant Labs Source-Available (a commercial license is required at scale).
  - Qwen3: Apache-2.0.
  - Anton font: SIL OFL.
- Torch is installed from plain PyPI. The PyPI Linux wheels are CUDA builds that support RTX 50-series GPUs.
