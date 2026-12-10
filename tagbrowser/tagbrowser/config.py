from __future__ import annotations

import os
import re
import tomllib
import tomli_w
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# Honour XDG_CONFIG_HOME/XDG_DATA_HOME (and an explicit TAGBROWSER_CONFIG_DIR /
# TAGBROWSER_DATA_DIR) so the tool can be run with an isolated config/database
# -- e.g. for tests or a scratch index -- instead of always touching the real
# ~/.config and ~/.local/share.
_ENV_CONFIG = os.environ.get("TAGBROWSER_CONFIG_DIR")
_ENV_DATA = os.environ.get("TAGBROWSER_DATA_DIR")
CONFIG_DIR = (
    Path(_ENV_CONFIG).expanduser()
    if _ENV_CONFIG
    else Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "tagbrowser"
)
CONFIG_PATH = CONFIG_DIR / "config.toml"
DATA_DIR = (
    Path(_ENV_DATA).expanduser()
    if _ENV_DATA
    else Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "tagbrowser"
)
DB_PATH = DATA_DIR / "index.db"

DEFAULT_EXCLUDE_DIRS = {
    "node_modules", "__pycache__", "venv", ".venv", "dist", "build",
    "target", ".cache", "cache", "Cache", "caches", "Trash", ".Trash",
}

# Any directory whose name starts with "." is skipped by default (covers
# .ssh, .gnupg, .aws, .config, .git, .mozilla, etc.) unless explicitly
# re-included here.
INCLUDE_DOTDIRS: set[str] = set()

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".py", ".js", ".ts", ".tsx", ".jsx",
    ".json", ".yaml", ".yml", ".toml", ".csv", ".log", ".sh", ".bash",
    ".zsh", ".rs", ".go", ".java", ".c", ".h", ".cpp", ".hpp", ".html",
    ".css", ".rst", ".ini", ".conf", ".cfg", ".sql", ".xml", ".el",
    ".lua", ".rb", ".php", ".kt", ".swift", ".nix",
}

DEFAULT_CONFIG = """\
# tagbrowser configuration

# API key for api.typesafe.ai. Leave blank to fall back to the
# TYPESAFE_API_KEY environment variable, or use `tagbrowser set-key <key>`
# / the TUI settings screen ('s') to fill this in without editing the file.
api_key = ""

use_jev = true            # ask the decision model for tags local rules can't
                           # resolve; set false to run entirely on the rules below
model = "jev-latest"

# Which decision backend answers the questions local rules can't:
#   "jev"        -- TypeSafe's hosted Jev API (api_key above)
#   "openrouter" -- the same Jev engine via OpenRouter's Decisions API
#                   (openrouter_api_key below, model ~typesafe/jev-latest)
#   "laya"       -- Laya, a local open-weights model (no key, no network
#                   after the weights are downloaded once; CPU or NVIDIA GPU)
# `tagbrowser index`/the TUI's 'r' use this; 's' also switches it. A single
# tag can override it with `backend = "..."` on its [[tags]] entry (or the
# TUI's tag editor), e.g. local Laya for one tag and Jev for another.
backend = "jev"
openrouter_api_key = ""                # or set OPENROUTER_API_KEY in the env
openrouter_model = "~typesafe/jev-latest"
laya_worker = "laya-worker"            # command that runs the local Laya worker
laya_model = "convaiinnovations/laya"  # HF repo; subfolder picks a checkpoint
laya_subfolder = ""                    # e.g. "multilingual"; "" = English root
laya_device = ""                       # "" = auto (GPU if usable), or "cuda"/"cpu"
laya_finetuned = ""                    # local path to a tagbrowser-trained model;
                                       # when set it overrides laya_model above,
                                       # keeping the fine-tune isolated from any
                                       # other program that uses stock Laya

# Where manual corrections are turned into fine-tuning sessions, and where the
# resulting checkpoints are written (tagbrowser-specific, never the HF cache --
# so a fine-tune can't leak into or overwrite another program's Laya).
finetune_dir = "~/.local/share/tagbrowser/finetune"
models_dir = "~/.local/share/tagbrowser/models"

# Local, offline enrichment: give the decision model text to read for files it
# otherwise can't (photos, audio). Both are opt-in because OCR/transcription
# take seconds per file. Results are cached in the database, so each file is
# only ever processed once. No network, no cloud.
ocr_images = false        # read text in images with tesseract
transcribe_audio = false  # transcribe speech in audio/video with whisper.cpp
ocr_command = "tesseract"
transcribe_command = "whisper-cli"
# whisper_model is left unset here on purpose: the packaged tagbrowser points
# WHISPER_MODEL at a bundled ggml model, which load_config picks up. Set it
# explicitly only to use a different/larger model.

threshold = 0.4          # noul probability above which a tag is assigned (lower = more tags)
snippet_chars = 2000     # how much of a text file's content to read
max_file_size = 2000000  # skip reading content beyond this many bytes
concurrency = 12         # concurrent Jev API requests during indexing

# Save each file's tags into its own extended attributes (user.xdg.tags --
# the same one KDE Dolphin/Baloo use) so they travel with the file on
# same-filesystem copies, `rsync -X`, `tar --xattrs`. Does NOT survive
# FAT32/exFAT drives, zip files, or most cloud-sync/email transfers --
# those strip xattrs since it's filesystem metadata, not file content.
write_xattrs = true

[[roots]]
path = "~"

[[tags]]
name = "code"
description = "Source code files: scripts, programs, config-as-code."
extensions = [".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".sh", ".rb", ".php", ".lua", ".nix"]

[[tags]]
name = "docs"
description = "Written documents, notes, articles, or reports meant to be read."
extensions = [".md", ".txt", ".pdf", ".docx", ".rst"]

[[tags]]
name = "finance"
description = "Receipts, invoices, bank statements, budgets, tax documents."
keywords = ["invoice", "receipt", "statement", "tax", "budget"]

[[tags]]
name = "media"
description = "Photos, videos, music, or other creative/media assets."
mime_prefixes = ["image/", "video/", "audio/"]

[[tags]]
name = "archive"
description = "Old, stale, or rarely-needed files kept only for reference."
keywords = ["backup", "old", "archive"]
extensions = [".zip", ".tar", ".gz", ".7z", ".bak"]

[[tags]]
name = "screenshots"
description = "Screen captures."
filename_patterns = ["screenshot", "screen shot", "screen recording"]
path_prefixes = ["Screenshots"]

[[tags]]
name = "downloads"
description = "Anything sitting in a Downloads folder."
path_prefixes = ["Downloads"]

[[tags]]
name = "large-files"
description = "Files over 100MB."
min_size_bytes = 100_000_000

[[tags]]
name = "empty"
description = "Zero-byte files."
max_size_bytes = 0

[[tags]]
name = "recent"
description = "Modified in the last 7 days."
max_age_days = 7

[[tags]]
name = "stale"
description = "Not touched in over 2 years."
min_age_days = 730

[[tags]]
name = "executable"
description = "Files with the executable permission bit set."
executable = true
"""


@dataclass
class Tag:
    name: str
    description: str
    extensions: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    mime_prefixes: list[str] = field(default_factory=list)
    path_prefixes: list[str] = field(default_factory=list)
    filename_patterns: list[str] = field(default_factory=list)
    min_size_bytes: int | None = None
    max_size_bytes: int | None = None
    min_age_days: float | None = None
    max_age_days: float | None = None
    executable: bool | None = None
    requires: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    ai_fallback: bool = False
    # Which decision backend asks this tag's questions when a local rule can't
    # resolve it. "" = use the global `backend` setting. This lets one tag use
    # the local Laya model (private, no cost) while another uses Jev, in the
    # same index run.
    backend: str = ""
    # Kept out of the main tag list and shown in a separate section -- for
    # utility tags (archive, empty, large-files, ...) that would otherwise
    # clutter the list. Still fully functional; only its placement changes.
    hidden: bool = False

    @property
    def has_local_rules(self) -> bool:
        return self.kind != "ai"

    @property
    def definition_sig(self) -> str:
        """A short hash of everything that affects this tag's evaluation.

        Stored per (file, tag) when the model rejects a pair, so a later index
        can tell whether the definition changed and that rejection deserves a
        re-scan. Includes the description (the model's prompt) and all rule
        fields -- changing any of them is a genuine reason to re-ask."""
        import hashlib
        import json

        payload = json.dumps(
            {
                "description": self.description,
                "extensions": sorted(self.extensions),
                "keywords": sorted(self.keywords),
                "mime_prefixes": sorted(self.mime_prefixes),
                "path_prefixes": sorted(self.path_prefixes),
                "filename_patterns": sorted(self.filename_patterns),
                "min_size_bytes": self.min_size_bytes,
                "max_size_bytes": self.max_size_bytes,
                "min_age_days": self.min_age_days,
                "max_age_days": self.max_age_days,
                "executable": self.executable,
                "requires": sorted(self.requires),
                "excludes": sorted(self.excludes),
                "backend": self.backend,
                "ai_fallback": self.ai_fallback,
            },
            sort_keys=True,
        )
        return hashlib.sha1(payload.encode()).hexdigest()[:12]

    @property
    def kind(self) -> str:
        """Which single mechanism this tag matches on -- computed from
        whichever fields are actually populated, rather than stored
        separately, so it can never drift out of sync with the rules
        themselves. "mixed" means it combines more than one mechanism
        (only possible by hand-editing the config; the guided TUI creation
        flow always sets exactly one)."""
        present = []
        if self.path_prefixes:
            present.append("folder")
        if self.extensions or self.mime_prefixes:
            present.append("format")
        if self.filename_patterns:
            present.append("name")
        if self.keywords:
            present.append("content")
        if self.min_size_bytes is not None or self.max_size_bytes is not None:
            present.append("size")
        if self.min_age_days is not None or self.max_age_days is not None:
            present.append("date")
        if self.executable is not None:
            present.append("executable")
        if not present:
            return "ai"
        if len(present) == 1:
            return present[0]
        return "mixed"


# Tag "kinds" the guided TUI creation flow offers -- each sets exactly one
# of Tag's local-rule field groups. (name, label, help, needs a value input)
# Every kind except "ai" can also set ai_fallback=True: the rule still
# decides immediately for whatever it matches, but a file it does NOT
# match still gets a second opinion from Jev (using the description)
# instead of being written off as a definite non-match. This is how a
# rule-based tag and an AI-decided tag combine, rather than being mutually
# exclusive kinds.
TAG_KINDS: list[tuple[str, str, str]] = [
    ("ai", "AI (Jev)", "Jev decides purely from the description below."),
    ("folder", "Folder", "Matches files under a folder name, e.g. Downloads."),
    ("format", "File format", "Matches by extension, comma-separated, e.g. .py, .js"),
    ("name", "Filename", "Matches when the FILENAME contains this text."),
    ("content", "Content", "Matches when the file's CONTENT contains this text."),
    ("size", "Size", "Bytes, e.g. 100MB. Leave a side blank for no bound."),
    ("date", "Date", "Days ago, or an absolute date like 2025-01-01. Leave a side blank for no bound."),
    ("executable", "Executable", "Has the exec permission bit and looks runnable (shebang/ELF)."),
]

KIND_LABELS: dict[str, str] = {k: label for k, label, _ in TAG_KINDS}
KIND_LABELS["mixed"] = "Mixed"


_SIZE_UNITS = {"": 1, "b": 1, "kb": 1000, "mb": 1000**2, "gb": 1000**3, "tb": 1000**4}


def parse_size(text: str) -> int:
    """"100MB" / "1.5GB" / "0" / "512" -> bytes."""
    s = text.strip().lower().replace(" ", "")
    m = re.match(r"^([0-9.]+)([a-z]*)$", s)
    if not m or m.group(2) not in _SIZE_UNITS:
        raise ValueError(f"can't parse size {text!r} (try e.g. 100MB, 512, 1.5GB)")
    return int(float(m.group(1)) * _SIZE_UNITS[m.group(2)])


def compute_tag_layers(tags: list[Tag]) -> tuple[list[list[Tag]], list[Tag]]:
    """Group tags into evaluation layers so a tag gated by `requires`/
    `excludes` is only ever checked (local rule or Jev question) after
    every tag it depends on has already been resolved for that file --
    and is skipped outright (scored 0) without spending a rule check or a
    Jev question if its condition already fails. Layer 0 is every tag
    with no requires/excludes; layer N is every remaining tag whose
    requires/excludes only reference tags in layers < N.

    Returns (layers, cyclic) -- `cyclic` holds any tags whose dependencies
    form a cycle (e.g. A requires B, B requires A) and can therefore never
    be placed in a layer; those are left permanently unscored (0) by the
    indexer rather than looping forever, and the caller should warn once.
    A requires/excludes name that isn't an actual tag is simply ignored
    for layering (see Tag.kind docstring for the same "unknown name" idea
    applied to matching instead of layering): a tag can never satisfy a
    requires on a name that doesn't exist, and an excludes on one can
    never trigger.
    """
    by_name = {t.name: t for t in tags}
    deps = {
        t.name: {d for d in (set(t.requires) | set(t.excludes)) if d in by_name}
        for t in tags
    }

    layers: list[list[Tag]] = []
    placed: set[str] = set()
    remaining = set(by_name)
    while remaining:
        ready = {n for n in remaining if deps[n] <= placed}
        if not ready:
            break
        layers.append([by_name[n] for n in sorted(ready)])
        placed |= ready
        remaining -= ready
    cyclic = [by_name[n] for n in sorted(remaining)]
    return layers, cyclic


def parse_age_days(text: str) -> float:
    """A plain number of days, or an absolute "YYYY-MM-DD" date converted
    to days-ago as of now (the conversion happens once, at creation time --
    the stored value is then a fixed day-count like any other age tag)."""
    s = text.strip()
    try:
        return float(s)
    except ValueError:
        pass
    dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 86400


@dataclass
class Config:
    api_key: str = ""
    use_jev: bool = True
    model: str = "jev-latest"
    backend: str = "jev"
    openrouter_api_key: str = ""
    openrouter_model: str = "~typesafe/jev-latest"
    laya_worker: str = "laya-worker"
    laya_model: str = "convaiinnovations/laya"
    laya_subfolder: str = ""
    laya_device: str = ""
    laya_finetuned: str = ""
    finetune_dir: str = "~/.local/share/tagbrowser/finetune"
    models_dir: str = "~/.local/share/tagbrowser/models"
    ocr_images: bool = False
    transcribe_audio: bool = False
    ocr_command: str = "tesseract"
    transcribe_command: str = "whisper-cli"
    whisper_model: str = ""
    threshold: float = 0.4
    snippet_chars: int = 2000
    max_file_size: int = 2_000_000
    concurrency: int = 12
    write_xattrs: bool = True
    roots: list[str] = field(default_factory=lambda: ["~"])
    tags: list[Tag] = field(default_factory=list)

    @property
    def root_paths(self) -> list[Path]:
        return [Path(r).expanduser() for r in self.roots]


def ensure_config() -> Path:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(DEFAULT_CONFIG)
        CONFIG_PATH.chmod(0o600)
    return CONFIG_PATH


def load_config() -> Config:
    ensure_config()
    with CONFIG_PATH.open("rb") as f:
        raw = tomllib.load(f)
    roots = [r["path"] for r in raw.get("roots", [{"path": "~"}])]
    tags = [
        Tag(
            t["name"],
            t.get("description", ""),
            extensions=[e.lower() for e in t.get("extensions", [])],
            keywords=[k.lower() for k in t.get("keywords", [])],
            mime_prefixes=[m.lower() for m in t.get("mime_prefixes", [])],
            path_prefixes=[p.lower() for p in t.get("path_prefixes", [])],
            filename_patterns=list(t.get("filename_patterns", [])),
            min_size_bytes=t.get("min_size_bytes"),
            max_size_bytes=t.get("max_size_bytes"),
            min_age_days=t.get("min_age_days"),
            max_age_days=t.get("max_age_days"),
            executable=t.get("executable"),
            requires=list(t.get("requires", [])),
            excludes=list(t.get("excludes", [])),
            ai_fallback=bool(t.get("ai_fallback", False)),
            backend=t.get("backend", ""),
            hidden=bool(t.get("hidden", False)),
        )
        for t in raw.get("tags", [])
    ]
    return Config(
        api_key=raw.get("api_key", ""),
        use_jev=bool(raw.get("use_jev", True)),
        model=raw.get("model", "jev-latest"),
        backend=raw.get("backend", "jev"),
        openrouter_api_key=raw.get("openrouter_api_key", ""),
        openrouter_model=raw.get("openrouter_model", "~typesafe/jev-latest"),
        laya_worker=raw.get("laya_worker", "laya-worker"),
        laya_model=raw.get("laya_model", "convaiinnovations/laya"),
        laya_subfolder=raw.get("laya_subfolder", ""),
        laya_device=raw.get("laya_device", ""),
        laya_finetuned=raw.get("laya_finetuned", ""),
        finetune_dir=raw.get("finetune_dir", "~/.local/share/tagbrowser/finetune"),
        models_dir=raw.get("models_dir", "~/.local/share/tagbrowser/models"),
        ocr_images=bool(raw.get("ocr_images", False)),
        transcribe_audio=bool(raw.get("transcribe_audio", False)),
        ocr_command=raw.get("ocr_command", "tesseract"),
        transcribe_command=raw.get("transcribe_command", "whisper-cli"),
        whisper_model=raw.get("whisper_model") or os.environ.get("WHISPER_MODEL") or "",
        threshold=float(raw.get("threshold", 0.4)),
        snippet_chars=int(raw.get("snippet_chars", 2000)),
        max_file_size=int(raw.get("max_file_size", 2_000_000)),
        concurrency=int(raw.get("concurrency", 12)),
        write_xattrs=bool(raw.get("write_xattrs", True)),
        roots=roots,
        tags=tags,
    )


def _tag_to_raw(t: Tag) -> dict:
    raw: dict = {"name": t.name, "description": t.description}
    if t.extensions:
        raw["extensions"] = t.extensions
    if t.keywords:
        raw["keywords"] = t.keywords
    if t.mime_prefixes:
        raw["mime_prefixes"] = t.mime_prefixes
    if t.path_prefixes:
        raw["path_prefixes"] = t.path_prefixes
    if t.filename_patterns:
        raw["filename_patterns"] = t.filename_patterns
    if t.min_size_bytes is not None:
        raw["min_size_bytes"] = t.min_size_bytes
    if t.max_size_bytes is not None:
        raw["max_size_bytes"] = t.max_size_bytes
    if t.min_age_days is not None:
        raw["min_age_days"] = t.min_age_days
    if t.max_age_days is not None:
        raw["max_age_days"] = t.max_age_days
    if t.executable is not None:
        raw["executable"] = t.executable
    if t.requires:
        raw["requires"] = t.requires
    if t.excludes:
        raw["excludes"] = t.excludes
    if t.ai_fallback:
        raw["ai_fallback"] = t.ai_fallback
    if t.backend:
        raw["backend"] = t.backend
    if t.hidden:
        raw["hidden"] = t.hidden
    return raw


def save_config(config: Config) -> None:
    ensure_config()
    raw = {
        "api_key": config.api_key,
        "use_jev": config.use_jev,
        "model": config.model,
        "backend": config.backend,
        "openrouter_api_key": config.openrouter_api_key,
        "openrouter_model": config.openrouter_model,
        "laya_worker": config.laya_worker,
        "laya_model": config.laya_model,
        "laya_subfolder": config.laya_subfolder,
        "laya_device": config.laya_device,
        "laya_finetuned": config.laya_finetuned,
        "finetune_dir": config.finetune_dir,
        "models_dir": config.models_dir,
        "ocr_images": config.ocr_images,
        "transcribe_audio": config.transcribe_audio,
        "ocr_command": config.ocr_command,
        "transcribe_command": config.transcribe_command,
        "whisper_model": config.whisper_model,
        "threshold": config.threshold,
        "snippet_chars": config.snippet_chars,
        "max_file_size": config.max_file_size,
        "concurrency": config.concurrency,
        "write_xattrs": config.write_xattrs,
        "roots": [{"path": r} for r in config.roots],
        "tags": [_tag_to_raw(t) for t in config.tags],
    }
    with CONFIG_PATH.open("wb") as f:
        tomli_w.dump(raw, f)
    CONFIG_PATH.chmod(0o600)
