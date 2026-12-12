"""Ask the user's own Discord client to read a channel's recent history.

The plugin used to forward only what the client received while running, so
when the client was down from 20 November to 3 December 2026 those two weeks
were simply missing, and nothing could fill them. Now Herald can queue a read:
`herald discord read <channel> --since <date>`. The HeraldForward plugin checks
the queue about once a minute, pages backward through that channel with the
client's own session (the same request the client makes when someone scrolls
up), pauses a few seconds between pages, stops at the date, and forwards the
messages through the ordinary ingest path, which already de-duplicates by id.

Account risk, stated plainly: Discord's terms prohibit automating a user
account. The plugin is already a modified client; asking it to fetch history on
request is closer to what Discord looks for than passive forwarding. The limits
here keep it to small, paced, on-demand reads of channels the user can already
see: one channel at a time, `max_pages` of 100 messages each, never polling.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import secrets

from herald import config, db

QUEUE = config.HOME / "run" / "discord-reads.json"
LOCK = config.HOME / "run" / "discord-reads.lock"


class _Locked:
    def __enter__(self):
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        self.fd = open(LOCK, "w")
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        try:
            self.rows = json.loads(QUEUE.read_text())
        except (OSError, ValueError):
            self.rows = []
        return self

    def save(self):
        tmp = QUEUE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.rows, indent=1))
        os.replace(tmp, QUEUE)

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        self.fd.close()


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def add(channel_id: str, since: str, label: str, max_pages: int = 20) -> dict:
    with _Locked() as q:
        for r in q.rows:
            if r["channel_id"] == channel_id and r["status"] in ("queued", "reading"):
                r["since"] = min(r["since"], since)
                q.save()
                return r
        job = {"id": secrets.token_hex(4), "channel_id": channel_id, "label": label,
               "since": since, "max_pages": max_pages, "status": "queued", "queued": _now(),
               "via": "bot" if _bot_channel(channel_id) else "client"}
        q.rows.append(job)
        q.save()
        return job


def _bot_channel(channel_id: str) -> bool:
    """A channel in a server the bot records is read through the bot's official API."""
    import discord_bot
    hit = [c for c in _inventory() if c["id"] == channel_id]
    return bool(hit) and discord_bot.covers(hit[0].get("guild_id"))


def pending(via: str = "client") -> list[dict]:
    """What the plugin (or the bot) should read next: queued jobs, plus any stuck reading for 30 minutes."""
    cutoff = dt.datetime.now().astimezone() - dt.timedelta(minutes=30)
    with _Locked() as q:
        out = []
        for r in q.rows:
            stale = r["status"] == "reading" and dt.datetime.fromisoformat(r["started"]) < cutoff
            if r.get("via", "client") != via:
                continue
            if r["status"] == "queued" or stale:
                r["status"], r["started"] = "reading", _now()
                out.append(r)
                break  # one channel at a time
        q.save()
        return out


def finish(job_id: str, result: dict) -> bool:
    with _Locked() as q:
        for r in q.rows:
            if r["id"] == job_id:
                r.update(status="error" if result.get("error") else "done", finished=_now(),
                         count=result.get("count"), oldest=result.get("oldest"),
                         error=result.get("error"))
                q.save()
                return True
    return False


def _inventory() -> list[dict]:
    # The client's inventory (external_id 'client') covers its servers; each bot
    # server has its own row ('bot:<guild>'), which wins for that server.
    with db.session() as c:
        rows = c.execute("SELECT external_id, data FROM facts WHERE source='discord' "
                         "AND kind='inventory'").fetchall()
    out: dict[str, dict] = {}
    for row in sorted(rows, key=lambda r: r["external_id"] != "client"):
        data = json.loads(row["data"] or "{}")
        guilds = {g["id"]: g["name"] for g in data.get("guilds", [])}
        for ch in data.get("channels", []):
            out[ch["id"]] = {**ch, "guild": guilds.get(ch.get("guild_id"), "")}
    return list(out.values())


def resolve(name: str) -> list[dict]:
    """A channel id, `guild/channel`, or a channel name (matched across servers)."""
    chans = _inventory()
    if name.isdigit():
        hit = [c for c in chans if c["id"] == name]
        return hit or [{"id": name, "name": name, "guild": "?"}]
    guild, _, chan = name.rpartition("/")
    chan = chan.lstrip("#").lower()
    hits = [c for c in chans if c["name"].lower() == chan
            and (not guild or guild.lower() in c["guild"].lower())]
    exact = [c for c in hits if guild and c["guild"].lower() == guild.lower()]
    return exact or hits


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="herald discord")
    sub = p.add_subparsers(dest="op", required=True)
    rd = sub.add_parser("read", help="ask the client to read channels' recent history")
    rd.add_argument("channels", nargs="*", help="channel id, guild/channel, or channel name")
    rd.add_argument("--watched", action="store_true", help="every channel in discord.watch_channels")
    rd.add_argument("--dms", action="store_true", help="every DM and group DM active since the date")
    rd.add_argument("--since", required=True, help="YYYY-MM-DD: read back to this date")
    rd.add_argument("--pages", type=int, default=20, help="most pages of 100 per channel (default 20)")
    sub.add_parser("reads", help="the read queue and results")
    args = p.parse_args(argv)
    if args.op == "reads":
        with _Locked() as q:
            rows = q.rows[-40:]
        for r in rows:
            extra = (f", {r.get('count')} messages back to {r.get('oldest')}" if r["status"] == "done"
                     else f", {r.get('error')}" if r["status"] == "error" else "")
            print(f"{r['id']}  {r['status']:8} {r['label']} since {r['since'][:10]}{extra}")
        if not rows:
            print("no reads queued")
        return 0
    since = dt.datetime.fromisoformat(args.since).astimezone().isoformat(timespec="seconds")
    targets = []
    if args.watched:
        known = {c["id"]: c for c in _inventory()}
        for cid in (config.get("discord.watch_channels") or {}):
            c = known.get(cid, {"id": cid, "name": cid, "guild": "?"})
            targets.append(c)
    if args.dms:
        targets.append({"id": "dms", "name": "recent DMs", "guild": "DM"})
    for name in args.channels:
        hits = resolve(name)
        if len(hits) != 1:
            print(f"{name}: {'no' if not hits else len(hits)} matching channels"
                  + ("" if not hits else ": " + ", ".join(f"{h['guild']}/{h['name']} ({h['id']})"
                                                        for h in hits[:8])))
            return 2
        targets += hits
    if not targets:
        print("name channels, or pass --watched or --dms")
        return 2
    for c in targets:
        job = add(c["id"], since, f"{c.get('guild', '?')}/#{c.get('name', c['id'])}", args.pages)
        print(f"queued {job['label']} back to {args.since} ({job['id']})")
    print("Channels in servers the bot records are read by the bot; others by the client, "
          "one channel at a time, a page every few seconds; "
          "`herald discord reads` shows progress.")
    return 0
