import datetime as dt, json, pathlib, sqlite3, sys, unittest
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(pathlib.Path.home() / "herald" / "lib"))


def user(uid="5", name="ada-1815", glob="Ada", nick="Ada Lovelace"):
    return NS(id=uid, name=name, global_name=glob, nick=nick, bot=False)


def message(mid="100", channel=None, content="hello", author=None):
    guild = NS(id=603, name="Rover Team")
    channel = channel or NS(id=9, name="software")
    return NS(id=mid, guild=guild, channel=channel, author=author or user(), content=content,
              created_at=dt.datetime(2026, 12, 11, 20, 0, tzinfo=dt.timezone.utc),
              attachments=[NS(filename="plot.png", url="https://cdn.discordapp.com/a/plot.png")],
              embeds=[], reference=NS(message_id=99), edited_at=None,
              type=NS(name="reply"))


class BotTest(unittest.TestCase):
    def setUp(self):
        from herald import db
        self.db = db
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA)
        self.addCleanup(self.con.close)
        import discord_bot, discord_ingest
        self.B, self.ing = discord_bot, discord_ingest

    def data(self, ext="9:100"):
        r = self.con.execute("SELECT title, data FROM facts WHERE external_id=?", (ext,)).fetchone()
        return r["title"], json.loads(r["data"])

    def test_event_shape_matches_plugin_keys(self):
        ev = self.B.event("create", message())
        self.assertEqual((ev["id"], ev["channel_id"], ev["guild_id"]), ("100", "9", "603"))
        self.assertEqual(ev["author"]["name"], "Ada Lovelace")
        self.assertEqual(ev["author"]["username"], "ada-1815")
        self.assertEqual(ev["reply_to"], "99")
        self.assertEqual(ev["attachments"], ["plot.png"])
        self.assertNotIn("message_type", ev)

    def test_thread_records_parent(self):
        parent = NS(name="sim")
        thread = NS(id=77, name="radio test", parent=parent, parent_id=12)
        ev = self.B.event("create", message(channel=thread))
        self.assertEqual(ev["channel"], "sim › radio test")
        self.assertEqual(ev["thread"]["parent_id"], "12")

    def test_client_event_keeps_bot_nickname(self):
        self.ing.ingest(self.con, [self.B.event("create", message())])
        client = {"type": "update", "id": "100", "channel_id": "9", "content": "hello!",
                  "author": {"id": "5", "name": "Ada"}}
        self.ing.ingest(self.con, [client])
        title, d = self.data()
        self.assertEqual(d["author"]["name"], "Ada Lovelace")
        self.assertEqual(title, "Ada Lovelace in Rover Team #software")
        self.assertEqual(d["seen_by"], ["bot", "client"])

    def test_one_row_for_both_feeds(self):
        self.ing.ingest(self.con, [{"type": "create", "id": "100", "channel_id": "9",
                                    "author": {"id": "5", "name": "Ada"}, "content": "hello",
                                    "ts": "2026-12-11T20:00:00+00:00"}])
        self.ing.ingest(self.con, [self.B.event("create", message())])
        n = self.con.execute("SELECT count(*) FROM facts WHERE source='discord'").fetchone()[0]
        self.assertEqual(n, 1)

    def test_cursor_only_moves_forward(self):
        cur = {}
        self.assertTrue(self.B.advance(cur, "9", "100"))
        self.assertFalse(self.B.advance(cur, "9", "50"))
        self.assertTrue(self.B.advance(cur, "9", "1000"))
        self.assertEqual(cur, {"9": "1000"})
        self.B.mark(self.con, cur)
        self.assertEqual(self.B.cursors(self.con), {"9": "1000"})

    def test_attachment_path_is_contained(self):
        p = self.B.attachment_path("9", "100", 0, "../../etc/passwd")
        self.assertNotIn("..", p.name)
        self.assertEqual(p.parent.name, "9")

    def test_covers_only_listed_guilds(self):
        with mock.patch.object(self.B.config, "get", return_value={"guilds": [603]}):
            self.assertTrue(self.B.covers(603))
            self.assertTrue(self.B.covers("603"))
            self.assertFalse(self.B.covers(604))
            self.assertFalse(self.B.covers(None))

    def test_bot_never_writes_to_discord(self):
        src = (pathlib.Path(__file__).resolve().parents[1] / "bin" / "herald-discord-bot").read_text()
        for call in (".send(", ".reply(", "add_reaction", ".join()", ".leave(", ".delete(",
                     ".edit(", "create_thread", ".typing("):
            self.assertNotIn(call, src)


if __name__ == "__main__":
    unittest.main()
