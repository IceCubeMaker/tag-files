from __future__ import annotations

import mimetypes
import re
import time
from pathlib import Path

from .config import Tag

EXTENSION_SCORE = 0.95
MIME_SCORE = 0.95
PATH_SCORE = 0.9
PATTERN_SCORE = 0.85
SIZE_SCORE = 0.85
AGE_SCORE = 0.85
EXEC_SCORE = 0.85
KEYWORD_SCORE = 0.8


def _word_matches(haystack: str, keyword: str) -> bool:
    return re.search(rf"\b{re.escape(keyword)}\b", haystack) is not None


def _matches_size(size: int, tag: Tag) -> bool:
    if tag.min_size_bytes is None and tag.max_size_bytes is None:
        return False
    if tag.min_size_bytes is not None and size < tag.min_size_bytes:
        return False
    if tag.max_size_bytes is not None and size > tag.max_size_bytes:
        return False
    return True


def _matches_age(age_days: float, tag: Tag) -> bool:
    if tag.min_age_days is None and tag.max_age_days is None:
        return False
    if tag.min_age_days is not None and age_days < tag.min_age_days:
        return False
    if tag.max_age_days is not None and age_days > tag.max_age_days:
        return False
    return True


def score_tag_locally(
    path: Path,
    snippet: str | None,
    tag: Tag,
    size: int,
    mtime: float,
    is_executable: bool,
    now: float | None = None,
) -> float | None:
    """Return a probability for this tag using only local rules, or None if
    this tag defines no local rule at all (i.e. unknown -> ask Jev).
    """
    if not tag.has_local_rules:
        return None

    now = time.time() if now is None else now
    scores: list[float] = []

    suffix = path.suffix.lower()
    if tag.extensions and suffix in tag.extensions:
        scores.append(EXTENSION_SCORE)

    if tag.mime_prefixes:
        guessed, _ = mimetypes.guess_type(path.name)
        if guessed and any(guessed.startswith(prefix) for prefix in tag.mime_prefixes):
            scores.append(MIME_SCORE)

    if tag.path_prefixes:
        parts_lower = [part.lower() for part in path.parts]
        if any(prefix in parts_lower for prefix in tag.path_prefixes):
            scores.append(PATH_SCORE)

    if tag.filename_patterns:
        name = path.name
        if any(re.search(pat, name, re.IGNORECASE) for pat in tag.filename_patterns):
            scores.append(PATTERN_SCORE)

    if _matches_size(size, tag):
        scores.append(SIZE_SCORE)

    age_days = (now - mtime) / 86400
    if _matches_age(age_days, tag):
        scores.append(AGE_SCORE)

    if tag.executable is not None and tag.executable == is_executable:
        scores.append(EXEC_SCORE)

    # Keyword matches are checked as whole words (not substrings), otherwise
    # e.g. the keyword "old" would false-positive on "threshold" or "folder".
    if tag.keywords:
        haystack = path.name.lower() + " " + str(path).lower()
        if snippet:
            haystack += " " + snippet.lower()
        if any(_word_matches(haystack, kw) for kw in tag.keywords):
            scores.append(KEYWORD_SCORE)

    # This tag has rules defined but none matched this file.
    return max(scores) if scores else 0.0


def score_tags_locally(
    path: Path,
    snippet: str | None,
    tags: list[Tag],
    size: int,
    mtime: float,
    is_executable: bool,
    now: float | None = None,
) -> tuple[dict[str, float], list[Tag]]:
    """Split tags into ones resolved locally and ones with no applicable rule.

    Returns (resolved_scores, unresolved_tags).
    """
    resolved: dict[str, float] = {}
    unresolved: list[Tag] = []
    for tag in tags:
        score = score_tag_locally(path, snippet, tag, size, mtime, is_executable, now)
        if score is None:
            unresolved.append(tag)
        elif score <= 0.0 and tag.ai_fallback:
            # The rule didn't match, but this tag wants a second opinion
            # from Jev rather than treating that as a definite no.
            unresolved.append(tag)
        else:
            resolved[tag.name] = score
    return resolved, unresolved
