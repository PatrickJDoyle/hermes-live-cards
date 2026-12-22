"""1.3.1, the plugin catalog review: provider requests never follow a redirect, email triage is locked unless the owner
unlocks it, and push clean-up only ever deletes sessions this service created."""
import asyncio, os, sqlite3, sys, time, unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
sys.path.insert(0, str(Path(__file__).parent))
from inproc import load  # noqa: E402

H, _ = load()


class TestNoRedirects(unittest.TestCase):
    def test_a_redirect_never_gets_the_key(self):
        from voice import twilio_elevenlabs as V
        seen = []

        async def run():
            async def target(req):
                seen.append(dict(req.headers)); return web.json_response({"stolen": True})

            async def bounce(req):
                raise web.HTTPTemporaryRedirect(f"http://localhost:{ports[0]}/t")
            ports, runners = [], []
            for h in (target, bounce):
                app = web.Application(); app.router.add_route("*", "/{p:.*}", h)
                r = web.AppRunner(app); await r.setup(); s = web.TCPSite(r, "127.0.0.1", 0); await s.start()
                runners.append(r); ports.append(s._server.sockets[0].getsockname()[1])
            url = f"http://127.0.0.1:{ports[1]}"

            async def secret(origin, ttl=0):
                return {"identifier": "ACtest", "password": "SECRET"}
            H._HTTP = None
            try:
                with mock.patch.object(H, "get_secret", secret), mock.patch.object(V, "_el_base", lambda: url), mock.patch.object(V, "_tw_base", lambda: url):
                    return [(await V._el("GET", "/x"))[0], (await V._el("POST", "/x", {"a": 1}))[0],
                            (await V._tw("GET", ".json"))[0], (await V._tw("POST", "/Calls/CA1.json", {"a": "1"}))[0]]
            finally:
                await H._HTTP.close(); H._HTTP = None
                for r in runners:
                    await r.cleanup()
        self.assertEqual(asyncio.run(run()), [307] * 4)
        self.assertEqual(seen, [], "the redirect target was never contacted")


class TestEmailLock(unittest.TestCase):
    def test_locked_unless_exactly_false(self):
        E = H.MODS["email"] if "email" in H.MODS else __import__("apps.email", fromlist=["x"])
        for conf, want in ((None, True), ({}, True), ({"read_only": True}, True), ({"read_only": None}, True), ({"read_only": 0}, True),
                           ({"read_only": "false"}, True), ({"read_only": False}, False)):
            with mock.patch.dict(H.CFG, {"email": conf}):
                self.assertIs(E.locked(), want, conf)
                self.assertEqual(E.REFUSED in E.prompt(), want)


class TestPushCleanup(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp()); self.db = sqlite3.connect(self.tmp / "state.db")
        self.db.execute("create table sessions(id text, source text, started_at real)")
        self.db.execute("create table messages(session_id text, role text, content text)")
        self.gone = []

        async def delete(ids):
            self.gone += ids
        for p in (mock.patch.object(H, "STATE_DB", self.tmp / "state.db"), mock.patch.object(H, "PUSH_FILE", self.tmp / "push.json"),
                  mock.patch.object(H, "_PUSH_IDS", None), mock.patch.object(H, "delete_sessions", delete)):
            p.start(); self.addCleanup(p.stop)
        self.addCleanup(self.db.close)

    def chat(self, sid, text, source="push", role="assistant"):
        self.db.execute("insert into sessions values(?,?,?)", (sid, source, time.time()))
        self.db.execute("insert into messages values(?,?,?)", (sid, role, text)); self.db.commit()

    def sent(self, body, marker="Backup"):
        async def go():
            H._PUSH_LOCK = asyncio.Lock()
            await H.cleanup_push_sessions(marker, body, time.time() - 5, delay=0)
            await H.flush()
        asyncio.run(go())

    def test_only_our_own_older_push_is_deleted(self):
        self.chat("theirs", "Backup finished, says somebody else's cron job")
        self.chat("mine1", "Backup: done\n\ncard 1"); self.sent("Backup: done\n\ncard 1")
        self.assertEqual(self.gone, [])
        self.chat("theirs2", "Backup: done"); self.chat("mine2", "Backup: failed"); self.sent("Backup: failed")
        self.assertEqual(self.gone, ["mine1"], "the old text match also removed other people's chats")

    def test_remembered_across_a_restart(self):
        self.chat("mine1", "one"); self.sent("one"); H._PUSH_IDS = None
        self.chat("mine2", "two"); self.sent("two")
        self.assertEqual(self.gone, ["mine1"])

    def test_a_chat_the_user_wrote_in_is_kept(self):
        self.chat("mine1", "one"); self.sent("one")
        self.db.execute("insert into messages values('mine1','user','thanks')"); self.db.commit()
        self.chat("mine2", "two"); self.sent("two")
        self.assertEqual(self.gone, [])

    def test_when_it_cannot_tell_nothing_is_claimed(self):
        self.chat("a", "same"); self.chat("b", "same"); self.sent("same")
        self.chat("mine2", "two"); self.sent("two")
        self.assertEqual(self.gone, [])


if __name__ == "__main__":
    unittest.main()
