// YouTube Data API v3: resumable video upload, thumbnail, captions, channel info.
// Protocol: https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol
import { open, readFile, stat } from 'node:fs/promises';

export type TokenFn = (forceRefresh?: boolean) => Promise<string>;

export interface VideoMetadata {
    snippet: {
        title: string; // max 100 chars, no < >
        description: string; // max 5000 chars
        tags?: string[];
        categoryId?: string;
        defaultLanguage?: string;
        defaultAudioLanguage?: string;
    };
    status: {
        privacyStatus: 'private' | 'unlisted' | 'public';
        publishAt?: string; // ISO 8601; only with privacyStatus=private
        selfDeclaredMadeForKids: boolean;
        containsSyntheticMedia?: boolean;
        embeddable?: boolean;
        license?: 'youtube' | 'creativeCommon';
    };
}

export interface UploadOptions {
    chunkSize?: number; // must be a multiple of 256 KiB
    onProgress?: (sent: number, total: number) => void;
    /** Previously saved session URL (to resume after a crash); returned sessions are passed to onSession. */
    sessionUrl?: string | undefined;
    onSession?: (url: string) => void | Promise<void>;
    maxRetries?: number;
    baseUrl?: string; // for tests
}

const API = 'https://www.googleapis.com';
const KiB256 = 256 * 1024;
const RETRYABLE = new Set([500, 502, 503, 504]);

export class YouTubeError extends Error {
    status: number;
    body: string;
    constructor(message: string, status: number, body: string) {
        super(message);
        this.status = status;
        this.body = body;
    }
}

async function authed(token: TokenFn, url: string, init: RequestInit, retryAuth = true): Promise<Response> {
    const headers = new Headers(init.headers);
    headers.set('Authorization', `Bearer ${await token()}`);
    const res = await fetch(url, { ...init, headers, redirect: 'manual' });
    if (res.status === 401 && retryAuth) {
        await token(true); // force a refresh through Nango, then retry once
        return authed(token, url, init, false);
    }
    return res;
}

async function fail(res: Response, what: string): Promise<never> {
    const body = await res.text();
    let reason = '';
    try {
        const j = JSON.parse(body);
        reason = j?.error?.errors?.[0]?.reason || j?.error?.message || '';
    } catch {
        /* not JSON */
    }
    throw new YouTubeError(`${what} failed: HTTP ${res.status}${reason ? ` (${reason})` : ''}`, res.status, body);
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** Ask the session how many bytes it has. Returns the next offset, or 'done' with the video. */
async function queryOffset(token: TokenFn, sessionUrl: string, size: number): Promise<number | { done: any }> {
    const res = await authed(token, sessionUrl, { method: 'PUT', headers: { 'Content-Range': `bytes */${size}`, 'Content-Length': '0' } });
    if (res.status === 200 || res.status === 201) {
        return { done: await res.json() };
    }
    if (res.status === 308) {
        const range = res.headers.get('Range'); // "bytes=0-12345"
        const m = range?.match(/bytes=0-(\d+)/);
        return m ? Number(m[1]) + 1 : 0;
    }
    if (res.status === 404) {
        throw new YouTubeError('upload session expired', 404, await res.text());
    }
    return fail(res, 'Upload status check');
}

async function startSession(token: TokenFn, meta: VideoMetadata, size: number, mime: string, base: string): Promise<string> {
    const url = `${base}/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status`;
    const res = await authed(token, url, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json; charset=UTF-8',
            'X-Upload-Content-Length': String(size),
            'X-Upload-Content-Type': mime
        },
        body: JSON.stringify(meta)
    });
    if (!res.ok) {
        return fail(res, 'Starting the upload');
    }
    const location = res.headers.get('Location');
    if (!location) {
        throw new YouTubeError('Upload session started but no Location header was returned', res.status, '');
    }
    return location;
}

/** Upload a video with the resumable protocol, in chunks, resuming after errors. Returns the video resource. */
export async function uploadVideo(token: TokenFn, file: string, meta: VideoMetadata, opts: UploadOptions = {}): Promise<any> {
    const base = opts.baseUrl ?? API;
    const chunkSize = opts.chunkSize ?? 32 * KiB256 * 4; // 32 MiB
    if (chunkSize % KiB256 !== 0) {
        throw new Error('chunkSize must be a multiple of 256 KiB');
    }
    const maxRetries = opts.maxRetries ?? 8;
    const { size } = await stat(file);
    const mime = file.toLowerCase().endsWith('.mp4') ? 'video/mp4' : 'application/octet-stream';

    let sessionUrl = opts.sessionUrl;
    let offset = 0;
    if (sessionUrl) {
        try {
            const r = await queryOffset(token, sessionUrl, size);
            if (typeof r !== 'number') {
                return r.done;
            }
            offset = r;
        } catch (e) {
            if (!(e instanceof YouTubeError && e.status === 404)) throw e;
            sessionUrl = undefined; // expired: start over
        }
    }
    if (!sessionUrl) {
        sessionUrl = await startSession(token, meta, size, mime, base);
        offset = 0;
        await opts.onSession?.(sessionUrl);
    }

    const fh = await open(file, 'r');
    try {
        let retries = 0;
        opts.onProgress?.(offset, size);
        while (true) {
            const end = Math.min(offset + chunkSize, size); // exclusive
            const buf = Buffer.alloc(end - offset);
            await fh.read(buf, 0, buf.length, offset);
            let res: Response;
            try {
                res = await authed(token, sessionUrl, {
                    method: 'PUT',
                    headers: { 'Content-Type': mime, 'Content-Range': `bytes ${offset}-${end - 1}/${size}` },
                    body: buf
                });
            } catch (netErr) {
                res = new Response(null, { status: 599 }); // network error: treat as retryable
                if (retries >= maxRetries) throw netErr;
            }

            if (res.status === 200 || res.status === 201) {
                opts.onProgress?.(size, size);
                return await res.json();
            }
            if (res.status === 308) {
                const range = res.headers.get('Range');
                const m = range?.match(/bytes=0-(\d+)/);
                offset = m ? Number(m[1]) + 1 : 0;
                retries = 0;
                opts.onProgress?.(offset, size);
                continue;
            }
            if ((RETRYABLE.has(res.status) || res.status === 599) && retries < maxRetries) {
                retries++;
                await res.body?.cancel();
                await sleep(Math.min(2 ** retries * 500, 30_000) + Math.random() * 500);
                const r = await queryOffset(token, sessionUrl, size); // ask where to continue
                if (typeof r !== 'number') return r.done;
                offset = r;
                continue;
            }
            return fail(res, 'Uploading video bytes');
        }
    } finally {
        await fh.close();
    }
}

/** Custom thumbnail (JPEG/PNG, ≤ 2 MiB recommended; API max 50 MiB). Costs 50 quota units. */
export async function setThumbnail(token: TokenFn, videoId: string, image: string, baseUrl = API): Promise<any> {
    const bytes = await readFile(image);
    const type = image.toLowerCase().endsWith('.png') ? 'image/png' : 'image/jpeg';
    const res = await authed(token, `${baseUrl}/upload/youtube/v3/thumbnails/set?videoId=${encodeURIComponent(videoId)}&uploadType=media`, {
        method: 'POST',
        headers: { 'Content-Type': type, 'Content-Length': String(bytes.length) },
        body: bytes
    });
    if (!res.ok) return fail(res, 'Setting the thumbnail');
    return res.json();
}

/** Upload a caption track (.srt with timings). Needs the youtube.force-ssl scope. Costs 400 quota units. */
export async function insertCaption(token: TokenFn, videoId: string, srtFile: string, language: string, name: string, baseUrl = API): Promise<any> {
    const media = await readFile(srtFile);
    const boundary = `cortes${Date.now().toString(36)}`;
    const meta = JSON.stringify({ snippet: { videoId, language, name, isDraft: false } });
    const body = Buffer.concat([
        Buffer.from(`--${boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n${meta}\r\n`),
        Buffer.from(`--${boundary}\r\nContent-Type: application/octet-stream\r\n\r\n`),
        media,
        Buffer.from(`\r\n--${boundary}--\r\n`)
    ]);
    const res = await authed(token, `${baseUrl}/upload/youtube/v3/captions?uploadType=multipart&part=snippet`, {
        method: 'POST',
        headers: { 'Content-Type': `multipart/related; boundary=${boundary}`, 'Content-Length': String(body.length) },
        body
    });
    if (!res.ok) return fail(res, 'Uploading captions');
    return res.json();
}

/** The authorized user's channel (title, id, subscriber count). */
export async function myChannel(token: TokenFn, baseUrl = API): Promise<{ id: string; title: string; customUrl?: string } | null> {
    const res = await authed(token, `${baseUrl}/youtube/v3/channels?part=snippet,statistics&mine=true`, { method: 'GET' });
    if (!res.ok) return fail(res, 'Reading your channel');
    const j: any = await res.json();
    const c = j.items?.[0];
    return c ? { id: c.id, title: c.snippet?.title, customUrl: c.snippet?.customUrl } : null;
}
