#!/usr/bin/env python3
"""The only code that touches the Hermes vault, and it only ever writes to it. Run by the hub with the
Hermes agent's own python; HERMES_AGENT_DIR (the folder that contains the `agent` package) is put on sys.path.
Uses agent.vault_store.VaultStore (add_item): Hermes' own vault code, not yet on its public plugin API
list. Nothing here reads a password, token or card number back out of the vault.

  vault_io.py save      payload JSON on STDIN (never argv) -> {"ok", "handle", "label", "identifier"}

No vault module available -> {"ok": false, "error": ...}; nothing is saved.

save kinds:
  login   {kind, origin, label, identifier, password}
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
    if kind == "login":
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


cmd = sys.argv[1] if len(sys.argv) > 1 else "save"
try:
    if cmd != "save":
        fail("Unknown command.")
    save(json.loads(sys.stdin.read(8192) or "{}"))
except SystemExit:
    raise
except Exception as e:      # never echo the payload; the exception type is enough to debug
    fail(f"The vault refused it ({type(e).__name__}).")
