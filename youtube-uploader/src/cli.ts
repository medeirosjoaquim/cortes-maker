#!/usr/bin/env -S node --env-file-if-exists=.env
// cortes-maker → YouTube uploader. Run `npm run yt -- help`.
import { existsSync } from 'node:fs';
import { readFile, stat, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { parseArgs } from 'node:util';
import { buildJob, clearSession, expandTargets, readSession, readUploaded, writeSession, writeUploaded, type MetaOptions } from './clips.ts';
import { createConnectLink, listConnections, loadConfig, tokenProvider, waitForConnection } from './nango.ts';
import { insertCaption, myChannel, setThumbnail, uploadVideo, YouTubeError } from './youtube.ts';

const HERE = path.dirname(path.dirname(new URL(import.meta.url).pathname));
const ENV_FILE = path.join(HERE, '.env');

const HELP = `cortes-maker YouTube uploader (OAuth via Nango)

usage: npm run yt -- <command> [options]

commands:
  connect                 open a Google sign-in link, wait for it, save NANGO_CONNECTION_ID to .env
  status                  show the Nango connection(s) and the YouTube channel uploads will go to
  upload <path...>        upload clips. A path is a clip folder (output/<video>/clip_05)
                          or a whole video folder (output/<video>) for all its clips.
  thumbnail <path...>      set thumbnail.jpg on clips that are already uploaded (no re-upload); --force replaces it

upload options:
  --privacy <p>           private (default) | unlisted | public
  --publish-at <iso>      schedule (implies private until then), e.g. 2026-12-20T18:00:00-03:00
  --lang <code>           video language (default pt-BR)
  --category <id>         YouTube category id (default 25 = News & Politics; 22 = People & Blogs)
  --tags a,b,c            extra tags
  --no-thumbnail          don't set the custom thumbnail
  --no-captions           don't upload clip.srt as captions
  --force                 upload again even if youtube.json says it was uploaded
  --dry-run               print what would be uploaded; no Nango/YouTube calls

quota: uploads have their own bucket (100/day); thumbnail = 50 and captions = 400 come
out of 10,000 units, so about 22 clips a day with both.`;

function fmtBytes(n: number): string {
    return n > 1e9 ? `${(n / 1e9).toFixed(2)} GB` : `${(n / 1e6).toFixed(1)} MB`;
}

async function saveEnv(key: string, value: string): Promise<void> {
    let text = existsSync(ENV_FILE) ? await readFile(ENV_FILE, 'utf8') : '';
    const line = `${key}=${value}`;
    const re = new RegExp(`^${key}=.*$`, 'm');
    text = re.test(text) ? text.replace(re, line) : `${text.trimEnd()}${text ? '\n' : ''}${line}\n`;
    await writeFile(ENV_FILE, text);
}

async function cmdConnect(): Promise<void> {
    const cfg = loadConfig();
    const started = new Date(Date.now() - 5_000);
    const { link, expiresAt } = await createConnectLink(cfg);
    console.log(`\nOpen this link in your browser and sign in with the Google account that owns the channel:\n\n  ${link}\n`);
    console.log(`(expires ${new Date(expiresAt).toLocaleString()}). Waiting for you to finish…`);
    const connectionId = await waitForConnection(cfg, { since: started });
    await saveEnv('NANGO_CONNECTION_ID', connectionId);
    console.log(`\n✔ connected: NANGO_CONNECTION_ID=${connectionId} (saved to ${ENV_FILE})`);
    const ch = await myChannel(tokenProvider({ ...cfg, connectionId }));
    console.log(ch ? `✔ uploads will go to channel "${ch.title}" (${ch.customUrl ?? ch.id})` : '⚠ this Google account has no YouTube channel yet — create one, then run `status`.');
}

async function cmdStatus(): Promise<void> {
    const cfg = loadConfig();
    const conns = await listConnections(cfg);
    console.log(`integration "${cfg.integrationId}": ${conns.length} connection(s)`);
    for (const c of conns) {
        const mark = c.connection_id === cfg.connectionId ? '→' : ' ';
        const errs = c.errors?.length ? `  ⚠ ${c.errors.map((e) => e.type).join(', ')}` : '';
        console.log(`  ${mark} ${c.connection_id}  created ${c.created}${errs}`);
    }
    if (!cfg.connectionId) {
        console.log('\nNANGO_CONNECTION_ID is not set: run `npm run yt -- connect`.');
        return;
    }
    const ch = await myChannel(tokenProvider(cfg));
    console.log(ch ? `\nchannel: "${ch.title}" (${ch.customUrl ?? ch.id})` : '\n⚠ connected Google account has no YouTube channel yet.');
}

async function cmdUpload(argv: string[]): Promise<number> {
    const { values: o, positionals } = parseArgs({
        args: argv,
        allowPositionals: true,
        options: {
            privacy: { type: 'string', default: 'private' },
            'publish-at': { type: 'string' },
            lang: { type: 'string', default: 'pt-BR' },
            category: { type: 'string', default: '25' },
            tags: { type: 'string', default: '' },
            'no-thumbnail': { type: 'boolean', default: false },
            'no-captions': { type: 'boolean', default: false },
            force: { type: 'boolean', default: false },
            'dry-run': { type: 'boolean', default: false }
        }
    });
    if (!positionals.length) {
        console.error('upload: give at least one clip folder or video folder');
        return 2;
    }
    if (!['private', 'unlisted', 'public'].includes(o.privacy!)) {
        console.error('--privacy must be private, unlisted or public');
        return 2;
    }
    if (o['publish-at'] && Number.isNaN(Date.parse(o['publish-at']))) {
        console.error('--publish-at must be an ISO date, e.g. 2026-12-20T18:00:00-03:00');
        return 2;
    }
    const metaOpts: MetaOptions = {
        privacy: o.privacy as MetaOptions['privacy'],
        publishAt: o['publish-at'],
        language: o.lang!,
        categoryId: o.category!,
        extraTags: o.tags!.split(',').map((t) => t.trim()).filter(Boolean)
    };

    // `npm run` changes cwd to this package; resolve paths against where the user ran the command.
    const base = process.env.INIT_CWD || process.cwd();
    const dirs = await expandTargets(positionals.map((p) => path.resolve(base, p)));
    const jobs = await Promise.all(dirs.map((d) => buildJob(d, metaOpts)));
    const todo = jobs.filter((j) => o.force || !j.uploaded);
    for (const j of jobs.filter((j) => j.uploaded && !o.force)) {
        console.log(`skip ${path.relative(process.cwd(), j.clipDir)}: already uploaded → ${j.uploaded!.url}`);
    }
    if (!todo.length) {
        console.log('nothing to upload.');
        return 0;
    }

    if (o['dry-run']) {
        for (const j of todo) {
            const size = (await stat(j.video)).size;
            console.log(`\n── ${path.relative(process.cwd(), j.clipDir)}  (${fmtBytes(size)})`);
            console.log(`title:    ${j.meta.snippet.title}`);
            console.log(`privacy:  ${j.meta.status.privacyStatus}${j.meta.status.publishAt ? `, publishes ${j.meta.status.publishAt}` : ''}`);
            console.log(`tags:     ${j.meta.snippet.tags?.join(', ')}`);
            console.log(`thumb:    ${o['no-thumbnail'] ? 'no' : (j.thumbnail ?? 'none found')}`);
            console.log(`captions: ${o['no-captions'] ? 'no' : (j.captions ?? 'none found')}`);
            console.log(`description:\n${j.meta.snippet.description.replace(/^/gm, '  │ ')}`);
        }
        console.log(`\ndry run: ${todo.length} clip(s) would be uploaded.`);
        return 0;
    }

    const cfg = loadConfig();
    const token = tokenProvider(cfg);
    const ch = await myChannel(token);
    if (!ch) {
        console.error('The connected Google account has no YouTube channel. Create the channel, then try again.');
        return 2;
    }
    console.log(`uploading ${todo.length} clip(s) to "${ch.title}" as ${metaOpts.publishAt ? 'scheduled' : metaOpts.privacy}\n`);

    let failed = 0;
    for (const j of todo) {
        const rel = path.relative(process.cwd(), j.clipDir);
        const size = (await stat(j.video)).size;
        console.log(`── ${rel}: "${j.meta.snippet.title}" (${fmtBytes(size)})`);
        try {
            let last = -1;
            const video = await uploadVideo(token, j.video, j.meta, {
                sessionUrl: await readSession(j.clipDir, size),
                onSession: (url) => writeSession(j.clipDir, url, size),
                onProgress: (sent, total) => {
                    const pct = Math.floor((100 * sent) / total);
                    if (pct !== last) {
                        last = pct;
                        process.stdout.write(`\r   video ${String(pct).padStart(3)}%  ${fmtBytes(sent)} / ${fmtBytes(total)}`);
                    }
                }
            });
            process.stdout.write('\n');
            await clearSession(j.clipDir);
            const url = `https://youtu.be/${video.id}`;
            console.log(`   ✔ uploaded: ${url}`);

            let thumbOk = false;
            if (j.thumbnail && !o['no-thumbnail']) {
                try {
                    await setThumbnail(token, video.id, j.thumbnail);
                    thumbOk = true;
                    console.log('   ✔ thumbnail set');
                } catch (e) {
                    console.log(`   ⚠ thumbnail not set: ${(e as Error).message}${(e as YouTubeError).status === 403 ? ' (custom thumbnails need a phone-verified channel: youtube.com/verify)' : ''}`);
                }
            }
            let capsOk = false;
            if (j.captions && !o['no-captions']) {
                try {
                    await insertCaption(token, video.id, j.captions, metaOpts.language, metaOpts.language.startsWith('pt') ? 'Português' : metaOpts.language);
                    capsOk = true;
                    console.log('   ✔ captions uploaded');
                } catch (e) {
                    console.log(`   ⚠ captions not uploaded: ${(e as Error).message}${(e as YouTubeError).status === 403 ? ' (needs the youtube.force-ssl scope on the Nango integration)' : ''}`);
                }
            }
            await writeUploaded(j.clipDir, {
                videoId: video.id,
                url,
                uploadedAt: new Date().toISOString(),
                privacyStatus: j.meta.status.privacyStatus,
                title: j.meta.snippet.title,
                thumbnail: thumbOk,
                captions: capsOk
            });
        } catch (e) {
            failed++;
            process.stdout.write('\n');
            const err = e as YouTubeError;
            console.error(`   ✖ ${err.message}`);
            if (err.body) console.error(`     ${err.body.slice(0, 400).replace(/\n/g, ' ')}`);
            if (err.message.includes('quotaExceeded') || err.message.includes('uploadLimitExceeded')) {
                console.error('   daily quota/upload limit reached; stopping. It resets at midnight Pacific Time.');
                break;
            }
            console.error('   (re-run the same command to resume: the upload session is saved)');
        }
    }
    console.log(failed ? `\ndone with ${failed} failure(s).` : '\ndone.');
    return failed ? 1 : 0;
}

/** Set (or replace) the custom thumbnail of clips already on YouTube. No re-upload, 50 quota units each. */
async function cmdThumbnail(argv: string[]): Promise<number> {
    const { values: o, positionals } = parseArgs({
        args: argv,
        allowPositionals: true,
        options: { force: { type: 'boolean', default: false } }
    });
    if (!positionals.length) {
        console.error('thumbnail: give clip folders or video folders that were already uploaded');
        return 2;
    }
    const base = process.env.INIT_CWD || process.cwd();
    const dirs = await expandTargets(positionals.map((p) => path.resolve(base, p)));
    const token = tokenProvider(loadConfig());
    let failed = 0;
    for (const dir of dirs) {
        const rel = path.relative(process.cwd(), dir);
        const rec = await readUploaded(dir);
        const image = path.join(dir, 'thumbnail.jpg');
        if (!rec) {
            console.log(`skip ${rel}: not uploaded yet`);
            continue;
        }
        if (!existsSync(image)) {
            console.log(`skip ${rel}: no thumbnail.jpg`);
            continue;
        }
        if (rec.thumbnail && !o.force) {
            console.log(`skip ${rel}: thumbnail already set → ${rec.url}`);
            continue;
        }
        try {
            await setThumbnail(token, rec.videoId, image);
            await writeUploaded(dir, { ...rec, thumbnail: true });
            console.log(`✔ ${rel}: thumbnail set on ${rec.url}`);
        } catch (e) {
            failed++;
            const err = e as YouTubeError;
            console.error(`✖ ${rel}: ${err.message}`);
            if (err.status === 403) {
                console.error('   custom thumbnails need a phone-verified channel: YouTube Studio → Settings → Channel → Feature eligibility (or youtube.com/verify), then re-run this command');
            }
        }
    }
    return failed ? 1 : 0;
}

async function main(): Promise<number> {
    const [cmd, ...rest] = process.argv.slice(2);
    switch (cmd) {
        case 'connect':
            await cmdConnect();
            return 0;
        case 'status':
            await cmdStatus();
            return 0;
        case 'upload':
            return cmdUpload(rest);
        case 'thumbnail':
            return cmdThumbnail(rest);
        case undefined:
        case 'help':
        case '--help':
        case '-h':
            console.log(HELP);
            return 0;
        default:
            console.error(`unknown command "${cmd}"\n\n${HELP}`);
            return 2;
    }
}

main().then(
    (code) => process.exit(code),
    (e) => {
        console.error(`error: ${(e as Error).message}`);
        process.exit(1);
    }
);
