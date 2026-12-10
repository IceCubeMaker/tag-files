"""Preview helpers for the TUI: classify a file and extract something to show.

Kept UI-agnostic (no Textual imports) so it can be tested on its own. Images
and video frames are handed back as a path for a textual-image widget to
render; everything else becomes text.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path

from .config import TEXT_EXTENSIONS

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".ico", ".avif"}
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv", ".wmv", ".mpg", ".mpeg"}
AUDIO_EXTS = {".mp3", ".flac", ".ogg", ".opus", ".m4a", ".wav", ".aac", ".wma"}
ARCHIVE_EXTS = {".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".7z", ".rar"}
PDF_EXTS = {".pdf"}
# Office / word-processor documents whose text lives inside a binary container
# (Word .docx, OpenDocument, rich text, slides, e-books). Google Docs exports
# land as .docx or .pdf, so both are covered. Text is extracted with pandoc.
DOC_EXTS = {".docx", ".doc", ".odt", ".rtf", ".pptx", ".odp", ".epub", ".xlsx"}

_THUMB_DIR = Path(tempfile.gettempdir()) / "tagbrowser-thumbs"
# Cap extracted document text so a huge manual doesn't bloat the DB / prompt.
MAX_DOC_CHARS = 20_000


def classify(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in PDF_EXTS:
        return "pdf"
    if ext in DOC_EXTS:
        return "document"
    if ext in ARCHIVE_EXTS:
        return "archive"
    if ext in TEXT_EXTENSIONS:
        return "text"
    return "binary"


def image_size(path: Path) -> tuple[int, int] | None:
    """(width, height) if Pillow can actually read it, else None."""
    try:
        from PIL import Image as PILImage

        with PILImage.open(path) as im:
            return im.size
    except Exception:
        return None


def _run(cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess | None:
    if shutil.which(cmd[0]) is None:
        return None
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def video_thumbnail(path: Path) -> Path | None:
    """Extract one frame to a cached PNG (needs ffmpeg). None if unavailable."""
    if shutil.which("ffmpeg") is None:
        return None
    try:
        key = hashlib.sha1(f"{path}:{path.stat().st_mtime}".encode()).hexdigest()[:16]
    except OSError:
        return None
    out = _THUMB_DIR / f"{key}.png"
    if out.exists():
        return out
    _THUMB_DIR.mkdir(parents=True, exist_ok=True)
    # Try a frame ~1s in (nicer than a title card / black first frame), then
    # fall back to the very first frame for very short clips.
    for ss in ("1", "0"):
        _run(
            ["ffmpeg", "-y", "-ss", ss, "-i", str(path), "-frames:v", "1",
             "-vf", "scale='min(640,iw)':-1", str(out)]
        )
        if out.exists():
            return out
    return None


def media_info(path: Path) -> str:
    """Duration/bitrate/codec summary via ffprobe, or a size-only fallback."""
    try:
        size_mb = path.stat().st_size / 1e6
    except OSError:
        size_mb = 0.0
    res = _run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration,bit_rate:stream=codec_name,width,height",
         "-of", "json", str(path)]
    )
    if res is None or res.returncode != 0:
        return f"{size_mb:.1f} MB (ffprobe unavailable)"
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return f"{size_mb:.1f} MB"
    fmt = data.get("format", {})
    parts = [f"{size_mb:.1f} MB"]
    if fmt.get("duration"):
        try:
            parts.append(f"{float(fmt['duration']):.1f}s")
        except ValueError:
            pass
    if fmt.get("bit_rate"):
        try:
            parts.append(f"{int(fmt['bit_rate']) // 1000} kbps")
        except ValueError:
            pass
    streams = data.get("streams", [])
    if streams:
        s = streams[0]
        if s.get("codec_name"):
            parts.append(str(s["codec_name"]))
        if s.get("width") and s.get("height"):
            parts.append(f"{s['width']}x{s['height']}")
    return "  ".join(parts)


def archive_listing(path: Path, limit: int = 40) -> str:
    names: list[str] = []
    try:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
        elif tarfile.is_tarfile(path):
            with tarfile.open(path) as t:
                names = t.getnames()
    except (OSError, tarfile.TarError, zipfile.BadZipFile):
        return "(unreadable archive)"
    if not names:
        return "(empty or unsupported archive)"
    shown = "\n".join(names[:limit])
    extra = f"\n... and {len(names) - limit} more" if len(names) > limit else ""
    return f"{len(names)} entries:\n{shown}{extra}"


def text_preview(path: Path, max_bytes: int = 8000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")[:max_bytes]
    except OSError:
        return "(unreadable file)"


def document_text(path: Path, max_chars: int = MAX_DOC_CHARS) -> str | None:
    """Extract plain text from a Word/OpenDocument/RTF/slides/e-book or PDF
    file, using pandoc (for the zip-based office formats) or pdftotext.

    Returns None if no extractor is available or the file can't be read.
    """
    ext = path.suffix.lower()
    if ext in PDF_EXTS:
        res = _run(["pdftotext", "-layout", str(path), "-"], timeout=60)
        text = res.stdout if res else None
    else:
        # pandoc infers the input format from the extension and prints plain
        # text; --wrap=none keeps lines as they are instead of reflowing.
        res = _run(["pandoc", "-t", "plain", "--wrap=none", str(path)], timeout=60)
        text = res.stdout if res else None
    if not text:
        return None
    text = text.strip()
    return text[:max_chars] if text else None


def file_metadata(path: Path, st) -> dict:
    """A compact, always-available description of a file, to give the decision
    model context it can't get from the filename or a text snippet -- especially
    for binary files (photos, videos, archives) that have no readable content.

    Cheap and offline: uses mimetypes + the stat it already has, plus (only for
    images) Pillow's header read. Does NOT shell out to ffmpeg/ffprobe here --
    this runs once per file during indexing, where that would be far too slow.

    Returns a dict with only the keys that are meaningful, e.g.
    {"kind": "image", "mime": "image/png", "size_bytes": 12345,
     "size_human": "12.1 KB", "dimensions": "1920x1080",
     "age_days": 3.2, "executable": false}
    """
    import mimetypes
    import time as _time

    meta: dict = {}
    kind = classify(path)
    meta["kind"] = kind

    guessed, _ = mimetypes.guess_type(path.name)
    if guessed:
        meta["mime"] = guessed

    try:
        size = st.st_size
        meta["size_bytes"] = size
        meta["size_human"] = _human_size(size)
    except (AttributeError, TypeError):
        pass

    if kind == "image":
        dims = image_size(path)
        if dims:
            meta["dimensions"] = f"{dims[0]}x{dims[1]}"

    try:
        age_days = (_time.time() - st.st_mtime) / 86400
        meta["age_days"] = round(age_days, 1)
        # A coarse bucket reads better to a model than a float.
        meta["modified"] = "today" if age_days < 1 else (
            f"{int(age_days)} days ago" if age_days < 60 else f"{int(age_days / 30)} months ago"
        )
    except (AttributeError, TypeError):
        pass

    try:
        meta["executable"] = bool(st.st_mode & 0o111)
    except (AttributeError, TypeError):
        pass

    return {k: v for k, v in meta.items() if v not in (None, "")}


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n / 1:.1f} {unit}" if n < 10 else f"{n:.0f} {unit}"
        n /= 1000.0
    return f"{n:.0f} TB"
