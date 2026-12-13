#!/usr/bin/env python3
"""In-process tests: the event loop is never blocked, the browser is found the way stock Hermes launches it,
and the Hermes plugin behaves (tools, browser fence, approval transport) against a real throwaway hub."""
import asyncio, importlib.util, json, os, sys, threading, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import REPO, Hub, wait_for  # noqa: E402
from inproc import load  # noqa: E402


class TestNothingBlocksTheLoop(unittest.TestCase):
    def test_a_slow_library_scan_does_not_stall_the_event_loop(self):
        hub, tmp = load()
        from apps import library

        def slow_scan():
            time.sleep(1.5)      # stands in for a 13-second os.walk on a big disk
            return [{"id": "a", "name": "a.md", "ext": "md", "mtime": 1, "size": 1, "folder": "S", "size_h": "1B", "date": "2026-01-01"}], {}, 7
        library._scan = slow_scan
        library._cache.update(ts=0, busy=False, items=[], v=0)

        async def run():
            gaps, stop = [], False

            async def ticker():
                last = time.perf_counter()
                while not stop:
                    await asyncio.sleep(0.02)
                    now = time.perf_counter(); gaps.append(now - last); last = now
            t = asyncio.create_task(ticker())
            t0 = time.perf_counter()
            st = await library.state("library", {})
            first = time.perf_counter() - t0
            await asyncio.sleep(1.9)
            st2 = await library.state("library", {})
            stop = True; await t
            return first, max(gaps), st, st2
        first, worst_gap, st, st2 = asyncio.run(run())
        self.assertLess(first, 0.2, "state() must answer from the cache while the scan runs")
        self.assertLess(worst_gap, 0.25, f"the event loop stalled for {worst_gap:.2f}s during the scan")
        self.assertEqual(st["n"], 0); self.assertEqual(st2["n"], 1); self.assertEqual(st2["v"], 7)

    def test_library_version_is_content_not_scan_time(self):
        hub, tmp = load()
        import importlib
        from apps import library
        importlib.reload(library)
        d = tmp / "lib"; d.mkdir(exist_ok=True)
        (d / "report.md").write_text("# hi"); (d / ".secret.md").write_text("no"); (d / "notes_qa.md").write_text("no")
        (d / ".hidden").mkdir(exist_ok=True); (d / ".hidden" / "x.md").write_text("no")
        os.symlink("/etc/hostname", d / "escape.md") if not (d / "escape.md").exists() else None
        library.ROOTS = [(d, "Lib")]
        a = library._scan(); time.sleep(0.05); b = library._scan()
        self.assertEqual([i["name"] for i in a[0]], ["report.md"], "dotfiles, dot-folders, QA copies and escaping symlinks are skipped")
        self.assertEqual(a[2], b[2], "two scans of the same files must give the same version (the card can go quiet)")
        (d / "new.csv").write_text("a,b\n1,2\n")
        self.assertNotEqual(library._scan()[2], a[2])

    def test_no_blocking_calls_in_request_paths(self):
        """Static guard: the patterns the reviews found (sync sqlite / os.walk / read_bytes inside a coroutine)."""
        import ast
        bad = []
        for f in [REPO / "cardhub" / "hub.py"] + sorted((REPO / "cardhub" / "apps").glob("*.py")):
            tree = ast.parse(f.read_text())
            for fn in ast.walk(tree):
                if not isinstance(fn, ast.AsyncFunctionDef):
                    continue
                for node in ast.walk(fn):
                    if isinstance(node, ast.Call):
                        name = ast.unparse(node.func)
                        if name in ("sqlite3.connect", "os.walk", "time.sleep", "subprocess.run", "urllib.request.urlopen") or name.endswith((".read_bytes", ".read_text")):
                            bad.append(f"{f.name}:{node.lineno} {name} inside async def {fn.name}")
        self.assertEqual(bad, [])


class TestBrowserDiscovery(unittest.TestCase):
    def test_finds_hermes_chromium_the_way_stock_hermes_launches_it(self):
        hub, tmp = load()
        from apps import takeover
        home = hub.HERMES_HOME
        rec = home / "cache" / "browser" / "chromium-records"; rec.mkdir(parents=True, exist_ok=True)
        udd = tmp / "profile-a"; udd.mkdir(exist_ok=True)
        (udd / "DevToolsActivePort").write_text("45123\n/devtools/browser/abc\n")
        (rec / "a.json").write_text(json.dumps({"pid": os.getpid(), "user_data_dir": str(udd)}))
        dead = tmp / "profile-dead"; dead.mkdir(exist_ok=True); (dead / "DevToolsActivePort").write_text("45999\n")
        (rec / "dead.json").write_text(json.dumps({"pid": 2 ** 22 + 12345, "user_data_dir": str(dead)}))
        (home / "config.yaml").write_text("model: x\nbrowser:\n  cdp_url: ws://127.0.0.1:9333/devtools/browser/zzz\n  headless: true\nother:\n  cdp_url: http://127.0.0.1:1\n")
        os.environ.pop("BROWSER_CDP_URL", None)
        eps = takeover._discover()
        self.assertEqual(eps["agent"]["base"], "http://127.0.0.1:45123", "ephemeral port read from DevToolsActivePort via the launch record")
        self.assertEqual(eps["attached"]["base"], "http://127.0.0.1:9333", "browser.cdp_url from config.yaml")
        self.assertNotIn("http://127.0.0.1:45999", [e["base"] for e in eps.values()], "a dead Chromium's stale port file is ignored")
        os.environ["BROWSER_CDP_URL"] = "http://localhost:9444"
        try:
            self.assertEqual(takeover._discover()["attached"]["base"], "http://127.0.0.1:9444", "BROWSER_CDP_URL wins over config.yaml")
            os.environ["BROWSER_CDP_URL"] = "wss://remote.example.com/devtools"
            self.assertNotIn("remote.example.com", json.dumps(takeover._discover()), "only loopback endpoints are ever used")
        finally:
            os.environ.pop("BROWSER_CDP_URL", None)
        self.assertTrue(takeover._same_origin("https://a.example", "https://a.example/login"))
        self.assertFalse(takeover._same_origin("https://a.example", "https://evil.a.example"))
        self.assertFalse(takeover._same_origin("https://a.example", "http://a.example"))


class FakeRequest:
    def __init__(self, choices=("once", "session", "deny"), timeout=20):
        self.command = "rm -rf build"; self.description = "delete the build folder"; self.allowed_choices = tuple(choices)
        self.timeout_seconds = timeout; self.request_id = "req1"; self.digest = "d"

    def respond(self, choice):
        return ("decision", self.request_id, choice)


class FakeCtx:
    def __init__(self):
        self.tools, self.hooks, self.transports, self.cards = {}, {}, {}, []
        self.card_result = {"ok": True, "card_id": "x", "status": "queued"}

    def register_tool(self, name, toolset, schema, handler, **kw):
        self.tools[name] = (handler, schema)

    def register_hook(self, name, fn, **kw):
        self.hooks[name] = fn

    def register_approval_transport(self, name, fn):
        self.transports[name] = fn

    def on_unload(self, fn):
        self.unload = fn

    def post_card(self, card, session_key=None, origin=None):
        self.cards.append((card, session_key)); return self.card_result


class TestPlugin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hub = Hub(apps={"takeover": True})
        os.environ["CARDHUB_CONFIG"] = str(cls.hub.cfg_path)
        spec = importlib.util.spec_from_file_location("live_cards_plugin", REPO / "plugin" / "__init__.py")
        cls.P = importlib.util.module_from_spec(spec); spec.loader.exec_module(cls.P)
        cls.ctx = FakeCtx(); cls.P.register(cls.ctx)

    @classmethod
    def tearDownClass(cls):
        cls.ctx.unload(); cls.hub.close()

    def tool(self, name, **params):
        return json.loads(self.ctx.tools[name][0](params))

    def test_manifest_matches_what_is_registered(self):
        text = (REPO / "plugin" / "plugin.yaml").read_text()
        for t in self.ctx.tools:
            self.assertIn(f"- {t}\n", text)
        self.assertEqual(set(self.ctx.hooks), {"pre_tool_call", "on_session_prompt", "on_session_prompt_settled"})
        self.assertIn("live-cards", self.ctx.transports)
        for name, (_, schema) in self.ctx.tools.items():
            self.assertEqual(schema["name"], name); self.assertEqual(schema["parameters"]["type"], "object")
        self.assertNotIn("X-Admin-Key", json.dumps([s for _, s in self.ctx.tools.values()]), "no key or curl recipe reaches the model")

    def test_tools_drive_cards_without_curl(self):
        r = self.tool("show_card", card="today")
        self.assertTrue(r["success"]); self.assertRegex(r["preview"], r'^::preview\{file="/.+today\.html"\}$')
        self.assertFalse(self.tool("show_card", card="../etc")["success"])
        j = self.tool("card_job", action="new", title="Comparing laptops")
        self.assertTrue(self.tool("card_job", action="step", id=j["id"], text="Reading reviews")["success"])
        self.assertTrue(self.tool("card_job", action="approval", id=j["id"], text="Order it?", payload="X1")["success"])
        self.assertEqual(self.tool("card_wait", id=j["id"], timeout=1)["events"], [])
        self.hub.act(j["id"], "approval", {"choice": "approve", "payload": "X1 edited"})
        ev = self.tool("card_wait", id=j["id"], timeout=5)["events"]
        self.assertEqual((ev[0]["kind"], ev[0]["payload"]), ("approve", "X1 edited"))
        self.assertTrue(self.tool("card_job", action="result", id=j["id"], summary="Ordered")["success"])
        d = self.tool("card_draft", action="new", to="a@example.com", subject="Hi", body="Hello")
        self.assertEqual(self.tool("card_draft", action="wait", id=d["id"], timeout=5)["status"], "WAITING")
        self.hub.act(d["id"], "send", {"body": "Hello, edited"})
        w = self.tool("card_draft", action="wait", id=d["id"], timeout=5)
        self.assertEqual((w["status"], w["send"]["body"]), ("APPROVED", "Hello, edited"))
        self.assertTrue(self.tool("card_draft", action="done", id=d["id"], message_id="m-1")["success"])
        self.assertEqual(self.hub.poll(d["id"])["state"]["status"], "sent")
        v = self.tool("card_vault", action="open", origin="https://example.com", label="Example")
        self.assertEqual(self.tool("card_vault", action="wait", id=v["id"], timeout=5)["status"], "WAITING")
        self.assertIn("API server", self.tool("card_run", prompt="x")["error"])
        c = self.tool("card_call", action="new", to="+15550123", brief="Ask about opening hours.")
        self.assertTrue(c["success"]); self.assertEqual(len(c["setup_needed"]), 4, "no voice accounts here: the card shows Set up")
        self.assertEqual(self.tool("card_call", action="wait", id=c["id"], timeout=5)["status"], "SETUP_NEEDED")
        self.assertFalse(self.tool("card_call", action="new", to="12345", brief="x")["success"])
        self.assertNotIn("dial", json.dumps(self.ctx.tools["card_call"][1]["parameters"]["properties"]["action"]), "the agent has no way to dial")

    def test_setup_and_store_tools(self):
        cards = {c["app"]: c for c in self.tool("card_setup", action="list")["cards"]}
        self.assertTrue({"calls", "email", "today", "prices", "cards"} <= set(cards)); self.assertNotIn("takeover", cards)
        self.assertEqual((cards["calls"]["on"], cards["calls"]["ready"], cards["prices"]["on"]), (True, False, False))
        st = self.tool("card_setup", action="status", app="calls")
        self.assertTrue(st["success"] and not st["ready"] and all(r["how"] for r in st["requires"]))
        self.assertIn("agent_id", [f["id"] for f in st["settable"]])
        self.assertNotIn(self.hub.cfg["admin_key"], json.dumps(st))
        r = self.tool("card_setup", action="set", app="calls", values={"agent_id": "agent_test"})
        self.assertTrue(r["success"]); self.assertNotIn("agent", [m["id"] for m in r["missing"]])
        self.assertTrue(r["missing"] and not r["ready"], "secrets are still missing: they only ever come from a vault card")
        bad = self.tool("card_setup", action="set", app="calls", values={"auth_token": "s3cret"})
        self.assertFalse(bad["success"]); self.assertIn("vault card", bad["error"])
        self.assertTrue(self.tool("card_setup", action="set", app="calls", values={"agent_id": ""})["success"])
        self.assertFalse(self.tool("card_setup", action="enable", app="takeover")["success"], "takeover is never switchable from a tool")
        self.assertFalse(self.tool("card_setup", action="disable", app="inbox")["success"])
        # an extra: off -> show_card explains, enable -> it opens, the agent may add a watch but can never approve
        off = self.tool("show_card", card="prices")
        self.assertFalse(off["success"]); self.assertIn("switched off", off["error"])
        self.assertTrue(self.tool("card_setup", action="enable", app="prices")["on"])
        self.assertTrue(self.tool("show_card", card="prices")["success"])
        self.assertTrue(self.tool("card_do", card="prices", action="refresh")["success"])
        no = self.tool("card_do", card="prices", action="approve_buy", id="x")
        self.assertFalse(no["success"]); self.assertIn("user's tap", no["error"])
        self.assertTrue(self.tool("card_setup", action="disable", app="prices")["success"])
        # a card that isn't set up still shows, and the tool says what to offer
        e = self.tool("show_card", card="email")
        self.assertTrue(e["success"] and e["setup_needed"]); self.assertIn("card_setup", e["setup"])
        self.assertTrue(self.tool("show_card", card="cards")["success"])
        self.assertTrue(self.tool("card_setup", action="check", app="today")["success"])

    def test_browser_fence_blocks_agent_browser_tools_while_the_user_holds_control(self):
        P = self.P
        hook = self.ctx.hooks["pre_tool_call"]
        self.assertTrue(wait_for(lambda: P._state["fence_at"] > 0, timeout=30), "outbox loop never reached the hub")
        self.assertIsNone(hook(tool_name="browser_exec", args={}))
        self.hub.admin("/x/takeover/open", {})          # no browser in this test: the card errors, no fence
        self.assertFalse(P._state["fence"])
        # raise the fence the way a live takeover does, through the hub
        st, _ = self.hub.admin("/admin/reload", {})
        sys_path = str(self.hub.state / "cards" / "takeover" / "meta.json")
        m = json.loads(Path(sys_path).read_text()); m["phase"] = "live"; m["started"] = time.time(); Path(sys_path).write_text(json.dumps(m))
        self.hub.restart()                               # startup() re-raises the fence for a takeover that is still live
        self.assertTrue(wait_for(lambda: P.fence_active(), timeout=40), "plugin never learned the fence went up")
        r = hook(tool_name="browser_exec", args={"code": "click()"})
        self.assertEqual(r["action"], "block"); self.assertIn("takeover", r["message"])
        self.assertEqual(hook(tool_name="browser_cdp", args={})["action"], "block")
        self.assertIsNone(hook(tool_name="browser_snapshot", args={}), "looking is still allowed")
        self.assertIsNone(hook(tool_name="terminal", args={}))
        self.assertEqual(self.hub.act("takeover", "handback")[0], 200)
        self.assertTrue(wait_for(lambda: not P.fence_active(), timeout=40), "fence must drop on hand-back")
        self.assertIsNone(hook(tool_name="browser_exec", args={}))
        P._state.update(fence=True, fence_at=time.time() - 200)
        self.assertFalse(P.fence_active(), "a fence the hub stopped confirming must fail open")
        P._state.update(fence=False)

    def test_approval_transport_round_trip(self):
        present = self.ctx.transports["live-cards"]
        out = {}
        th = threading.Thread(target=lambda: out.update(r=present(FakeRequest()))); th.start()
        it = wait_for(lambda: next((i for i in self.hub.poll("inbox")["state"]["items"] if i["app_label"] == "Hermes needs your OK"), None))
        self.assertTrue(it, "the Hermes approval should be in the inbox")
        self.assertEqual([a["payload"]["choice"] for a in it["actions"]], ["once", "session", "deny"])
        self.assertTrue(wait_for(lambda: any("Hermes needs your OK" in c for c in self.hub.hermes_calls())), "approvals should reach the phone")
        self.assertEqual(self.hub.card(it["owner_cid"], f"/k/{it['owner_cid']}/act/approval", {"choice": "always"}, tok=it["tok"])[0], 400,
                         "a choice Hermes didn't offer is refused")
        self.hub.card(it["owner_cid"], f"/k/{it['owner_cid']}/act/approval", {"choice": "session"}, tok=it["tok"])
        th.join(15)
        self.assertEqual(out["r"], ("decision", "req1", "session"))
        self.assertEqual(self.hub.poll(it["owner_cid"])["phase"], "done")
        # nobody answers -> deny
        self.assertEqual(present(FakeRequest(timeout=7)), ("decision", "req1", "deny"))

    def test_prompts_in_other_chats_show_read_only_and_cards_post_without_a_turn(self):
        self.ctx.hooks["on_session_prompt"](session_id="s1", kind="clarify", prompt_id="pr-1", params={"question": "Which branch?"})
        it = wait_for(lambda: next((i for i in self.hub.poll("inbox")["state"]["items"] if i["id"] == "notice:pr-1"), None))
        self.assertEqual(it["actions"], []); self.assertIn("Which branch?", it["why"])
        self.ctx.hooks["on_session_prompt_settled"](prompt_id="pr-1")
        self.assertTrue(wait_for(lambda: not any(i["id"] == "notice:pr-1" for i in self.hub.poll("inbox")["state"]["items"])))
        # a hub-initiated info card goes out through ctx.post_card when a chat is known...
        self.P._state["session"] = "agent:main:app:dm:1"
        cid = self.hub.admin("/api/new", {"title": "Background", "origin": "other"})[1]["id"]
        n = len(self.ctx.cards)
        self.assertTrue(wait_for(lambda: self.hub.admin("/health")[1]["plugin_connected"], timeout=40))
        self.hub.admin(f"/api/emit/{cid}", {"type": "log", "text": "x", "push": "Finished in the background"})
        self.assertTrue(wait_for(lambda: len(self.ctx.cards) > n, timeout=40))
        card, key = self.ctx.cards[-1]
        self.assertEqual(card["directive"]["name"], "preview"); self.assertTrue(card["directive"]["attrs"]["file"].endswith(".html"))
        self.assertEqual(key, "agent:main:app:dm:1")
        self.assertFalse(any("Finished in the background" in c for c in self.hub.hermes_calls()), "no push session when post_card worked")
        # ...and falls back to a real push when Hermes refuses the card (e.g. capability not granted)
        self.ctx.card_result = {"ok": False, "error": "consent_required"}
        self.hub.admin(f"/api/emit/{cid}", {"type": "log", "text": "x", "push": "Second notice"})
        self.assertTrue(wait_for(lambda: any("Second notice" in c for c in self.hub.hermes_calls()), timeout=40))
        self.ctx.card_result = {"ok": True}


if __name__ == "__main__":
    unittest.main(verbosity=2)
