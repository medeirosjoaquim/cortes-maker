# cortes-maker: TODO

Status as of 2026-12-11. `[x]` done, `[ ]` open.

## Next up

- [ ] **Phone-verify the channel** (Joaquim, ~2 min), then run `npm run yt -- thumbnail ../output` to put the designed thumbnails on the clips already live
- [ ] **Schedule the first public release** in the dashboard (http://localhost:8088) and check that it goes public on time
- [ ] **Reconnect before the token expires** (≈ 2026-12-18): `youtube-uploader/connect-link.sh`
- [ ] Keep the scheduler running across reboots (systemd user service)
- [ ] Housekeeping: `RESUME.md` and the leftover downloads (see the bottom)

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
- [ ] Review the clickbait headlines about real people before publishing (code blocks invented names/numbers but not exaggerated framing like "eles mentiram…"). One is already public: "O PT não toca no sistema" (`output/o-pt-fara…/clip_01`), published by Joaquim on 2026-12-11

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
- [x] `scripts/html-grep.py`: print the parts of a saved HTML page around given keywords (used to read Google's docs)
- [ ] Run a real full cycle and a thumbnail regeneration through the TUI (only navigation and cancel paths were tested)

### Robustness
- [x] Fail fast when a 4-bit model has no CUDA GPU (instead of hours on CPU)
- [x] `clip.txt` thumbnail block replaced cleanly on re-runs
- [ ] After kernel updates, the NVIDIA module for the new kernel must be installed (`linux-modules-nvidia-595-open-$(uname -r)`), or the GPU disappears. Consider a `nvidia-smi` check in the TUI header

## YouTube uploader (Node.js + Nango, `youtube-uploader/`): connected, first clips live

### Open
- [ ] **Phone-verify the channel.** Only Joaquim can, as the channel's primary owner switched to CortesFatiadosBR: YouTube Studio → Settings → Channel → Feature eligibility → Verify phone number (or youtube.com/verify; one phone number verifies at most 2 channels). Until then YouTube refuses custom thumbnails by API **and** in Studio (`403 forbidden`, domain `youtube.thumbnail`), so `I36O2T6a2Q0` is live with an auto-picked frame. Evidence it's the channel and not the code: `channels.list` returns `longUploadsStatus: "eligible"`, which Google defines as "can unlock after the owner verifies their account", and custom thumbnails sit in that tier. Afterwards: `npm run yt -- thumbnail ../output` sets `thumbnail.jpg` on already-uploaded clips without re-uploading (so far only its refusal path has been exercised)
- [ ] **The first scheduled public release is untested.** Done so far: private upload, `unlisted` through the API, public through Studio. Not yet seen: YouTube flipping a video from private to public at `status.publishAt`
- [ ] **Weekly reconnect, with nothing to remind us.** The Google token comes from an app in Testing mode, so it expires after 7 days (connected 2026-12-11 → expect uploads to fail from ≈ 2026-12-18). Fix: `youtube-uploader/connect-link.sh`, then click through in Firefox. To do: a visible warning in the dashboard once the connection stops working. Permanent fix: publish the app (needs homepage and privacy policy URLs on an owned domain)
- [ ] **The scheduler only runs while `npm run serve` is open** in a terminal (the Nango containers do come back after a reboot). Make it a systemd user service
- [ ] **Vertical (X) clips become Shorts**: no custom thumbnail, and the cover is a video frame. Decide whether to burn a cover frame in, and whether to publish the tweet-card versions instead (`clip_tweet_bottom.mp4` / `clip_tweet_top.mp4`; an option like `--tweet-version bottom`)
- [ ] **Records drift when videos are edited in Studio**: `I36O2T6a2Q0` is public, but its `youtube.json` and its job row still say private. Optional: a `status` sync
- [ ] Small: the scheduler uploads the caption track unnamed (`""`), the CLI names it "Português". Align
- [ ] TUI: an "upload to YouTube" item (the uploader is connected now) and/or a shortcut to the dashboard

### Done, and worth remembering
- [x] **Channel**: https://www.youtube.com/@CortesFatiadosBR (brand account `CortesFatiadosBR`, primary owner johnboxcodes@gmail.com; id `UC6VjlcHHH395HoutKYXQSsA`), connected through Nango on 2026-12-11 (connection `802f7311-…`)
- [x] **Google Cloud, project `cortesfatiados` (free tier)**: YouTube Data API v3 enabled; Auth Platform branding "Cortes Fatiados" (External, logo, support and contact email; no homepage, since youtube.com can't be an authorized domain); OAuth client `nango-local` (Web application, redirect `http://localhost:3003/oauth/callback`), credentials in `nango/google-oauth-client.json` (chmod 600); johnboxcodes@gmail.com is the tester
- [x] **Nango self-hosted** (free, no Nango Cloud account): Docker Compose in `nango/` (Postgres, Redis and `nangohq/nango-server:hosted-0.72.8`; API and dashboard on 127.0.0.1:3003, Connect UI on 127.0.0.1:3009; secrets in `nango/.env`; see `nango/README.md`). The integration `youtube` uses our client id and secret; the mounted `providers/providers.yaml` is patched so the `youtube` template asks for `youtube.upload` + `youtube.force-ssl` (`providers/youtube-scope.patch`)
- [x] **CLI** (`src/`, `npm run yt -- …`): `connect`, `status`, `upload <clip|video>` (`--dry-run`, `--privacy`, `--publish-at`, …) and `thumbnail <clip|video>` (added 2026-12-11: set `thumbnail.jpg` on clips already uploaded, `--force` replaces it). Resumable chunked upload straight to Google, a caption track from `clip.srt`, and a `youtube.json` per clip so nothing is uploaded twice. Tests 4/4, strict typecheck clean
- [x] **Release scheduler** (`server/`, `npm run serve` → http://localhost:8088): Express with a durable SQLite queue (`node:sqlite`, no extra dependencies). The dashboard previews and schedules a clip; the worker uploads `UPLOAD_LEAD_MINUTES` (default 120) before the release time with YouTube's `status.publishAt` set; interrupted uploads resume; failed jobs are retried 3× with backoff; the queue survives restarts. Fixed on 2026-12-11: re-scheduling a cancelled clip no longer hits the `UNIQUE(clip_dir)` constraint, and an error in one request no longer crashes the process
- [x] **Testing mode is enough; publishing the app is not needed.** The early consent failures came from an empty tester list (the "Add users" dialog needs Enter before Save). The brand account consents fine once its owner is a tester
- [x] **First uploads (2026-12-11, through the scheduler)**: `o-pt…/clip_01` → https://www.youtube.com/watch?v=I36O2T6a2Q0 (made public by Joaquim in Studio) and the vertical X clip `2131091826748665856-…/clip_03` → https://www.youtube.com/watch?v=brXTk-V5snc (private, a Short). Both `processed`; captions accepted; the description is the transcript, then "🎬 Trecho de: <source>", then a link to the original: timestamped for YouTube (`&t=<s>`), plain for X posts
- [x] **Public uploads need no audit.** Google dropped the private lock on uploads from un-audited projects (its `videos.insert` reference and quota guide say so). The **Audit and Quota Extension Form** (https://support.google.com/youtube/contact/yt_api_form; the `…/yt_api_service` URL is a 404) is only for quota beyond the default; it asks for an https privacy policy URL and a complete upload script or an end-to-end screencast. Caution: an upload with no `status.privacyStatus` now defaults to public; `buildJob` always sets it
- [x] **Quota, per project and day** (checked in Google's docs; had it wrong until 2026-12-11): uploads have their own bucket, **100 per day**; thumbnail (50) and captions (400) share 10,000 units, so about 22 clips a day with both
- [x] README corrected: vertical clips of 3 minutes or less become Shorts

### Gotchas
- Google rejects the automation browser on accounts.google.com consent screens ("This browser or app may not be secure"), so those clicks are Joaquim's, in his own Firefox. `ff-automation/ff.js` and `reset-ff.sh` (gitignored; they hold a copy of the browser cookies) work for console.cloud.google.com
- The self-hosted Connect UI calls Nango Cloud unless its link carries `&apiURL=http%3A%2F%2Flocalhost%3A3003`; `connect-link.sh` adds it and opens the link in Firefox
- Right after a write, `videos.list` can return the previous state for a few seconds; read again before concluding

## Housekeeping
- [x] **Commit and push**: all work is on `origin/main`
- [x] The unused Gemma model: its weights are already gone from the Hugging Face cache (a 1.2 MB stub remains)
- [ ] Delete the leftover downloads: `output/2131091826748665856-*/source_480p.mp4` (25 MB) and `source_incomplete.mp4` (197 MB), and the partial `output/k3-*/source.f399.mp4.part` (8 MB; the complete `source.mp4` is next to it)
- [ ] `RESUME.md` is stale (describes the Qwen3.5-2B / LFM era); delete it or replace it with a pointer to this file (it's gitignored)
- [ ] Burn captions and/or calls to action into the clips (the original spec's goal for `clip.txt`/`clip.srt`): today only the `ffmpeg -vf subtitles=clip.srt` one-liner in the README
