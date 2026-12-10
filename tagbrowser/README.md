# tagbrowser

A TUI that browses files by **tag** instead of by folder. Tags come from free,
offline local rules (extension, MIME type, path segment, size, age, executable
bit) and, for whatever those rules can't resolve, from a decision model.

## Install

```bash
nix run github:IceCubeMaker/tag-files#tagbrowser   # no install
nix profile install github:IceCubeMaker/tag-files#tagbrowser
pip install ./tagbrowser                            # textual + 4 deps
```

The Nix package wraps it with ffmpeg, pandoc, poppler-utils, tesseract and
whisper-cli on `PATH` (previews, OCR, transcription) and points `WHISPER_MODEL`
at a bundled model. With pip you supply those yourself.

The local `laya` backend needs the separate `laya-worker` runtime (torch +
CUDA, several GB); it is wired up by the NixOS module, not by this package.

## Decision backends

Tags local rules can't resolve are sent to one of two backends (`backend` in
the config, switchable from the TUI's Settings screen, `s`):

| backend | what | needs |
|---|---|---|
| `jev` (default) | TypeSafe's hosted Jev API | an API key (`tagbrowser set-key <key>`) |
| `openrouter` | the same Jev engine via OpenRouter's Decisions API | an OpenRouter key (`tagbrowser set-openrouter-key <key>`); model `~typesafe/jev-latest` |
| `laya` | Laya, a local open-weights decision model | `custom.tagbrowser.laya.enable = true` (installs `laya-worker`); runs on the GPU if one is usable, else CPU |

`laya` needs no key and no network after the first run. Its weights (~850 MB)
download to `~/.cache/huggingface` on first use; pre-fetch them with
`tagbrowser laya-prefetch`. The runtime is built from a **pinned** nixpkgs
input (`nixpkgs-laya` in `flake.nix`) so the weekly auto-upgrade never
triggers a multi-GB CUDA rebuild.

### Per-tag backend

The backend above is the default for every tag, but a single tag can override
it in the TUI's tag editor (Manage tags → `e` → "Decision backend") or with
`backend = "..."` on a `[[tags]]` entry. So one tag can use the local Laya
model (private, free) while another uses Jev, in the same index run. A tag
whose backend needs a key it doesn't have is simply skipped -- never an error.

### What the model is shown

For each file the decision model receives a `state`:

- `filename` and `path` — always;
- `content` — the first `snippet_chars` characters (default 2000), only for
  recognised text files under `max_file_size`;
- `metadata` — for everything else (photos, video, archives, oversized files,
  where there is no readable text): `kind`, `mime`, `size_bytes`/`size_human`,
  `dimensions` (images), a rough `modified` bucket and age, and the executable
  bit. Cheap and offline (no ffmpeg/ffprobe during indexing), so a photo is not
  judged by its filename alone.

Each tag is then asked one yes/no (`noul`) question built from its name and
description; all of a file's unanswered tags go in a single call.

### Local OCR & transcription (opt-in)

For images and audio there is a local, offline enrichment layer that turns the
file into text the model can read:

- `ocr_images = true` — read text in images with `tesseract` (screenshots,
  scans, receipts, memes).
- `transcribe_audio = true` — transcribe speech in audio/video with
  `whisper-cli` (whisper.cpp); the packaged tagbrowser ships a `base.en` ggml
  model and points `WHISPER_MODEL` at it.

Both are **off by default** because they take seconds per file. Results are
cached in the database (`extracted_text`), so each file is enriched at most
once; re-indexing never repeats it. Extracted text is fed to the model as
`content` (with `content_source` = `ocr` / `transcript`); if there's no text to
extract, the cheap `metadata` block is used instead. No network, no cloud.

```toml
ocr_images = true
transcribe_audio = true
# whisper_model = "/path/to/ggml-model.bin"   # only to override the bundled one
```

## Manual corrections (the point of this tool)

In the file list, for the currently selected tag:

- `y` — mark the highlighted file **correct** (it belongs to this tag)
- `n` — mark it **incorrect** (it does not)
- `u` — clear the override, returning it to "undecided"
- `R` — **retag this whole tag** across every file
- `M` — show/hide files you manually marked **incorrect** for this tag
  (normally below threshold and invisible). Handy for spotting a wrong click;
  highlight one and press `u` to undo it.
- `U` — **undo** the last action (manual mark, tag edit, or tag reorder). The
  footer's `Undo` item is also clickable.

A manual yes/no is authoritative: indexing and retagging never overwrite it.
It is stored in two places:

- the database (`file_tags.source = 'manual'`), and
- the file's own metadata:
  - `user.xdg.tags` — the positive set, the same xattr KDE Dolphin/Baloo uses;
  - `user.tagbrowser.manual` — JSON `{tag: true|false}`, i.e. your gold labels.

The second one is what makes manual corrections useful later: they are the
labelled examples to fine-tune a local model on. Export them with:

```
tagbrowser export-labels -o labels.jsonl
```

Each line is `{"path", "tag", "tag_description", "assigned"}`.

## Editing tags

In the TUI, Manage tags (`t`) opens the tag list. From there:

- `a` adds a tag, `e` edits the selected one, `d` deletes it.
- Editing changes **anything**: name (rename), kind, rule values (folder /
  extension / filename / content / size / date / executable), the AI-fallback
  toggle, requires/excludes, the per-tag backend, **hidden**, and the
  description. The kind picker pre-fills from the tag's current values;
  switching kind drops the rules that no longer apply.
- A tag can't require or exclude itself, and two tags can't share a name.

### Hiding tags

A tag marked **hidden** (`hidden = true` in the config, or "hide from the main
tag list? yes" in the editor) is kept out of the everyday tag list — useful for
utility tags (`archive`, `empty`, `large-files`, …). Press `H` in the main list
to reveal a separate `── hidden ──` section at the bottom (and `H` again to
hide it). Hidden tags are otherwise fully functional.

The description is what the model matches against; requires/excludes let a tag
skip evaluation based on another tag already found on the file.

### Ordering tags

The tag sidebar follows the order of `[[tags]]` in the config. To reorder by
hand, focus the sidebar and press **`J`** / **`K`** to move the highlighted tag
down / up; the new order is saved immediately. Moves stay within the tag's
group, so a visible tag never jumps into the hidden section.

## Preview pane

Selecting a file shows a preview on the right:

- **Images** (`png/jpg/gif/webp/bmp/tiff/ico/avif`) render inline as real
  images via [textual-image](https://github.com/lnqs/textual-image) — using
  Kitty's graphics protocol in Kitty/konsole/wezterm, Sixel elsewhere, or a
  Unicode half-block fallback.
- **Documents** — Word `.docx`, OpenDocument `.odt`, `.rtf`, slides, e-books
  and PDFs — show their **extracted text** (via `pandoc` / `pdftotext`).
  Google Docs exports land as `.docx`/`.pdf`, so both work. The same text is
  fed to the decision model as `content`, so a document can be tagged by what
  it says, not just its name.
- **Videos** show a frame (extracted with `ffmpeg`) plus duration/codec.
- **Audio / PDF** show a metadata summary (ffprobe / file size).
- **Archives** (`zip`, `tar.*`) list their entries.
- **Text** files show their contents; anything else says so.

No extra setup: the image renderer is a normal dependency, and the
document/video/audio extras light up automatically (`pandoc`, `poppler`,
`ffmpeg`, `tesseract`, `whisper-cli` are all bundled on the wrapper PATH).

### File list layout

The file table puts **source** (`auto` / `•M` manual) and **confidence** on
the left, path last. Paths longer than 32 characters are shortened with a
leading `…` (this may cut the filename too — the full path is always shown in
the preview caption).

## Fine-tuning a local model on your corrections

Once enough manual corrections exist, turn them into a fine-tuning session
(TUI: `F`; CLI: `tagbrowser finetune [tag]`):

```
tagbrowser finetune            # all tags
tagbrowser finetune finance    # just one tag
```

That writes a **self-contained** session under `finetune_dir`
(`~/.local/share/tagbrowser/finetune/<timestamp>-<tag>/`) containing:

- `train.jsonl` / `val.jsonl` — cases of `{state, questions, gold}`, using the
  exact `noul` question wording the runtime asks and your y/n as the labels;
- `train_laya.py` — a portable trainer (a single-device port of Convai's
  official Laya notebook: RLCD policy-gradient + cross-entropy);
- `session.json` — counts and the exact run command;
- `README.md` — instructions.

Train it somewhere with a real GPU (the reference recipe is 2×T4 for ~5 min;
this laptop's 4 GB GPU is not enough for a full fine-tune):

```
pip install laya torch transformers
python train_laya.py --session <session dir> --out <model dir>
```

That script is `tagbrowser/finetune_train.py` (a single-device port of Convai's
official Laya notebook: RLCD policy-gradient + cross-entropy, plus temperature
calibration on the val split).

### Or launch it from the TUI

Press **`F`** to open the fine-tuning screen. It builds the session and can
**run the trainer right there**, streaming its output:

- **Scope**: **all tags (pooled)** by default — recommended, because Laya is
  conditioned on the question text so one model serves every tag, and pooling
  gives it the most data. A single tag can be selected for the rare
  high-volume case.
- **Start training** runs `laya-train <trainer> --session … --out …`, i.e. the
  trainer inside the Laya runtime (which has torch). Be realistic: a full
  fine-tune on this 4 GB laptop GPU is slow and may not finish; that's a
  convenience, not a promise. The same command is shown so you can run it on a
  bigger machine instead.
- **Use trained model** activates the result (`laya_finetuned`) once training
  wrote a checkpoint.

Then point tagbrowser at the result (the CLI equivalent):

```
tagbrowser finetune-use <model dir>     # sets laya_finetuned
tagbrowser finetune-use --clear         # back to the base model
```

**Isolation:** the fine-tuned checkpoint is written under tagbrowser's own
`models_dir`, never the shared Hugging Face cache, and only tagbrowser's worker
loads it (via `laya_finetuned`). Any other program using stock Laya is
unaffected, and reverting is one command.

## What gets (re)tagged

- A normal `tagbrowser index` (or `r` in the TUI) evaluates **undecided
  (file, tag) pairs**. A brand-new tag still applies to existing files.
- A pair the model **assigned** is never re-scanned — no churn on decided
  positives.
- A pair the model **rejected** is re-scanned **only when something that could
  change the answer has changed since it was last scanned**:
  - the tag's **definition** (description or any rule) changed, or
  - the **model** changed — most usefully, a local Laya **fine-tune** was
    enabled or replaced (tracked by the checkpoint's path + mtime), or a
    different model was selected.
  Otherwise the rejection stands, so a plain re-index stays cheap.
- **Manual** decisions are never re-scanned.
- `tagbrowser retag <tag>` (or `R`) is the manual override: it re-runs **one**
  tag across every file, ignoring its previous *auto* decisions, while still
  leaving manual decisions untouched.

Which signatures each pair was scanned under is stored in the database
(`file_tags.tag_sig` / `model_sig`), so upgrading an existing index just
re-scans the rejections once, then settles.

The assignment threshold is `threshold` in the config (default **0.4**): a
`noul` probability at or above it assigns the tag. Lower it for more tags.

## Commands

```
tagbrowser                 # launch the TUI (default)
tagbrowser index           # scan roots and tag files
tagbrowser retag <tag>     # re-run one tag everywhere (manual kept)
tagbrowser tui             # launch the TUI
tagbrowser set-key <key>   # save a TypeSafe (Jev) API key
tagbrowser set-openrouter-key <key>  # save an OpenRouter key (Jev via OpenRouter)
tagbrowser laya-prefetch   # download/cache the local Laya weights
tagbrowser export-labels   # dump manual yes/no as JSONL
tagbrowser sync-xattrs     # backfill file metadata for already-indexed files
tagbrowser config-path     # print the config file path
```

Config lives at `~/.config/tagbrowser/config.toml`; the index database at
`~/.local/share/tagbrowser/index.db`.
