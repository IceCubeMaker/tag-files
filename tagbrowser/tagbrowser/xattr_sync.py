from __future__ import annotations

import json
import os
from pathlib import Path

# The freedesktop.org convention KDE's Dolphin/Baloo and GNOME Files both
# read/write for user-assigned tags -- a comma-separated list of tag names.
# Using the same name means tags saved here also show up in Dolphin's own
# tag view, and vice versa.
XATTR_NAME = "user.xdg.tags"

# tagbrowser's own record of the user's manual yes/no corrections, as JSON
# {tag: true|false}. Kept separate from user.xdg.tags (which only lists the
# positive set, for Dolphin compatibility) so that: (a) a tag being manual vs
# auto is recorded per tag, and (b) manual *rejections* survive too -- they are
# the negative examples a local model can later be fine-tuned on.
MANUAL_XATTR_NAME = "user.tagbrowser.manual"

_SUPPORTED = hasattr(os, "getxattr") and hasattr(os, "setxattr")  # Linux only


def read_tags(path: Path) -> set[str] | None:
    """Tag names previously saved into this file's own metadata, or None
    if unset, unsupported (different filesystem, no permission, non-Linux)
    -- never raises."""
    if not _SUPPORTED:
        return None
    try:
        raw = os.getxattr(path, XATTR_NAME, follow_symlinks=False)
    except OSError:
        return None
    text = raw.decode("utf-8", errors="ignore").strip()
    if not text:
        return None
    return {t.strip() for t in text.split(",") if t.strip()}


def read_manual(path: Path) -> dict[str, bool]:
    """Manual corrections recorded in this file's metadata, or {} if none/
    unreadable. Never raises."""
    if not _SUPPORTED:
        return {}
    try:
        raw = os.getxattr(path, MANUAL_XATTR_NAME, follow_symlinks=False)
        data = json.loads(raw.decode("utf-8", errors="ignore"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): bool(v) for k, v in data.items()}


def write_tags(path: Path, tag_names: set[str]) -> None:
    """Best-effort: save this file's current tags into its own extended
    attributes so they travel with the file on same-filesystem copies,
    `rsync -X`/`tar --xattrs`, and show up in KDE Dolphin's own tag view.

    Does NOT survive FAT32/exFAT drives, zip files, or most cloud-sync/
    email transfers -- those strip xattrs since it's filesystem metadata,
    not part of the file's bytes. Silently does nothing on failure
    (unsupported filesystem, permission denied, non-Linux) -- this is a
    portability nice-to-have, never something indexing should fail over.
    """
    if not _SUPPORTED:
        return
    value = ",".join(sorted(tag_names)).encode("utf-8")
    try:
        if tag_names:
            os.setxattr(path, XATTR_NAME, value, follow_symlinks=False)
        else:
            os.removexattr(path, XATTR_NAME, follow_symlinks=False)
    except OSError:
        pass


def write_manual(path: Path, decisions: dict[str, bool]) -> None:
    """Best-effort: record which tags the user set by hand (and whether yes or
    no). Empty means remove the attribute. Never raises."""
    if not _SUPPORTED:
        return
    try:
        if decisions:
            value = json.dumps(decisions, sort_keys=True).encode("utf-8")
            os.setxattr(path, MANUAL_XATTR_NAME, value, follow_symlinks=False)
        else:
            os.removexattr(path, MANUAL_XATTR_NAME, follow_symlinks=False)
    except OSError:
        pass
