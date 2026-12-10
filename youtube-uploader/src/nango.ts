// Nango handles the YouTube OAuth flow and keeps the access token fresh.
// We only use it for auth: uploads go straight to Google with that token (see youtube.ts),
// because Nango's proxy documents no streaming/size guarantees for multi-hundred-MB bodies.
import { Nango } from '@nangohq/node';

export interface NangoConfig {
    apiKey: string;
    host?: string | undefined; // omit for Nango Cloud; self-hosted URL otherwise
    integrationId: string; // the integration's unique key in your Nango dashboard (e.g. "youtube")
    connectionId?: string | undefined; // set after `connect`
    endUserId: string; // tag used to find the connection created by `connect`
}

export function loadConfig(env = process.env): NangoConfig {
    const apiKey = env.NANGO_API_KEY ?? env.NANGO_SECRET_KEY;
    if (!apiKey) {
        throw new Error('NANGO_API_KEY is not set. Copy .env.example to .env and fill it in (Nango dashboard → Environment Settings → API Keys).');
    }
    return {
        apiKey,
        host: env.NANGO_HOST || undefined,
        integrationId: env.NANGO_INTEGRATION_ID || 'youtube',
        connectionId: env.NANGO_CONNECTION_ID || undefined,
        endUserId: env.NANGO_END_USER_ID || 'cortes-maker'
    };
}

export function client(cfg: NangoConfig): Nango {
    return new Nango({ apiKey: cfg.apiKey, ...(cfg.host ? { host: cfg.host } : {}) });
}

/** Start the OAuth flow: returns a link to open in a browser (valid 30 minutes). */
export async function createConnectLink(cfg: NangoConfig): Promise<{ link: string; expiresAt: string }> {
    const { data } = await client(cfg).createConnectSession({
        tags: { end_user_id: cfg.endUserId },
        allowed_integrations: [cfg.integrationId]
    });
    return { link: data.connect_link, expiresAt: data.expires_at };
}

/** Poll until a connection tagged with our end user exists for the integration. */
export async function waitForConnection(cfg: NangoConfig, { timeoutMs = 10 * 60_000, everyMs = 3000, since = new Date(0) } = {}): Promise<string> {
    const nango = client(cfg);
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
        const res = await nango.listConnections({ integrationId: cfg.integrationId, tags: { end_user_id: cfg.endUserId } });
        const fresh = res.connections
            .filter((c) => new Date(c.created) >= since)
            .sort((a, b) => b.created.localeCompare(a.created));
        if (fresh[0]) {
            return fresh[0].connection_id;
        }
        await new Promise((r) => setTimeout(r, everyMs));
    }
    throw new Error('Timed out waiting for the YouTube connection. Did you finish the Google sign-in?');
}

export async function listConnections(cfg: NangoConfig) {
    const res = await client(cfg).listConnections({ integrationId: cfg.integrationId });
    return res.connections;
}

/**
 * Returns a function that yields a valid Google access token.
 * Nango refreshes tokens expiring within 15 minutes on getConnection; its docs advise not caching
 * tokens for more than 5 minutes, so we cache for 4.
 */
export function tokenProvider(cfg: NangoConfig): (forceRefresh?: boolean) => Promise<string> {
    if (!cfg.connectionId) {
        throw new Error('NANGO_CONNECTION_ID is not set. Run `npm run yt -- connect` first.');
    }
    const nango = client(cfg);
    const connectionId = cfg.connectionId;
    let cached: { token: string; at: number } | undefined;
    return async (forceRefresh = false) => {
        if (!forceRefresh && cached && Date.now() - cached.at < 4 * 60_000) {
            return cached.token;
        }
        const conn = await nango.getConnection(cfg.integrationId, connectionId, forceRefresh);
        const creds = conn.credentials as { access_token?: string; type?: string };
        if (!creds?.access_token) {
            throw new Error(`Connection ${connectionId} has no OAuth access token (credentials type: ${creds?.type ?? 'unknown'}).`);
        }
        cached = { token: creds.access_token, at: Date.now() };
        return creds.access_token;
    };
}
