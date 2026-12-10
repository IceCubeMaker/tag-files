#!/usr/bin/env python3
"""tagfiles -- a tag-first file manager.

Run with no arguments to open the window (starting the local server if needed).
`--serve` runs only the server. Everything is stdlib; the heavy lifting is
delegated to 7z (archives), magick/ffmpeg/pdftoppm (thumbnails) and gio (trash),
which the Nix wrapper puts on PATH.

Model: every node you can filter by looks the same in the UI.
  * tags     -- virtual labels you create ("Work/Invoices"); a file can have many
  * smart    -- derived labels (Images, Documents/PDF, Recent/This week, ...)
  * folders  -- the real directory a file lives in; a file has exactly one
Each can have children, and a filter on a parent includes everything beneath it.
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOME = os.path.expanduser("~")
STATE_DIR = os.environ.get("TAGFILES_STATE") or os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share"), "tagfiles")
CONF_DIR = os.environ.get("TAGFILES_CONFIG") or os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "tagfiles")
THEME_JSON = os.environ.get("TAGFILES_THEME") or os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "theme", "colors.json")
WEB_DIR = os.environ.get("TAGFILES_WEB") or os.path.dirname(os.path.abspath(__file__))
RUNTIME = os.environ.get("TAGFILES_RUNTIME") or os.path.join(
    os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(), "tagfiles.json")
PREFERRED_PORT = int(os.environ.get("TAGFILES_PORT") or 47610)
MAX_FILES = 600_000
DEFAULT_IGNORE = {"node_modules", "__pycache__", "target", "venv", ".venv"}
DENY_PARTS = {".ssh", ".gnupg", ".password-store", ".pki", ".aws", ".kube", ".mozilla", ".thunderbird"}

DEFAULT_THEME = {
    "base": "1a1b26", "mantle": "16161e", "crust": "101014", "surface": "2a2b3d", "border": "2f3146",
    "text": "c0caf5", "textDim": "9aa5ce", "overlay": "6c7099", "muted": "414868", "accent": "7aa2f7",
    "brand": "bb9af7", "success": "9ece6a", "warn": "e0af68", "danger": "f7768e", "info": "7dcfff",
}

# ------------------------------------------------------------------ smart tags

TYPE_TAGS = [
    ("Images", "jpg jpeg png gif webp bmp tif tiff heic heif avif ico jxl"),
    ("Images/Vector", "svg"),
    ("Images/RAW", "cr2 cr3 nef arw dng raf orf rw2"),
    ("Images/Design", "psd xcf kra ai afphoto sketch fig"),
    ("Video", "mp4 mkv webm mov avi flv wmv m4v mpg mpeg ogv"),
    ("Audio", "mp3 flac wav ogg opus m4a aac wma aiff mid midi"),
    ("Documents/PDF", "pdf"),
    ("Documents/Word", "doc docx odt rtf pages"),
    ("Documents/Sheets", "xls xlsx ods numbers"),
    ("Documents/Slides", "ppt pptx odp key"),
    ("Documents/Text", "txt md markdown rst org tex log"),
    ("Books", "epub mobi azw azw3 djvu cbz cbr fb2"),
    ("Archives", "zip rar 7z tar gz tgz bz2 tbz2 xz txz zst lz lzma cab jar war tar.gz tar.bz2 tar.xz tar.zst"),
    ("Disk images", "iso img qcow2 vmdk vdi dmg"),
    ("Code/Python", "py pyw ipynb pyi"),
    ("Code/Web", "html htm css scss js mjs jsx ts tsx vue svelte php"),
    ("Code/Nix", "nix"),
    ("Code/Lua", "lua"),
    ("Code/Systems", "c h cpp cc cxx hpp rs go java kt cs swift zig"),
    ("Code/Shell", "sh bash zsh fish ps1 bat"),
    ("Data", "json yaml yml toml xml csv tsv sql db sqlite sqlite3 parquet"),
    ("Config", "conf cfg ini desktop service rc"),
    ("Fonts", "ttf otf woff woff2"),
    ("Apps", "appimage exe msi deb rpm apk flatpakref"),
]
EXT_TAG = {}
for _tag, _exts in TYPE_TAGS:
    for _e in _exts.split():
        EXT_TAG[_e] = _tag
MULTI_EXT = ("tar.gz", "tar.bz2", "tar.xz", "tar.zst")
KIND_OF_TAG = {"Images": "image", "Video": "video", "Audio": "audio", "Documents/PDF": "pdf", "Archives": "archive",
               "Disk images": "archive"}


def ext_of(name):
    low = name.lower()
    for m in MULTI_EXT:
        if low.endswith("." + m):
            return m
    return low.rsplit(".", 1)[1] if "." in low.lstrip(".") else ""


def kind_of(tag):
    if tag:
        for k, v in KIND_OF_TAG.items():
            if tag == k or tag.startswith(k + "/"):
                return v
        if tag.startswith("Code/") or tag in ("Documents/Text", "Data", "Config"):
            return "text"
    return "file"


def dynamic_tags(size, mtime, now):
    out = []
    age = now - mtime
    if age < 86400:
        out.append("Recent/Today")
    if age < 7 * 86400:
        out.append("Recent/This week")
    if age < 30 * 86400:
        out.append("Recent/This month")
    if size < 1 << 20:
        out.append("Size/Small")
    elif size < 100 << 20:
        out.append("Size/Medium")
    elif size < 1 << 30:
        out.append("Size/Large")
    else:
        out.append("Size/Huge")
    return out


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


def prefixes(tag):
    parts = tag.split("/")
    for i in range(1, len(parts) + 1):
        yield "/".join(parts[:i])


# ------------------------------------------------------------------ store

class Store:
    """Index of files under the roots + persisted user tags."""

    def __init__(self):
        self.lock = threading.RLock()
        os.makedirs(STATE_DIR, exist_ok=True)
        self.conf = self._load_conf()
        self.roots = [os.path.realpath(os.path.expanduser(r)) for r in self.conf["roots"]]
        self.ignore = DEFAULT_IGNORE | set(self.conf.get("ignore", []))
        self.items = {}          # path -> (size, mtime, ext, smart_tags tuple)
        self.dirs = {}           # dir -> sorted child dirs
        self.dir_total = {}      # dir -> files beneath it
        self.smart_sets = {}
        self.user = {"files": {}, "tags": {}}   # files: path -> [tags]; tags: name -> {}
        self.user_sets = {}
        self.dir_cache = {}
        self.dirty = True
        self.scanning = False
        self.scanned_at = 0.0
        self.truncated = False
        self.jobs = {}
        self._load_user()

    # --- persistence
    def _load_conf(self):
        conf = {"roots": [HOME]}
        override = os.environ.get("TAGFILES_ROOTS")
        if override:
            conf["roots"] = [r for r in override.split(os.pathsep) if r]
            return conf
        try:
            with open(os.path.join(CONF_DIR, "config.json")) as f:
                conf.update(json.load(f))
        except (OSError, ValueError):
            pass
        return conf

    def _load_user(self):
        try:
            with open(os.path.join(STATE_DIR, "tags.json")) as f:
                d = json.load(f)
            self.user["files"] = {k: v for k, v in d.get("files", {}).items() if v}
            self.user["tags"] = d.get("tags", {})
        except (OSError, ValueError):
            pass
        self._rebuild_user()

    def _save_user(self):
        tmp = os.path.join(STATE_DIR, "tags.json.tmp")
        with open(tmp, "w") as f:
            json.dump(self.user, f, indent=1)
        os.replace(tmp, os.path.join(STATE_DIR, "tags.json"))

    # --- scanning
    @staticmethod
    def _mountpoints():
        """Every mount point on the system. Network/FUSE mounts (sshfs of another
        machine's home, automounts) must never be walked: touching them blocks."""
        out = set()
        try:
            with open("/proc/self/mountinfo") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) > 4:
                        out.add(parts[4].replace("\\040", " "))
        except OSError:
            pass
        return out

    def _walk(self, top, items, dirs, now):
        """Scan `top` (a directory) into items/dirs. Returns False if capped."""
        stack = [top]
        mounts = self._mountpoints() - {top}
        while stack:
            d = stack.pop()
            kids = []
            try:
                it = os.scandir(d)
            except OSError:
                dirs[d] = []
                continue
            with it:
                for e in it:
                    name = e.name
                    if name.startswith("."):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if name in self.ignore or e.path in mounts:
                                continue
                            kids.append(e.path)
                            continue
                        st = e.stat()
                    except OSError:
                        continue
                    if st.st_mode & 0o170000 != 0o100000:
                        continue
                    ext = ext_of(name)
                    tag = EXT_TAG.get(ext)
                    tags = ((tag,) if tag else ()) + tuple(dynamic_tags(st.st_size, st.st_mtime, now))
                    items[e.path] = (st.st_size, st.st_mtime, ext, tags)
                    if len(items) >= MAX_FILES:
                        dirs[d] = kids
                        return False
            kids.sort(key=lambda p: os.path.basename(p).casefold())
            dirs[d] = kids
            stack.extend(kids)
        return True

    def scan_all(self):
        if self.scanning:
            return
        self.scanning = True
        try:
            items, dirs, now = {}, {}, time.time()
            ok = True
            for r in self.roots:
                if os.path.isdir(r):
                    ok = self._walk(r, items, dirs, now) and ok
            with self.lock:
                self.items, self.dirs, self.truncated = items, dirs, not ok
                self.scanned_at = now
                self.dirty = True
        finally:
            self.scanning = False

    def rescan_subtree(self, top):
        top = os.path.realpath(top)
        items, dirs, now = {}, {}, time.time()
        if os.path.isdir(top):
            self._walk(top, items, dirs, now)
        pre = top + os.sep
        with self.lock:
            for p in [p for p in self.items if p.startswith(pre)]:
                del self.items[p]
            for d in [d for d in self.dirs if d == top or d.startswith(pre)]:
                del self.dirs[d]
            self.items.update(items)
            self.dirs.update(dirs)
            parent = os.path.dirname(top)
            if parent in self.dirs:
                kids = [p for p in self.dirs[parent] if p != top]
                if os.path.isdir(top):
                    kids.append(top)
                self.dirs[parent] = sorted(kids, key=lambda p: os.path.basename(p).casefold())
            self.dirty = True

    def _ensure_built(self):
        with self.lock:
            if not self.dirty:
                return
            sets, totals, rootset = {}, {}, set(self.roots)
            for path, (_s, _m, _e, tags) in self.items.items():
                for t in tags:
                    for pre in prefixes(t):
                        sets.setdefault(pre, set()).add(path)
                d = os.path.dirname(path)
                while True:
                    totals[d] = totals.get(d, 0) + 1
                    nd = os.path.dirname(d)
                    if d in rootset or nd == d:
                        break
                    d = nd
            self.smart_sets = sets
            self.dir_total = totals
            self.dir_cache = {}
            self.dirty = False

    def _rebuild_user(self):
        sets = {}
        for path, tags in self.user["files"].items():
            for t in tags:
                for pre in prefixes(t):
                    sets.setdefault(pre, set()).add(path)
        for t in self.user["tags"]:
            for pre in prefixes(t):
                sets.setdefault(pre, set())
        self.user_sets = sets

    # --- path safety
    def allowed(self, path, allow_root=True):
        real = os.path.realpath(path)
        for r in self.roots:
            if real == r:
                return real if allow_root else False
            if real.startswith(r + os.sep):
                if any(p in DENY_PARTS for p in real.split(os.sep)):
                    return False
                return real
        return False

    # --- queries
    def _dir_set(self, d):
        s = self.dir_cache.get(d)
        if s is None:
            pre = d + os.sep
            s = {p for p in self.items if p.startswith(pre)}
            self.dir_cache[d] = s
        return s

    def _node_set(self, nid):
        kind, _, ref = nid.partition(":")
        if kind == "a":
            return self.smart_sets.get(ref, set())
        if kind == "u":
            return self.user_sets.get(ref, set())
        if kind == "d":
            return self._dir_set(ref)
        return set()

    def query(self, req):
        self._ensure_built()
        with self.lock:
            include = [n for n in req.get("include", []) if isinstance(n, str)]
            exclude = [n for n in req.get("exclude", []) if isinstance(n, str)]
            mode = req.get("mode", "all")
            q = str(req.get("q") or "").strip().casefold().split()
            sort = req.get("sort", "modified")
            desc = bool(req.get("desc", True))
            offset = max(0, int(req.get("offset", 0)))
            limit = min(500, max(1, int(req.get("limit", 200))))
            expand = [d for d in req.get("expand", []) if isinstance(d, str)]

            cand = None
            if include:
                sets = [self._node_set(n) for n in include]
                if mode == "any":
                    cand = set().union(*sets)
                else:
                    sets.sort(key=len)
                    cand = set(sets[0])
                    for s in sets[1:]:
                        cand &= s
            if exclude:
                if cand is None:
                    cand = set(self.items)
                for n in exclude:
                    cand -= self._node_set(n)
            if q:
                base = self.items if cand is None else cand
                cand = {p for p in base
                        if all(t in os.path.basename(p).casefold() or t in os.path.dirname(p).casefold() for t in q)}
            paths = self.items.keys() if cand is None else cand
            filtered = cand is not None

            smart = [{"id": "a:" + n, "name": n, "count": len(s & cand) if filtered else len(s)}
                     for n, s in self.smart_sets.items()]
            usr = [{"id": "u:" + n, "name": n, "count": len(s & cand) if filtered else len(s)}
                   for n, s in self.user_sets.items()]
            dirs_out = {}
            for d in expand:
                real = self.allowed(d)
                if not real or real not in self.dirs:
                    continue
                kids = self.dirs[real]
                if filtered:
                    counts, pre = {}, real + os.sep
                    for p in cand:
                        if p.startswith(pre):
                            c = p[len(pre):].split(os.sep, 1)
                            if len(c) > 1:
                                counts[c[0]] = counts.get(c[0], 0) + 1
                    dirs_out[real] = [{"id": "d:" + k, "name": os.path.basename(k), "sub": bool(self.dirs.get(k)),
                                       "count": counts.get(os.path.basename(k), 0)} for k in kids]
                else:
                    dirs_out[real] = [{"id": "d:" + k, "name": os.path.basename(k), "sub": bool(self.dirs.get(k)),
                                       "count": self.dir_total.get(k, 0)} for k in kids]

            keyf = {
                "name": lambda p: os.path.basename(p).casefold(),
                "size": lambda p: self.items[p][0],
                "type": lambda p: (self.items[p][2], os.path.basename(p).casefold()),
            }.get(sort, lambda p: self.items[p][1])
            ordered = sorted(paths, key=keyf, reverse=desc)
            nbytes = sum(self.items[p][0] for p in ordered)
            files = []
            for p in ordered[offset:offset + limit]:
                size, mtime, ext, tags = self.items[p]
                smart_t = [t for t in tags if not t.startswith(("Recent/", "Size/"))]
                files.append({"p": p, "n": os.path.basename(p), "e": ext, "s": size, "m": mtime,
                              "k": kind_of(smart_t[0] if smart_t else None),
                              "d": os.path.dirname(p), "t": self.user["files"].get(p, []), "a": smart_t})
            return {"total": len(ordered), "bytes": nbytes, "files": files, "smart": smart, "user": usr,
                    "dirs": dirs_out, "roots": self.roots, "home": HOME, "scanning": self.scanning,
                    "truncated": self.truncated, "scanned_at": self.scanned_at}

    # --- tag mutations
    @staticmethod
    def clean_tag(name):
        parts = [re.sub(r"\s+", " ", p).strip() for p in str(name).replace("\\", "/").split("/")]
        parts = [p for p in parts if p and p not in (".", "..")]
        return "/".join(parts)[:120]

    def set_tags(self, paths, add, remove):
        add = [t for t in (self.clean_tag(a) for a in add) if t]
        remove = [self.clean_tag(r) for r in remove]
        with self.lock:
            for p in paths:
                if p not in self.items:
                    continue
                cur = [c for c in self.user["files"].get(p, []) if c not in remove]
                for t in add:
                    if t not in cur:
                        cur.append(t)
                if cur:
                    self.user["files"][p] = cur
                else:
                    self.user["files"].pop(p, None)
            for t in add:
                self.user["tags"].setdefault(t, {})
            self._rebuild_user()
            self._save_user()

    def create_tag(self, name):
        name = self.clean_tag(name)
        if name:
            with self.lock:
                self.user["tags"].setdefault(name, {})
                self._rebuild_user()
                self._save_user()
        return name

    def rename_tag(self, old, new):
        old, new = self.clean_tag(old), self.clean_tag(new)
        if not old or not new:
            return False

        def mv(t):
            if t == old:
                return new
            if t.startswith(old + "/"):
                return new + t[len(old):]
            return t
        with self.lock:
            self.user["tags"] = {mv(t): v for t, v in self.user["tags"].items()}
            for p, tags in list(self.user["files"].items()):
                seen = []
                for t in map(mv, tags):
                    if t not in seen:
                        seen.append(t)
                self.user["files"][p] = seen
            self._rebuild_user()
            self._save_user()
        return True

    def delete_tag(self, name):
        name = self.clean_tag(name)

        def dead(t):
            return t == name or t.startswith(name + "/")
        with self.lock:
            self.user["tags"] = {t: v for t, v in self.user["tags"].items() if not dead(t)}
            for p, tags in list(self.user["files"].items()):
                keep = [t for t in tags if not dead(t)]
                if keep:
                    self.user["files"][p] = keep
                else:
                    del self.user["files"][p]
            self._rebuild_user()
            self._save_user()

    def move_tags(self, old, new):
        """Re-key user tags when a file or folder moves/renames."""
        with self.lock:
            changed = False
            for p in list(self.user["files"]):
                if p == old or p.startswith(old + os.sep):
                    self.user["files"][new + p[len(old):]] = self.user["files"].pop(p)
                    changed = True
            if changed:
                self._rebuild_user()
                self._save_user()

    def forget(self, path):
        with self.lock:
            for p in [p for p in self.user["files"] if p == path or p.startswith(path + os.sep)]:
                del self.user["files"][p]
            self._rebuild_user()
            self._save_user()


STORE = None


# ------------------------------------------------------------------ file operations

def unique_path(dirpath, name):
    cand = os.path.join(dirpath, name)
    if not os.path.lexists(cand):
        return cand
    stem, ext = os.path.splitext(name)
    for m in MULTI_EXT:
        if name.lower().endswith("." + m):
            stem, ext = name[:-(len(m) + 1)], name[-(len(m) + 1):]
    n = 2
    while True:
        cand = os.path.join(dirpath, "%s (%d)%s" % (stem, n, ext))
        if not os.path.lexists(cand):
            return cand
        n += 1


def archive_stem(name):
    low = name.lower()
    for m in MULTI_EXT:
        if low.endswith("." + m):
            return name[:-(len(m) + 1)]
    return os.path.splitext(name)[0] or name


def list_archive(path, limit=300):
    r = subprocess.run(["7z", "l", "-slt", "-ba", "-sccUTF-8", path], capture_output=True, timeout=30,
                       stdin=subprocess.DEVNULL)
    out, cur = [], {}
    for line in r.stdout.decode("utf-8", "replace").splitlines() + [""]:
        if not line.strip():
            if "Path" in cur:
                out.append({"name": cur["Path"], "size": int(cur.get("Size") or 0),
                            "dir": cur.get("Folder") == "+" or cur.get("Attributes", "").startswith("D")})
            cur = {}
        elif " = " in line:
            k, _, v = line.partition(" = ")
            cur[k.strip()] = v
    blob = r.stdout + r.stderr
    encrypted = bool(re.search(rb"[Ee]ncrypted = \+|password", blob)) or (not out and r.returncode != 0 and b"ncrypt" in blob)
    return {"entries": out[:limit], "count": len(out), "encrypted": encrypted,
            "error": "" if out else (r.stderr.decode("utf-8", "replace").strip()[-200:] or "empty archive")}


def run_extract(job, path, mode, password):
    tmp = None
    try:
        parent = os.path.dirname(path)
        tmp = tempfile.mkdtemp(prefix=".tagfiles-x-", dir=parent)
        cmd = ["7z", "x", "-y", "-bsp1", "-bso0", "-bse0", "-aoa", "-sccUTF-8", "-o" + tmp]
        if password:
            cmd.append("-p" + password)
        proc = subprocess.Popen(cmd + [path], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        buf = b""
        while True:
            chunk = proc.stdout.read1(256)
            if not chunk:
                break
            buf = (buf + chunk)[-4000:]
            m = re.findall(rb"(\d+)%", buf)
            if m:
                job["pct"] = int(m[-1])
        rc = proc.wait()
        if rc != 0:
            if re.search(rb"password|ncrypted|Wrong", buf, re.I) or (rc == 2 and not password and not os.listdir(tmp)):
                job["needs_password"] = True
                raise RuntimeError("Wrong password" if password else "This archive is password protected")
            raise RuntimeError("Extraction failed (7z exit %d)" % rc)
        top = sorted(os.listdir(tmp))
        if not top:
            raise RuntimeError("The archive is empty")
        stem = archive_stem(os.path.basename(path))
        made = []
        if mode == "folder" or (mode == "auto" and len(top) != 1):
            dest = unique_path(parent, stem)
            os.rename(tmp, dest)
            tmp = None
            made.append(dest)
        else:
            for name in top:
                dest = unique_path(parent, name)
                os.rename(os.path.join(tmp, name), dest)
                made.append(dest)
        job["made"] = made
        STORE.rescan_subtree(parent)
        job["state"] = "done"
    except Exception as e:  # noqa: BLE001 - surfaced to the UI
        job["state"] = "error"
        job["error"] = str(e) or e.__class__.__name__
    finally:
        if tmp and os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
    if job["state"] == "done":
        job["pct"] = 100


def pdf_page_count(path):
    """Pages in a PDF, or 0 if pdfinfo cannot tell us."""
    if not shutil.which("pdfinfo"):
        return 0
    try:
        out = subprocess.run(["pdfinfo", path], capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return 0
    m = re.search(r"^Pages:\s+(\d+)", out, re.M)
    return int(m.group(1)) if m else 0


def run_pdf2img(job, path, mode):
    """Render a PDF to PNGs: mode "pages" = one file per page, "first" = page 1
    only, "single" = every page stacked into one tall image. Outputs land next
    to the PDF; the job reports the paths so the UI can flash them."""
    parent = os.path.dirname(path)
    stem = os.path.splitext(os.path.basename(path))[0] or "page"
    tmp = tempfile.mkdtemp(prefix=".tagfiles-i-", dir=parent)
    try:
        if not shutil.which("pdftoppm"):
            raise RuntimeError("pdftoppm is not available")
        total = 1 if mode == "first" else (pdf_page_count(path) or 1)
        made = []
        for i in range(1, total + 1):
            out = os.path.join(tmp, "p-%04d" % i)
            try:
                subprocess.run(["pdftoppm", "-png", "-r", "150", "-f", str(i), "-l", str(i),
                                "-singlefile", path, out], check=True, capture_output=True, timeout=180)
            except subprocess.CalledProcessError:
                # Encrypted and damaged files both land here; pdftoppm's own
                # message ("Incorrect password") is not worth showing raw.
                raise RuntimeError("could not read this PDF — it may be encrypted or damaged")
            page = out + ".png"
            if not os.path.exists(page):
                raise RuntimeError("page %d could not be rendered" % i)
            job["pct"] = int(90 * i / total)
            if mode == "single":
                made.append(page)
            else:
                name = stem + ".png" if mode == "first" else "%s-%d.png" % (stem, i)
                dest = unique_path(parent, name)
                os.rename(page, dest)
                made.append(dest)
        if mode == "single":
            dest = unique_path(parent, stem + ".png")
            subprocess.run(["magick"] + made + ["-append", dest], check=True, capture_output=True, timeout=600)
            made = [dest]
        job["made"] = made
        job["pct"] = 100
        STORE.rescan_subtree(parent)
        job["state"] = "done"
    except Exception as e:
        job["state"] = "error"
        job["error"] = str(e)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def trash(path):
    if shutil.which("gio"):
        r = subprocess.run(["gio", "trash", "--", path], capture_output=True)
        if r.returncode == 0:
            return
    tdir = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share"), "Trash")
    os.makedirs(os.path.join(tdir, "files"), exist_ok=True)
    os.makedirs(os.path.join(tdir, "info"), exist_ok=True)
    dest = unique_path(os.path.join(tdir, "files"), os.path.basename(path))
    with open(os.path.join(tdir, "info", os.path.basename(dest) + ".trashinfo"), "w") as f:
        f.write("[Trash Info]\nPath=%s\nDeletionDate=%s\n" % (path, time.strftime("%Y-%m-%dT%H:%M:%S")))
    shutil.move(path, dest)


# ------------------------------------------------------------------ thumbnails

THUMB_SEM = threading.Semaphore(3)


def make_thumb(path, size):
    st = os.stat(path)
    key = hashlib.sha1(("%s|%s|%s|%d" % (path, st.st_mtime, st.st_size, size)).encode()).hexdigest()
    cdir = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.join(HOME, ".cache"), "tagfiles", "thumbs")
    os.makedirs(cdir, exist_ok=True)
    out = os.path.join(cdir, key + ".jpg")
    if os.path.exists(out):
        return out if os.path.getsize(out) else None
    tag = EXT_TAG.get(ext_of(os.path.basename(path)), "")
    sz = "%dx%d" % (size, size)
    with THUMB_SEM:
        try:
            if tag.startswith("Images") and shutil.which("magick"):
                subprocess.run(["magick", path + "[0]", "-auto-orient", "-thumbnail", sz + ">", "-background", "white",
                                "-flatten", "-quality", "82", "jpg:" + out], capture_output=True, timeout=20)
            elif tag == "Video" and shutil.which("ffmpeg"):
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "2", "-i", path, "-frames:v", "1",
                                "-vf", "scale=%d:-2" % size, out], capture_output=True, timeout=20)
            elif tag == "Documents/PDF" and shutil.which("pdftoppm"):
                subprocess.run(["pdftoppm", "-jpeg", "-r", "60" if size < 600 else "110", "-f", "1", "-l", "1",
                                "-singlefile", path, out[:-4]], capture_output=True, timeout=20)
        except (subprocess.SubprocessError, OSError):
            pass
    if not os.path.exists(out) or not os.path.getsize(out):
        if os.path.exists(out):
            os.unlink(out)
        open(out, "wb").close()   # negative cache so broken files are tried once
        return None
    return out


# ------------------------------------------------------------------ http

class Handler(BaseHTTPRequestHandler):
    server_version = "tagfiles"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # --- plumbing
    def _host_ok(self):
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in ("127.0.0.1:%d" % port, "localhost:%d" % port)

    def _auth(self):
        if not self._host_ok():
            return False
        port = self.server.server_address[1]
        origin = self.headers.get("Origin")
        if origin and origin not in ("http://127.0.0.1:%d" % port, "http://localhost:%d" % port):
            return False
        cookies = [c.strip() for c in self.headers.get("Cookie", "").split(";")]
        return ("tf=" + self.server.token) in cookies

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype, cache=False):
        try:
            size = os.path.getsize(path)
            f = open(path, "rb")
        except OSError:
            return self._send(404, {"error": "not found"})
        with f:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "private, max-age=3600" if cache else "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            shutil.copyfileobj(f, self.wfile)

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path == "/":
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            if qs.get("t", [""])[0] == self.server.token:
                return self._send(302, b"", extra={
                    "Location": "/", "Set-Cookie": "tf=%s; Path=/; HttpOnly; SameSite=Strict" % self.server.token})
            if not self._auth():
                return self._send(403, "Open tagfiles from its launcher.", "text/plain")
            return self._file(os.path.join(WEB_DIR, "index.html"), "text/html; charset=utf-8")
        if not self._auth() or not u.path.startswith("/api/"):
            return self._send(403, {"error": "forbidden"})
        fn = getattr(self, "get_" + u.path[5:].replace("/", "_"), None)
        if not fn:
            return self._send(404, {"error": "not found"})
        try:
            fn(qs)
        except ApiError as e:
            self._send(e.code, {"error": e.msg})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": "%s: %s" % (e.__class__.__name__, e)})

    def do_POST(self):
        if not self._auth():
            return self._send(403, {"error": "forbidden"})
        u = urlparse(self.path)
        fn = getattr(self, "post_" + u.path[5:].replace("/", "_"), None) if u.path.startswith("/api/") else None
        if not fn:
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n < 8_000_000 else {}
            self._send(200, fn(body) or {"ok": True})
        except ApiError as e:
            self._send(e.code, {"error": e.msg})
        except OSError as e:
            self._send(400, {"error": e.strerror or str(e)})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": "%s: %s" % (e.__class__.__name__, e)})

    def _path(self, raw, root_ok=False):
        real = STORE.allowed(raw or "", allow_root=root_ok)
        if not real or not os.path.lexists(real):
            raise ApiError(403, "that location is not available")
        return real

    # --- GET
    def get_ping(self, _):
        self.server.last_ping = time.time()
        self._send(200, {"ok": True, "pid": os.getpid()})

    def get_theme(self, qs):
        # colors.json (the palette), then guikit's design tokens: ui.json overlaid by ui.local.json,
        # which ui-studio writes live (its colour edits win over the palette)
        tdir = os.path.dirname(THEME_JSON)
        files = [THEME_JSON, os.path.join(tdir, "ui.json"), os.path.join(tdir, "ui.local.json")]

        def mt(f):
            try:
                return os.path.getmtime(f)
            except OSError:
                return 0.0
        stamp = repr(tuple(mt(f) for f in files))
        if qs.get("since", [""])[0] == stamp:
            return self._send(200, {"same": True})

        def rd(f):
            try:
                with open(f) as fh:
                    return json.load(fh)
            except (OSError, ValueError):
                return {}
        colors = rd(THEME_JSON).get("colors", {})
        ui = {}
        for f in files[1:]:
            ui.update({k: v for k, v in rd(f).items() if isinstance(v, (int, float)) and not isinstance(v, bool)})
        merged = dict(DEFAULT_THEME)
        merged.update({k: v for k, v in colors.items() if isinstance(v, str) and re.fullmatch(r"[0-9a-fA-F]{6}", v)})
        # ui-studio's palette roles -> this app's
        role = {"bg": "base", "panel": "mantle", "fg": "text", "sub": "textDim", "dim": "overlay", "accent": "accent",
                "error": "danger", "ok": "success", "warn": "warn", "border": "border", "selection": "surface"}
        for k, v in (rd(files[2]).get("colors") or {}).items():
            if k in role and isinstance(v, str) and re.fullmatch(r"#?[0-9a-fA-F]{6}", v):
                merged[role[k]] = v.lstrip("#")
        self._send(200, {"mtime": stamp, "colors": merged, "ui": ui})

    def get_thumb(self, qs):
        path = self._path(qs.get("path", [""])[0])
        out = make_thumb(path, 900 if qs.get("big") else 320) if os.path.isfile(path) else None
        if not out:
            return self._send(404, {"error": "no thumbnail"})
        self._file(out, "image/jpeg", cache=True)

    def get_text(self, qs):
        path = self._path(qs.get("path", [""])[0])
        with open(path, "rb") as f:
            data = f.read(6000)
        if b"\0" in data:
            return self._send(415, {"error": "binary"})
        self._send(200, data.decode("utf-8", "replace"), "text/plain; charset=utf-8")

    def get_archive(self, qs):
        self._send(200, list_archive(self._path(qs.get("path", [""])[0])))

    def get_job(self, qs):
        job = STORE.jobs.get(qs.get("id", [""])[0])
        if not job:
            return self._send(404, {"error": "unknown job"})
        self._send(200, job)

    # --- POST
    def post_query(self, body):
        return STORE.query(body)

    def post_rescan(self, body):
        if not STORE.scanning:
            threading.Thread(target=STORE.scan_all, daemon=True).start()

    def post_tag(self, body):
        paths = [self._path(p) for p in body.get("paths", [])]
        STORE.set_tags(paths, body.get("add", []), body.get("remove", []))

    def post_tag_create(self, body):
        return {"name": STORE.create_tag(body.get("name", ""))}

    def post_tag_rename(self, body):
        if not STORE.rename_tag(body.get("from", ""), body.get("to", "")):
            raise ApiError(400, "invalid tag name")

    def post_tag_delete(self, body):
        STORE.delete_tag(body.get("name", ""))

    def _launch(self, target):
        subprocess.Popen(["xdg-open", target], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)

    def post_open(self, body):
        self._launch(self._path(body.get("path"), root_ok=True))

    def post_reveal(self, body):
        path = self._path(body.get("path"), root_ok=True)
        self._launch(path if os.path.isdir(path) else os.path.dirname(path))

    def post_extract(self, body):
        path = self._path(body.get("path"))
        if not os.path.isfile(path):
            raise ApiError(400, "not a file")
        mode = body.get("mode") if body.get("mode") in ("auto", "folder", "here") else "auto"
        job = {"id": secrets.token_hex(6), "state": "running", "pct": 0, "name": os.path.basename(path),
               "made": [], "error": "", "needs_password": False}
        STORE.jobs[job["id"]] = job
        threading.Thread(target=run_extract, args=(job, path, mode, str(body.get("password") or "")),
                         daemon=True).start()
        return {"id": job["id"]}

    def post_pdf2img(self, body):
        path = self._path(body.get("path"))
        if not os.path.isfile(path):
            raise ApiError(400, "not a file")
        if not path.lower().endswith(".pdf"):
            raise ApiError(400, "not a PDF")
        mode = body.get("mode") if body.get("mode") in ("pages", "first", "single") else "pages"
        job = {"id": secrets.token_hex(6), "state": "running", "pct": 0, "name": os.path.basename(path),
               "made": [], "error": "", "needs_password": False}
        STORE.jobs[job["id"]] = job
        threading.Thread(target=run_pdf2img, args=(job, path, mode), daemon=True).start()
        return {"id": job["id"]}

    def post_trash(self, body):
        parents = set()
        for raw in body.get("paths", []):
            p = self._path(raw)
            if p in STORE.roots:
                raise ApiError(400, "cannot trash a root folder")
            trash(p)
            STORE.forget(p)
            parents.add(os.path.dirname(p))
        for d in parents:
            STORE.rescan_subtree(d)

    def post_rename(self, body):
        p = self._path(body.get("path"))
        name = os.path.basename(str(body.get("name", "")).strip())
        if not name or name.startswith("."):
            raise ApiError(400, "invalid name")
        dest = os.path.join(os.path.dirname(p), name)
        if os.path.lexists(dest):
            raise ApiError(409, "something with that name already exists")
        os.rename(p, dest)
        STORE.move_tags(p, dest)
        STORE.rescan_subtree(os.path.dirname(p))
        return {"path": dest}

    def post_move(self, body):
        dest_dir = self._path(body.get("dest"), root_ok=True)
        if not os.path.isdir(dest_dir):
            raise ApiError(400, "destination is not a folder")
        parents, moved = {dest_dir}, []
        for raw in body.get("paths", []):
            p = self._path(raw)
            if p in STORE.roots or dest_dir == p or dest_dir.startswith(p + os.sep) or os.path.dirname(p) == dest_dir:
                continue
            dest = unique_path(dest_dir, os.path.basename(p))
            shutil.move(p, dest)
            STORE.move_tags(p, dest)
            parents.add(os.path.dirname(p))
            moved.append(dest)
        for d in parents:
            STORE.rescan_subtree(d)
        return {"moved": moved}

    def post_newfile(self, body):
        parent = self._path(body.get("parent"), root_ok=True)
        if not os.path.isdir(parent):
            raise ApiError(400, "destination is not a folder")
        name = os.path.basename(str(body.get("name", "")).strip())
        if not name or name.startswith("."):
            raise ApiError(400, "invalid name")
        dest = os.path.join(parent, name)
        try:
            os.close(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        except FileExistsError:
            raise ApiError(409, "something with that name already exists")
        STORE.rescan_subtree(parent)
        if body.get("tags"):
            STORE.set_tags([dest], body["tags"], [])
        return {"path": dest}

    def post_mkdir(self, body):
        parent = self._path(body.get("parent"), root_ok=True)
        name = os.path.basename(str(body.get("name", "")).strip())
        if not name or name.startswith("."):
            raise ApiError(400, "invalid name")
        dest = os.path.join(parent, name)
        if os.path.lexists(dest):
            raise ApiError(409, "something with that name already exists")
        os.mkdir(dest)
        STORE.rescan_subtree(parent)
        return {"path": dest}


# ------------------------------------------------------------------ server / launcher

def serve():
    global STORE
    STORE = Store()
    srv = None
    for port in (PREFERRED_PORT, 0):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        sys.exit("tagfiles: no free port")
    srv.daemon_threads = True
    srv.token = secrets.token_urlsafe(24)
    srv.last_ping = time.time()
    info = {"port": srv.server_address[1], "token": srv.token, "pid": os.getpid()}
    tmp = RUNTIME + ".%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(info, f)
    os.replace(tmp, RUNTIME)
    threading.Thread(target=STORE.scan_all, daemon=True).start()

    def reaper():
        # The window pings every few seconds; once it has been silent for a
        # while (closed), the server quits so nothing lingers in the background.
        while True:
            time.sleep(5)
            if time.time() - srv.last_ping > 25:
                try:
                    os.unlink(RUNTIME)
                except OSError:
                    pass
                os._exit(0)
    threading.Thread(target=reaper, daemon=True).start()
    srv.serve_forever()


def running_server():
    try:
        import urllib.request
        with open(RUNTIME) as f:
            info = json.load(f)
        req = urllib.request.Request("http://127.0.0.1:%d/api/ping" % info["port"],
                                     headers={"Cookie": "tf=" + info["token"]})
        with urllib.request.urlopen(req, timeout=2) as r:
            if r.status == 200:
                return info
    except Exception:  # noqa: BLE001
        pass
    return None


BROWSERS = ("brave", "chromium", "google-chrome-stable", "google-chrome", "vivaldi", "microsoft-edge")


def qt_window(url):
    """Own native window (Qt WebEngine): its own process and app id, no browser needed."""
    from PySide6.QtCore import QUrl, Qt
    from PySide6.QtGui import QColor, QIcon
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication

    origin = urlparse(url)

    class Page(QWebEnginePage):
        def acceptNavigationRequest(self, u, kind, main):   # never leave the app
            return u.host() == origin.hostname and u.port() == origin.port

    app = QApplication(["tagfiles"])
    app.setApplicationName("tagfiles")
    app.setDesktopFileName("tagfiles")
    icon = os.path.join(WEB_DIR, "tagfiles.svg")
    if os.path.exists(icon):
        app.setWindowIcon(QIcon(icon))
    profile = QWebEngineProfile("tagfiles")
    profile.setPersistentStoragePath(os.path.join(STATE_DIR, "qt"))
    profile.setCachePath(os.path.join(STATE_DIR, "qt", "cache"))
    profile.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.NoPersistentCookies)
    page = Page(profile)
    page.setBackgroundColor(QColor("#1a1b26"))
    page.settings().setAttribute(QWebEngineSettings.WebAttribute.ScrollAnimatorEnabled, True)
    view = QWebEngineView()
    view.setPage(page)
    view.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
    view.setWindowTitle("Tag Files")
    page.titleChanged.connect(view.setWindowTitle)
    view.resize(1320, 840)
    view.load(QUrl(url))
    view.show()
    return app.exec()


def open_window(url):
    try:
        sys.exit(qt_window(url))
    except ImportError:
        pass
    prof = os.path.join(STATE_DIR, "window")
    for b in BROWSERS:
        exe = shutil.which(b)
        if exe:
            subprocess.Popen([exe, "--app=" + url, "--user-data-dir=" + prof, "--class=tagfiles",
                              "--no-first-run", "--no-default-browser-check", "--window-size=1320,840",
                              "--ozone-platform-hint=auto", "--disable-features=Translate,MediaRouter",
                              "--password-store=basic"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return
    subprocess.Popen(["xdg-open", url], start_new_session=True)


def main():
    if "--serve" in sys.argv:
        return serve()
    info = running_server()
    if not info:
        subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "--serve"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            time.sleep(0.1)
            info = running_server()
            if info:
                break
    if not info:
        sys.exit("tagfiles: server did not start")
    url = "http://127.0.0.1:%d/?t=%s" % (info["port"], info["token"])
    if "--url" in sys.argv:
        print(url)
        return
    open_window(url)


if __name__ == "__main__":
    main()
