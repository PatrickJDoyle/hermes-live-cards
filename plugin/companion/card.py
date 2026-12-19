#!/usr/bin/env python3
"""card.py: drive cardhub from any script or shell. Prints the ::preview line to post in chat.
(Inside Hermes, prefer the live-cards plugin's tools: show_card, card_job, card_draft, card_vault, ...)

  card.py open today|inbox|routines|library|email|cards|<extra>   -> open a dedicated card
  card.py cards [--enable APP | --disable APP]       -> every card: tier, on/off, ready or what it needs
  card.py setup <app> [--set id=value ...] [--check] -> save plain setup values, list what is missing
  card.py run "<prompt>" --title T [--origin other]  -> job card driven by a Hermes background run
  card.py new --title T [--sub S] [--origin other]   -> job card you publish to (prints id + preview)
  card.py emit <id> progress --pct 40 --label "Scanning"
  card.py emit <id> step "Reading inbox"        | step_done
  card.py emit <id> log "text"                  | error "text"
  card.py emit <id> question "Which one?" --options "A|B|C"
  card.py emit <id> approval "Send this email?" --payload "<editable text>"
  card.py emit <id> result --summary "..." --fields '{"Reference":"EK44"}'
  card.py wait <id> [--since N] [--timeout 25]  -> blocks, prints the user's taps as JSON

  card.py draft new --to ADDR --subject TEXT --body-file PATH [--cc ADDR] [--thread ID] [--attach PATH ...]
  card.py draft wait <id> [--timeout 1800]      -> APPROVED {json} | SENT <message_id> | DISCARDED | TIMEOUT
  card.py draft done <id> [--message-id ID | --error TEXT]

  card.py vault open --origin https://site.example --label "Site login" [--kind login|secret|payment]
  card.py vault wait <id> [--timeout 1900]      -> SAVED handle=... | NOT SAVED (<why>)

  card.py call new --to +15550123 --brief-file PATH [--name "Who"] [--opening "One sentence"]
  card.py call wait <id> [--timeout 1800]       -> ENDED {json} | CANCELLED | SETUP NEEDED (...) | TIMEOUT
                                                   (only the user can dial, by tapping Dial in the card)

  card.py takeover open [--match "<part of the url>"] [--reason "<what the user must do>"]
  card.py takeover wait [--since N] [--timeout 900]   -> HANDBACK | GIVEUP | TIMEOUT


Talks only to 127.0.0.1:<port> with the admin key from config.json (which never appears in any card).
"""
import argparse, json, os, sys, time, urllib.error, urllib.request
from pathlib import Path

CFG = json.load(open(os.environ.get("CARDHUB_CONFIG") or (Path(__file__).resolve().parent / "config.json")))
H = f"http://127.0.0.1:{CFG.get('port', 8663)}"
KEY = CFG.get("admin_key") or ""


def call(path, body=None, method=None, timeout=70):
    req = urllib.request.Request(H + path, data=None if body is None else json.dumps(body).encode(),
                                 method=method or ("POST" if body is not None else "GET"),
                                 headers={"Content-Type": "application/json", "X-Admin-Key": KEY})
    try:
        r = urllib.request.urlopen(req, timeout=timeout).read().decode()
    except urllib.error.HTTPError as e:
        sys.exit(f"cardhub said {e.code}: {e.read().decode()[:300]}")
    except urllib.error.URLError as e:
        sys.exit(f"can't reach cardhub on {H}: {e.reason}. Is the hermes-cardhub service running?")
    try:
        return json.loads(r)
    except ValueError:
        return r


def preview(card):
    print(f'::preview{{file="{card}"}}')


def state_of(cid):
    return call(f"/k/{cid}").get("state") or {}


def wait_until(cid, check, timeout):
    """Long-poll the card until check(state) returns something. No busy polling: /api/wait wakes on a change."""
    end = time.time() + timeout
    n = 0
    while True:
        r = check(state_of(cid))
        if r is not None:
            return r
        left = end - time.time()
        if left <= 0:
            return None
        n = call(f"/api/wait/{cid}?since={n}&timeout={int(max(1, min(25, left)))}").get("n", n)


def main():
    a = argparse.ArgumentParser(description="Drive cardhub from a script."); s = a.add_subparsers(dest="cmd", required=True)
    o = s.add_parser("open"); o.add_argument("what", help="today, inbox, routines, library, email, cards, or an extra that is switched on")
    c = s.add_parser("cards"); c.add_argument("--enable"); c.add_argument("--disable")
    su = s.add_parser("setup"); su.add_argument("app"); su.add_argument("--set", action="append", default=[], metavar="ID=VALUE"); su.add_argument("--check", action="store_true")
    r = s.add_parser("run"); r.add_argument("prompt"); r.add_argument("--title", default="Hermes job"); r.add_argument("--origin", default="app")
    n = s.add_parser("new"); n.add_argument("--title", required=True); n.add_argument("--sub", default=""); n.add_argument("--origin", default="app")
    e = s.add_parser("emit"); e.add_argument("id"); e.add_argument("type"); e.add_argument("text", nargs="?", default="")
    for f in ("--pct", "--label", "--options", "--payload", "--summary", "--fields", "--push"):
        e.add_argument(f)
    w = s.add_parser("wait"); w.add_argument("id"); w.add_argument("--since", type=int, default=0); w.add_argument("--timeout", type=int, default=25)
    d = s.add_parser("draft").add_subparsers(dest="sub", required=True)
    dn = d.add_parser("new"); dn.add_argument("--to", default=""); dn.add_argument("--subject", required=True); dn.add_argument("--body-file", required=True)
    dn.add_argument("--thread"); dn.add_argument("--cc"); dn.add_argument("--attach", action="append", default=[])
    dw = d.add_parser("wait"); dw.add_argument("id"); dw.add_argument("--timeout", type=int, default=1800)
    dd = d.add_parser("done"); dd.add_argument("id"); dd.add_argument("--message-id"); dd.add_argument("--error")
    v = s.add_parser("vault").add_subparsers(dest="sub", required=True)
    vo = v.add_parser("open"); vo.add_argument("--origin", default=""); vo.add_argument("--label", default=""); vo.add_argument("--kind", default="login")
    vo.add_argument("--identifier-label", default="")
    vw = v.add_parser("wait"); vw.add_argument("id"); vw.add_argument("--timeout", type=int, default=1900)
    c = s.add_parser("call").add_subparsers(dest="sub", required=True)
    cn = c.add_parser("new"); cn.add_argument("--to", required=True); cn.add_argument("--brief-file", required=True); cn.add_argument("--name", default="")
    cn.add_argument("--opening", default="")
    cw = c.add_parser("wait"); cw.add_argument("id"); cw.add_argument("--timeout", type=int, default=1800)
    t = s.add_parser("takeover").add_subparsers(dest="sub", required=True)
    to = t.add_parser("open"); to.add_argument("--match", default=""); to.add_argument("--reason", default=""); to.add_argument("--browser", default="")
    tw = t.add_parser("wait"); tw.add_argument("--since", type=int, default=0); tw.add_argument("--timeout", type=int, default=900)
    g = s.add_parser("tg-send"); g.add_argument("id"); g.add_argument("text", nargs="?", default=""); g.add_argument("button", nargs="?", default="")
    g.add_argument("--chat", default="")
    x = a.parse_args()

    if x.cmd == "open":
        preview(call(f"/x/{x.what}/open", {})["card"])
    elif x.cmd == "cards":      # every card: tier, on/off, ready or what it still needs (never a secret)
        r = call("/api/cards", {"app": x.enable or x.disable, "on": bool(x.enable)} if (x.enable or x.disable) else None)
        for c in r["cards"]:
            missing = [q["label"] for q in c["requires"] if not q["ok"] and not q["optional"]]
            print(f"{c['tier']:<12}{c['name']:<10}{c['title']:<18}{'off' if not c['enabled'] else 'ready' if not missing else 'needs setup: ' + ', '.join(missing)}")
    elif x.cmd == "setup":      # plain values only; secrets go through `card.py vault open`
        vals = dict(v.split("=", 1) for v in x.set)
        r = call(f"/api/setup/{x.app}", {**({"values": vals} if vals else {}), "verify": x.check})
        for q in r["requires"]:
            mark = "ok " if q["ok"] and q.get("verified", True) else "-- "
            print(f"{mark}{q['label']}{' (optional)' if q['optional'] else ''}" + (f": {q.get('detail') or q.get('how')}" if mark == "-- " or q.get("detail") else ""))
        print("READY" if r["ready"] else "NEEDS SETUP"); sys.exit(0 if r["ready"] else 1)
    elif x.cmd == "run":
        r = call("/api/run", {"prompt": x.prompt, "title": x.title, "origin": x.origin}); print(r["id"]); preview(r["card"])
    elif x.cmd == "new":
        r = call("/api/new", {"title": x.title, "subtitle": x.sub, "origin": x.origin}); print(r["id"]); preview(r["card"])
    elif x.cmd == "emit":
        b = {"type": x.type, "text": x.text}
        if x.pct is not None: b["pct"] = float(x.pct)
        if x.label: b["label"] = x.label
        if x.options: b["options"] = x.options.split("|")
        if x.payload is not None: b["payload"] = x.payload
        if x.summary: b["summary"] = x.summary
        if x.fields: b["fields"] = json.loads(x.fields)
        if x.push: b["push"] = x.push
        print(call(f"/api/emit/{x.id}", b))
    elif x.cmd == "wait":
        print(json.dumps(call(f"/api/wait/{x.id}?since={x.since}&timeout={x.timeout}")))
    elif x.cmd == "draft":
        if x.sub == "new":
            p = {"to": x.to, "subject": x.subject, "body": open(x.body_file).read(), "attachments": x.attach}
            if x.thread: p["thread_id"] = x.thread
            if x.cc: p["cc"] = x.cc
            r = call("/x/draft/new", p); print(r["id"]); preview(r["card"])
        elif x.sub == "done":
            print(call(f"/k/{x.id}/act/{'mark_failed' if x.error else 'mark_sent'}", {"message_id": x.message_id, "error": x.error}))
        else:
            def chk(st):
                if st.get("status") == "approved":
                    ev = [e for e in call(f"/api/wait/{x.id}?since=0&timeout=1").get("events", []) if e.get("kind") == "approve"]
                    fields = (ev[-1].get("payload") if ev else None) or {k: st.get(k) for k in ("to", "cc", "subject", "body", "thread_id")}
                    return "APPROVED " + json.dumps(fields)
                if st.get("status") == "sent":
                    return f"SENT {st.get('message_id') or '(dry run: nothing actually sent)'}"
                if st.get("status") == "discarded":
                    return "DISCARDED"
            r = wait_until(x.id, chk, x.timeout)
            print(r or "TIMEOUT (still a draft)"); sys.exit(0 if r else 1)
    elif x.cmd == "vault":
        if x.sub == "open":
            r = call("/x/vault/open", {"kind": x.kind, "origin": x.origin, "label": x.label,
                                       **({"identifier_label": x.identifier_label} if x.identifier_label else {})}); print(r["id"]); preview(r["card"])
        else:
            def chk(st):
                if st.get("phase") == "saved":
                    return f"SAVED handle={st['handle']} " + (f"identifier={st['identifier']}" if st.get("identifier") else f"label={st.get('saved_label')}")
                if st.get("phase") in ("expired", "cancelled"):
                    return f"NOT SAVED ({st['phase']})"
            r = wait_until(x.id, chk, x.timeout)
            print(r or "NOT SAVED (timeout)"); sys.exit(0 if r and r.startswith("SAVED") else 1)
    elif x.cmd == "call":
        if x.sub == "new":
            r = call("/x/calls/new", {"to": x.to, "name": x.name, "brief": open(x.brief_file).read(), "opening": x.opening})
            print(r["id"])
            if r.get("setup_needed"):
                print("SETUP NEEDED (" + "; ".join(r["setup_needed"]) + ")")
            preview(r["card"])
        else:
            end, n = time.time() + x.timeout, 0
            while True:
                d = call(f"/k/{x.id}?since=0")
                st, setup = d.get("state") or {}, d.get("setup") or {}
                if not st and setup and not setup.get("ready"):
                    print("SETUP NEEDED (" + "; ".join(i["label"] for i in setup.get("items", []) if not i.get("ok") and not i.get("optional")) + ")"); sys.exit(1)
                if st.get("status") == "cancelled":
                    print("CANCELLED"); return
                if st.get("status") in ("ended", "failed"):
                    print("ENDED " + json.dumps({"outcome": st.get("outcome") or st["status"], "summary": st.get("summary") or "", "duration": st.get("duration") or 0,
                                                 "note": st.get("note") or "",
                                                 "transcript": [{"who": e.get("who"), "text": e.get("text")} for e in d.get("events", []) if e.get("kind") == "say"]}))
                    return
                left = end - time.time()
                if left <= 0:
                    print("TIMEOUT (" + ("not dialled yet" if st.get("status") == "draft" else "still in progress") + ")"); sys.exit(1)
                n = call(f"/api/wait/{x.id}?since={n}&timeout={int(max(1, min(25, left)))}").get("n", n)
    elif x.cmd == "takeover":
        if x.sub == "open":
            r = call("/x/takeover/open", {"match": x.match, "reason": x.reason, **({"browser": x.browser} if x.browser else {})})
            if r.get("error"):
                print("ERROR " + r["error"])
            else:
                print(f"since={r.get('since', 0)}")
            preview(r["card"])
        else:
            end, since = time.time() + x.timeout, x.since
            while time.time() < end:
                r = call(f"/api/wait/takeover?since={since}&timeout=25")
                acts = [e for e in r.get("events", []) if e.get("kind") == "action" and e.get("action") in ("handback", "giveup")]
                if acts:
                    print(acts[-1]["action"].upper()); return
                since = r.get("n", since)
            print("TIMEOUT"); sys.exit(1)
    elif x.cmd == "tg-send":      # the bot token stays inside Hermes: only the plugin's card_telegram tool can send
        sys.exit("tg-send: sending to Telegram needs Hermes' bot token, which only the live-cards plugin reads (inside "
                 "Hermes). Ask Hermes to send the card to Telegram (its card_telegram tool).")


if __name__ == "__main__":
    main()
