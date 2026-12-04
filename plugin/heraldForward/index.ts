import { definePluginSettings } from "@api/Settings";
import definePlugin, { OptionType, PluginNative } from "@utils/types";
import { ChannelStore, GuildStore, RestAPI, UserStore } from "@webpack/common";

const Native = VencordNative.pluginHelpers.HeraldForward as PluginNative<typeof import("./native")>;

const settings = definePluginSettings({
    url: { type: OptionType.STRING, description: "Herald ingest URL", default: "" },
    token: { type: OptionType.STRING, description: "Herald bearer token", default: "" },
});

const MAX_QUEUE = 5000;
const FLUSH_MS = 2000;
let queue: any[] = [];
let timer: ReturnType<typeof setTimeout> | null = null;
let inventoryTimer: ReturnType<typeof setTimeout> | null = null;
let readsTimer: ReturnType<typeof setTimeout> | null = null;
let reading = false;

// Inventory inspects only stores the client already loaded. The one thing that
// asks Discord for anything is readHistory below, and only when Herald has
// queued a read (`herald discord read`): it never marks messages read, joins,
// subscribes or sends.
function inventory() {
    const guilds = Object.values(GuildStore.getGuilds()).map(g => ({ id: g.id, name: g.name }));
    const channels = guilds.flatMap(g =>
        Object.values(ChannelStore.getMutableGuildChannelsForGuild(g.id))
            .filter(c => c.name && c.name !== "___hidden___").map(c => ({
            id: c.id, name: c.name, guild_id: g.id, type: c.type, parent_id: c.parent_id,
        })));
    enqueue({ type: "inventory", guilds, channels, ts: new Date().toISOString() });
}

function queueInventory() {
    if (!inventoryTimer) inventoryTimer = setTimeout(() => {
        inventoryTimer = null;
        inventory();
    }, 15000);
}

function describe(channelId: string, guildId?: string) {
    const channel: any = ChannelStore.getChannel(channelId);
    const dm = !!channel && (channel.type === 1 || channel.type === 3);
    let name: string | undefined = channel?.name;
    if (dm && !name) {
        name = (channel.recipients ?? [])
            .map((id: string) => (UserStore.getUser(id) as any)?.globalName ?? UserStore.getUser(id)?.username)
            .join(", ");
    }
    return { dm, channel: name, guild: guildId ? GuildStore.getGuild(guildId)?.name : undefined };
}

function toEvent(type: string, message: any, guildId?: string) {
    const channelId = message.channel_id ?? message.channelId;
    const author = message.author && {
        id: message.author.id,
        name: message.author.globalName ?? message.author.global_name ?? message.author.username,
    };
    const ts = message.timestamp?.toISOString?.() ?? message.timestamp;
    return {
        type, id: message.id, channel_id: channelId, guild_id: guildId ?? message.guild_id,
        ...describe(channelId, guildId ?? message.guild_id),
        author, content: message.content, ts,
        attachments: (message.attachments ?? []).map((a: any) => a.filename),
        attachment_urls: (message.attachments ?? []).map((a: any) => a.url).filter(Boolean),
        embeds: (message.embeds ?? []).map((e: any) => ({
            title: e.title, description: e.description, url: e.url,
            fields: (e.fields ?? []).map((f: any) => ({ name: f.name, value: f.value })),
            image: e.image?.url, thumbnail: e.thumbnail?.url,
        })),
        reply_to: message.message_reference?.message_id,
    };
}

function enqueue(ev: any) {
    if (queue.length >= MAX_QUEUE) queue.shift();
    queue.push(ev);
    if (!timer) timer = setTimeout(flush, FLUSH_MS);
}

async function flush() {
    timer = null;
    if (!queue.length || !settings.store.url || !settings.store.token) return;
    const batch = queue;
    queue = [];
    const res = await Native.post(settings.store.url, settings.store.token, JSON.stringify({ events: batch }));
    if (res.status !== 200) {
        // Keep the batch for the next attempt, newest events last.
        queue = batch.concat(queue).slice(-MAX_QUEUE);
        timer = setTimeout(flush, 15000);
    }
}


const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));
const readsUrl = () => settings.store.url.replace(/\/ingest\/?$/, "/reads");

// Page backward through one channel the user can already see, the way the
// client does when someone scrolls up: 100 messages a page, a pause of three to
// seven seconds between pages, stopping at the requested date or page limit.
async function readHistory(job: any) {
    const channel: any = ChannelStore.getChannel(job.channel_id);
    if (!channel) return { error: "channel not visible to this client" };
    const since = Date.parse(job.since);
    let before: string | undefined;
    let count = 0;
    let oldest: string | undefined;
    for (let page = 0; page < (job.max_pages ?? 20); page++) {
        const res: any = await RestAPI.get({
            url: `/channels/${job.channel_id}/messages`,
            query: { limit: 100, ...(before ? { before } : {}) },
            retries: 2,
        });
        const batch: any[] = res?.body ?? [];
        if (!batch.length) break;
        for (const m of batch) {
            enqueue(toEvent("create", { ...m, channel_id: job.channel_id }, channel.guild_id));
            count++;
        }
        const last = batch[batch.length - 1];
        before = last.id;
        oldest = last.timestamp;
        if (Date.parse(last.timestamp) < since || batch.length < 100) break;
        await sleep(3000 + Math.random() * 4000);
    }
    return { count, oldest };
}

// "dms": every direct or group conversation whose last message is after `since`.
function recentDms(since: number): string[] {
    const store: any = ChannelStore;
    const chans: any[] = store.getSortedPrivateChannels?.() ?? [];
    const when = (id?: string) => id ? Number((BigInt(id) >> 22n) + 1420070400000n) : 0;
    return chans.filter(c => when(c.lastMessageId) >= since).slice(0, 25).map(c => c.id);
}

async function runJob(job: any) {
    if (job.channel_id !== "dms") return readHistory(job);
    let count = 0;
    let oldest: string | undefined;
    for (const id of recentDms(Date.parse(job.since))) {
        const r: any = await readHistory({ ...job, channel_id: id });
        count += r.count ?? 0;
        if (r.oldest && (!oldest || r.oldest < oldest)) oldest = r.oldest;
        await sleep(3000 + Math.random() * 4000);
    }
    return { count, oldest };
}

async function checkReads() {
    readsTimer = null;
    try {
        if (!reading && settings.store.url && settings.store.token) {
            const res = await Native.get(readsUrl(), settings.store.token);
            const jobs = res.status === 200 ? JSON.parse(res.body ?? "{}").reads ?? [] : [];
            for (const job of jobs) {
                reading = true;
                let result: any;
                try {
                    result = await runJob(job);
                } catch (e) {
                    result = { error: String(e).slice(0, 300) };
                }
                await flush();
                await Native.post(`${readsUrl()}/${job.id}/done`, settings.store.token, JSON.stringify(result));
                reading = false;
            }
        }
    } finally {
        reading = false;
        readsTimer = setTimeout(checkReads, 50000 + Math.random() * 20000);
    }
}

function start() {
    queueInventory();
    readsTimer = setTimeout(checkReads, 30000);
}

export default definePlugin({
    name: "HeraldForward",
    description: "Forwards every message this client receives to a Herald server, and reads channel history Herald asks for.",
    authors: [{ name: "Herald", id: 0n }],
    settings,
    start,
    stop() {
        if (inventoryTimer) clearTimeout(inventoryTimer);
        inventoryTimer = null;
        if (timer) clearTimeout(timer);
        timer = null;
        if (readsTimer) clearTimeout(readsTimer);
        readsTimer = null;
    },
    flux: {
        GUILD_CREATE: queueInventory,
        GUILD_DELETE: queueInventory,
        CHANNEL_CREATE: queueInventory,
        CHANNEL_UPDATE: queueInventory,
        CHANNEL_DELETE: queueInventory,
        MESSAGE_CREATE({ message, optimistic, guildId }: any) {
            if (optimistic || !message) return;
            enqueue(toEvent("create", message, guildId));
        },
        // History the client pages in by itself, as someone scrolls a channel.
        // This never asks Discord for anything; it keeps what was already fetched.
        LOAD_MESSAGES_SUCCESS({ channelId, messages }: any) {
            const guildId = (ChannelStore.getChannel(channelId) as any)?.guild_id;
            for (const message of messages ?? []) {
                if (message.content != null) enqueue(toEvent("create", { ...message, channel_id: channelId }, guildId));
            }
        },
        MESSAGE_UPDATE({ message, guildId }: any) {
            if (!message || message.content == null) return;
            enqueue(toEvent("update", message, guildId));
        },
        MESSAGE_DELETE({ id, channelId, guildId }: any) {
            enqueue({ type: "delete", id, channel_id: channelId, guild_id: guildId });
        },
    },
});
