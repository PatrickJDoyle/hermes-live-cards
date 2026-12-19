#!/usr/bin/env python3
"""1.2.0: a card opened inside Telegram as a Mini App. The bot token and user ids here are made up; the Bot API is a
stub on 127.0.0.1. Nothing reaches Telegram. 1.3.0: the card service never sees the bot token (and reads no .env): the
plugin reads it through Hermes, sends the message itself and hands over only the Mini App signature key.

  python3 -W ignore -m unittest tests.test_telegram -v
"""
import hashlib, hmac, importlib.util, json, os, sys, threading, time, unittest
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugin" / "companion"))
import tg  # noqa: E402
import test_units  # noqa: E402  (FakeCtx only)
from harness import ADMIN, REPO, SECRET, Hub, StubSite, token, wait_for  # noqa: E402

BOT = "123456:TEST-not-a-real-bot-token"
USER = 4242
KEY = tg.webapp_key(BOT)


def init_data(uid=USER, bot=BOT, age=60, **extra):
    """initData signed exactly the way Telegram does it."""
    f = {"auth_date": str(int(time.time() - age)), "query_id": "AAtest", "user": json.dumps({"id": uid, "first_name": "Sam"}), **extra}
    secret = hmac.new(b"WebAppData", bot.encode(), hashlib.sha256).digest()
    f["hash"] = hmac.new(secret, "\n".join(f"{k}={f[k]}" for k in sorted(f)).encode(), hashlib.sha256).hexdigest()
    return urlencode(f)


class TestInitData(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(tg.check(init_data(), KEY, {USER}), USER)

    def test_tampered_hash_or_field(self):
        d = init_data()
        self.assertIsNone(tg.check(d.replace("hash=", "hash=0"), KEY, {USER}))
        self.assertIsNone(tg.check(d.replace("Sam", "Eve"), KEY, {USER}), "any field changed breaks the hash")
        self.assertIsNone(tg.check(d, tg.webapp_key("999:other-bot"), {USER}), "another bot's initData is not ours")
        self.assertIsNone(tg.check(d + "&auth_date=1", KEY, {USER}), "duplicate keys are refused")

    def test_wrong_user(self):
        self.assertIsNone(tg.check(init_data(uid=777), KEY, {USER}))
        self.assertIsNone(tg.check(init_data(), KEY, set()), "no allowlist, nobody")

    def test_expired(self):
        self.assertEqual(tg.check(init_data(age=86000), KEY, {USER}), USER)
        self.assertIsNone(tg.check(init_data(age=86401 + 60), KEY, {USER}))

    def test_missing(self):
        for d in ("", "user=%7B%22id%22%3A4242%7D", "garbage", init_data().split("&hash=")[0]):
            self.assertIsNone(tg.check(d, KEY, {USER}), d)
        self.assertIsNone(tg.check(init_data(), b"", {USER}), "no key handed over, nothing validates")

    def test_allowlist_from_config_or_hermes(self):
        self.assertEqual(tg.allowed({}, "4242, 17,@name,*"), {4242, 17})
        self.assertEqual(tg.allowed({"allowed_users": [5]}, "4242"), {5})
        self.assertEqual(tg.allowed({}), set())

    def test_the_key_is_not_the_token(self):
        self.assertNotIn(BOT.encode(), KEY); self.assertEqual(len(KEY), 32)
        self.assertFalse(hasattr(tg, "hermes_env"), "no .env reader left")


def hand_over(hub, bot=BOT, users=str(USER)):
    """What the plugin does (POST /api/plugin/secrets), without the plugin."""
    return hub.admin("/api/plugin/secrets", {"values": {}, "tg": {"key": tg.webapp_key(bot).hex(), "users": users}})


class TestTelegramHub(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub()
        (cls.hub.home / ".env").write_text(f"TELEGRAM_BOT_TOKEN={BOT}\nTELEGRAM_ALLOWED_USERS={USER}\n")   # must be ignored
        cls.cid = cls.hub.admin("/api/new", {"title": "Comparing laptops"})[1]["id"]
        assert cls.hub.admin("/api/tg/send", {"id": cls.cid})[0] == 409, "nothing handed over: the .env is never read"
        assert cls.hub.anon(f"/tg/{cls.cid}")[0] == 404
        assert hand_over(cls.hub)[0] == 200
        cls.other = cls.hub.admin("/api/new", {"title": "Never sent"})[1]["id"]
        assert cls.hub.admin("/api/tg/send", {"id": cls.cid})[0] == 200

    @classmethod
    def tearDownClass(cls):
        cls.hub.close()

    def test_loader_carries_no_card_and_no_key(self):
        st, page = self.hub.anon(f"/tg/{self.cid}")
        self.assertEqual(st, 200)
        self.assertIn(tg.SCRIPT, page)
        for secret in (token(self.cid), ADMIN, SECRET, "__CARD__", "Comparing laptops"):
            self.assertNotIn(secret, page)
        self.assertEqual(self.hub.anon("/tg/job_doesnotexist")[0], 404)
        self.assertEqual(self.hub.anon(f"/tg/{self.other}")[0], 404, "a card never sent to Telegram doesn't open there")
        self.assertEqual(self.hub.anon(f"/tg/{self.other}", init_data().encode(), headers={"Content-Type": "text/plain"})[0], 404)

    def test_no_card_content_without_valid_init_data(self):
        for body in (b"", b"garbage", init_data(uid=777).encode(), init_data(age=90000).encode(),
                     init_data().replace("hash=", "hash=f").encode()):
            st, out = self.hub.anon(f"/tg/{self.cid}", body, headers={"Content-Type": "text/plain"})
            self.assertEqual(st, 403, body)
            self.assertNotIn(token(self.cid), out); self.assertNotIn("Comparing", out)

    def test_valid_init_data_gets_the_card_with_the_telegram_shim(self):
        st, out = self.hub.anon(f"/tg/{self.cid}", init_data().encode(), headers={"Content-Type": "text/plain", "X-Forwarded-For": "100.64.0.9"})
        self.assertEqual(st, 200)
        self.assertIn(token(self.cid), out, "the card's own per-card token, as in the Hermes app")
        self.assertLess(out.index("__TG__"), out.index("Content-Security-Policy"), "shim first in <head>")
        self.assertIn('--muted-foreground', out)
        self.assertNotIn(ADMIN, out)

    def test_font_fallback_only_when_the_host_sets_none(self):
        css = (REPO / "plugin" / "companion" / "templates" / "_glass.css").read_text()
        self.assertIn(':where(html){font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}', css)
        card = Path(json.loads((self.hub.state / "cards" / self.cid / "meta.json").read_text())["card"]).read_text()
        self.assertIn(":where(html){font-family:system-ui", card)

    def test_send_gets_the_card_ready_and_never_holds_the_token(self):
        st, d = self.hub.admin("/api/tg/send", {"id": self.cid, "text": "Your laptop comparison", "button": "Open"})
        self.assertEqual(st, 200, d)
        self.assertEqual((d["chat"], d["url"], d["text"], d["button"]),
                         (str(USER), f"{self.hub.url}/tg/{self.cid}", "Your laptop comparison", "Open"), "the single allowed user by default")
        for secret in (token(self.cid), ADMIN, SECRET, BOT, KEY.hex()):
            self.assertNotIn(secret, json.dumps(d))
        self.assertNotIn(BOT, (self.hub.tmp / "hub.log").read_text())
        self.assertEqual(self.hub.card(self.cid, "/api/tg/send", {"id": self.cid})[0], 403, "admin only")
        self.assertEqual(self.hub.anon("/api/tg/send", {"id": self.cid})[0], 403)

    def test_say_needs_init_data_and_the_plugin(self):
        self.assertEqual(self.hub.anon(f"/tg/{self.cid}/say", {"init_data": init_data(uid=1), "text": "hi"})[0], 403)
        self.assertEqual(self.hub.anon(f"/tg/{self.cid}/say", {"init_data": init_data(), "text": "hi"}), (200, {"ok": False}),
                         "no plugin connected: the card says 'Reply in the chat instead'")


class FakeCtx(test_units.FakeCtx):
    def __init__(self, settings=None):
        super().__init__(settings); self.injected = []

    def inject_message(self, content, role="user", *, session_key=None, origin=None):
        self.injected.append((content, role, origin)); return True


class TestTelegramSayThroughPlugin(unittest.TestCase):
    """A model-turn button in Telegram reaches Hermes' public ctx.inject_message for that user's Telegram DM."""

    @classmethod
    def setUpClass(cls):
        cls.bot = StubSite(lambda m, p, q, b, h: (200, {"ok": True, "result": {"message_id": 1}}))
        cls.hub = Hub()
        test_units.fake_secret_scope().update({"TELEGRAM_BOT_TOKEN": BOT, "TELEGRAM_ALLOWED_USERS": str(USER)})
        spec = importlib.util.spec_from_file_location("live_cards_plugin_tg", REPO / "plugin" / "__init__.py")
        cls.P = importlib.util.module_from_spec(spec); spec.loader.exec_module(cls.P)
        cls.P.TELEGRAM_API = cls.bot.url
        cls.ctx = FakeCtx({"companion_config": str(cls.hub.cfg_path)}); cls.P.register(cls.ctx)

    @classmethod
    def tearDownClass(cls):
        cls.ctx.unload(); cls.hub.close(); test_units.SECRETS.clear()

    def test_card_telegram_sends_a_keyless_button_from_inside_hermes(self):
        cid = self.hub.admin("/api/new", {"title": "Comparing laptops"})[1]["id"]
        n = len(self.bot.calls)
        r = json.loads(self.ctx.tools["card_telegram"][0]({"id": cid, "text": "Your laptop comparison", "button": "Open"}))
        self.assertTrue(r["success"], r)
        method, path, body, _ = self.bot.calls[n]
        self.assertEqual((method, path), ("POST", f"/bot{BOT}/sendMessage"), "sent by the plugin, with the token it read through Hermes")
        self.assertEqual(body["chat_id"], str(USER))
        url = body["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
        self.assertEqual(url, f"{self.hub.url}/tg/{cid}")
        for secret in (token(cid), ADMIN, SECRET, BOT):
            self.assertNotIn(secret, json.dumps(body))
        # the card service got only the signature key, and now opens the card for that user
        st, out = self.hub.anon(f"/tg/{cid}", init_data().encode(), headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 200); self.assertIn(token(cid), out)
        self.assertNotIn(BOT, json.dumps(self.hub.admin("/health")[1])); self.assertNotIn(BOT, (self.hub.tmp / "hub.log").read_text())

    def test_say_is_injected_into_the_users_telegram_chat(self):
        self.assertIn("card_telegram", self.ctx.tools)
        self.assertTrue(wait_for(lambda: "say" in self.hub.admin("/health")[1].get("plugin_caps", []), timeout=15))
        self.assertTrue(wait_for(lambda: self.P._state["fence_at"], timeout=40), "the plugin's first poll (it only learns the sequence)")
        cid = self.hub.admin("/api/new", {"title": "Job"})[1]["id"]
        st, d = self.hub.anon(f"/tg/{cid}/say", {"init_data": init_data(), "text": "show the cards card"})
        self.assertEqual((st, d), (200, {"ok": True}))
        self.assertEqual(self.ctx.injected, [("show the cards card", "user",
                                              {"platform": "telegram", "chat_id": str(USER), "chat_type": "dm", "user_id": str(USER)})])


if __name__ == "__main__":
    unittest.main(verbosity=2)
