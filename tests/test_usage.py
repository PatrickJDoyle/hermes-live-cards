#!/usr/bin/env python3
"""Claude usage: the Set up face without a sign-in, defensive parsing, expiry, alerts, and the token staying put.
The API is a StubSite; nothing here talks to Anthropic."""
import json, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Hub, StubSite, wait_for  # noqa: E402

TOKEN = "sk-ant-oat01-TEST-TOKEN-never-shown-anywhere"
GOOD = {"five_hour": {"utilization": 42.0, "resets_at": "2030-01-01T10:00:00+00:00"},
        "seven_day": {"utilization": 17, "resets_at": "2030-01-05T00:00:00Z"},
        "seven_day_opus": None, "future_window": {"utilization": 3.5, "resets_at": None},
        "flag": {"utilization": True}, "words": {"utilization": "lots"}, "note": "text", "extra_usage": {"is_enabled": False, "utilization": None}}


class TestUsage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.answer = [200, GOOD]
        cls.api = StubSite(lambda method, path, q, body, headers: tuple(cls.answer) if path == "/api/oauth/usage" else None)
        cls.dir = Path(tempfile.mkdtemp(prefix="usage-test-"))
        cls.cred = cls.dir / ".credentials.json"
        cls.hub = Hub(apps={"usage": True}, cfg={"usage": {"credentials": str(cls.cred), "api_url": cls.api.url, "refresh_min": 0}})

    @classmethod
    def tearDownClass(cls):
        cls.hub.close(); cls.api.close()

    def state(self):
        return self.hub.poll("usage").get("state") or {}

    def refresh(self, until):
        self.hub.act("usage", "refresh")
        self.assertTrue(wait_for(lambda: until(self.state()), timeout=10), self.state())

    def test_setup_face_then_usage(self):
        h = self.hub
        self.assertIn("usage", h.anon("/health")[1]["apps"])
        self.assertEqual(h.admin("/x/usage/open", {})[0], 200)
        # no sign-in yet: the Set up face, and the app's own code does not run
        d = h.poll("usage")
        self.assertNotIn("state", d)
        self.assertFalse(d["setup"]["ready"])
        self.assertEqual([(i["id"], i["ok"], i["optional"]) for i in d["setup"]["items"]], [("signin", False, False)])
        self.assertTrue(d["setup"]["items"][0]["why"])
        self.assertEqual(self.api.calls, [], "nothing is asked of Claude without a sign-in")
        card = next(c for c in h.admin("/api/cards")[1]["cards"] if c["name"] == "usage")
        self.assertEqual((card["tier"], card["enabled"], card["ready"]), ("extra", True, False))
        self.assertIn("claude", card["requires"][0]["how"].lower())
        self.cred.write_text(json.dumps({"claudeAiOauth": {"accessToken": "", "subscriptionType": "max"}}))
        self.assertFalse(h.admin("/api/setup/usage", {})[1]["ready"], "an empty token is not a sign-in")
        # signed in: the card works
        self.cred.write_text(json.dumps({"claudeAiOauth": {"accessToken": TOKEN, "refreshToken": "r-" + TOKEN, "subscriptionType": "max"}}))
        self.assertTrue(wait_for(lambda: "state" in h.poll("usage"), timeout=10))
        self.assertNotIn("setup", h.poll("usage"))
        self.assertTrue(wait_for(lambda: len(self.state().get("windows") or []) == 3, timeout=10), self.state())
        s = self.state()
        self.assertEqual([(w["id"], w["pct"]) for w in s["windows"]], [("five_hour", 42.0), ("seven_day", 17.0), ("future_window", 3.5)])
        self.assertEqual(s["windows"][0]["label"], "Current session (5 hours)")
        self.assertEqual(s["windows"][2]["label"], "Future window", "an unknown window is shown by name")
        self.assertEqual(s["windows"][0]["resets"], 1893492000.0); self.assertIsNone(s["windows"][2]["resets"])
        self.assertEqual((s["plan"], s["error"]), ("max", None))
        method, path, _, hdr = self.api.calls[-1]
        self.assertEqual((method, path, hdr["Authorization"]), ("GET", "/api/oauth/usage", "Bearer " + TOKEN))
        self.assertEqual(hdr.get("anthropic-beta"), "oauth-2025-04-20")
        self.assertEqual(self.pushes(), [], "nothing is near a limit")

        # a limit is crossed: one push, not one per refresh
        self.answer[1] = {**GOOD, "five_hour": {"utilization": 95.2, "resets_at": "2030-01-01T10:00:00+00:00"}}
        self.refresh(lambda s: s["windows"][0]["pct"] == 95.2)
        self.assertTrue(wait_for(lambda: len(self.pushes()) == 1), self.pushes())
        self.assertIn("95%", self.pushes()[0])
        n = len(self.api.calls)
        self.hub.act("usage", "refresh")
        self.assertTrue(wait_for(lambda: len(self.api.calls) > n))
        self.assertTrue(any(sec["id"] == "usage" for sec in h.poll("today")["state"]["sections"]))
        h.restart()
        self.assertTrue(wait_for(lambda: len(self.state().get("windows") or []) == 3, timeout=10))
        self.assertEqual(len(self.pushes()), 1, "still one push after another refresh and a restart")
        # the next window (a new reset time) may alert again
        self.answer[1] = {**GOOD, "five_hour": {"utilization": 91, "resets_at": "2030-01-01T15:00:00+00:00"}}
        self.refresh(lambda s: s["windows"] and s["windows"][0]["pct"] == 91.0)
        self.assertTrue(wait_for(lambda: len(self.pushes()) == 2), self.pushes())

        # expired sign-in, garbage, an answer with nothing in it: plain words, the last good figures kept
        self.answer[:] = [401, {"error": {"type": "authentication_error"}}]
        self.refresh(lambda s: s["error"] and "expired" in s["error"])
        self.assertEqual(len(self.state()["windows"]), 3)
        self.answer[:] = [200, "<html>gateway error</html>"]
        self.refresh(lambda s: s["error"] and "Couldn't read" in s["error"])
        self.answer[:] = [500, {"error": "boom"}]
        self.refresh(lambda s: s["error"] and "Couldn't read" in s["error"])
        self.answer[:] = [200, {"note": "nothing here", "five_hour": {"used": 3}}]
        self.refresh(lambda s: s["error"] and "no usage figures" in s["error"])
        self.answer[:] = [200, GOOD]
        self.refresh(lambda s: s["error"] is None and s["windows"][0]["pct"] == 42.0)

        # the token went to the API and nowhere else
        blobs = [json.dumps(h.poll("usage")), json.dumps(h.admin("/api/cards")[1]), h.logtext(), "\n".join(h.hermes_calls())]
        blobs += [f.read_text(errors="ignore") for f in h.state.rglob("*") if f.is_file()]
        for b in blobs:
            self.assertNotIn(TOKEN, b)
        self.assertEqual(h.mode(h.state / "data" / "usage" / "state.json"), 0o600)
        self.assertEqual(json.loads(self.cred.read_text())["claudeAiOauth"]["accessToken"], TOKEN, "the credentials file is never written")

    def pushes(self):
        return [c for c in self.hub.hermes_calls() if c.startswith("send -t push") and "Claude usage" in c]


class TestParse(unittest.TestCase):
    def test_parse_is_defensive(self):
        from inproc import load
        load()
        from apps import usage as U
        self.assertEqual(U.parse_usage(None), []); self.assertEqual(U.parse_usage([1, 2]), []); self.assertEqual(U.parse_usage({"a": 1}), [])
        w = U.parse_usage({"seven_day_opus": {"utilization": 120, "resets_at": 1893492000}, "five_hour": {"utilization": -4, "resets_at": "garbage"}})
        self.assertEqual([(x["id"], x["pct"], x["resets"]) for x in w], [("five_hour", 0.0, None), ("seven_day_opus", 120.0, 1893492000.0)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
