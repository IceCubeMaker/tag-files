from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import db, enrich, preview, xattr_sync
from .config import DEFAULT_EXCLUDE_DIRS, TEXT_EXTENSIONS, Config, Tag, compute_tag_layers
from .local_tagger import score_tags_locally
from .tagger import TaggerError, backend_usable, make_client, model_sig


def _is_hidden(name: str) -> bool:
    return name.startswith(".")


def _scandir_dir(directory: str):
    """One directory read: return (subdirs, [(file, stat), ...], entries_seen).

    Stats are taken here so they happen inside the parallel walk rather than
    one-by-one later -- over a network mount each stat is a round-trip, and
    doing them across the worker threads is dramatically faster. Runs in a
    thread pool, so it touches no shared state.
    """
    dirs: list[str] = []
    files: list[tuple[str, os.stat_result]] = []
    count = 0
    try:
        with os.scandir(directory) as it:
            for entry in it:
                name = entry.name
                if _is_hidden(name):
                    continue
                count += 1
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if name not in DEFAULT_EXCLUDE_DIRS:
                            dirs.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        files.append((entry.path, entry.stat(follow_symlinks=False)))
                except OSError:
                    continue
    except OSError:
        pass
    return dirs, files, count


# Reading directories over a network mount (sshfs) costs one round-trip each,
# and the naive sequential walk spends most of its time waiting on latency. A
# thread pool overlaps those waits (~10x on a real sshfs tree). Kept modest so
# a single remote server isn't hammered.
WALK_WORKERS = 16


def walk_files(roots: list[Path], on_scan=None):
    """Yield (path, stat) for every regular, non-hidden file under `roots`.

    Directories are read concurrently (see WALK_WORKERS) and each file's stat
    is taken there too, so the caller needs no second pass over the tree.
    `on_scan(count)` is called at most ~3x/second with the running entry count
    so a slow scan is visibly progressing rather than looking hung.
    """
    seen: set[str] = set()
    scanned = 0
    last_emit = 0.0
    for root in roots:
        try:
            if not root.exists():
                continue
        except OSError:
            continue
        stack = [str(root)]
        with ThreadPoolExecutor(max_workers=WALK_WORKERS) as pool:
            while stack:
                batch = stack[:WALK_WORKERS]
                del stack[:WALK_WORKERS]
                for dirs, files, count in pool.map(_scandir_dir, batch):
                    scanned += count
                    now = time.monotonic()
                    if on_scan and now - last_emit >= 0.3:
                        last_emit = now
                        on_scan(scanned)
                    for f, st in files:
                        if f not in seen:
                            seen.add(f)
                            yield Path(f), st
                    stack.extend(dirs)
    if on_scan:
        on_scan(scanned)


def has_executable_content(path: Path) -> bool:
    """Whether a file actually looks runnable (ELF binary or #! script),
    as opposed to merely having an exec permission bit set. Sync/backup
    tools (seen in practice: an Obsidian vault's "GitHub Vault Backup"
    copy) can leave plain .md/.png files at mode 775, which would
    otherwise false-positive the "executable" tag on ordinary data files.
    """
    try:
        with path.open("rb") as f:
            head = f.read(4)
    except OSError:
        return False
    return head[:2] == b"#!" or head == b"\x7fELF"


def read_snippet(path: Path, max_size: int, snippet_chars: int) -> str | None:
    ext = path.suffix.lower()
    # Office documents and PDFs keep their text in a binary container, so read
    # a snippet via the same extraction the preview uses (pandoc / pdftotext).
    if ext in preview.DOC_EXTS or ext in preview.PDF_EXTS:
        try:
            if path.stat().st_size > max_size:
                return None
        except OSError:
            return None
        text = preview.document_text(path)
        return text[:snippet_chars] if text else None
    if ext not in TEXT_EXTENSIONS:
        return None
    try:
        if path.stat().st_size > max_size:
            return None
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            return f.read(snippet_chars)
    except OSError:
        return None


@dataclass
class IndexProgress:
    total: int = 0
    done: int = 0
    tagged: int = 0
    errors: int = 0
    current: str = ""
    jev_skipped_no_key: bool = False
    cyclic_tag_names: list[str] = field(default_factory=list)
    scanning: bool = False


ProgressCallback = Callable[[IndexProgress], None]


def tags_needing_eval(
    conn,
    path_str: str,
    tag_names: set[str],
    tags_by_name: dict[str, Tag],
    config: Config,
) -> set[str]:
    """Which of `tag_names` still need evaluating for this file.

    - never evaluated            -> yes
    - manual (either way)        -> no   (authoritative, never re-asked)
    - auto-assigned (>= thresh)  -> no   (already tagged; don't churn it)
    - auto-rejected (< thresh)   -> yes, but only if the tag's definition or
      the model has changed since it was last evaluated. That is the whole
      point: a rejection is re-scanned after a fine-tune or a description
      change, but not on every plain index run.
    """
    details = db.file_tag_details(conn, path_str)
    needed: set[str] = set()
    for name in tag_names:
        d = details.get(name)
        if d is None:
            needed.add(name)
            continue
        prob, source, tag_sig, stored_model_sig = d
        if source == "manual" or prob >= config.threshold:
            continue
        t = tags_by_name.get(name)
        if t is None:
            continue
        cur_tag_sig = t.definition_sig
        cur_model_sig = model_sig(config, t.backend or config.backend)
        if tag_sig != cur_tag_sig or stored_model_sig != cur_model_sig:
            needed.add(name)
    return needed


async def run_index(
    config: Config,
    on_progress: ProgressCallback | None = None,
    only_tag: str | None = None,
    only_paths: list[str] | None = None,
) -> IndexProgress:
    """Index files under the configured roots.

    By default only *undecided* (file, tag) pairs are evaluated: a tag that
    already has a stored decision -- assigned by the model, or rejected by it,
    and especially one the user set by hand -- is never re-asked. Manual
    decisions are authoritative and never overwritten.

    `only_tag` retags a single tag across every indexed file, ignoring that
    tag's previous *auto* decisions (the escape hatch for "this tag's
    definition changed, redo it everywhere") while still leaving any manual
    decisions for that tag untouched.
    """
    progress = IndexProgress()
    # Walk off the event loop, and report the running count so a caller can
    # show the scan is alive -- over an sshfs-mounted tree this phase can take
    # a long time, and it used to look like a freeze with zero output.
    progress.scanning = True

    def on_scan(count: int) -> None:
        progress.total = count
        if on_progress:
            on_progress(progress)

    def _collect():
        if only_paths is not None:
            # Tag just these files (the web GUI's "tag this file / folder"): no
            # walk, and nothing else in the index is touched or pruned.
            out = []
            for raw in only_paths:
                try:
                    out.append((Path(raw), os.stat(raw)))
                except OSError:
                    pass
            return out
        # (path, stat) pairs -- the stat was taken during the parallel walk.
        return list(walk_files(config.root_paths, on_scan))

    files = await asyncio.to_thread(_collect)
    progress.scanning = False
    progress.total = len(files)

    tags_by_name: dict[str, Tag] = {t.name: t for t in config.tags}
    if only_tag is not None:
        if only_tag not in tags_by_name:
            raise ValueError(f"Unknown tag {only_tag!r}")
        tag_names = {only_tag}
    else:
        tag_names = set(tags_by_name)

    backend = (config.backend or "jev").strip().lower()
    # Whether the model layer runs at all. Individual tags may still pick a
    # different backend (Tag.backend); `backend_usable` decides per backend
    # whether it can actually run (Jev needs a key, Laya is local, OpenRouter
    # needs its key).
    effective_use_model = config.use_jev
    if not effective_use_model:
        progress.jev_skipped_no_key = False
    elif not backend_usable(config, backend):
        progress.jev_skipped_no_key = True

    # Layer tags by requires/excludes so a gated tag is only ever rule-checked
    # or asked to Jev after every tag it depends on is already known for that
    # file -- and is skipped for free (scored 0) the moment its condition
    # already fails. A requires/excludes cycle (e.g. two tags each excluding
    # the other) can never be placed in a layer; those tags are evaluated
    # ungated in a final layer instead of hanging forever, with a warning.
    tag_layers, cyclic_tags = compute_tag_layers(config.tags)
    cyclic_names = {t.name for t in cyclic_tags}
    if cyclic_tags:
        tag_layers = tag_layers + [cyclic_tags]
        progress.cyclic_tag_names = sorted(cyclic_names)

    with db.connect() as conn:
        existing_paths = {str(p) for p, _ in files}
        if only_paths is None:
            db.prune_missing(conn, existing_paths)

        to_process: list[tuple[Path, os.stat_result]] = []
        for p, st in files:
            path_str = str(p)
            already_scored = db.scored_tags_for_file(conn, path_str)
            if only_tag is not None:
                # Retag: redo this one tag everywhere, except where the user
                # answered it by hand -- those are never touched.
                if db.manual_decision(conn, path_str, only_tag) is not None:
                    progress.done += 1
                    continue
                to_process.append((p, st))
                continue
            state = db.get_file_state(conn, path_str)
            unchanged = state is not None and state == (st.st_mtime, st.st_size)
            needed_tags = tags_needing_eval(conn, path_str, tag_names, tags_by_name, config)
            if unchanged and not needed_tags:
                progress.done += 1
                continue
            to_process.append((p, st))

        # Only spin up a decision-model client (and, for Jev, require an API
        # key) if some file actually needs a question local rules can't resolve.
        # A tag may name its own `backend`; otherwise it uses config.backend,
        # so one run can mix local Laya and hosted Jev. Clients are created
        # lazily per backend and reused.
        clients: dict[str, object] = {}
        sem = asyncio.Semaphore(config.concurrency)
        lock = asyncio.Lock()

        def get_client(backend: str):
            if backend not in clients:
                clients[backend] = make_client(config, backend)
            return clients[backend]

        async def process(p: Path, st: os.stat_result) -> None:
            path_str = str(p)

            already_scored = db.scored_tags_for_file(conn, path_str)
            if only_tag is not None:
                needed_names = (
                    set() if db.manual_decision(conn, path_str, only_tag) is not None
                    else {only_tag}
                )
            else:
                needed_names = tags_needing_eval(conn, path_str, tag_names, tags_by_name, config)
            if not needed_names:
                async with lock:
                    db.upsert_file(conn, path_str, st.st_mtime, st.st_size, time.time())
                    progress.done += 1
                return

            # Seed with whatever earlier runs already resolved, so a tag
            # gated on one from a previous index (e.g. its own definition
            # didn't change, only a new dependent tag was added) still gates
            # correctly against real history instead of assuming absence.
            resolved: dict[str, float] = dict(db.all_tags_scored(conn, path_str))
            # Anything we're about to (re-)evaluate must not look already
            # resolved, or it would be filtered out below. For a retag that's
            # the one tag; for a normal index it's the previously rejected
            # pairs whose definition/model signature changed.
            for name in needed_names:
                resolved.pop(name, None)

            # Manual decisions (in the DB, or carried in the file's own
            # metadata from another machine) are authoritative: they seed
            # gating and are never re-evaluated.
            manual_map = db.manual_decisions_for_file(conn, path_str)
            xattr_manual = xattr_sync.read_manual(p)
            for tag, assigned in xattr_manual.items():
                if tag in tag_names:
                    manual_map[tag] = assigned
            for tag, assigned in manual_map.items():
                resolved[tag] = 1.0 if assigned else 0.0

            # A file carrying its own tags in metadata (saved by a previous
            # run here, another machine, or KDE Dolphin itself) adopts them
            # for free -- no rule check, no Jev question -- for whichever
            # needed tags it lists. This never asserts absence: a tag not
            # listed just falls through to normal evaluation below, since
            # the xattr could simply predate that tag's definition. Skipped
            # during a retag, which is explicitly re-asking the model.
            xattr_tags = xattr_sync.read_tags(p)
            if xattr_tags and only_tag is None:
                for name in needed_names:
                    if name in xattr_tags and name not in resolved:
                        resolved[name] = 1.0

            snippet = read_snippet(p, config.max_file_size, config.snippet_chars)
            is_executable = bool(st.st_mode & 0o111) and has_executable_content(p)

            for layer in tag_layers:
                layer_needed = [
                    t for t in layer
                    if t.name in needed_names
                    and t.name not in resolved
                    and t.name not in manual_map
                ]
                if not layer_needed:
                    continue

                gated: list[Tag] = []
                for t in layer_needed:
                    if t.name in cyclic_names:
                        gated.append(t)
                        continue
                    if t.requires and not all(
                        resolved.get(r, 0.0) >= config.threshold for r in t.requires
                    ):
                        resolved[t.name] = 0.0
                        continue
                    if t.excludes and any(
                        resolved.get(e, 0.0) >= config.threshold for e in t.excludes
                    ):
                        resolved[t.name] = 0.0
                        continue
                    gated.append(t)

                if not gated:
                    continue

                local_scores, unresolved = score_tags_locally(
                    p, snippet, gated, st.st_size, st.st_mtime, is_executable
                )
                resolved.update(local_scores)

                if unresolved and effective_use_model:
                    state = {"filename": p.name, "path": str(p)}
                    if snippet:
                        state["content"] = snippet
                    else:
                        # No readable text (binary media, archives, oversized
                        # files). First try cached local enrichment (OCR /
                        # transcription); otherwise fall back to cheap offline
                        # metadata so the model isn't judging a photo or a zip
                        # by filename alone.
                        enriched, source = db.get_extracted(conn, path_str) or (None, "")
                        if enriched is None and (config.ocr_images or config.transcribe_audio):
                            text, src = await asyncio.to_thread(enrich.extract_text, p, config)
                            if text:
                                enriched, source = text, src
                                async with lock:
                                    db.set_extracted(conn, path_str, text, src, time.time())
                        if enriched:
                            state["content"] = enriched
                            state["content_source"] = source or "extracted"
                        else:
                            meta = preview.file_metadata(p, st)
                            if meta:
                                state["metadata"] = meta

                    # Group this file's unresolved tags by the backend each one
                    # asks for, so a single file can hit Laya for some tags and
                    # Jev for others (one call per backend).
                    by_backend: dict[str, list[Tag]] = {}
                    for t in unresolved:
                        be = (t.backend or backend).strip().lower()
                        by_backend.setdefault(be, []).append(t)

                    for be, group in by_backend.items():
                        model_tags = [(t.name, t.description) for t in group]
                        async with sem:
                            for attempt in range(4):
                                try:
                                    if not backend_usable(config, be):
                                        break  # e.g. Jev with no key -> skip
                                    model_scores = await get_client(be).score_tags(state, model_tags)
                                    resolved.update(model_scores)
                                    break
                                except TaggerError as e:
                                    if str(e) == "rate_limited" and attempt < 3:
                                        await asyncio.sleep(1.5 * (attempt + 1))
                                        continue
                                    async with lock:
                                        progress.errors += 1
                                    break

            scores = {n: v for n, v in resolved.items() if n in needed_names}

            if config.write_xattrs:
                current_tags = {n for n, v in resolved.items() if n in tag_names and v >= config.threshold}
                xattr_sync.write_tags(p, current_tags)
                xattr_sync.write_manual(p, manual_map)

            async with lock:
                db.upsert_file(conn, path_str, st.st_mtime, st.st_size, time.time())
                for tag, assigned in xattr_manual.items():
                    if tag in tag_names:
                        db.set_manual_decision(conn, path_str, tag, assigned)
                if scores:
                    # Record the definition/model signatures this evaluation
                    # used, so a future index can tell whether a rejection here
                    # should be re-scanned (definition or model changed).
                    meta = {}
                    for name in scores:
                        t = tags_by_name.get(name)
                        if t is not None:
                            meta[name] = (
                                t.definition_sig,
                                model_sig(config, t.backend or backend),
                            )
                    db.set_file_tag_scores(conn, path_str, scores, meta=meta)
                if any(v >= config.threshold for v in scores.values()):
                    progress.tagged += 1
                progress.done += 1
                progress.current = path_str
                # Commit each file: the connection is shared for the whole run,
                # and leaving a transaction open across slow model calls would
                # hold the write lock and freeze the TUI for long stretches.
                # WAL makes a per-file commit cheap.
                conn.commit()
                if on_progress:
                    on_progress(progress)

        try:
            await asyncio.gather(*(process(p, st) for p, st in to_process))
        finally:
            for c in clients.values():
                try:
                    await c.aclose()
                except Exception:
                    pass

    return progress


def sync_all_xattrs(config: Config) -> int:
    """Write every already-indexed file's current tags into its own
    metadata (see xattr_sync) -- a one-time backfill for files indexed
    before write_xattrs existed, or while it was off. Normal indexing
    only writes xattrs for files it actually (re-)processes; this covers
    everything already sitting in the database. Returns how many files
    were written to."""
    with db.connect() as conn:
        by_path = db.all_file_tags_above_threshold(conn, config.threshold)
        manual_by_path: dict[str, dict[str, bool]] = {}
        for path_str, tag, assigned in db.all_manual_decisions(conn):
            manual_by_path.setdefault(path_str, {})[tag] = assigned
    for path_str, tags in by_path.items():
        xattr_sync.write_tags(Path(path_str), tags)
        xattr_sync.write_manual(Path(path_str), manual_by_path.get(path_str, {}))
    return len(by_path)
