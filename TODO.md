# cortes-maker: TODO

Status as of 2026-12-10. `[x]` done, `[ ]` open.

## Pipeline (Python, `cortes_maker/`)

### Core
- [x] uv venv (Python 3.12) + `requirements.txt`
- [x] yt-dlp: timestamped subtitles (manual first, then the original-language auto captions); **abort if there are none** (exit 2) before downloading any video
- [x] Parse json3 / srv3 / vtt / srt into timed words, then sentences (punctuation, pauses, `>>` speaker turns, `(Risos)`-style sound tags dropped)
- [x] Clip selection with `desert-ant-labs/clips` (Python port of the Swift pipeline, LiteRT on CPU)
- [x] ffmpeg cut; per clip: `clip.mp4`, `clip.txt` (description), `clip.srt` (burn-in captions); `clips.json` and `transcript.json` per video
- [x] The source video is downloaded once and never deleted (`--delete-source` is opt-in); re-runs reuse it

### Clip edges
- [x] Extend past unfinished sentences and over connectives ("mesmo assim", "então", "mas"…); pull in the setup sentence at the start
- [x] Never cross a speaker turn; back up to the last finished sentence when the speaker is interrupted; skip one-word openers
- [x] Optional LLM check of where the thought starts and ends
- [x] Drop clips that overlap a better-ranked clip by more than 40% (needed for short videos)
- [ ] Check whether the LLM edge check actually helps: compare a run with and without `--no-llm` on the same video
- [ ] Tune the overlap threshold (in the Fernanda X video, clips 2 and 3 still share ~18 s; 40% may be too loose)

### Thumbnails
- [x] Frame pick: sharpest frames, then the biggest sharp face (OpenCV Haar cascade)
- [x] Headline workflow: summarize → write candidates → reject invented names/numbers → rate one at a time → pick; extracted line as fallback; all candidates in `clip.txt`
- [x] Clickbait style
- [x] LLM: **Qwen3-4B-Instruct-2507 4-bit** (transformers + bitsandbytes, ~3 GB VRAM) is the default. Tried and dropped: Qwen3.5-2B (too big then), LFM2.5-350M (incoherent), Gemma 3 1B (generic)
- [x] Layout: landscape 1280×720; vertical sources 1080×1920 with a face-centered crop, the headline on a band below the face that also hides captions burned into the source, and clear of the Shorts UI
- [x] `thumbs --clip <dir>` / `thumbs --all [video]` to redo thumbnails without re-cutting
- [ ] **Regenerate the two YouTube videos' thumbnails with Qwen** (they still have the Gemma ones): `./cortes thumbs --all output/D1E_0IahSOA-* output/cDblgZ2uYKg-*`
- [ ] Review the clickbait headlines about real people before publishing (code blocks invented names/numbers but not exaggerated framing like "eles mentiram…")

### Sources
- [x] YouTube
- [x] X/Twitter: subtitles served as an HLS playlist of WebVTT segments; resolution cap on the short side (vertical 1080×1920); HLS fragments retried, never silently skipped
- [x] X tweet versions (1080×1920, tweet card from the public embed endpoint): `clip_tweet_bottom.mp4` (clip fills the top with a face-centered crop, tweet below, long text fades out) and `clip_tweet_top.mp4` (tweet above, clip below over a blurred copy); `--tweet-card [bottom|top|both]`, `tweetcard --layout`, TUI layout question and menu item
- [ ] **Videos without captions** (many X posts, some YouTube): local transcription fallback, e.g. Whisper via transformers (`openai/whisper-large-v3-turbo`, ~1.6 GB) with word timestamps; decide whether it replaces the "abort" rule or is opt-in
- [ ] Tweet card: quote tweets / threads / image-only tweets; ZWJ emoji (👨‍👩‍👧) render as separate parts
- [ ] Use X's per-word caption timings (`<X-word-ms>` tags) instead of spreading words evenly across each cue

### Interface
- [x] `./cortes` launcher; no arguments = TUI (questionary): full cycle, thumbnails for a video / for clip(s), tweet on top, browse clips
- [x] `scripts/hf-download-progress.sh`: live progress of a Hugging Face model download
- [ ] Run a real full cycle and a thumbnail regeneration through the TUI (only navigation and cancel paths were tested)
- [ ] TUI: an "upload to YouTube" item once the uploader is connected

### Robustness
- [x] Fail fast when a 4-bit model has no CUDA GPU (instead of hours on CPU)
- [x] `clip.txt` thumbnail block replaced cleanly on re-runs
- [ ] After kernel updates, the NVIDIA module for the new kernel must be installed (`linux-modules-nvidia-595-open-$(uname -r)`), or the GPU disappears. Consider a `nvidia-smi` check in the TUI header

## YouTube uploader (Node.js + Nango, `youtube-uploader/`)

- [x] Scaffold: TypeScript run directly by Node ≥ 22.18; only runtime dependency `@nangohq/node`
- [x] Commands `connect` (Nango connect link → saves `NANGO_CONNECTION_ID`), `status`, `upload <clip|video>` with `--dry-run`
- [x] Resumable chunked upload straight to Google (retry, resume after a crash), custom thumbnail, `clip.srt` as a pt-BR caption track, `youtube.json` record so clips aren't uploaded twice
- [x] Tests pass (4/4, fake upload server) and the strict typecheck is clean; dry-run works on current clips
- [ ] **Create the YouTube channel** (and verify it by phone at youtube.com/verify, required for custom thumbnails)
- [ ] **Nango account + YouTube integration** (dev environment; Nango's developer app for testing, or your own Google Cloud OAuth client with redirect `https://api.nango.dev/oauth/callback`)
- [ ] `cp .env.example .env`, set `NANGO_API_KEY`, run `npm run yt -- connect` then `npm run yt -- status`
- [ ] First real upload, private, of one clip; check the title, description, thumbnail and captions on YouTube
- [ ] Option to upload a tweet version (`clip_tweet_bottom.mp4` / `clip_tweet_top.mp4`) instead of `clip.mp4` (e.g. `--tweet-version bottom`)
- [ ] Credit link: `?t=<seconds>` only works for YouTube sources; for X links drop it
- [ ] Update its README: vertical X clips of 3 minutes or less **will** become Shorts (it currently says clips are never Shorts)
- [ ] Google Cloud project audit if uploads must be public: videos uploaded through unverified API projects may be locked to private. Check this before relying on `--privacy public`
- [ ] Refresh tokens expire after 7 days while your own Google OAuth app is in Testing mode: re-run `connect`, or publish the app (YouTube scopes need Google verification)

## Housekeeping
- [ ] **Commit and push**: everything since the initial commit is uncommitted (edge fixes, thumbnail workflow, Qwen default, `thumbs`/`tweetcard`, TUI, X support, progress script, `youtube-uploader/`, this file)
- [ ] Delete the unused Gemma model from the Hugging Face cache (958 MB): `unsloth/gemma-3-1b-it-bnb-4bit`
- [ ] Delete the leftover X test downloads: `output/2131091826748665856-*/source_480p.mp4` and `source_incomplete.mp4`
- [ ] `RESUME.md` is stale (describes the Qwen3.5-2B / LFM era); delete it or replace it with a pointer to this file (it's gitignored)
- [ ] Burn captions and/or calls to action into the clips (the original spec's goal for `clip.txt`/`clip.srt`): today only the `ffmpeg -vf subtitles=clip.srt` one-liner in the README
