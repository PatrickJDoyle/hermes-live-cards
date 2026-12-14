#!/usr/bin/env python3
"""The only code that touches the Hermes vault. Run by the hub with the Hermes agent's own python;
HERMES_AGENT_DIR (the folder that contains the `agent` package) is put on sys.path.

  vault_io.py save      payload JSON on STDIN (never argv) -> {"ok", "handle", "label", "identifier"}
  vault_io.py list      -> {"ok", "items": [{id, kind, label, origin, origins, identifier, has_otp, created_at}]}   (metadata only)
  vault_io.py resolve   {"id": ...} on STDIN -> {"ok", "identifier", "password", "otp"} on STDOUT, read by the hub
                        over a pipe and typed into the browser server-side. Never logged, never sent to a card.

No vault module available -> {"ok": false, "error": ...}; nothing is saved or revealed.

save kinds:
  login   {kind, origin, label, identifier, password}
  secret  {kind, origin, label, identifier?, password}   (API/bot tokens. Hermes' vault has no kind for them, so the
          hub passes `origin` already rewritten to its reserved <name>.api-token.invalid address (hub.api_origin): the
          item is a "login" no page can ever match, so no browser tool or takeover card can offer or fill it.)
  payment {kind, label(nick), name, num, mm, yy, cvc, pc?}
"""
import json, os, re, sys
from datetime import date


def out(d):
    print(json.dumps(d)); sys.exit(0)


def fail(msg):
    out({"ok": False, "error": msg})


if os.environ.get("HERMES_AGENT_DIR"):
    sys.path.insert(0, os.environ["HERMES_AGENT_DIR"])
    try:   # store-python installs (`hermes` is a #!/bin/sh wrapper) keep third-party deps such as `cryptography`
        from pathlib import Path    # outside sys.path until Hermes activates them, exactly as its own launcher does
        from pm.environments import activate_dependencies
        activate_dependencies(Path(os.environ["HERMES_AGENT_DIR"]))
    except Exception:
        pass                         # older layouts: deps are already importable
try:
    from agent.vault_store import VaultStore
except Exception:
    fail("This Hermes install has no vault module, so nothing was saved.")


def luhn(n):
    s, alt = 0, False
    for d in reversed(n):
        x = int(d)
        if alt:
            x = x * 2 - 9 if x > 4 else x * 2
        s += x; alt = not alt
    return s % 10 == 0


def save(d):
    kind = d.get("kind")
    if kind in ("login", "secret"):
        ident = (d.get("identifier") or "").strip() or ("token@" + re.sub(r"^https?://", "", d.get("origin", "")).split("/")[0])
        pw = d.get("password") or ""
        if not pw:
            fail("Password is empty.")
        if not d.get("origin"):
            fail("Missing site.")
        itype = "email" if "@" in ident else "username"
        meta = VaultStore().add_item(kind="login", label=d.get("label") or d["origin"], origin=d["origin"],
                                     secret={"identifier_type": itype, "identifier": ident, "password": pw})
        out({"ok": True, "handle": meta.id, "label": d.get("label"), "identifier": ident})
    if kind == "payment":
        num = re.sub(r"[\s-]", "", d.get("num", ""))
        if not (num.isdigit() and 12 <= len(num) <= 19 and luhn(num)):
            fail("That card number doesn't look valid (checksum failed).")
        mm, yy = str(d.get("mm", "")).strip(), str(d.get("yy", "")).strip()
        if len(yy) == 2:
            yy = "20" + yy
        if not (mm.isdigit() and 1 <= int(mm) <= 12 and yy.isdigit() and len(yy) == 4):
            fail("Expiry should be MM and YYYY.")
        t = date.today()
        if (int(yy), int(mm)) < (t.year, t.month):
            fail("That card has expired.")
        cvc = str(d.get("cvc", "")).strip()
        if not (cvc.isdigit() and len(cvc) in (3, 4)):
            fail("CVC should be 3 or 4 digits.")
        if not (d.get("name") or "").strip():
            fail("Name on card is required.")
        label = f"{(d.get('label') or 'Card').strip()[:40]} ••{num[-4:]}"
        sec = {"card_number": num, "cardholder_name": d["name"].strip(), "exp_month": f"{int(mm):02d}", "exp_year": yy, "cvc": cvc}
        if (d.get("pc") or "").strip():
            sec["billing_postal_code"] = d["pc"].strip()[:10]
        meta = VaultStore().add_item(kind="payment", label=label, secret=sec)
        out({"ok": True, "handle": meta.id, "label": label})
    fail("Unknown kind.")


def listing():
    items = []
    for m in VaultStore().list_items():
        items.append({"id": m.id, "kind": m.kind, "label": m.label, "origin": m.origin,
                      "origins": list(getattr(m, "allowed_origins", ()) or ()) or ([m.origin] if m.origin else []),
                      "identifier": getattr(m, "identifier", None), "has_otp": bool(getattr(m, "has_otp", False)),
                      "created_at": getattr(m, "created_at", None)})
    out({"ok": True, "items": items})


def resolve(d):
    store = VaultStore()
    meta = store.get_meta(str(d.get("id") or ""))
    if meta is None or meta.kind != "login":
        fail("No such login in the vault.")
    sec = store.resolve_secret(meta.id)
    otp = ""
    if sec.get("otp_secret"):
        try:
            from agent.vault_store import totp_now
            otp = totp_now(sec["otp_secret"])
        except Exception:
            otp = ""
    out({"ok": True, "origin": meta.origin, "origins": list(getattr(meta, "allowed_origins", ()) or ()) or [meta.origin],
         "identifier": getattr(meta, "identifier", "") or "", "password": sec.get("password") or "", "otp": otp})


cmd = sys.argv[1] if len(sys.argv) > 1 else "save"
try:
    if cmd == "list":
        listing()
    payload = json.loads(sys.stdin.read(8192) or "{}")
    if cmd == "resolve":
        resolve(payload)
    save(payload)
except SystemExit:
    raise
except Exception as e:      # never echo the payload; the exception type is enough to debug
    fail(f"The vault refused it ({type(e).__name__}).")
