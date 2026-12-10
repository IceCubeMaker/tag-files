from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .config import DB_PATH

# The DB path whose schema has already been applied in this process. Keyed by
# path (not a bool) so tests -- or any runtime DB_PATH change -- still set up.
_schema_path: str | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    indexed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS file_tags (
    path TEXT NOT NULL,
    tag TEXT NOT NULL,
    probability REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'auto',
    -- Signatures recorded at evaluation time, so a rejected pair can be
    -- re-scanned only when the tag definition or the model has changed since
    -- (see indexer). NULL means "unknown / before this existed" -> re-scan.
    tag_sig TEXT,
    model_sig TEXT,
    PRIMARY KEY (path, tag)
);

-- Cached OCR / transcription results, so expensive local enrichment runs at
-- most once per file ever. `source` records how it was produced ('ocr' or
-- 'transcript').
CREATE TABLE IF NOT EXISTS extracted_text (
    path TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    extracted_at REAL NOT NULL
);
"""

# Indexes are applied *after* _migrate, so an index on a column that only
# exists after migration (e.g. file_tags.source, added post-1.0) can't run
# before that column has been added to an existing table.
INDEXES = """
CREATE INDEX IF NOT EXISTS idx_file_tags_tag ON file_tags(tag);
CREATE INDEX IF NOT EXISTS idx_file_tags_source ON file_tags(source);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing database up to the current schema.

    `source` was added after the first release (older rows are auto-tagged);
    `tag_sig`/`model_sig` later still, for re-scan gating -- NULL there simply
    means 're-scan it once', which is the safe direction."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(file_tags)")}
    if "source" not in columns:
        conn.execute("ALTER TABLE file_tags ADD COLUMN source TEXT NOT NULL DEFAULT 'auto'")
    if "tag_sig" not in columns:
        conn.execute("ALTER TABLE file_tags ADD COLUMN tag_sig TEXT")
    if "model_sig" not in columns:
        conn.execute("ALTER TABLE file_tags ADD COLUMN model_sig TEXT")


@contextmanager
def connect():
    global _schema_path
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # timeout/busy_timeout: wait for a concurrent writer (another TUI, a
    # running index) instead of failing instantly with "database is locked".
    # WAL: readers don't block the writer, which matters because the TUI opens
    # several short-lived connections while an index may be writing.
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    # Schema/migration/index setup runs ONCE per (process, path). Doing it on
    # every connect made even a read-only lookup a write transaction, which
    # contended with a running index and froze the TUI.
    if _schema_path != str(DB_PATH):
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executescript(INDEXES)
        _schema_path = str(DB_PATH)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def get_file_state(conn: sqlite3.Connection, path: str) -> tuple[float, int] | None:
    row = conn.execute(
        "SELECT mtime, size FROM files WHERE path = ?", (path,)
    ).fetchone()
    return (row[0], row[1]) if row else None


def scored_tags_for_file(conn: sqlite3.Connection, path: str) -> set[str]:
    rows = conn.execute("SELECT tag FROM file_tags WHERE path = ?", (path,))
    return {r[0] for r in rows}


def upsert_file(conn: sqlite3.Connection, path: str, mtime: float, size: int, indexed_at: float) -> None:
    conn.execute(
        "INSERT INTO files (path, mtime, size, indexed_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size, indexed_at=excluded.indexed_at",
        (path, mtime, size, indexed_at),
    )


def set_file_tag_scores(
    conn: sqlite3.Connection,
    path: str,
    scores: dict[str, float],
    source: str = "auto",
    meta: dict[str, tuple[str | None, str | None]] | None = None,
) -> None:
    """Store computed scores. Never overwrites a row the user set by hand --
    the `WHERE file_tags.source != 'manual'` guard makes manual decisions
    sticky even if a caller forgets to filter them out first.

    `meta` maps tag -> (tag_sig, model_sig), the signatures at evaluation time
    used to decide later whether a rejected pair needs re-scanning."""
    meta = meta or {}
    rows = []
    for tag, prob in scores.items():
        tag_sig, model_sig = meta.get(tag, (None, None))
        rows.append((path, tag, prob, source, tag_sig, model_sig))
    conn.executemany(
        "INSERT INTO file_tags (path, tag, probability, source, tag_sig, model_sig) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(path, tag) DO UPDATE SET probability=excluded.probability, "
        "source=excluded.source, tag_sig=excluded.tag_sig, model_sig=excluded.model_sig "
        "WHERE file_tags.source != 'manual'",
        rows,
    )


def set_manual_decision(conn: sqlite3.Connection, path: str, tag: str, assigned: bool) -> None:
    """Record the user's own yes/no for this (file, tag) pair. `assigned=False`
    is stored explicitly (probability 0, source 'manual') rather than deleted,
    so the model can be fine-tuned on the negatives too, and so indexing never
    re-asks a pair the user already answered."""
    conn.execute(
        "INSERT INTO file_tags (path, tag, probability, source) VALUES (?, ?, ?, 'manual') "
        "ON CONFLICT(path, tag) DO UPDATE SET probability=excluded.probability, source='manual'",
        (path, tag, 1.0 if assigned else 0.0),
    )


def clear_manual_decision(conn: sqlite3.Connection, path: str, tag: str) -> None:
    """Drop a manual override, returning the pair to 'undecided' so the next
    index/retag can re-evaluate it."""
    conn.execute(
        "DELETE FROM file_tags WHERE path = ? AND tag = ? AND source = 'manual'", (path, tag)
    )


def manual_decisions_for_file(conn: sqlite3.Connection, path: str) -> dict[str, bool]:
    rows = conn.execute(
        "SELECT tag, probability FROM file_tags WHERE path = ? AND source = 'manual'", (path,)
    )
    return {tag: prob >= 0.5 for tag, prob in rows}


def manual_decision(conn: sqlite3.Connection, path: str, tag: str) -> bool | None:
    row = conn.execute(
        "SELECT probability FROM file_tags WHERE path = ? AND tag = ? AND source = 'manual'",
        (path, tag),
    ).fetchone()
    return None if row is None else row[0] >= 0.5


def all_manual_decisions(conn: sqlite3.Connection) -> list[tuple[str, str, bool]]:
    """Every manual yes/no as (path, tag, assigned) -- the gold set for
    fine-tuning a local model later."""
    rows = conn.execute(
        "SELECT path, tag, probability FROM file_tags WHERE source = 'manual' ORDER BY tag, path"
    )
    return [(path, tag, prob >= 0.5) for path, tag, prob in rows]


def indexed_paths(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT path FROM files ORDER BY path")]


def file_tag_rows(conn: sqlite3.Connection, path: str) -> list[tuple[str, float, str]]:
    return conn.execute(
        "SELECT tag, probability, source FROM file_tags WHERE path = ? ORDER BY tag", (path,)
    ).fetchall()


def file_tag_details(
    conn: sqlite3.Connection, path: str
) -> dict[str, tuple[float, str, str | None, str | None]]:
    """tag -> (probability, source, tag_sig, model_sig) for one file."""
    rows = conn.execute(
        "SELECT tag, probability, source, tag_sig, model_sig FROM file_tags WHERE path = ?",
        (path,),
    )
    return {tag: (prob, source, tag_sig, model_sig) for tag, prob, source, tag_sig, model_sig in rows}


def get_extracted(conn: sqlite3.Connection, path: str) -> tuple[str, str] | None:
    """Cached (text, source) for a file, or None if not enriched yet."""
    row = conn.execute(
        "SELECT text, source FROM extracted_text WHERE path = ?", (path,)
    ).fetchone()
    return (row[0], row[1]) if row else None


def set_extracted(conn: sqlite3.Connection, path: str, text: str, source: str, now: float) -> None:
    conn.execute(
        "INSERT INTO extracted_text (path, text, source, extracted_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET text=excluded.text, source=excluded.source, "
        "extracted_at=excluded.extracted_at",
        (path, text, source, now),
    )


def delete_extracted(conn: sqlite3.Connection, path: str) -> None:
    conn.execute("DELETE FROM extracted_text WHERE path = ?", (path,))


def delete_file(conn: sqlite3.Connection, path: str) -> None:
    conn.execute("DELETE FROM files WHERE path = ?", (path,))
    conn.execute("DELETE FROM file_tags WHERE path = ?", (path,))
    conn.execute("DELETE FROM extracted_text WHERE path = ?", (path,))


def prune_missing(conn: sqlite3.Connection, existing_paths: set[str]) -> int:
    rows = conn.execute("SELECT path FROM files").fetchall()
    removed = 0
    for (path,) in rows:
        if path not in existing_paths:
            delete_file(conn, path)
            removed += 1
    return removed


def tag_counts(conn: sqlite3.Connection, threshold: float) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT tag, COUNT(*) FROM file_tags WHERE probability >= ? GROUP BY tag ORDER BY tag",
        (threshold,),
    ).fetchall()
    return rows


def files_for_tag(conn: sqlite3.Connection, tag: str, threshold: float) -> list[tuple[str, float, str]]:
    rows = conn.execute(
        "SELECT path, probability, source FROM file_tags WHERE tag = ? AND probability >= ? "
        "ORDER BY probability DESC",
        (tag, threshold),
    ).fetchall()
    return rows


def manual_rejections_for_tag(conn: sqlite3.Connection, tag: str) -> list[tuple[str, float, str]]:
    """Files the user explicitly marked as NOT this tag (manual, below
    threshold). Hidden from the normal list on purpose -- this is how the TUI
    surfaces them so a mistaken click can be found and undone."""
    rows = conn.execute(
        "SELECT path, probability, source FROM file_tags "
        "WHERE tag = ? AND source = 'manual' AND probability < 0.5 "
        "ORDER BY path",
        (tag,),
    ).fetchall()
    return rows


def untagged_files(conn: sqlite3.Connection, threshold: float) -> list[str]:
    rows = conn.execute(
        """
        SELECT f.path FROM files f
        WHERE NOT EXISTS (
            SELECT 1 FROM file_tags ft
            WHERE ft.path = f.path AND ft.probability >= ?
        )
        ORDER BY f.path
        """,
        (threshold,),
    ).fetchall()
    return [r[0] for r in rows]


def all_tags_scored(conn: sqlite3.Connection, path: str) -> dict[str, float]:
    rows = conn.execute("SELECT tag, probability FROM file_tags WHERE path = ?", (path,))
    return {r[0]: r[1] for r in rows}


def total_file_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]


def all_file_tags_above_threshold(conn: sqlite3.Connection, threshold: float) -> dict[str, set[str]]:
    rows = conn.execute("SELECT path, tag FROM file_tags WHERE probability >= ?", (threshold,))
    result: dict[str, set[str]] = {}
    for path, tag in rows:
        result.setdefault(path, set()).add(tag)
    return result
