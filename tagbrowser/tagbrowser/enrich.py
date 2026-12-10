"""Local, offline enrichment: turn images and audio into text the decision
model can actually read.

- Images: OCR via `tesseract` (screen text, screenshots, scans, memes).
- Audio/video: transcription via `whisper-cli` (whisper.cpp) with a ggml model.

Both are external CLI tools invoked as subprocesses, so tagbrowser itself stays
a light TUI (no torch, no ML runtime). Results are cached in the database (see
db.get_extracted / db.set_extracted) because OCR/ASR are seconds-per-file and
re-indexing must not repeat them.

Never raises: any missing tool, timeout or unreadable file just yields None and
indexing carries on.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .config import Config

# Reject absurd inputs outright; OCR/ASR on a multi-GB file is never worth it.
MAX_ENRICH_BYTES = 200_000_000


def _run(cmd: list[str], timeout: int) -> str | None:
    if shutil.which(cmd[0]) is None:
        return None
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return res.stdout


def ocr_image(path: Path, command: str = "tesseract", timeout: int = 60) -> str | None:
    """Extract visible text from an image. `tesseract <img> stdout`."""
    text = _run([command, str(path), "stdout"], timeout)
    if not text:
        return None
    text = text.strip()
    # Tesseract happily returns a lone form-feed on a text-free image.
    text = text.replace("\f", " ").strip()
    return text or None


def transcribe_audio(
    path: Path,
    model: str,
    command: str = "whisper-cli",
    timeout: int = 300,
) -> str | None:
    """Transcribe speech to text via whisper.cpp. Needs a ggml model path."""
    if not model or not Path(model).exists():
        return None
    # -nt: no timestamps, just the text. -np: no progress prints.
    text = _run([command, "-m", model, "-f", str(path), "-nt", "-np"], timeout)
    if not text:
        return None
    # whisper.cpp prints a blank line then the transcript; drop bracket cues.
    lines = [l.strip() for l in text.splitlines()]
    lines = [l for l in lines if l and not (l.startswith("[") and l.endswith("]"))]
    return " ".join(lines).strip() or None


def extract_text(path: Path, config: Config) -> tuple[str | None, str]:
    """Return (text, source) for an image or audio/video file, or (None, "").

    `source` is a short tag ("ocr" / "transcript") so the caller can label the
    text it feeds the model. Enrichment is opt-in per kind via config.
    """
    try:
        if path.stat().st_size > MAX_ENRICH_BYTES:
            return None, ""
    except OSError:
        return None, ""

    from . import preview

    kind = preview.classify(path)
    if kind == "image" and config.ocr_images:
        return ocr_image(path, config.ocr_command), "ocr"
    if kind in ("audio", "video") and config.transcribe_audio:
        return transcribe_audio(path, config.whisper_model, config.transcribe_command), "transcript"
    return None, ""
