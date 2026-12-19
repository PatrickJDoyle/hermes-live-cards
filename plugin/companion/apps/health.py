"""Server health card: disks, memory, load and services for this machine, plus any SSH hosts the user adds.
Fix buttons exist, but every one waits for an approval that shows the exact command first.

This machine   /proc/mounts + shutil.disk_usage, /proc/meminfo, os.getloadavg (all off the event loop),
               `systemctl --failed` and `systemctl is-active` for the watched `services`. No systemd here
               (a container) -> the services part says so; it is not an error.
SSH hosts      `hosts` (guided setup, or typed into the card) only PROPOSES a host. The hub fetches its public
               host key with `ssh-keyscan` and shows the SHA256 fingerprint; nothing goes over ssh until the
               user taps Trust (`trust_host`, TAP_ONLY). That pins the scanned key in the hub's own known_hosts
               (data/health/known_hosts, 0600), the only one ssh is given: StrictHostKeyChecking=yes, no global
               file, nothing is ever accepted on first use. A key that later differs is shown as "host key
               changed" and stays refused until the user taps Trust on the new fingerprint. Removing a host
               removes its pinned keys (their fingerprints are remembered, so a re-add with another key says so).
               A trusted host gets ONE fixed read-only command over `ssh -o BatchMode=yes` (key auth only, never
               a password prompt), parsed the same way. A host that doesn't answer is shown as unreachable.
               Host names are pattern-checked and can never start with "-", so they can't be read as an option.
Fixes          from a fixed set only, never free text:
                 restart   systemctl restart <unit>       (a failed unit or a watched service that is down)
                 journal   journalctl --vacuum-size=200M  (a disk above the warn level)
                 aptclean  apt-get clean                  (a disk above the warn level)
               `fix` only stages the approval; `approve` runs it (prefixed with `sudo -n` when the service
               isn't root). Both are TAP_ONLY: the agent can neither stage nor approve one. On a host the same
               fixed command goes over ssh.

Config (config.json "health", server-side only): ssh_bin, keyscan_bin, systemctl_bin, journalctl_bin, apt_bin, sudo
(true/false; default: only when not root), interval (seconds between sweeps, default 90).
A sweep runs in the background; something that newly goes red is a "failure" push (a full disk, a failed
unit, a host unreachable twice in a row). What is already red at startup never pushes.
"""
import asyncio, base64, binascii, hashlib, json, os, re, shutil, time, uuid, zlib
from aiohttp import web
import hub

KINDS = ["health"]
CID = "health"
ICON = "🩺"
TIER = "extra"
TITLE = "Server health"
BLURB = "Disk, memory and services for this machine and your SSH hosts, with fixes you approve first."
TAP_ONLY = ("approve", "fix", "trust_host")       # everything that reaches a machine, or decides which machine is trusted
AGENT_ACTIONS = ("refresh", "add_host", "remove_host")      # add_host only proposes: nothing is trusted without a tap
HOST_RE = r"(?:[A-Za-z0-9_][A-Za-z0-9._-]{0,31}@)?[A-Za-z0-9][A-Za-z0-9.-]{0,252}"
UNIT_RE = r"[A-Za-z0-9][A-Za-z0-9@._:-]{0,120}"
SECTIONS = [["local", "This machine"], ["hosts", "SSH hosts"], ["result", "Last fix"]]
SETTINGS = [
    {"id": "disk_warn", "label": "Disk warning at (%)", "type": "number", "default": 80, "min": 50, "max": 95, "step": 5, "group": "Health"},
    {"id": "disk_crit", "label": "Disk alert at (%)", "type": "number", "default": 92, "min": 60, "max": 99, "step": 1, "group": "Health"},
    {"id": "mem_warn", "label": "Memory warning at (%)", "type": "number", "default": 90, "min": 50, "max": 99, "step": 5, "group": "Health"},
    {"id": "show_fine", "label": "Show disks that are fine", "type": "toggle", "default": True, "group": "Health"},
]
SETUP = [
    {"id": "hosts", "label": "SSH hosts", "hint": "user@host or host, reachable with this machine's SSH key; each waits for a Trust tap in the card", "type": "list", "pattern": HOST_RE},
    {"id": "services", "label": "Watched services", "hint": "systemd unit names on this machine, e.g. nginx", "type": "list", "pattern": UNIT_RE},
]
REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "bcachefs"}
# one fixed, read-only command per host; the markers split its output
REMOTE = ("df -P -k -x tmpfs -x devtmpfs -x squashfs -x overlay 2>/dev/null; echo @@MEM; cat /proc/meminfo 2>/dev/null; echo @@LOAD; "
          "cat /proc/loadavg 2>/dev/null; nproc 2>/dev/null; echo @@FAILED; systemctl --failed --no-legend --plain 2>/dev/null; echo @@END")
FIXES = {"restart": "Restart {arg}", "journal": "Trim the system journal to 200 MB", "aptclean": "Clean the package cache"}
_C = {"ts": 0.0, "machines": [], "busy": False, "red": None, "miss": {}}     # red: keys already alerted (None until seeded)


def _lists(key, pattern):
    v = hub.conf("health").get(key) or []
    return [x for x in (v if isinstance(v, list) else str(v).split(",")) if re.fullmatch(pattern, str(x).strip())][:20]


def hosts(): return _lists("hosts", HOST_RE)
def services(): return _lists("services", UNIT_RE)


def _bin(name, default):
    return str(hub.xpath(hub.conf("health").get(f"{name}_bin") or default))


def _sudo():
    s = hub.conf("health").get("sudo")
    return (os.geteuid() != 0) if s is None else bool(s)


def _h(kb):
    b = float(kb) * 1024
    for u in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or u == "TB":
            return f"{b:.0f} {u}" if u in ("B", "KB", "MB") else f"{b:.1f} {u}"
        b /= 1024


def _mem(text):
    kv = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        try:
            kv[k.strip()] = int(v.split()[0])
        except (ValueError, IndexError):
            pass
    tot, avail = kv.get("MemTotal", 0), kv.get("MemAvailable", kv.get("MemFree", 0))
    return {"pct": round(100 * (tot - avail) / tot) if tot else 0, "used_h": _h(tot - avail), "total_h": _h(tot)} if tot else None


def _failed(text):
    return [w[0] for w in (ln.replace("●", " ").split() for ln in text.splitlines()) if w and re.fullmatch(UNIT_RE, w[0]) and "." in w[0]][:20]


def _local():
    """Blocking: this machine's disks, memory and load. Run off the loop."""
    disks, seen = [], set()
    try:
        mounts = [ln.split() for ln in open("/proc/mounts")]
    except OSError:
        mounts = []
    for parts in mounts:
        if len(parts) < 3:
            continue
        dev, mnt, fs = parts[0], parts[1].replace("\\040", " "), parts[2]
        if (fs not in REAL_FS and mnt != "/") or dev in seen or mnt.startswith(("/snap/", "/var/lib/docker/", "/run/", "/boot/efi")):
            continue
        try:
            u = shutil.disk_usage(mnt)
        except OSError:
            continue
        if u.total <= 0:
            continue
        seen.add(dev)
        disks.append({"mount": mnt, "pct": round(100 * u.used / u.total), "used_h": _h(u.used / 1024), "total_h": _h(u.total / 1024)})
    try:
        mem = _mem(open("/proc/meminfo").read())
    except OSError:
        mem = None
    try:
        load = {"l1": round(os.getloadavg()[0], 2), "cpus": os.cpu_count() or 1}
    except OSError:
        load = None
    return {"disks": sorted(disks, key=lambda d: d["mount"])[:12], "mem": mem, "load": load}


def _parse_remote(out):
    """The REMOTE command's output -> the same shape _local() returns, plus failed units."""
    sec = {"DF": []}
    cur = "DF"
    for line in out.splitlines():
        if line.startswith("@@"):
            cur = line[2:].strip(); sec.setdefault(cur, []); continue
        sec.setdefault(cur, []).append(line)
    disks = []
    for line in sec.get("DF", [])[1:]:
        p = line.split()
        if len(p) >= 6 and p[1].isdigit() and p[2].isdigit() and int(p[1]) > 0:
            disks.append({"mount": " ".join(p[5:]), "pct": round(100 * int(p[2]) / int(p[1])), "used_h": _h(int(p[2])), "total_h": _h(int(p[1]))})
    ld = sec.get("LOAD", [])
    load = None
    try:
        load = {"l1": round(float(ld[0].split()[0]), 2), "cpus": int(ld[1]) if len(ld) > 1 and ld[1].strip().isdigit() else 1}
    except (IndexError, ValueError):
        pass
    return {"disks": disks[:12], "mem": _mem("\n".join(sec.get("MEM", []))), "load": load, "failed": _failed("\n".join(sec.get("FAILED", []))),
            "systemd": True}


async def _run(argv, timeout=20):
    """(rc, output). rc None = the binary is missing; rc -1 = timed out. Never a shell, never stdin."""
    try:
        await hub.flush()       # the pinned known_hosts is written off the event loop: ssh must never run ahead of it
        p = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except (FileNotFoundError, PermissionError):
        return None, ""
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return -1, "timed out"
    return p.returncode, out.decode(errors="replace")


# ---------------- which host keys are trusted ----------------
# data/health/hosts.json is the record: {"hosts": {host: {"pin": [[type, b64]], "seen": [[type, b64]], "err": str}},
# "was": {host: [fingerprints it had when it was last trusted]}}. known_hosts is rewritten from the pins on every
# change, so it can never hold a key the user didn't tap for.
_K = None


def _kh():
    return hub.data_dir("health") / "known_hosts"


def _db():
    global _K
    if _K is None:
        try:
            _K = json.loads((hub.data_dir("health") / "hosts.json").read_text())
        except (OSError, ValueError):
            _K = {}
        _K = {"hosts": _K.get("hosts") or {}, "was": _K.get("was") or {}} if isinstance(_K, dict) else {"hosts": {}, "was": {}}
        _db_save()
    return _K


def _db_save():
    hub.write_private(hub.data_dir("health") / "hosts.json", json.dumps(_K, indent=1))
    hub.write_private(_kh(), "".join(f"{_name(h)} {t} {b}\n" for h, r in sorted(_K["hosts"].items()) for t, b in r.get("pin") or []))


def _name(host):
    """The name the host's keys are pinned under (ssh is told to look up exactly this: HostKeyAlias)."""
    return host.rpartition("@")[2].lower()


def _fp(b64):
    return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(b64)).digest()).decode().rstrip("=")


def _fps(keys):
    return [{"type": t, "fp": _fp(b)} for t, b in keys or []]


def _tid(keys):
    """Names one exact set of scanned keys: a Trust tap carries it, so it can only pin the fingerprints that were on screen."""
    return hashlib.sha256(json.dumps(sorted(map(list, keys or []))).encode()).hexdigest()[:16]


def _rec(host):
    return _db()["hosts"].setdefault(host, {})


def trusted(host):
    return bool((_db()["hosts"].get(host) or {}).get("pin"))


def _forget(host):
    r = _db()["hosts"].pop(host, None)
    if r and r.get("pin"):
        was = _K["was"]
        was.pop(host, None); was[host] = [k["fp"] for k in _fps(r["pin"])]
        for old in list(was)[:-50]:
            del was[old]
    if r is not None:
        _db_save()


def _reconcile():
    """A host taken out of the list (in the card or through guided setup) loses its pinned keys."""
    for h in [h for h in _db()["hosts"] if h not in hosts()]:
        _forget(h)


def _parse_keys(out):
    """`ssh-keyscan` output -> [[type, base64]]. Only well-formed plain key lines: the type must be the one inside the blob."""
    keys = []
    for line in out.splitlines():
        p = line.split()
        if len(p) != 3 or line.startswith(("#", "@")) or not re.fullmatch(r"[a-z0-9][a-z0-9@.-]{2,60}", p[1]):
            continue
        try:
            blob = base64.b64decode(p[2], validate=True)
        except (binascii.Error, ValueError):
            continue
        n = int.from_bytes(blob[:4], "big")
        if blob[4:4 + n] == p[1].encode() and [p[1], p[2]] not in keys:
            keys.append([p[1], p[2]])
    return sorted(keys)[:8]


async def _scan(host):
    """Fetch the host's public keys (no login, nothing is trusted) and keep them as `seen` for the user to confirm."""
    name, port = _name(host), "22"
    rc, out = await _run([_bin("ssh", "ssh"), "-G", "--", host], 10)       # no connection: only where ~/.ssh/config points this name
    if rc == 0:
        kv = dict(ln.split(None, 1) for ln in out.splitlines() if len(ln.split(None, 1)) == 2)
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}", kv.get("hostname", "").strip()) and kv.get("port", "").strip().isdigit():
            name, port = kv["hostname"].strip(), kv["port"].strip()
    rc, out = await _run([_bin("keyscan", "ssh-keyscan"), "-T", "6", "-p", port, "--", name], 20)
    keys = _parse_keys(out) if rc is not None else []
    if host not in hosts():
        return
    r = _rec(host)
    if keys:
        r.pop("err", None)
        if keys == sorted(map(list, r.get("pin") or [])):
            r.pop("seen", None)        # the same key as the pinned one: nothing new to decide
        elif keys != r.get("seen"):
            r.update(seen=keys, at=time.time())
    else:
        r["err"] = "No ssh-keyscan on this machine." if rc is None else "Couldn't read this host's key. Is it reachable on its SSH port?"
    _db_save()


def _ssh(host, command):
    return [_bin("ssh", "ssh"), "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={_kh()}", "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"HostKeyAlias={_name(host)}",
            "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no", "--", host, command]


def _waiting_row(host):
    """A host that isn't trusted yet: what the card needs for its confirm face. Never contacted over ssh."""
    r = _db()["hosts"].get(host) or {}
    seen = r.get("seen") or []
    was = _db()["was"].get(host) or []
    new = [k["fp"] for k in _fps(seen)]
    return {"id": host, "name": host, "ok": False, "state": "pending", "level": "warn", "fixes": [], "fps": _fps(seen), "tid": _tid(seen) if seen else "",
            "was": was if seen and was and not set(was) & set(new) else [], "error": "" if seen else r.get("err") or ""}


async def _read_local():
    m = {"id": "local", "name": "This machine", "ok": True, **await hub.off_loop(_local), "failed": [], "services": [], "systemd": True}
    sc = _bin("systemctl", "systemctl")
    rc, out = await _run([sc, "--failed", "--no-legend", "--plain"], 10)
    if rc is None or (rc not in (0, 1) and not out.strip()) or "not been booted with systemd" in out or "Failed to connect to bus" in out:
        m["systemd"] = False
        return m
    m["failed"] = _failed(out)
    svc = services()
    if svc:
        rc, out = await _run([sc, "is-active", *svc], 10)
        states = [ln.strip() for ln in out.splitlines() if ln.strip()]
        m["services"] = [{"unit": u, "state": states[i] if i < len(states) else "unknown"} for i, u in enumerate(svc)]
    return m


async def _read_host(host):
    if not trusted(host):
        if not (_db()["hosts"].get(host) or {}).get("seen"):
            await _scan(host)
        return _waiting_row(host)
    rc, out = await _run(_ssh(host, REMOTE), 25)
    if rc is None:
        return {"id": host, "name": host, "ok": False, "error": "No ssh client on this machine."}
    if "Host key verification failed" in out or "HOST IDENTIFICATION HAS CHANGED" in out:
        # never accepted here: fetch what the host offers now, so the user can compare it and decide with a tap
        if not _rec(host).get("seen"):
            await _scan(host)
        r = _db()["hosts"].get(host) or {}
        seen = r.get("seen") or []
        return {"id": host, "name": host, "ok": False, "state": "changed", "fps": _fps(seen), "tid": _tid(seen) if seen else "", "was": [k["fp"] for k in _fps(r.get("pin"))],
                "error": "Host key changed. This is not the key you trusted, so nothing was sent to it."}
    if "@@END" not in out:
        err = (out.strip().splitlines() or ["no answer"])[-1][:160]
        return {"id": host, "name": host, "ok": False, "error": err}
    return {"id": host, "name": host, "ok": True, "services": [], **_parse_remote(out)}


def _grade(m, s):
    """level + the fixes on offer for one machine."""
    if not m.get("ok"):
        m.update(level="red", fixes=[]); return m
    warn, crit, memw = float(s.get("disk_warn") or 80), float(s.get("disk_crit") or 92), float(s.get("mem_warn") or 90)
    for d in m.get("disks") or []:
        d["level"] = "red" if d["pct"] >= crit else "warn" if d["pct"] >= warn else "ok"
    down = [x["unit"] for x in m.get("services") or [] if x["state"] not in ("active", "activating", "reloading")]
    fixes = [{"fix": "restart", "arg": u, "label": f"Restart {u}"} for u in dict.fromkeys((m.get("failed") or []) + down)][:8]
    if any(d["level"] != "ok" for d in m.get("disks") or []) and m.get("systemd"):
        fixes += [{"fix": "journal", "arg": "", "label": "Trim journal"}, {"fix": "aptclean", "arg": "", "label": "Clean package cache"}]
    levels = [d["level"] for d in m.get("disks") or []] + (["red"] if m.get("failed") or down else [])
    if m.get("mem") and m["mem"]["pct"] >= memw:
        levels.append("warn")
    m.update(level="red" if "red" in levels else "warn" if "warn" in levels else "ok", fixes=fixes)
    return m


async def refresh(force=False):
    """One scan at a time. A forced refresh that arrives mid-scan (a host was just added) makes the running scan go
    round once more, so a slower, older scan can never overwrite a newer host list."""
    if _C["busy"]:
        if force:
            _C["again"] = True
        return
    _C["busy"] = True
    try:
        while True:
            _C["again"] = False
            _reconcile()
            s = hub.settings_for("health", CID)
            ms = await asyncio.gather(_read_local(), *[_read_host(h) for h in hosts()])
            _C.update(ts=time.time(), machines=[m if m.get("state") == "pending" else _grade(m, s) for m in ms if m["id"] == "local" or m["id"] in hosts()])
            _alert()
            if not _C.get("again"):
                break
    finally:
        _C["busy"] = False
        hub._STATE.pop(CID, None)


def _alert():
    red, miss = {}, {}
    for m in _C["machines"]:
        if m.get("state") == "pending":        # waiting for the user, not broken
            continue
        if m.get("state") == "changed":
            red[f"hostkey:{m['id']}"] = f"{m['name']}: the SSH host key changed"
            continue
        if not m["ok"]:
            miss[m["id"]] = _C["miss"].get(m["id"], 0) + 1
            if miss[m["id"]] >= 2:
                red[f"host:{m['id']}"] = f"{m['name']} is unreachable"
            continue
        for d in m.get("disks") or []:
            if d.get("level") == "red":
                red[f"disk:{m['id']}:{d['mount']}"] = f"{m['name']}: disk {d['mount']} is {d['pct']}% full"
        for u in m.get("failed") or []:
            red[f"unit:{m['id']}:{u}"] = f"{m['name']}: {u} has failed"
    _C["miss"] = miss
    if _C["red"] is not None:
        card = hub.meta(CID).get("card")
        for k, text in red.items():
            if k not in _C["red"]:
                hub.spawn(hub.push(f"⚠️ {text}", card, kind="health", cid=CID, level="failure", marker=text[:40]))
    _C["red"] = set(red)


async def _watch():
    while True:
        try:
            await refresh()
        except Exception as e:
            hub.log("health sweep error", repr(e))
        try:
            every = max(30, float(hub.conf("health").get("interval") or 90))
        except (TypeError, ValueError):
            every = 90
        await asyncio.sleep(every)


def _fix_argv(fix, arg):
    """The one fixed argv for a fix (before sudo / ssh). Raises on anything not in the set."""
    if fix == "restart" and re.fullmatch(UNIT_RE, arg or ""):
        return [_bin("systemctl", "systemctl"), "restart", arg]
    if fix == "journal":
        return [_bin("journalctl", "journalctl"), "--vacuum-size=200M"]
    if fix == "aptclean":
        return [_bin("apt", "apt-get"), "clean"]
    raise web.HTTPBadRequest(text="not a fix this card offers")


def _fix_plan(machine, fix, arg):
    """(argv to run here, the command line shown to the user)."""
    if machine == "local":
        argv = (["sudo", "-n"] if _sudo() else []) + _fix_argv(fix, arg)
        return argv, " ".join(argv)
    if machine not in hosts() or not trusted(machine):
        raise web.HTTPBadRequest(text="unknown host")
    remote = {"restart": f"systemctl restart {arg}", "journal": "journalctl --vacuum-size=200M", "aptclean": "apt-get clean"}
    if fix not in remote or (fix == "restart" and not re.fullmatch(UNIT_RE, arg or "")):
        raise web.HTTPBadRequest(text="not a fix this card offers")
    cmd = ("" if machine.startswith("root@") else "sudo -n ") + remote[fix]
    return _ssh(machine, cmd), f"ssh {machine} {cmd}"


def _save_hosts(hs):
    hub.setup_save("health", {"hosts": hs or None})


# ---------------- card ----------------
async def state(cid, m):
    if time.time() - _C["ts"] > 300 and not _C["busy"]:
        hub.spawn(refresh(), app="health")
    p = m.get("pending")
    ms = _C["machines"]
    payload = {"loaded": _C["ts"] > 0, "local": next((x for x in ms if x["id"] == "local"), None), "hosts": [x for x in ms if x["id"] != "local"],
               "red": sum(1 for x in ms if x.get("level") == "red"), "warn": sum(1 for x in ms if x.get("level") == "warn" and not x.get("state")),
               "confirm": sum(1 for x in ms if x.get("state") == "pending"),
               "pending": {k: p.get(k) for k in ("id", "title", "detail", "command", "label")} if p else None,
               "last": m.get("last"), "working": bool(m.get("working"))}
    payload["v"] = zlib.crc32(json.dumps(payload, sort_keys=True, default=str).encode())
    return payload


async def act(cid, action, body):
    m = hub.meta(cid)
    if action == "refresh":
        await refresh(force=True)
        return "ok"
    if action == "add_host":
        h = str(body.get("host") or "").strip()
        if not re.fullmatch(HOST_RE, h):
            raise web.HTTPBadRequest(text="That doesn't look like user@host.")
        if h not in hosts():
            if len(hosts()) >= 20:
                raise web.HTTPBadRequest(text="That's the most hosts this card watches. Remove one first.")
            _save_hosts(hosts() + [h])
            hub.spawn(refresh(force=True), app="health")
        return "ok" if trusted(h) else "proposed: nothing is sent to this host until the user confirms its key fingerprint with a tap in the card"
    if action == "remove_host":
        h = str(body.get("host") or "")
        _save_hosts([x for x in hosts() if x != h])
        _forget(h)
        _C["machines"] = [x for x in _C["machines"] if x["id"] != h]
        return "ok"
    if action == "rescan":      # read the key again (a typo'd fingerprint, a host that was down); trusts nothing
        h = str(body.get("host") or "")
        if h not in hosts():
            raise web.HTTPBadRequest(text="unknown host")
        _rec(h).pop("seen", None)
        await refresh(force=True)
        return "ok"
    if action == "trust_host":  # TAP_ONLY: pins exactly the keys whose fingerprints the card was showing
        h = str(body.get("host") or "")
        r = _db()["hosts"].get(h) or {}
        if h not in hosts() or not r.get("seen") or str(body.get("id") or "") != _tid(r["seen"]):
            raise web.HTTPConflict(text="That key isn't the one waiting for your OK any more. Look at the card again.")
        r["pin"] = r.pop("seen"); r.pop("err", None)
        _db()["was"].pop(h, None)
        _db_save()
        hub.emit(cid, "trust_host", f"{h} {' '.join(k['fp'] for k in _fps(r['pin']))}")
        _C["machines"] = [{"id": h, "name": h, "ok": False, "state": "pending", "checking": True, "level": "ok", "fixes": [], "fps": [], "tid": "", "was": [], "error": ""}
                          if x["id"] == h else x for x in _C["machines"]]
        hub.spawn(refresh(force=True), app="health")
        return "trusted"
    if action == "fix":       # stage only: nothing runs until Approve
        machine, fix, arg = str(body.get("machine") or "local"), str(body.get("fix") or ""), str(body.get("arg") or "")
        _, shown = _fix_plan(machine, fix, arg)
        where = "this machine" if machine == "local" else machine
        title = f"{FIXES[fix].format(arg=arg)} on {where}?"
        hub.upd(cid, pending={"id": uuid.uuid4().hex[:10], "machine": machine, "fix": fix, "arg": arg, "title": title, "command": shown,
                              "label": "Run it", "at": time.time(),
                              "detail": "This exact command runs once, then the card checks again. Nothing else is changed."})
        hub.spawn(hub.push(f"✋ {title}", m.get("card"), kind="health", cid=cid, level="action", marker=title[:40]))
        return "staged"
    if action == "cancel":
        if m.get("pending"):
            hub.upd(cid, pending=None, last={"ok": True, "text": "Cancelled. Nothing was run.", "at": time.time()})
        return "cancelled"
    if action == "approve":
        p = m.get("pending")
        if not p or (body.get("id") and body["id"] != p["id"]):
            raise web.HTTPConflict(text="Nothing is waiting for approval.")
        if body.get("dry_run"):
            hub.upd(cid, pending=None, last={"ok": True, "text": f"DRY RUN: not run: {p['command']}", "at": time.time()})
            return "dry_run ok"
        argv, shown = _fix_plan(p["machine"], p["fix"], p["arg"])      # rebuilt from the fixed set, never taken from the card
        hub.upd(cid, pending=None, working=True)
        rc, out = await _run(argv, 120)
        tail = "\n".join(out.strip().splitlines()[-6:])[:600]
        ok = rc == 0
        text = (f"Done: {shown}" if ok else f"Failed ({'not installed' if rc is None else 'timed out' if rc == -1 else 'exit ' + str(rc)}): {shown}") + (f"\n{tail}" if tail else "")
        hub.upd(cid, working=False, last={"ok": ok, "text": text, "at": time.time()})
        hub.emit(cid, "approve", shown)
        hub.spawn(refresh(force=True), app="health")
        return "done" if ok else "error: " + text[:160]
    return None


def waiting():
    p = hub.meta(CID).get("pending")
    out = [{"id": "health:" + p["id"], "app": "health", "app_label": "Server health", "owner_cid": CID, "title": p["title"],
            "why": p["command"], "updated": p.get("at", 0), "low_risk": False, "color": "#30d158",
            "actions": [{"label": "Cancel", "action": "cancel", "payload": {}, "style": "ghost"},
                        {"label": "Run it", "action": "approve", "payload": {"id": p["id"]}, "style": "orange"}]}] if p else []
    for h in hosts():       # a host key waiting for a yes: the fingerprint is the whole question
        r = _db()["hosts"].get(h) or {}
        if not r.get("seen"):
            continue
        fps = ", ".join(f"{k['type']} {k['fp']}" for k in _fps(r["seen"]))
        changed = bool(r.get("pin")) or bool(_waiting_row(h)["was"])
        out.append({"id": f"health:host:{h}:{_tid(r['seen'])}", "app": "health", "app_label": "Server health", "owner_cid": CID,
                    "title": f"The SSH host key of {h} changed. Trust the new one?" if changed else f"Trust the SSH host key of {h}?",
                    "why": f"Compare with the server's own fingerprint first: {fps}"[:400], "updated": r.get("at", 0), "low_risk": False, "color": "#30d158",
                    "say": "show the health card",
                    "actions": [{"label": "Remove host", "action": "remove_host", "payload": {"host": h}, "style": "ghost"},
                                {"label": "Trust this key", "action": "trust_host", "payload": {"host": h, "id": _tid(r["seen"])}, "style": "orange"}]})
    return out


def today_sections():
    items = []
    for m in _C["machines"]:
        if m.get("level") != "red":
            continue
        why = m.get("error") if not m.get("ok") else ", ".join([f"{d['mount']} {d['pct']}% full" for d in m.get("disks") or [] if d.get("level") == "red"] +
                                                            [f"{u} failed" for u in m.get("failed") or []]) or "needs a look"
        items.append({"title": m["name"], "sub": str(why)[:140], "alert": True, "color": "#ff453a", "say": "show the health card"})
    return [{"id": "health", "title": "Server health", "icon": ICON, "order": 36, "items": items[:6]}] if items else []


REQUIRES = [{
    "id": "hosts", "label": "Other servers over SSH", "optional": True, "section": "hosts", "check": lambda: bool(hosts()),
    "why": "Add a host to watch its disks, memory and failed services here too.",
    "how": "The cardhub service user needs key-based SSH to the host (no password prompt): create a key with ssh-keygen if there is none, "
           "add the public key to the host's ~/.ssh/authorized_keys, then card_setup set health hosts=[user@host,...]. That only proposes "
           "the host: the card shows its SHA256 host key fingerprint and the user must tap Trust after comparing it with the server's own "
           "(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub on that server). You cannot confirm it for them. Fix buttons on a host need "
           "root there, or a sudoers rule naming each exact command (see the setup guide); never a wildcard.",
}]


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, TITLE, "health.html"))
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, TITLE, "health.html")
    if hub.meta(CID).get("working"):
        hub.upd(CID, working=False, last={"ok": False, "text": "Interrupted by a service restart. Check the machine before retrying.", "at": time.time()})
    hub.spawn(_watch(), app="health")
