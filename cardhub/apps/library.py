"""Library: searchable list of files Hermes produced for the user, with inline preview + send-to-chat.

Scans (read-only, never writes anywhere) the folders in config "library_dirs": [[path, label], ...]
(default: <HERMES_HOME>/cache/scratch). Only .md .pdf .csv .xlsx .png .jpg .jpeg .html; skips dotfiles and
dot-folders, cardhub's own folders, symlinks that leave the folder, and anything with "qa" as a filename token.

Nothing here blocks the event loop: the scan runs in a worker thread, one at a time, and the card is served the
previous index while a new scan runs. Files are streamed. Raw filesystem paths are never sent to the client:
files are addressed by an opaque id (hash of the real path) resolved server-side.
"""
import csv as csvmod
import hashlib, io, json, mimetypes, os, re, time, zlib
from pathlib import Path
from aiohttp import web
import hub

KINDS = ["library"]
TIER = "recommended"
TITLE = "Library"
BLURB = "Search and preview the files your agent made."
CID = "library"
ICON = "📁"
CARD_HTTP = ("file",)      # /x/library/file is the only path a library card's own token may call
SETTINGS = [
    {"id": "default_type", "label": "Open on", "type": "select", "default": "all", "group": "Library",
     "options": [["all", "All"], ["md", "Markdown"], ["pdf", "PDF"], ["csv", "CSV"], ["xlsx", "Excel"], ["img", "Images"], ["html", "HTML"]]},
    {"id": "sort", "label": "Sort by", "type": "select", "default": "newest", "group": "Library",
     "options": [["newest", "Newest"], ["name", "Name"], ["size", "Size"]]},
    {"id": "page_size", "label": "Files per page", "type": "number", "default": 40, "min": 10, "max": 200, "step": 10, "group": "Library"},
    {"id": "preview_rows", "label": "Table rows in a preview", "type": "number", "default": 60, "min": 20, "max": 200, "step": 20, "group": "Library"},
]

ROOTS = [(hub.xpath(p), label) for p, label in
         (hub.CFG.get("library_dirs") or [[str(hub.HERMES_HOME / "cache" / "scratch"), "Scratch"]])]
EXTS = {".md": "md", ".pdf": "pdf", ".csv": "csv", ".xlsx": "xlsx", ".png": "img", ".jpg": "img", ".jpeg": "img", ".html": "html"}
EXCLUDE_DIRS = {str(hub.OUT), str(hub.CARDS), str(hub.DATA), str(hub.H)}
QA_TOKEN = re.compile(r"qa\d*([_\-.]|$)", re.I)
SCAN_TTL = 60
MAX_FILES = 5000
MAX_BLOB = 25 * 1024 * 1024       # images / PDFs
MAX_TEXT = 2 * 1024 * 1024        # csv / md / html read for a preview

_cache = {"ts": 0.0, "items": [], "by_id": {}, "v": 0, "busy": False}


def _excluded(p: Path) -> bool:
    sp = str(p)
    return any(sp == ex or sp.startswith(ex + os.sep) for ex in EXCLUDE_DIRS) or bool(QA_TOKEN.search(p.stem))


def _scan():
    """Blocking (worker thread)."""
    items, by_id = [], {}
    for root, label in ROOTS:
        if not root.exists():
            continue
        real_root = os.path.realpath(root)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            dp = Path(dirpath)
            if _excluded(dp):
                dirnames[:] = []
                continue
            for fn in filenames:
                ext = Path(fn).suffix.lower()
                if fn.startswith(".") or ext not in EXTS:
                    continue
                p = dp / fn
                if _excluded(p):
                    continue
                try:
                    rp = os.path.realpath(p)
                    if rp != real_root and not rp.startswith(real_root + os.sep):
                        continue           # a symlink pointing out of the library folder
                    st = os.stat(rp)
                except OSError:
                    continue
                fid = hashlib.sha256(str(p).encode()).hexdigest()[:20]
                items.append({"id": fid, "name": fn, "ext": EXTS[ext], "mtime": st.st_mtime, "size": st.st_size, "folder": label,
                              "size_h": human_size(st.st_size), "date": time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))})
                by_id[fid] = Path(rp)
                if len(items) >= MAX_FILES:
                    break
    items.sort(key=lambda x: -x["mtime"])
    v = zlib.crc32(json.dumps([[i["id"], i["mtime"], i["size"]] for i in items]).encode())   # contents, not scan time
    return items, by_id, v


async def _rescan():
    try:
        items, by_id, v = await hub.off_loop(_scan)
        _cache.update(items=items, by_id=by_id, v=v)
    except Exception as e:
        hub.log("library scan error", repr(e))
    finally:
        _cache.update(ts=time.time(), busy=False)
        hub._STATE.pop(CID, None)


def get_index(force=False):
    """Never waits: returns the current index and starts one background rescan if it is stale."""
    if (force or time.time() - _cache["ts"] > SCAN_TTL) and not _cache["busy"]:
        _cache["busy"] = True
        hub.spawn(_rescan(), app="library")
    return _cache["items"], _cache["by_id"]


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


async def state(cid, m):
    items, _ = get_index()
    return {"v": _cache["v"], "items": items, "n": len(items), "scanning": _cache["busy"] and not _cache["ts"]}


async def act(cid, action, body):
    if action == "rescan":
        get_index(force=True)
        return "ok"
    return None


# ---------------- inline preview (blocking helpers run in a worker thread) ----------------
def _xlsx_rows(p, max_rows=200):
    try:
        import openpyxl
    except ImportError:
        return {"error": "openpyxl isn't installed on this machine, so .xlsx can't be previewed inline."}
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= max_rows:
                break
            rows.append(["" if c is None else str(c)[:200] for c in row[:40]])
        return {"sheet": ws.title, "rows": rows}
    finally:
        wb.close()


def _read_text(p, kind):
    with open(p, "rb") as f:
        text = f.read(MAX_TEXT).decode(errors="replace")
    if kind == "csv":
        return {"rows": [[c[:200] for c in r[:40]] for r in list(csvmod.reader(io.StringIO(text)))[:200]]}
    return {"text": text[:400000]}


async def h_file(req):
    fid = req.query.get("id", "")
    _, by_id = get_index()
    p = by_id.get(fid)
    if not p or not p.is_file():
        raise web.HTTPNotFound(text="unknown file")
    kind = EXTS.get(p.suffix.lower())
    try:
        if kind in ("img", "pdf"):
            if p.stat().st_size > MAX_BLOB:
                raise web.HTTPRequestEntityTooLarge(max_size=MAX_BLOB, actual_size=p.stat().st_size)
            ctype = "application/pdf" if kind == "pdf" else (mimetypes.guess_type(p.name)[0] or "application/octet-stream")
            return web.FileResponse(p, headers={"Content-Type": ctype, "Content-Disposition": "inline"})   # streamed
        if kind == "xlsx":
            if p.stat().st_size > MAX_BLOB:
                return web.json_response({"error": "Too big to preview here."})
            return web.json_response(await hub.off_loop(_xlsx_rows, p))
        return web.json_response(await hub.off_loop(_read_text, p, kind))
    except web.HTTPException:
        raise
    except Exception as e:
        hub.log("library preview error", repr(e))
        return web.json_response({"error": "Couldn't read that file."})


async def http(req, tail):
    if tail == "open" and req.method == "POST":
        return web.json_response(hub.singleton(CID, "Library", "library.html"))
    if tail == "file" and req.method == "GET":
        return await h_file(req)
    raise web.HTTPNotFound()


async def startup():
    hub.singleton(CID, "Library", "library.html")
    get_index(force=True)
