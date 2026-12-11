# youtube-uploader

Upload cortes-maker clips to YouTube from the command line.
[Nango](https://github.com/NangoHQ/nango) handles the Google OAuth flow and keeps the token fresh. The video bytes go straight to Google using YouTube's resumable upload protocol: chunked, and resumable after a crash or a dropped connection.

Each clip gets:
- **The video:** `clip.mp4`.
- **The title:** the thumbnail headline.
- **The description:** the clip transcript, plus credit to the source video with a link to the exact second the clip starts.
- **The custom thumbnail:** `thumbnail.jpg`.
- **Captions:** `clip.srt` as a pt-BR caption track.

Requires Node ≥ 22.18. It runs the TypeScript directly, with no build step; the only runtime dependency is `@nangohq/node`.

## One-time setup

1. **Nango account.** Sign up at [app.nango.dev](https://app.nango.dev). In the **dev** environment, copy the API key (Environment Settings → API Keys).
2. **YouTube integration in Nango.** Integrations → Add → **YouTube**.
   - **Quickest (testing):** use Nango's own developer OAuth app, so no Google Cloud setup is needed.
   - **Your own Google app (for real use):**
     1. In Google Cloud, create a project and enable **YouTube Data API v3**.
     2. Set up the OAuth consent screen (External; while in *Testing*, add your Google account as a test user).
     3. Create an OAuth client of type **Web application**, with redirect URI `https://api.nango.dev/oauth/callback`.
     4. Paste the client ID and secret into the Nango integration.
   - **Scopes** (on the integration):
     `https://www.googleapis.com/auth/youtube.upload,https://www.googleapis.com/auth/youtube.force-ssl`.
     `youtube.force-ssl` is needed for captions and for reading your channel.
   - Keep the integration's unique key as `youtube`, or put yours in `NANGO_INTEGRATION_ID`.
3. **YouTube channel.** Create it on the Google account you'll connect. To upload custom thumbnails, YouTube requires the channel to be verified (youtube.com/verify, phone).
4. **Configure and connect:**
   ```bash
   cd youtube-uploader
   npm install
   cp .env.example .env              # then set NANGO_API_KEY
   npm run yt -- connect             # prints a link; sign in with Google; saves NANGO_CONNECTION_ID to .env
   npm run yt -- status              # shows which channel uploads will go to
   ```

## Uploading

Paths are relative to where you run the command. From the repo root, use `npm --prefix youtube-uploader run yt -- …`.

```bash
# preview what would be sent (no API calls)
npm run yt -- upload ../output/<video>/clip_05 --dry-run

# one clip, private (the default)
npm run yt -- upload ../output/<video>/clip_05

# every clip of a video, unlisted, with extra tags
npm run yt -- upload ../output/<video> --privacy unlisted --tags "jones manoel,política"

# schedule a public release
npm run yt -- upload ../output/<video>/clip_02 --publish-at 2026-12-20T18:00:00-03:00
```

| option | default | |
|---|---|---|
| `--privacy` | `private` | `private`, `unlisted` or `public` |
| `--publish-at <iso>` | | schedule; the video stays private until then |
| `--lang` | `pt-BR` | video and caption language |
| `--category` | `25` | YouTube category id (25 News & Politics, 22 People & Blogs) |
| `--tags a,b` | | extra tags (`cortes` and parts of the source title are added) |
| `--no-thumbnail`, `--no-captions` | | skip those steps |
| `--force` | | upload again even if already uploaded |
| `--dry-run` | | print title, description, tags and files; no API calls |

### Thumbnails on clips already uploaded

```bash
# a clip went up without its thumbnail (e.g. the channel wasn't phone-verified yet): no re-upload
npm run yt -- thumbnail ../output/<video>            # every uploaded clip of that video
npm run yt -- thumbnail ../output/<video>/clip_01    # one clip; --force replaces the current one
```

YouTube refuses custom thumbnails, by API and in YouTube Studio, until the channel is phone-verified (`403 forbidden`, "doesn't have permissions to upload and set custom video thumbnails"). Do it as the channel's primary owner, switched to the channel: **YouTube Studio → Settings → Channel → Feature eligibility → Verify phone number** (or youtube.com/verify). A phone number verifies at most 2 channels.

After a successful upload, the clip folder gets `youtube.json` with the video id and URL, and later runs skip that clip. If an upload is interrupted, the session URL is kept in `.youtube-session.json`, and re-running the same command continues from where it stopped.

## Limits and notes

- **Quota** (per Google Cloud project, per day, reset at midnight Pacific Time): uploads have their **own bucket of 100 per day**; everything else shares 10,000 units — thumbnail = 50, captions = 400 — so about **22 clips a day** with both. More than that needs the audit form.
- **Public uploads work without an audit.** Google removed the private lock on uploads from un-audited projects in November 2026 (checked on this project: a test video accepted `unlisted`). The [Audit and Quota Extension Form](https://support.google.com/youtube/contact/yt_api_form) is only for going beyond the default quota. Note that an upload with no `privacyStatus` now defaults to **public**; this tool always sets it.
- **Privacy defaults to private** so you can review before publishing. Headlines are machine-written clickbait about real people: check them first.
- **Refresh tokens expire after 7 days** while your own Google OAuth app is in *Testing* mode, so you'd have to run `connect` again. Publishing the app removes that, but YouTube scopes are "sensitive" and need Google verification.
- **Shorts.** The 16:9 clips (40–90 s) upload as regular videos with the custom thumbnail. Vertical X clips (1080×1920, up to 3 minutes) are treated by YouTube as Shorts: there is no API flag for it, and they don't take custom thumbnails.
- **Self-hosted Nango:** set `NANGO_HOST`.

## Development

```bash
npm test          # upload protocol tests against a local fake of Google's upload server
npm run typecheck # strict TypeScript check (tsc --noEmit)
```

| file | what |
|---|---|
| `src/cli.ts` | commands: `connect`, `status`, `upload` |
| `src/nango.ts` | Nango client: connect link, waiting for the connection, fresh access tokens |
| `src/youtube.ts` | resumable upload (chunks, retry, resume), thumbnail, captions, channel info |
| `src/clips.ts` | cortes-maker folder → title/description/tags/files; upload records |
