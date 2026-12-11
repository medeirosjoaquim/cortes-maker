// Turn cortes-maker output folders into upload jobs.
// Layout (from the Python pipeline):
//   output/<video>/clips.json                 source {id,title,url}, clips[] {dir,start,end,text,hook,thumbnail{text}}
//   output/<video>/clip_NN/clip.mp4|thumbnail.jpg|clip.srt
import { existsSync } from 'node:fs';
import { readFile, writeFile, unlink } from 'node:fs/promises';
import path from 'node:path';
import type { VideoMetadata } from './youtube.ts';

export interface ClipJob {
    clipDir: string;
    video: string;
    thumbnail?: string | undefined;
    captions?: string | undefined;
    meta: VideoMetadata;
    uploaded?: UploadRecord | undefined;
}

export interface UploadRecord {
    videoId: string;
    url: string;
    uploadedAt: string;
    privacyStatus: string;
    title: string;
    thumbnail: boolean;
    captions: boolean;
}

export interface MetaOptions {
    privacy: 'private' | 'unlisted' | 'public';
    publishAt?: string | undefined;
    language: string; // e.g. pt-BR
    categoryId: string; // 25 = News & Politics, 22 = People & Blogs
    extraTags: string[];
    titleSuffix?: string | undefined;
}

const UPLOADED = 'youtube.json';
const SESSION = '.youtube-session.json';

function hms(sec: number): string {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}` : `${m}:${String(r).padStart(2, '0')}`;
}

/** YouTube titles: ≤ 100 chars, no angle brackets. */
export function cleanTitle(t: string): string {
    const s = t.replace(/[<>]/g, '').replace(/\s+/g, ' ').trim();
    return s.length <= 100 ? s : s.slice(0, 99).trimEnd() + '…';
}

function cleanDescription(t: string): string {
    const s = t.replace(/[<>]/g, '');
    return s.length <= 5000 ? s : s.slice(0, 4999) + '…';
}

/** Tags: ≤ 500 chars in total (YouTube silently drops the rest). */
function fitTags(tags: string[]): string[] {
    const out: string[] = [];
    let len = 0;
    for (const t of tags.map((x) => x.replace(/[<>,]/g, '').trim()).filter(Boolean)) {
        if (out.some((x) => x.toLowerCase() === t.toLowerCase())) continue;
        const add = t.length + (t.includes(' ') ? 2 : 0) + (out.length ? 1 : 0);
        if (len + add > 480) break;
        out.push(t);
        len += add;
    }
    return out;
}

function sourceKind(url: string): 'youtube' | 'x' | 'other' {
    let host = '';
    try {
        host = new URL(url).hostname.replace(/^www\./, '');
    } catch {
        /* not a URL */
    }
    if (/(^|\.)youtube\.com$/.test(host) || host === 'youtu.be') return 'youtube';
    if (/(^|\.)x\.com$/.test(host) || /(^|\.)twitter\.com$/.test(host)) return 'x';
    return 'other';
}

/** Credit lines for the original source. Only YouTube links take a `?t=<seconds>` timestamp; X posts don't. */
function sourceCredit(url: string, title: string, start: number): string[] {
    const head = title ? `🎬 Trecho de: ${title}` : '';
    if (!url) return [head];
    if (sourceKind(url) === 'youtube') {
        let linked = url;
        try {
            const u = new URL(url);
            u.searchParams.set('t', `${Math.floor(start)}s`);
            linked = u.toString();
        } catch {
            /* keep the raw url */
        }
        return [head, `▶️ Vídeo completo (a partir de ${hms(start)}): ${linked}`];
    }
    if (sourceKind(url) === 'x') {
        return [head, `▶️ Publicação original no X: ${url}`];
    }
    return [head, `▶️ Fonte: ${url}`];
}

export async function loadVideoFolder(videoDir: string): Promise<{ source: any; clips: any[] }> {
    const f = path.join(videoDir, 'clips.json');
    if (!existsSync(f)) {
        throw new Error(`${videoDir} has no clips.json (is it a cortes-maker output folder?)`);
    }
    return JSON.parse(await readFile(f, 'utf8'));
}

export async function buildJob(clipDir: string, opts: MetaOptions): Promise<ClipJob> {
    const dir = path.resolve(clipDir);
    const videoDir = path.dirname(dir);
    const { source, clips } = await loadVideoFolder(videoDir);
    const clip = clips.find((c) => c.dir === path.basename(dir));
    if (!clip) {
        throw new Error(`${path.basename(dir)} is not listed in ${videoDir}/clips.json`);
    }
    const video = path.join(dir, 'clip.mp4');
    if (!existsSync(video)) {
        throw new Error(`missing ${video}`);
    }

    const headline: string = clip.thumbnail?.text || clip.hook || `Corte ${clip.clip}`;
    const title = cleanTitle(opts.titleSuffix ? `${headline} ${opts.titleSuffix}` : headline);
    const srcTitle: string = source?.title ?? '';
    const srcUrl: string = source?.url ?? '';
    const transcript: string = (clip.text ?? '').trim();

    const description = cleanDescription(
        [
            transcript.length > 1500 ? transcript.slice(0, 1500).trimEnd() + '…' : transcript,
            '',
            ...sourceCredit(srcUrl, srcTitle, clip.start),
            '',
            '#cortes'
        ]
            .filter((l, i, a) => l !== '' || (i > 0 && a[i - 1] !== ''))
            .join('\n')
            .trim()
    );

    const tags = fitTags(['cortes', ...opts.extraTags, ...srcTitle.split(/[|\-–—]/).map((s: string) => s.trim()).filter((s: string) => s.length > 2 && s.length < 40)]);

    const meta: VideoMetadata = {
        snippet: {
            title,
            description,
            tags,
            categoryId: opts.categoryId,
            defaultLanguage: opts.language,
            defaultAudioLanguage: opts.language
        },
        status: {
            privacyStatus: opts.publishAt ? 'private' : opts.privacy,
            ...(opts.publishAt ? { publishAt: new Date(opts.publishAt).toISOString() } : {}),
            selfDeclaredMadeForKids: false,
            containsSyntheticMedia: false,
            embeddable: true,
            license: 'youtube'
        }
    };

    const thumb = path.join(dir, 'thumbnail.jpg');
    const srt = path.join(dir, 'clip.srt');
    return {
        clipDir: dir,
        video,
        thumbnail: existsSync(thumb) ? thumb : undefined,
        captions: existsSync(srt) ? srt : undefined,
        meta,
        uploaded: await readUploaded(dir)
    };
}

/** Expand CLI targets: clip folders as-is; video folders (with clips.json) into their clips. */
export async function expandTargets(targets: string[]): Promise<string[]> {
    const out: string[] = [];
    for (const t of targets) {
        const abs = path.resolve(t);
        if (existsSync(path.join(abs, 'clips.json'))) {
            const { clips } = await loadVideoFolder(abs);
            out.push(...clips.map((c) => path.join(abs, c.dir)));
        } else if (existsSync(path.join(abs, 'clip.mp4'))) {
            out.push(abs);
        } else {
            throw new Error(`${t} is neither a clip folder (clip.mp4) nor a video folder (clips.json)`);
        }
    }
    return [...new Set(out)];
}

export async function readUploaded(clipDir: string): Promise<UploadRecord | undefined> {
    const f = path.join(clipDir, UPLOADED);
    return existsSync(f) ? JSON.parse(await readFile(f, 'utf8')) : undefined;
}

export async function writeUploaded(clipDir: string, rec: UploadRecord): Promise<void> {
    await writeFile(path.join(clipDir, UPLOADED), JSON.stringify(rec, null, 2));
}

/** The resumable session URL is saved so an interrupted upload can continue on the next run. */
export async function readSession(clipDir: string, size: number): Promise<string | undefined> {
    const f = path.join(clipDir, SESSION);
    if (!existsSync(f)) return undefined;
    const s = JSON.parse(await readFile(f, 'utf8'));
    return s.size === size ? s.url : undefined;
}

export async function writeSession(clipDir: string, url: string, size: number): Promise<void> {
    await writeFile(path.join(clipDir, SESSION), JSON.stringify({ url, size, at: new Date().toISOString() }));
}

export async function clearSession(clipDir: string): Promise<void> {
    await unlink(path.join(clipDir, SESSION)).catch(() => {});
}
