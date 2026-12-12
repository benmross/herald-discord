"""A read-only Discord bot for servers that have invited Herald.

The Vencord plugin sees what the user's own client receives, which in a large
server is not every channel, nothing while the client is down, and history only
by automating the user's account. A server that adds Herald as a bot gets all of
it through Discord's official API instead: every message, thread and forum post
in channels the bot can see, edits and deletes, and after any outage the bot
pages each channel forward from the last message it stored.

It never writes to Discord. The code has no send, react, join, leave or
moderation call, the invite asks only for View Channels and Read Message
History, and it records only the guilds listed in `discord.bot.guilds`.

Messages go through discord_ingest with the same `<channel>:<message>` keys as
the plugin, so the two feeds de-duplicate into one row per message.

This module holds the pure parts (message to event, cursors, attachment paths)
so they can be tested without a socket; bin/herald-discord-bot runs the client.
"""

from __future__ import annotations

import datetime as dt
import json
import re

from herald import config, db

NAME = "discord_bot"
ATTACH_MAX = 25 * 1024 * 1024


def settings() -> dict:
    s = config.get("discord.bot") or {}
    return {"guilds": [str(g) for g in s.get("guilds") or []],
            "backfill_days": int(s.get("backfill_days") or 30),
            "attachments": s.get("attachments", True),
            "attachments_max_mb": int(s.get("attachments_max_mb") or 25)}


def covers(guild_id) -> bool:
    return bool(guild_id) and str(guild_id) in settings()["guilds"]


def _author(user, member=None) -> dict | None:
    if user is None:
        return None
    nick = getattr(member, "nick", None) or getattr(user, "nick", None)
    glob = getattr(user, "global_name", None)
    out = {"id": str(user.id), "username": user.name,
           "name": nick or glob or user.name}
    if nick:
        out["nick"] = nick
    if glob:
        out["global_name"] = glob
    if getattr(user, "bot", False):
        out["bot"] = True
    return out


def _embed(e) -> dict:
    return {"title": e.title, "description": e.description, "url": e.url,
            "fields": [{"name": f.name, "value": f.value} for f in e.fields],
            "image": e.image.url if e.image else None,
            "thumbnail": e.thumbnail.url if e.thumbnail else None}


def where(channel) -> dict:
    """Channel fields for a message: a thread records its parent too."""
    parent = getattr(channel, "parent", None)
    out = {"channel_id": str(channel.id), "channel": getattr(channel, "name", None)}
    if parent is not None and getattr(channel, "parent_id", None):
        out["thread"] = {"id": str(channel.id), "name": channel.name,
                         "parent_id": str(channel.parent_id), "parent": parent.name}
        out["channel"] = f"{parent.name} › {channel.name}"
    return out


def event(kind: str, m) -> dict:
    """A discord.py Message as the plugin's event shape, with bot-only extras."""
    guild = m.guild
    ev = {"type": kind, "id": str(m.id), **where(m.channel),
          "guild_id": str(guild.id) if guild else None,
          "guild": guild.name if guild else None,
          "author": _author(m.author, m.author if hasattr(m.author, "nick") else None),
          "content": m.content,
          "ts": m.created_at.astimezone(dt.timezone.utc).isoformat(),
          "attachments": [a.filename for a in m.attachments],
          "attachment_urls": [a.url for a in m.attachments],
          "embeds": [_embed(e) for e in m.embeds],
          "reply_to": str(m.reference.message_id) if m.reference and m.reference.message_id else None,
          "via": "bot"}
    if m.edited_at:
        ev["edited_at"] = m.edited_at.astimezone(dt.timezone.utc).isoformat()
    if getattr(m, "type", None) is not None and m.type.name not in ("default", "reply"):
        ev["message_type"] = m.type.name
    return ev


def attachment_path(channel_id: str, message_id: str, index: int, filename: str):
    safe = re.sub(r"\.{2,}", "_", re.sub(r"[^A-Za-z0-9._-]+", "_", filename or "file"))
    safe = safe.lstrip(".")[-120:] or "file"
    return config.RAW / "discord-attachments" / str(channel_id) / f"{message_id}-{index}-{safe}"


def record_files(con, channel_id: str, message_id: str, files: list[str]) -> None:
    con.execute("UPDATE facts SET data=json_set(COALESCE(data,'{}'),'$.attachment_files',json(?)) "
                "WHERE source='discord' AND kind='message' AND external_id=?",
                (json.dumps(files), f"{channel_id}:{message_id}"))
    con.commit()


# Cursors: the newest message id the bot itself has stored, per channel. Kept
# separately from what the plugin stored, because the plugin may hold a later
# message while missing earlier ones.

def cursors(con) -> dict:
    row = con.execute("SELECT cursor FROM collector_state WHERE collector=?", (NAME,)).fetchone()
    try:
        return json.loads(row["cursor"]) if row and row["cursor"] else {}
    except ValueError:
        return {}


def advance(cur: dict, channel_id: str, message_id: str) -> bool:
    old = cur.get(str(channel_id))
    if old is None or int(message_id) > int(old):
        cur[str(channel_id)] = str(message_id)
        return True
    return False


def mark(con, cur: dict, ok: bool = True, *, error: str | None = None,
         partial: bool = False, coverage: dict | None = None) -> None:
    db.mark_collector(con, NAME, ok, cursor=json.dumps(cur, sort_keys=True), error=error,
                      partial=partial, coverage=coverage)


def inventory_fact(con, guild, channels: list[dict]) -> None:
    db.put_fact(con, "discord", "inventory", external_id=f"bot:{guild.id}",
                ts=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                title=f"Channels the Herald bot can read in {guild.name}",
                data={"guilds": [{"id": str(guild.id), "name": guild.name}],
                      "channels": channels, "coverage": "bot: channels it can view"})
    con.commit()
