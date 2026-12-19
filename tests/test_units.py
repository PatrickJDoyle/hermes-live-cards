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
        for f in [REPO / "plugin" / "companion" / "hub.py"] + sorted((REPO / "plugin" / "companion" / "apps").glob("*.py")):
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

    # Functions that touch the disk directly. Every one of them runs on a worker thread (off_loop, or the hub's
    # one writer thread via _io), or before the event loop exists. Nothing else in the hub or its apps may write.
    OFF_LOOP_ONLY = {
        "hub.py": {"_write_now", "_append_now", "_prune_once", "load_store", "_read_events", "_load_json", "_load_settings", "_fold_load"},
    }
    WRITES = ("os.open", "os.fdopen", "os.replace", "os.unlink", "os.remove", "os.rename", "os.makedirs", "os.mkdir", "shutil.rmtree", "shutil.copy",
              "shutil.copyfile", "shutil.move", "json.dump", "open")
    WRITE_ATTRS = (".write_text", ".write_bytes", ".mkdir", ".unlink", ".rmdir", ".touch", ".rename", ".replace_file")

    def test_no_file_write_can_run_on_the_event_loop(self):
        """Static guard for review item 15: save_meta, emit, meta, events, setup_save (and every other hub or app
        function) reach the disk only through hub.write_private / hub._io / hub.off_loop. A direct file write
        anywhere else fails here; so does calling one of the off-loop-only functions directly from loop code."""
        import ast
        HANDS = ("_io", "off_loop", "run_in_executor", "to_thread", "_cold")      # what hands work to a worker thread (or asserts it is off the loop)
        problems = []
        for f in [REPO / "plugin" / "companion" / "hub.py"] + sorted((REPO / "plugin" / "companion" / "apps").glob("*.py")) + sorted((REPO / "plugin" / "companion" / "voice").glob("*.py")):
            tree = ast.parse(f.read_text())
            allowed = self.OFF_LOOP_ONLY.get(f.name, set())
            parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}

            def owner(n):       # the innermost def this node is in, and whether it is handed to a worker (a lambda passed to _io / off_loop)
                handed = False
                while n in parents:
                    p = parents[n]
                    if isinstance(p, ast.Lambda):
                        gp = parents.get(p)
                        if isinstance(gp, ast.Call) and ast.unparse(gp.func).split(".")[-1] in HANDS:
                            handed = True
                    if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        return p, handed
                    n = p
                return None, handed

            # functions an app passes to hub.off_loop(...) / run_in_executor by name are worker-only too
            workers = set(allowed)
            for n in ast.walk(tree):
                if isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] in HANDS:
                    workers |= {a.id for a in n.args if isinstance(a, ast.Name)} | {a.attr for a in n.args if isinstance(a, ast.Attribute)}
            grew = True
            while grew:          # helpers only ever called from worker functions are worker code as well
                grew = False
                for fn in ast.walk(tree):
                    if isinstance(fn, ast.FunctionDef) and fn.name not in workers:
                        calls = [c for c in ast.walk(tree) if isinstance(c, ast.Call) and ast.unparse(c.func) == fn.name]
                        refs = [r for r in ast.walk(tree) if isinstance(r, ast.Name) and r.id == fn.name and isinstance(r.ctx, ast.Load)]
                        if calls and len(refs) == len(calls) and all((owner(c)[0] is not None and owner(c)[0].name in workers) or owner(c)[1] for c in calls):
                            workers.add(fn.name); grew = True
            for n in ast.walk(tree):
                if not isinstance(n, ast.Call):
                    continue
                name = ast.unparse(n.func)
                fn, handed = owner(n)
                where = fn.name if fn else "<module>"
                if fn is None or handed or where in workers:
                    continue                      # import time (no loop yet), or code that runs on a worker thread
                writes = name in self.WRITES or name.endswith(self.WRITE_ATTRS)
                if name == "open":                # reading is judged by the first test; only a write mode counts here
                    mode = n.args[1] if len(n.args) > 1 else next((k.value for k in n.keywords if k.arg == "mode"), None)
                    writes = isinstance(mode, ast.Constant) and any(c in str(mode.value) for c in "wax+")
                if writes:
                    problems.append(f"{f.name}:{n.lineno} {name}() in {where}(): a file write that can run on the event loop")
                if name in allowed or name.split(".")[-1] in allowed and name.startswith("hub."):
                    problems.append(f"{f.name}:{n.lineno} {where}() calls {name}() directly: it must go through hub._io / hub.off_loop")
        self.assertEqual(problems, [])

    def test_the_guard_above_really_catches_a_write(self):
        """The static test must fail on the pre-1.1.1 code, or it proves nothing."""
        import ast
        old = "def save_meta(cid, m):\n    fd = os.open(p, 1)\n    json.dump(m, open(p, 'w'))\n    d.mkdir()\n"
        hits = [ast.unparse(n.func) for n in ast.walk(ast.parse(old)) if isinstance(n, ast.Call)
                and (ast.unparse(n.func) in self.WRITES or ast.unparse(n.func).endswith(self.WRITE_ATTRS))]
        self.assertEqual(sorted(hits), ["d.mkdir", "json.dump", "open", "os.open"])

    def test_writes_happen_on_the_writer_thread_and_are_on_disk_before_the_answer(self):
        """Runtime proof for item 15: with the loop thread forbidden from opening files for writing, a card is
        created, updated, emits events and saves setup + settings; everything still lands on disk, in order."""
        import builtins
        hub, tmp = load()
        loop_thread, seen, real_open, real_os_open, real_replace = {}, [], builtins.open, os.open, os.replace

        def guard(what):
            if threading.get_ident() == loop_thread.get("id"):
                seen.append(what)

        def g_open(file, mode="r", *a, **k):
            if any(c in str(mode) for c in "wax+"):
                guard(f"open({file}, {mode})")
            return real_open(file, mode, *a, **k)

        def g_os_open(path, flags, *a, **k):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                guard(f"os.open({path})")
            return real_os_open(path, flags, *a, **k)

        def g_replace(a, b, **k):
            guard(f"os.replace({b})"); return real_replace(a, b, **k)

        async def run():
            loop_thread["id"] = threading.get_ident()
            cid, card = hub.new_card("job", "Loop test")
            for n in range(25):
                hub.upd(cid, progress={"pct": n}); hub.emit(cid, "log", f"line {n}")
            hub._SET["v"] += 1; hub.write_private(hub.SETTINGS_FILE, "{}")
            assert hub.meta(cid)["progress"] == {"pct": 24} and len(hub.events(cid)) == 25      # memory is current at once
            assert hub.meta("nope_zz") == {} or True
            await hub.flush()
            return cid, card

        builtins.open, os.open, os.replace = g_open, g_os_open, g_replace
        try:
            cid, card = asyncio.run(run())
        finally:
            builtins.open, os.open, os.replace = real_open, real_os_open, real_replace
        self.assertEqual(seen, [], "file writes on the event loop thread")
        self.assertEqual(json.loads((hub.CARDS / cid / "meta.json").read_text())["progress"], {"pct": 24})
        lines = (hub.CARDS / cid / "events.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(x)["text"] for x in lines], [f"line {n}" for n in range(25)], "appended in order")
        self.assertTrue(Path(card).exists()); self.assertEqual(os.stat(card).st_mode & 0o777, 0o600)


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
        self.assertFalse(hasattr(takeover, "vault_fill"), "1.3: the takeover card reads nothing out of Hermes' vault")


class FakeRequest:
    def __init__(self, choices=("once", "session", "deny"), timeout=20):
        self.command = "rm -rf build"; self.description = "delete the build folder"; self.allowed_choices = tuple(choices)
        self.timeout_seconds = timeout; self.request_id = "req1"; self.digest = "d"

    def respond(self, choice):
        return ("decision", self.request_id, choice)


SECRETS = {}       # what the fake agent.secret_scope.get_secret answers (Hermes' own, per agent, in real life)


def fake_secret_scope():
    """Stand-in for Hermes' public agent.secret_scope module: the plugin's only route to a secret."""
    import types
    if "agent.secret_scope" not in sys.modules:
        agent = sys.modules.get("agent") or types.ModuleType("agent")
        scope = types.ModuleType("agent.secret_scope")
        scope.get_secret = lambda name, default=None: SECRETS.get(name, default)
        agent.secret_scope = scope
        sys.modules.setdefault("agent", agent); sys.modules["agent.secret_scope"] = scope
    return SECRETS


class FakeCtx:
    def __init__(self, settings=None):
        self.tools, self.hooks, self.transports, self.cards, self.skills = {}, {}, {}, [], {}
        self.settings = dict(settings or {})
        self.card_result = {"ok": True, "card_id": "x", "status": "queued"}

    def get_config(self, key, default=None):          # plugins.entries.live-cards.settings.<key>
        return self.settings.get(key, default)

    def register_skill(self, name, path):
        self.skills[name] = path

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
        fake_secret_scope()
        spec = importlib.util.spec_from_file_location("live_cards_plugin", REPO / "plugin" / "__init__.py")
        cls.P = importlib.util.module_from_spec(spec); spec.loader.exec_module(cls.P)
        cls.ctx = FakeCtx({"companion_config": str(cls.hub.cfg_path)}); cls.P.register(cls.ctx)

    @classmethod
    def tearDownClass(cls):
        cls.ctx.unload(); cls.hub.close()

    def tool(self, name, **params):
        return json.loads(self.ctx.tools[name][0](params))

    def test_one_release_number_everywhere(self):
        """plugin.yaml, the plugin and the companion it ships are one release (the companion is set up from it)."""
        import re
        y = re.search(r"^version:\s*([0-9.]+)\s*$", (REPO / "plugin" / "plugin.yaml").read_text(), re.M).group(1)
        hub_v = re.search(r'^VERSION = "([0-9.]+)"', (REPO / "plugin" / "companion" / "hub.py").read_text(), re.M).group(1)
        self.assertEqual((y, self.P.VERSION, hub_v), (y, y, y))

    def test_skill_is_registered_from_the_plugin(self):
        self.assertEqual(set(self.ctx.skills), {"live-cards"})
        self.assertTrue(Path(self.ctx.skills["live-cards"]).read_text().startswith("---\nname: live-cards"))
        self.assertNotIn("{{", "".join(p.read_text() for p in (REPO / "plugin" / "skills").rglob("*.md")), "no install-time templating")

    def test_nothing_reads_a_dotenv_or_the_vault_back(self):
        """Catalog rule 11: secrets come through Hermes (get_secret), never from .env, and nothing reads the vault back."""
        import re
        for f in (REPO / "plugin").rglob("*"):
            if f.suffix not in (".py", ".sh") or "__pycache__" in f.parts:
                continue
            code = "\n".join(l for l in f.read_text().splitlines() if not l.lstrip().startswith("#"))
            self.assertIsNone(re.search(r"""open\([^)]*\.env\b|["'/]\.env["']|\$HERMES_HOME/\.env|sed .*\.env""", code), f"{f} reads a .env file")
            self.assertNotIn("resolve_secret", code, f"{f} reads a secret back out of Hermes' vault")

    def test_secrets_reach_the_card_service_only_through_hermes(self):
        """Declared secrets are read with get_secret inside Hermes and handed to the card service in memory: the API
        key turns background runs on, a token turns its card's requirement green, and nothing is echoed back."""
        P = self.P
        self.assertFalse(self.hub.admin("/health")[1]["api"])
        SECRETS.update({"API_SERVER_KEY": "k-from-hermes", "LIVE_CARDS_ELEVENLABS_API_KEY": "el-from-hermes",
                        "LIVE_CARDS_TWILIO_AUTH_TOKEN": "tw-token", "TELEGRAM_BOT_TOKEN": "123:abc", "NOT_DECLARED": "x"})
        try:
            P._state["pushed"] = ""
            self.tool("card_setup", action="list")                    # any tool call runs inside the turn's secret scope
            self.assertTrue(wait_for(lambda: self.hub.admin("/health")[1]["api"], timeout=10), "the API key arrived")
            st, d = self.hub.admin("/api/plugin/secrets", {"values": {"API_SERVER_KEY": "k-from-hermes", "NOT_DECLARED": "x"}})
            self.assertEqual((st, d["names"]), (200, ["API_SERVER_KEY"]), "only declared names are kept, and no value comes back")
            self.assertEqual(self.hub.anon("/api/plugin/secrets", {"values": {"API_SERVER_KEY": "evil"}})[0], 403, "admin only")
            P._state["pushed"] = ""
            self.tool("card_setup", action="list")
            st = self.tool("card_setup", action="status", app="calls")
            req = {r["id"]: r for r in st["requires"]}
            self.assertTrue(req["elevenlabs"]["ok"]); self.assertFalse(req["twilio"]["ok"], "Twilio also needs its Account SID")
            self.assertNotIn("el-from-hermes", json.dumps(st)); self.assertNotIn("el-from-hermes", (self.hub.tmp / "hub.log").read_text())
            self.assertNotIn("123:abc", json.dumps(self.hub.cfg_path.read_text()), "the bot token is never handed over or stored")
        finally:
            SECRETS.clear(); P._state["pushed"] = ""
            self.tool("card_setup", action="list")
        self.assertTrue(wait_for(lambda: not self.hub.admin("/health")[1]["api"], timeout=10), "removed in Hermes: gone here too")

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
        self.assertTrue(r["success"]); self.assertRegex(r["preview"], r'^::preview\{file="/.+today(\.[0-9a-f]{6})?\.html"\}$')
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
        self.assertFalse(c["success"], "Calls is hidden until set up: no card is made, so nothing about it lands in the chat")
        self.assertEqual(len(c["setup_needed"]), 4); self.assertNotIn("preview", c); self.assertIn("card_setup", c["error"])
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
        self.assertTrue(cards["calls"]["hidden_until_set_up"])
        self.assertTrue(next(f for f in st["settable"] if f["id"] == "agent_id")["needs_confirm"])
        # a sensitive value is only proposed: the tool hands back the Cards card for the user's confirm tap
        r = self.tool("card_setup", action="set", app="calls", values={"agent_id": "agent_test"})
        self.assertTrue(r["success"]); self.assertEqual(r["needs_confirm"], ["agent_id"]); self.assertFalse(r["ready"])
        self.assertIn("cards", r["preview"]); self.assertIn("cannot confirm", r["next"])
        self.assertFalse(next(x for x in self.tool("card_setup", action="status", app="calls")["requires"] if x["id"] == "agent")["ok"], "nothing was saved")
        nonce = next(c for c in self.hub.poll("cards")["state"]["cards"] if c["name"] == "calls")["confirm"]["nonce"]
        self.assertEqual(self.hub.act("cards", "setup_reject", {"app": "calls", "nonce": nonce})[0], 200)
        bad = self.tool("card_setup", action="set", app="calls", values={"auth_token": "s3cret"})
        self.assertFalse(bad["success"]); self.assertIn("plugins config live-cards", bad["error"])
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

    HERMES_SRC = Path(os.environ.get("HERMES_AGENT_SRC") or "/usr/local/lib/hermes-agent")
    # every tool stock Hermes 0.23.x registers for the agent's browser, the desktop preview pane and the desktop itself
    # (tools/*.py). The copy keeps the fence test meaningful on a machine without the Hermes source.
    KNOWN_HERMES_TOOLS = {"browser_exec", "browser_cdp", "browser_dialog", "browser_vault", "drive_preview", "desktop_preview",
                          "annotate_preview", "computer_use"}

    def hermes_browser_tools(self):
        """Tool names read from the real Hermes source: registry.register(name="...") in tools/."""
        import re
        found = set()
        if (self.HERMES_SRC / "tools").is_dir():
            for f in (self.HERMES_SRC / "tools").rglob("*.py"):
                try:
                    text = f.read_text(errors="ignore")
                except OSError:
                    continue
                for name in re.findall(r'registry\.register\(\s*name="([A-Za-z0-9_]+)"', text, re.S):
                    if name.startswith("browser_") or "preview" in name or name == "computer_use":
                        found.add(name)
        return found

    def test_every_hermes_browser_tool_is_handled_by_the_fence(self):
        """Fails when a Hermes release adds a browser tool this plugin has not classified (review item 2)."""
        P = self.P
        src = self.hermes_browser_tools()
        if src:
            self.assertEqual(src - self.KNOWN_HERMES_TOOLS, set(), "new tools in the Hermes source: add them to the plugin and to this list")
        for name in sorted(src | self.KNOWN_HERMES_TOOLS):
            self.assertTrue(P.fenced_tool(name) != (name in P.NOT_THE_BROWSER), f"{name} must be fenced or listed in NOT_THE_BROWSER")
            self.assertTrue(name in P.BROWSER_TOOLS or name in P.NOT_THE_BROWSER, f"{name}: classify it explicitly, don't rely on the prefix")
        for must in ("browser_exec", "browser_cdp", "browser_vault", "browser_dialog", "drive_preview"):
            self.assertIn(must, P.BROWSER_TOOLS)
        self.assertFalse(hasattr(P, "BROWSER_WRITE") or hasattr(P, "BROWSER_READ"), "the dead legacy name lists are gone")
        for dead in ("browser_press", "browser_scroll", "browser_back", "browser_fill", "browser_get_images", "browser_screenshot"):
            self.assertNotIn(dead, P.BROWSER_TOOLS)
        # exact names only: no prefix or pattern decides. Another browser tool is fenced when the owner names it.
        self.assertFalse(hasattr(P, "_MCP_BROWSER"), "no name patterns")
        self.assertFalse(P.fenced_tool("browser_something_new")); self.assertFalse(P.fenced_tool("mcp__playwright__browser_click"))
        self.ctx.settings["takeover_fenced_tools"] = ["mcp__playwright__browser_click"]
        try:
            self.assertTrue(P.fenced_tool("mcp__playwright__browser_click")); self.assertFalse(P.fenced_tool("mcp__playwright__browser_type"))
        finally:
            self.ctx.settings.pop("takeover_fenced_tools")
        self.assertFalse(P.fenced_tool("mcp__gmail__search_threads")); self.assertFalse(P.fenced_tool("terminal"))

    def test_browser_fence_blocks_every_agent_browser_tool_while_the_user_holds_control(self):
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
        self.ctx.settings["takeover_fenced_tools"] = ["mcp__playwright__browser_click", "camofox_click"]
        for name in ("browser_exec", "browser_cdp", "browser_vault", "browser_dialog", "drive_preview", "computer_use",
                     "mcp__playwright__browser_click", "camofox_click"):
            got = hook(tool_name=name, args={}, session_id="s1", task_id="t1", tool_call_id="c1")
            self.assertEqual((got or {}).get("action"), "block", f"{name} must be blocked while the user drives (1.1.0 let it through)")
            self.assertTrue(got["message"], "Hermes ignores a block without a message")
        for name in ("terminal", "desktop_preview", "annotate_preview", "read_file", "card_takeover", "mcp__playwright__browser_type"):
            self.assertIsNone(hook(tool_name=name, args={}), name)
        self.ctx.settings.pop("takeover_fenced_tools")
        # the takeover card's own controls belong to the user: the agent (admin key) can't hand the browser back to itself
        for a in ("handback", "giveup", "tap", "text", "key"):
            self.assertEqual(self.hub.admin(f"/k/takeover/act/{a}", {})[0], 403, a)
        self.assertTrue(P.fence_active())
        self.assertEqual(self.hub.act("takeover", "handback")[0], 200)
        self.assertTrue(wait_for(lambda: not P.fence_active(), timeout=40), "fence must drop on hand-back")
        self.assertIsNone(hook(tool_name="browser_exec", args={}))
        P._state.update(fence=True, fence_at=time.time() - 200)
        self.assertFalse(P.fence_active(), "a fence the hub stopped confirming must fail open")
        P._state.update(fence=False)

    def test_a_read_only_run_can_only_call_read_only_tools(self):
        """Review item 3: in a session the hub started as read-only (email triage), the plugin's pre_tool_call hook
        refuses everything that is not on the read-only allowlist, whatever the emails talked the model into."""
        P, hook = self.P, self.ctx.hooks["pre_tool_call"]
        ro = P.RO_PREFIX + "0123456789abcdef"
        self.assertEqual(P.RO_TOOLS, frozenset({"skills_list", "skill_view"}), "the built-in read-only list is explicit and tiny")
        self.ctx.settings["read_only_tools"] = ["mcp__gmail__search_threads", "mcp__gmail__get_message", "mcp__composio__GMAIL_FETCH_EMAILS"]
        try:
            allowed = ["mcp__gmail__search_threads", "mcp__gmail__get_message", "mcp__composio__GMAIL_FETCH_EMAILS", "skill_view", "skills_list"]
            # everything not named exactly is refused, however harmless its name sounds: no verbs, no prefixes
            refused = ["mcp__gmail__list_labels", "connectors__gmail__list_messages", "mcp__mail__readMessage", "mcp__gmail__search_threads2",
                       "MCP__GMAIL__SEARCH_THREADS", "mcp__gmail__send_message", "mcp__gmail__reply", "mcp__gmail__create_draft",
                       "mcp__gmail__trash_thread", "mcp__composio__GMAIL_SEND_EMAIL", "mcp__composio__COMPOSIO_MULTI_EXECUTE_TOOL",
                       "terminal", "execute_code", "write_file", "read_file", "patch", "delegate_task", "browser_exec", "send_message",
                       "memory", "cronjob", "card_draft", "card_run", "web_search", "a_tool_nobody_has_heard_of", ""]
            for name in allowed:
                self.assertIsNone(hook(tool_name=name, args={}, session_id=ro, task_id=ro), f"{name} should be allowed")
            for name in refused:
                r = hook(tool_name=name, args={}, session_id=ro, task_id=ro)
                self.assertEqual((r or {}).get("action"), "block", f"{name} must be refused in a read-only run")
                self.assertIn("read-only", r["message"])
            self.assertEqual(hook(tool_name="mcp__gmail__send_message", args={}, session_id="other", task_id=ro)["action"], "block", "task_id alone marks it too")
            self.assertIsNone(hook(tool_name="mcp__gmail__send_message", args={}, session_id="agent:main:dm:1", task_id="t"), "an ordinary chat is not touched")
        finally:
            self.ctx.settings.pop("read_only_tools")
        self.assertEqual(hook(tool_name="mcp__gmail__search_threads", args={}, session_id=ro)["action"], "block", "unlisted again: refused")
        # the older place still works: exact names in the card service's config.json, and nothing else opens with them
        self.assertTrue(P._ro_allowed("gmail_cli_search", {"email": {"read_tools": ["gmail_cli_search"]}}))
        self.assertFalse(P._ro_allowed("gmail_cli_send", {"email": {"read_tools": ["gmail_cli_search"]}}))
        # a broken config must not open the gate (a hook that raises does not block in Hermes)
        real = P._config
        P._config = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            self.assertEqual(hook(tool_name="mcp__gmail__search_threads", args={}, session_id=ro)["action"], "block", "fail closed")
        finally:
            P._config = real
        self.assertIn("ro", self.hub.admin("/health")[1]["plugin_caps"], "the plugin tells the hub it has this guard")

    def test_host_isolation_degrades_cleanly(self):
        """Review item 14: under plugins.isolation: host, post_card and register_approval_transport raise. The plugin
        must load, skip both, and let the hub fall back to a phone push."""
        class HostCtx(FakeCtx):
            def register_approval_transport(self, name, fn):
                raise RuntimeError("ctx.register_approval_transport() cannot run in the plugin host")

            def post_card(self, card, session_key=None, origin=None):
                raise RuntimeError("ctx.post_card() cannot run in the plugin host")
        os.environ["HERMES_PLUGIN_HOST_PROCESS"] = "1"
        try:
            spec = importlib.util.spec_from_file_location("live_cards_plugin_host", REPO / "plugin" / "__init__.py")
            H = importlib.util.module_from_spec(spec); spec.loader.exec_module(H)
        finally:
            os.environ.pop("HERMES_PLUGIN_HOST_PROCESS", None)
        self.assertTrue(H.HOST_ISOLATED)
        ctx = HostCtx({"companion_config": str(self.hub.cfg_path)})
        before = set(threading.enumerate())
        H.register(ctx)                                  # must not raise
        mine = [t for t in threading.enumerate() if t not in before]
        try:
            self.assertEqual(ctx.transports, {}, "no approval transport is registered there")
            self.assertIn("pre_tool_call", ctx.hooks); self.assertIn("show_card", ctx.tools)
            r = json.loads(ctx.tools["show_card"][0]({"card": "today"}))
            self.assertTrue(r["success"]); self.assertIn("::preview", r["preview"], "cards still reach the chat through the preview line")
            self.assertTrue(wait_for(lambda: "host" in self.hub.admin("/health")[1]["plugin_caps"], timeout=40), "the hub is told")
        finally:
            ctx.unload()
            for t in mine:
                t.join(40)          # its last long-poll ends before the other tests rely on the real plugin being the one connected
        self.assertEqual(ctx.cards, [])

    def test_approval_transport_round_trip(self):
        present = self.ctx.transports["live-cards"]
        out = {}
        th = threading.Thread(target=lambda: out.update(r=present(FakeRequest()))); th.start()
        it = wait_for(lambda: next((i for i in self.hub.poll("inbox")["state"]["items"] if i["app_label"] == "Hermes needs your OK"), None))
        self.assertTrue(it, "the Hermes approval should be in the inbox")
        self.assertEqual([(a["label"], a["tap"]) for a in it["actions"]], [("Allow once", True), ("Allow for this job", True), ("Deny", False)])
        self.assertTrue(wait_for(lambda: any("Hermes needs your OK" in c for c in self.hub.hermes_calls())), "approvals should reach the phone")
        cid = it["id"].split(":", 1)[1]
        self.assertEqual(self.hub.act("inbox", "press", {"item": it["id"], "i": 0, "action": "approval"})[0], 403, "allowing is tapped in the approval's own card")
        self.assertEqual(self.hub.admin(f"/k/{cid}/act/approval", {"choice": "session"})[0], 403, "the agent can't approve its own request")
        self.assertEqual(self.hub.act(cid, "approval", {"choice": "always"})[0], 400, "a choice Hermes didn't offer is refused")
        self.hub.act(cid, "approval", {"choice": "session"})
        th.join(15)
        self.assertEqual(out["r"], ("decision", "req1", "session"))
        self.assertEqual(self.hub.poll(cid)["phase"], "done")
        # denying is always safe, so the inbox may do that
        th = threading.Thread(target=lambda: out.update(r2=present(FakeRequest()))); th.start()
        it = wait_for(lambda: next((i for i in self.hub.poll("inbox")["state"]["items"] if i["app_label"] == "Hermes needs your OK"), None))
        self.assertEqual(self.hub.act("inbox", "press", {"item": it["id"], "i": 2, "action": "approval"})[0], 200)
        th.join(15)
        self.assertEqual(out["r2"], ("decision", "req1", "deny"))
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
        # (the host-isolation test's plugin copy may still be finishing its last long-poll: wait until the real one is the one the hub sees)
        self.assertTrue(wait_for(lambda: "host" not in self.hub.admin("/health")[1]["plugin_caps"] and self.hub.admin("/health")[1]["plugin_connected"], timeout=70))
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
