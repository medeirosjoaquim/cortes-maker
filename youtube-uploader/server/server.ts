// cortes-maker release scheduler: Express + a small durable SQLite queue.
// Schedules clip uploads to YouTube (OAuth via Nango). Survives restarts:
// jobs live in SQLite, interrupted uploads resume via the saved session URL.
//
//   npm run serve            (reads ../.env + .env)
//   POST /api/jobs { clip: "output/<video>/clip_03", publishAt?: ISO, privacy?, extraTags? }
//
// Scheduling semantics: `publishAt` is when the video goes public on YouTube.
// We push the bytes `UPLOAD_LEAD_MINUTES` before that (default 2 h) as private,
// with `status.publishAt` set so YouTube flips it public at the exact time.
import express from 'express';
import { DatabaseSync } from 'node:sqlite';
import path from 'node:path';
import { existsSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { buildJob, clearSession, expandTargets, readSession, writeSession, writeUploaded, readUploaded, type MetaOptions } from '../src/clips.ts';
import { loadConfig, tokenProvider, listConnections, client } from '../src/nango.ts';
import { insertCaption, myChannel, setThumbnail, uploadVideo, YouTubeError } from '../src/youtube.ts';

const HERE = path.dirname(path.dirname(fileURLToPath(import.meta.url))); // youtube-uploader/
const REPO_ROOT = path.dirname(HERE); // cortes-maker/
const DB_FILE = process.env.QUEUE_DB ?? path.join(HERE, 'queue.db');
const PORT = Number(process.env.PORT ?? 8088);
const LEAD_MIN = Number(process.env.UPLOAD_LEAD_MINUTES ?? 120);
const MAX_ATTEMPTS = Number(process.env.MAX_ATTEMPTS ?? 3);

// A long-lived queue must survive a stray error in one request; log it instead of exiting.
process.on('unhandledRejection', (e) => console.error('[server] unhandled rejection:', e));

const db = new DatabaseSync(DB_FILE);
db.exec(`
  PRAGMA journal_mode = WAL;
  CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_dir TEXT NOT NULL UNIQUE,
    privacy TEXT NOT NULL DEFAULT 'private',
    publish_at TEXT,
    upload_at TEXT NOT NULL,
    lang TEXT NOT NULL DEFAULT 'pt-BR',
    category_id TEXT NOT NULL DEFAULT '25',
    extra_tags TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'scheduled',   -- scheduled|uploading|uploaded|failed|cancelled
    attempts INTEGER NOT NULL DEFAULT 0,
    video_id TEXT,
    video_url TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    uploaded_at TEXT
  );
`);
const now = () => new Date().toISOString();
const getJob = (id: number) => db.prepare('SELECT * FROM jobs WHERE id = ?').get(id) as any | undefined;

// A job stuck in `uploading` means the process died mid-upload; the resumable
// session URL in the clip folder lets the next attempt continue where it stopped.
db.prepare(`UPDATE jobs SET status='scheduled', updated_at=? WHERE status='uploading'`).run(now());

// ---------------------------------------------------------------- enqueue API

interface ScheduleBody {
    clip?: string;
    privacy?: 'private' | 'unlisted' | 'public';
    publishAt?: string;
    uploadLeadMinutes?: number;
    lang?: string;
    category?: string;
    extraTags?: string[] | string;
}

function fail(res: express.Response, code: number, message: string) {
    res.status(code).json({ error: message });
}

async function scheduleJob(body: ScheduleBody, res: express.Response) {
    if (!body.clip) return fail(res, 400, 'missing "clip" (e.g. output/<video>/clip_03)');

    let clipDirs: string[];
    try {
        clipDirs = await expandTargets([body.clip]);
    } catch (e: any) {
        return fail(res, 400, String(e.message ?? e));
    }
    if (clipDirs.length !== 1) {
        return fail(res, 400, `schedule one clip per job (got ${clipDirs.length}) — pass output/<video>/clip_NN`);
    }
    const clipDir = clipDirs[0];

    let privacy = body.privacy ?? 'private';
    if (!['private', 'unlisted', 'public'].includes(privacy)) return fail(res, 400, `bad privacy "${privacy}"`);

    let publishAt: string | undefined;
    if (body.publishAt) {
        const d = new Date(body.publishAt);
        if (Number.isNaN(d.getTime())) return fail(res, 400, `bad publishAt "${body.publishAt}" (ISO expected)`);
        if (d.getTime() < Date.now() - 60_000) return fail(res, 400, 'publishAt is in the past');
        publishAt = d.toISOString();
        privacy = 'private'; // YouTube requires private + publishAt for scheduled releases
    }

    const lead = Math.max(0, Number(body.uploadLeadMinutes ?? LEAD_MIN));
    const uploadAt = publishAt
        ? new Date(Math.max(Date.now(), new Date(publishAt).getTime() - lead * 60_000)).toISOString()
        : now();

    const extraTags = Array.isArray(body.extraTags)
        ? body.extraTags
        : String(body.extraTags ?? '')
              .split(',')
              .map((s) => s.trim())
              .filter(Boolean);

    // sanity: the clip must be buildable before we accept the job
    try {
        await buildJob(clipDir, {
            privacy: privacy as MetaOptions['privacy'],
            publishAt,
            language: body.lang ?? 'pt-BR',
            categoryId: body.category ?? '25',
            extraTags
        });
    } catch (e: any) {
        return fail(res, 400, `clip not uploadable: ${e.message ?? e}`);
    }

    const active = db.prepare(`SELECT id, status FROM jobs WHERE clip_dir = ?`).get(clipDir) as any | undefined;
    if (active && (active.status === 'scheduled' || active.status === 'uploading')) {
        return fail(res, 409, `clip already scheduled (job ${active.id}, ${active.status})`);
    }
    if (active && active.status === 'uploaded') {
        return fail(res, 409, `clip already uploaded (job ${active.id}); set FORCE_REUPLOAD to replace it`);
    }

    const t = now();
    // clip_dir is UNIQUE: a cancelled/failed job for the same clip is revived instead of duplicated.
    db.prepare(
        `INSERT INTO jobs (clip_dir, privacy, publish_at, upload_at, lang, category_id, extra_tags, status, created_at, updated_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, 'scheduled', ?, ?)
         ON CONFLICT(clip_dir) DO UPDATE SET
           privacy=excluded.privacy, publish_at=excluded.publish_at, upload_at=excluded.upload_at,
           lang=excluded.lang, category_id=excluded.category_id, extra_tags=excluded.extra_tags,
           status='scheduled', attempts=0, error=NULL, video_id=NULL, video_url=NULL, uploaded_at=NULL,
           updated_at=excluded.updated_at`
    ).run(clipDir, privacy, publishAt ?? null, uploadAt, body.lang ?? 'pt-BR', body.category ?? '25', JSON.stringify(extraTags), t, t);
    const job = db.prepare(`SELECT * FROM jobs WHERE clip_dir = ?`).get(clipDir) as any;
    res.status(active ? 200 : 201).json(job);
}

// ------------------------------------------------------------------- worker

let running = false;

async function runJob(job: any): Promise<void> {
    const cfg = loadConfig();
    if (!cfg.connectionId) throw new Error('NANGO_CONNECTION_ID not set — connect the channel first');
    const token = tokenProvider(cfg);

    const opts: MetaOptions = {
        privacy: job.privacy,
        publishAt: job.publish_at ?? undefined,
        language: job.lang,
        categoryId: job.category_id,
        extraTags: JSON.parse(job.extra_tags ?? '[]')
    };
    const built = await buildJob(job.clip_dir, opts);
    if (built.uploaded && !process.env.FORCE_REUPLOAD) {
        db.prepare(`UPDATE jobs SET status='uploaded', video_id=?, video_url=?, uploaded_at=?, updated_at=?, error=NULL WHERE id=?`).run(
            built.uploaded.videoId,
            built.uploaded.url,
            built.uploaded.uploadedAt,
            now(),
            job.id
        );
        return;
    }

    const label = `${path.basename(path.dirname(job.clip_dir))}/${path.basename(job.clip_dir)}`;
    console.log(`[worker] uploading ${label} (${job.publish_at ? `publish ${job.publish_at}` : `privacy ${job.privacy}`})`);

    const { size } = await (await import('node:fs/promises')).stat(built.video);
    const video: any = await uploadVideo(token, built.video, built.meta, {
        sessionUrl: await readSession(job.clip_dir, size),
        onSession: (url) => writeSession(job.clip_dir, url, size),
        onProgress: (sent, total) => {
            if (sent === total || sent === 0) console.log(`[worker] ${label}: ${sent}/${total} bytes`);
        }
    });
    await clearSession(job.clip_dir);

    const videoId = video.id as string;
    const url = `https://www.youtube.com/watch?v=${videoId}`;
    let thumbOk = false;
    let capsOk = false;
    if (built.thumbnail && videoId) {
        try {
            await setThumbnail(token, videoId, built.thumbnail);
            thumbOk = true;
        } catch (e) {
            // 403: custom thumbnails need a phone-verified channel (youtube.com/verify); Shorts never take them.
            console.error(`[worker] thumbnail not set for ${videoId}:`, e instanceof YouTubeError ? `${e.status} ${e.body.slice(0, 200)}` : e);
        }
    }
    if (built.captions && videoId) {
        try {
            await insertCaption(token, videoId, built.captions, job.lang, '', void 0);
            capsOk = true;
        } catch (e) {
            console.error(`[worker] captions failed for ${videoId}:`, e instanceof YouTubeError ? `${e.status} ${e.body.slice(0, 200)}` : e);
        }
    }
    await writeUploaded(job.clip_dir, {
        videoId,
        url,
        uploadedAt: now(),
        privacyStatus: job.privacy,
        title: built.meta.snippet.title,
        thumbnail: thumbOk,
        captions: capsOk
    });
    db.prepare(`UPDATE jobs SET status='uploaded', video_id=?, video_url=?, uploaded_at=?, updated_at=?, error=NULL WHERE id=?`).run(
        videoId,
        url,
        now(),
        now(),
        job.id
    );
    console.log(`[worker] ✓ ${label} → ${url}`);
}

async function tick(): Promise<void> {
    if (running) return;
    const due = db
        .prepare(`SELECT * FROM jobs WHERE status='scheduled' AND upload_at <= ? ORDER BY upload_at LIMIT 1`)
        .get(now()) as any | undefined;
    if (!due) return;
    running = true;
    db.prepare(`UPDATE jobs SET status='uploading', attempts=attempts+1, updated_at=? WHERE id=?`).run(now(), due.id);
    try {
        await runJob({ ...due });
    } catch (e: any) {
        const msg = e instanceof YouTubeError ? `${e.status} ${e.body.slice(0, 500)}` : String(e.message ?? e);
        console.error(`[worker] job ${due.id} failed:`, msg);
        const attempts = due.attempts + 1;
        if (attempts < MAX_ATTEMPTS) {
            const backoff = new Date(Date.now() + 10 * 60_000 * attempts).toISOString();
            db.prepare(`UPDATE jobs SET status='scheduled', error=?, upload_at=?, updated_at=? WHERE id=?`).run(msg, backoff, now(), due.id);
        } else {
            db.prepare(`UPDATE jobs SET status='failed', error=?, updated_at=? WHERE id=?`).run(msg, now(), due.id);
        }
    } finally {
        running = false;
    }
}

setInterval(tick, 20_000);
void tick();

// ------------------------------------------------------------------- HTTP API

const app = express();
app.use(express.json());

app.get('/api/status', async (_req, res) => {
    const counts = db.prepare(`SELECT status, COUNT(*) n FROM jobs GROUP BY status`).all() as any[];
    let connection: any = null;
    let channel: any = null;
    let connectionError: string | null = null;
    try {
        const cfg = loadConfig();
        const conns = await listConnections(cfg);
        const active = conns.find((c) => c.connection_id === cfg.connectionId) ?? conns[0] ?? null;
        connection = active ? { connectionId: active.connection_id, created: active.created, errors: active.errors ?? [] } : null;
        if (cfg.connectionId && active) {
            channel = await myChannel(tokenProvider(cfg));
        }
    } catch (e: any) {
        connectionError = String(e.message ?? e);
    }
    res.json({ channel, connection, connectionError, queue: Object.fromEntries(counts.map((c) => [c.status, c.n])), leadMinutes: LEAD_MIN });
});

app.get('/api/jobs', (req, res) => {
    const status = String(req.query.status ?? '');
    const rows = status
        ? db.prepare(`SELECT * FROM jobs WHERE status = ? ORDER BY id DESC LIMIT 200`).all(String(status))
        : (db.prepare(`SELECT * FROM jobs ORDER BY id DESC LIMIT 200`).all() as any[]);
    res.json(rows);
});

app.post('/api/jobs', (req, res) => {
    scheduleJob(req.body as ScheduleBody, res).catch((e) => fail(res, 500, String(e.message ?? e)));
});

app.get('/api/preview', async (req, res) => {
    const clip = String(req.query.clip ?? '');
    try {
        const [dir] = await expandTargets([clip]);
        const built = await buildJob(dir, { privacy: 'private', language: 'pt-BR', categoryId: '25', extraTags: [] });
        res.json({
            clipDir: built.clipDir,
            title: built.meta.snippet.title,
            description: built.meta.snippet.description,
            tags: built.meta.snippet.tags,
            thumbnail: built.thumbnail,
            captions: built.captions,
            sizeBytes: (await (await import('node:fs/promises')).stat(built.video)).size,
            uploaded: built.uploaded ?? null
        });
    } catch (e: any) {
        fail(res, 400, String(e.message ?? e));
    }
});

app.delete('/api/jobs/:id', (req, res) => {
    const job = getJob(Number(req.params.id));
    if (!job) return fail(res, 404, 'no such job');
    if (job.status === 'uploading') return fail(res, 409, 'job is uploading right now — try again in a moment');
    if (job.status === 'uploaded') return fail(res, 409, 'already uploaded');
    db.prepare(`UPDATE jobs SET status='cancelled', updated_at=? WHERE id=?`).run(now(), job.id);
    res.json({ ok: true });
});

app.post('/api/jobs/:id/retry', (req, res) => {
    const job = getJob(Number(req.params.id));
    if (!job) return fail(res, 404, 'no such job');
    if (job.status !== 'failed' && job.status !== 'cancelled') return fail(res, 409, `can only retry failed/cancelled jobs (this one is ${job.status})`);
    db.prepare(`UPDATE jobs SET status='scheduled', attempts=0, error=NULL, upload_at=?, updated_at=? WHERE id=?`).run(now(), now(), job.id);
    res.json(getJob(job.id));
});

app.post('/api/scan', (_req, res) => {
    void tick();
    res.json({ ok: true });
});

// ----------------------------------------------------------------- dashboard

app.get('/', (_req, res) => {
    res.type('html').send(readFileSync(path.join(HERE, 'server', 'dashboard.html'), 'utf8'));
});

app.listen(PORT, () => {
    console.log(`[server] release scheduler on http://localhost:${PORT} (db: ${DB_FILE})`);
    console.log(`[server] worker scans every 20 s; uploads lead scheduled releases by ${LEAD_MIN} min`);
});
