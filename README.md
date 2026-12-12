# herald-discord

A [Herald](https://github.com/benmross/herald) extension. Messages from every
Discord server and DM your own client can see, kept as `source='discord',
kind='message'` facts, with selected club channels read for events and
opportunities.

```bash
herald ext install https://github.com/benmross/herald-discord
herald ext setup discord
```

Pieces: `bin/herald-discord-webhook` (listens on `discord.webhook_bind`, port
8791, bearer token `discord.webhook_token`), `lib/discord_ingest.py` (events to
facts), and `plugin/heraldForward/` (a Vencord user plugin that forwards the
client's MESSAGE_CREATE, MESSAGE_UPDATE and MESSAGE_DELETE events).

## Installing the plugin

On a machine that runs Discord:

1. Build Vencord from source with `plugin/heraldForward` copied to
   `src/userplugins/heraldForward`, using `pnpm buildStandalone`, which makes
   the `vencordDesktop*` files Vesktop loads. Point Vesktop at `dist` with
   `vencordDir` in `~/.config/vesktop/state.json` (not settings.json).
2. In the plugin's settings set the URL to `http://<webhook address>:8791/ingest`
   and the token to the value of `discord.webhook_token`.

The plugin also forwards any history the client pages in itself
(LOAD_MESSAGES_SUCCESS), so scrolling a channel backfills it, and attachment CDN
URLs are kept in `data.attachment_urls`. Those URLs are signed and expire.

Messages arrive only while that client is running and online. In very large
servers Discord may not deliver every channel to a client that is not looking
at it.

## Running the client without a desktop

The client does not need a desktop session or a VM. On a Linux machine with
`xvfb-run`, a user unit keeps it running on an invisible display (enable
lingering so it runs while you are logged out):

```ini
[Service]
ExecStart=/usr/bin/xvfb-run -a -s "-screen 0 1280x800x24 -nolisten tcp" %h/opt/vesktop/vesktop --disable-gpu
Restart=always
RestartSec=30
Nice=10
CPUQuota=100%
MemoryHigh=1400M
MemoryMax=2G

[Install]
WantedBy=default.target
```

It settles around 500 MB. Current Vencord needs Node 22 or newer to build. To
see the client, `DISPLAY=:99 import -window root shot.png` (ImageMagick).

## Reading history on request

`herald discord read <channel...> --since YYYY-MM-DD` (or `--watched`, or `--dms`)
queues a read. The plugin asks the webhook for work about once a minute, then
pages backward through one channel at a time with the client's own session
(the request the client makes when someone scrolls up), 100 messages a page
with a pause of three to seven seconds, stopping at the date or `--pages`.
Messages go through the normal ingest path, which de-duplicates by id.
`herald discord reads` shows progress.

This asks Discord for data, which passive forwarding never did. Discord's terms
prohibit automating a user account, so keep reads small, paced and on demand.

## Selected club announcements

`discord.watch_channels` explicitly selects channel IDs and their guild IDs,
with `events` and `opportunities` flags. `herald collect discord_watch` routes
only those already received messages into private event messages and opportunity
leads. DMs, deleted messages and messages containing any of
`discord.exclude_terms` are excluded.
Every source message retains its Discord link. Edits are read again.

`herald cycle discord_events` reads new announcements together in one bounded
session, including attachment images and embed text, using `discord.read_engine`
or the install's chosen engine. It makes no call when nothing changed. Its
timer runs twice an hour. Images use already received Discord CDN links, without
account credentials or redirects. Missing image details are left for retry.
The initial backlog is bounded by `discord.read_limit` (default 100).

With the [umd](https://github.com/benmross/herald-umd) extension, event
readings enter its campus review through `lib/discord_source.py`, listed in
`umd.extra_sources`, and `discord.after_events_collect` set to `umd_events`
publishes new ones straight away.
Opportunity leads enter the ordinary opportunities collector and Scout. Image
readings preserve stated eligibility and deadlines without assuming eligibility.
Private source content stays marked private, including when merged into a
public listing. A message deletion is not evidence of an event cancellation.

The plugin also forwards server/channel metadata from its existing cache and
embeds delivered with messages. It does not fetch history, add subscriptions,
join servers, send, react or mark messages read. Coverage is always partial:
the client must be online, and Discord need not deliver unloaded channels.
No user token is read or used by the integration. The existing Vesktop/Vencord
client itself is outside Discord's supported clients; passive delivery cannot
be represented as a guarantee against account enforcement.

## Delivery delay observation

`discord_delivery/state` records when observation began. For each newly stored
message in a monitored guild/channel, `discord_delivery/receipt` permanently
records the original Discord send time, first ledger write time and delay.
Duplicates, edits, history reloads and deletion cannot replace that first write.
Existing messages are not backfilled with guessed first-arrival times.

Run `herald-discord-latency --hours 24` to get measured message counts, median,
95th percentile, maximum delay, per-channel counts and links to the slowest
messages. The default significant delay is five minutes; change the report's
threshold with `--significant-seconds`. All timings are retained regardless
of that threshold. Reports are local, read-only and make no model calls.

Newly imported history sent before observation began is counted separately,
as are unknown send times and negative delays indicating clock inconsistency.
Zero measured delays cannot prove that no messages were permanently missed:
there is no independent census of what the client never received. This measures
arrival in the ledger, separately from scheduled AI and calendar processing.
It changes no Discord notification, subscription or channel-loading behavior.

## Read-only bot

A server can add Herald as a bot instead of relying on your client. The bot
uses Discord's official API: it receives every message, thread and forum post
in channels it can view, with edits and deletes, records server nicknames
beside usernames, saves attachments before their links expire (under
`raw/discord-attachments/`), stores scheduled events, and after any outage
pages each channel forward from the last message it stored. It never posts,
reacts, joins threads or changes anything; the invite asks only for View
Channels and Read Message History. It records only the servers in
`discord.bot.guilds` and ignores any other server it is added to. Your client
keeps covering DMs and every other server; both feeds land in the same rows.

1. discord.com/developers/applications, New Application. On the Bot page, turn
   on Message Content Intent and reset the token.
2. `herald secret request discord.bot_token --why 'Discord bot token'` and
   paste it there, never in chat.
3. `herald config set discord.bot '{"guilds": ["<server id>"]}'`.
4. Send a server admin the invite link (permissions 66560 = View Channels +
   Read Message History):
   `https://discord.com/oauth2/authorize?client_id=<application id>&scope=bot&permissions=66560`.
   For private channels, the admin adds the bot's role to them.
5. `herald services install && systemctl --user enable --now herald-discord-bot`.
   The unit can be enabled first: it waits for the token, and once connected
   it sends you the invite link and, after catching up, what it can read.

Health shows as the `discord_bot` collector. `herald discord read` on a channel
in a bot server is carried out by the bot rather than the client.
