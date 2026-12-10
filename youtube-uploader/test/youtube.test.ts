// Tests the YouTube client against a local fake of Google's resumable upload protocol.
import assert from 'node:assert/strict';
import { createServer, type IncomingMessage, type Server } from 'node:http';
import { mkdtemp, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { after, before, test } from 'node:test';
import { insertCaption, setThumbnail, uploadVideo, type VideoMetadata } from '../src/youtube.ts';

const KiB256 = 256 * 1024;

interface FakeState {
    received: Buffer;
    total: number;
    meta?: any;
    failNextPut: number; // respond 503 to the next N chunk PUTs
    expireTokenOnce: boolean; // respond 401 once
    tokensSeen: string[];
    thumb?: { type: string; bytes: number; videoId: string };
    caption?: { contentType: string; body: string };
}

const S: FakeState = { received: Buffer.alloc(0), total: 0, failNextPut: 0, expireTokenOnce: false, tokensSeen: [] };
let server: Server;
let base = '';

function body(req: IncomingMessage): Promise<Buffer> {
    return new Promise((resolve) => {
        const parts: Buffer[] = [];
        req.on('data', (c) => parts.push(c));
        req.on('end', () => resolve(Buffer.concat(parts)));
    });
}

before(async () => {
    server = createServer(async (req, res) => {
        const url = new URL(req.url!, base);
        const data = await body(req);
        S.tokensSeen.push(req.headers.authorization ?? '');
        if (S.expireTokenOnce) {
            S.expireTokenOnce = false;
            res.writeHead(401).end('{"error":{"message":"expired"}}');
            return;
        }
        // 1) start a resumable session
        if (req.method === 'POST' && url.pathname === '/upload/youtube/v3/videos') {
            assert.equal(url.searchParams.get('uploadType'), 'resumable');
            S.total = Number(req.headers['x-upload-content-length']);
            S.meta = JSON.parse(data.toString());
            S.received = Buffer.alloc(0);
            res.writeHead(200, { Location: `${base}/session/abc` }).end();
            return;
        }
        // 2) chunk PUTs and status queries
        if (req.method === 'PUT' && url.pathname === '/session/abc') {
            const cr = String(req.headers['content-range']);
            const status = cr.match(/^bytes \*\/(\d+)$/);
            if (!status) {
                if (S.failNextPut > 0) {
                    S.failNextPut--;
                    res.writeHead(503).end('busy');
                    return;
                }
                const m = cr.match(/^bytes (\d+)-(\d+)\/(\d+)$/)!;
                assert.ok(m, `bad Content-Range ${cr}`);
                assert.equal(Number(m[1]), S.received.length, 'chunk must start right after the last received byte');
                S.received = Buffer.concat([S.received, data]);
            }
            if (S.received.length >= S.total) {
                res.writeHead(201, { 'Content-Type': 'application/json' }).end(JSON.stringify({ id: 'VID123', snippet: S.meta.snippet }));
            } else {
                const headers: Record<string, string> = S.received.length ? { Range: `bytes=0-${S.received.length - 1}` } : {};
                res.writeHead(308, headers).end();
            }
            return;
        }
        if (req.method === 'POST' && url.pathname === '/upload/youtube/v3/thumbnails/set') {
            S.thumb = { type: String(req.headers['content-type']), bytes: data.length, videoId: url.searchParams.get('videoId')! };
            res.writeHead(200, { 'Content-Type': 'application/json' }).end('{"items":[]}');
            return;
        }
        if (req.method === 'POST' && url.pathname === '/upload/youtube/v3/captions') {
            S.caption = { contentType: String(req.headers['content-type']), body: data.toString() };
            res.writeHead(200, { 'Content-Type': 'application/json' }).end('{"id":"CAP1"}');
            return;
        }
        res.writeHead(404).end();
    });
    await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
    const addr = server.address();
    base = `http://127.0.0.1:${typeof addr === 'object' && addr ? addr.port : 0}`;
});

after(() => server.close());

const meta: VideoMetadata = {
    snippet: { title: 'Teste', description: 'desc', categoryId: '25' },
    status: { privacyStatus: 'private', selfDeclaredMadeForKids: false }
};

async function fakeVideo(bytes: number): Promise<{ file: string; content: Buffer }> {
    const dir = await mkdtemp(path.join(tmpdir(), 'yt-test-'));
    const content = Buffer.alloc(bytes);
    for (let i = 0; i < bytes; i++) content[i] = (i * 31 + 7) % 251;
    const file = path.join(dir, 'clip.mp4');
    await writeFile(file, content);
    return { file, content };
}

let refreshes = 0;
const token = async (force = false) => {
    if (force) refreshes++;
    return `tok-${refreshes}`;
};

test('uploads in chunks, survives a 503 and an expired token, and sends the right bytes', async () => {
    const { file, content } = await fakeVideo(3 * KiB256 + 1234); // 4 chunks of 256 KiB (last partial)
    S.failNextPut = 1;
    S.expireTokenOnce = false;
    const progress: number[] = [];
    let session = '';
    const result = await uploadVideo(token, file, meta, {
        baseUrl: base,
        chunkSize: KiB256,
        onProgress: (sent) => progress.push(sent),
        onSession: (u) => {
            session = u;
            S.expireTokenOnce = true; // the first chunk PUT gets a 401 → forced refresh → retry
        }
    });
    assert.equal(result.id, 'VID123');
    assert.equal(session, `${base}/session/abc`);
    assert.ok(S.received.equals(content), 'server got exactly the file bytes in order');
    assert.equal(S.meta.snippet.title, 'Teste');
    assert.equal(progress.at(-1), content.length);
    assert.ok(refreshes >= 1, 'a 401 forces a token refresh through the provider');
    assert.ok(S.tokensSeen.includes(`Bearer tok-${refreshes}`));
});

test('resumes a saved session from where the server says it stopped', async () => {
    const { file, content } = await fakeVideo(2 * KiB256 + 99);
    // start a session and pretend the process died after the first chunk
    S.total = content.length;
    S.meta = meta;
    S.received = content.subarray(0, KiB256);
    let sentFirstFrom = -1;
    const result = await uploadVideo(token, file, meta, {
        baseUrl: base,
        chunkSize: KiB256,
        sessionUrl: `${base}/session/abc`,
        onProgress: (sent) => {
            if (sentFirstFrom < 0) sentFirstFrom = sent;
        }
    });
    assert.equal(result.id, 'VID123');
    assert.equal(sentFirstFrom, KiB256, 'continued at the offset reported by the server, not from 0');
    assert.ok(S.received.equals(content));
});

test('rejects a chunk size that is not a multiple of 256 KiB', async () => {
    const { file } = await fakeVideo(10);
    await assert.rejects(uploadVideo(token, file, meta, { baseUrl: base, chunkSize: 1000 }), /multiple of 256 KiB/);
});

test('sets the thumbnail and uploads captions as multipart', async () => {
    const dir = await mkdtemp(path.join(tmpdir(), 'yt-test-'));
    const jpg = path.join(dir, 'thumbnail.jpg');
    const srt = path.join(dir, 'clip.srt');
    await writeFile(jpg, Buffer.alloc(5000, 1));
    await writeFile(srt, '1\n00:00:00,250 --> 00:00:03,000\nOlá mundo\n');
    await setThumbnail(token, 'VID123', jpg, base);
    assert.deepEqual(S.thumb, { type: 'image/jpeg', bytes: 5000, videoId: 'VID123' });
    const cap = await insertCaption(token, 'VID123', srt, 'pt-BR', 'Português', base);
    assert.equal(cap.id, 'CAP1');
    assert.match(S.caption!.contentType, /^multipart\/related; boundary=/);
    assert.match(S.caption!.body, /"videoId":"VID123","language":"pt-BR","name":"Português"/);
    assert.match(S.caption!.body, /Olá mundo/);
});
