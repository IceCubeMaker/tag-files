from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    ListItem,
    ListView,
    Label,
    RichLog,
    Select,
    Static,
)

from rich.text import Text

# textual-image renders real inline images via Kitty's graphics protocol (or
# Sixel / Unicode fallback). It must be imported before the app starts (it
# queries the terminal), which importing here at module load does. If it isn't
# installed, previews degrade to text only.
try:
    from textual_image.widget import Image as ImagePreview

    _HAVE_IMAGE = True
except Exception:  # pragma: no cover - depends on the install
    ImagePreview = None
    _HAVE_IMAGE = False

from . import db, preview as preview_mod, xattr_sync
from .config import (
    CONFIG_PATH,
    KIND_LABELS,
    TAG_KINDS,
    Config,
    Tag,
    load_config,
    parse_age_days,
    parse_size,
    save_config,
)
from .indexer import IndexProgress, run_index

UNTAGGED = "— untagged —"

# Placeholder text for the guided add-tag flow's value input(s), per kind.
_KIND_SINGLE_PLACEHOLDER = {
    "folder": "folder name(s), comma-separated, e.g. Downloads",
    "format": "extensions, comma-separated, e.g. .py, .js",
    "name": "text the FILENAME should contain (comma-separated = any of)",
    "content": "text the file's CONTENT should contain (comma-separated = any of)",
}


class AddTagScreen(ModalScreen[Tag | None]):
    """Add a brand-new tag, or fully edit an existing one.

    Both flows use the same guided kind picker (AI / Folder / File format /
    Filename / Content / Size / Date / Executable -- each sets exactly one of
    Tag's local-rule field groups). Editing can change the name, kind, rule
    values, requires/excludes and the description; switching kind clears the
    rules that no longer apply rather than leaving stale fields behind.
    """

    def __init__(self, editing: Tag | None = None, known_tag_names: list[str] | None = None):
        super().__init__()
        self.editing = editing
        self.known_tag_names = known_tag_names or []

    def compose(self) -> ComposeResult:
        editing = self.editing is not None
        with Vertical(id="add-tag-dialog"):
            yield Label("Edit tag" if editing else "New tag")
            yield Label(
                "Rename" if editing else "Name",
                classes="field-label",
            )
            # Renaming is allowed; the file-list/preview refresh on close. It
            # doesn't rewrite existing file_tags rows (those update on the next
            # index/retag), but the tag's definition itself is fully editable.
            yield Input(
                value=self.editing.name if editing else "",
                placeholder="name",
                id="tag-name",
            )
            yield Select(
                [(label, key) for key, label, _ in TAG_KINDS],
                value=self.editing.kind if editing and self.editing.kind in dict(
                    (k, 1) for k, _, _ in TAG_KINDS
                ) else "ai",
                allow_blank=False,
                id="tag-kind",
            )
            yield Label("", id="kind-help")
            yield Input(placeholder="value", id="tag-value1")
            yield Input(placeholder="value (second bound)", id="tag-value2")
            yield Input(
                placeholder="also ask AI for files the rule misses? yes/no (default no)",
                id="tag-ai-fallback",
            )
            yield Label(
                "Skip this file for these tags without asking the AI or checking rules "
                "(saves work): only if it already has ALL of these tags / NONE of these tags."
            )
            yield Input(placeholder="requires tags, comma-separated (optional)", id="tag-requires")
            yield Input(placeholder="excludes tags, comma-separated (optional)", id="tag-excludes")
            yield Label("Decision backend for this tag (Default follows the global setting):")
            yield Select(
                [
                    ("Default (global setting)", ""),
                    ("Laya (local model)", "laya"),
                    ("Jev (TypeSafe)", "jev"),
                    ("Jev via OpenRouter", "openrouter"),
                ],
                value=(self.editing.backend if editing and self.editing.backend in
                       ("", "laya", "jev", "openrouter") else ""),
                allow_blank=False,
                id="tag-backend",
            )
            yield Input(
                value=("yes" if editing and self.editing.hidden else "no") if editing else "no",
                placeholder="hide from the main tag list? yes/no (default no)",
                id="tag-hidden",
            )
            if self.known_tag_names:
                yield Label(f"Existing tags: {', '.join(self.known_tag_names)}", id="known-tags-hint")
            yield Input(
                value=self.editing.description if editing else "",
                placeholder="description (what this tag means / the AI prompt)",
                id="tag-desc",
            )
            with Horizontal():
                yield Button("Save" if editing else "Add", id="confirm", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        # A modal's children are attached just after it is mounted, so defer
        # the field initialisation one refresh -- querying here directly races
        # the compose pass and intermittently finds no widgets.
        self.call_after_refresh(self._init_fields)

    def _init_fields(self) -> None:
        if self.editing is not None:
            self._prefill_from_tag(self.editing)
        self._update_kind_fields(self.editing.kind if self.editing else "ai")

    def _prefill_from_tag(self, tag: Tag) -> None:
        """Populate the rule fields from an existing tag so editing starts from
        its current values instead of blank (mirrors how the add flow builds a
        tag, in reverse)."""
        v1 = self.query_one("#tag-value1", Input)
        v2 = self.query_one("#tag-value2", Input)
        if tag.path_prefixes:
            v1.value = ", ".join(tag.path_prefixes)
        elif tag.extensions or tag.mime_prefixes:
            v1.value = ", ".join(tag.extensions or tag.mime_prefixes)
        elif tag.filename_patterns:
            # patterns were re.escape'd on save; show them bare again
            v1.value = ", ".join(re.sub(r"\\(.)", r"\1", p) for p in tag.filename_patterns)
        elif tag.keywords:
            v1.value = ", ".join(tag.keywords)
        elif tag.min_size_bytes is not None or tag.max_size_bytes is not None:
            v1.value = str(tag.min_size_bytes) if tag.min_size_bytes is not None else ""
            v2.value = str(tag.max_size_bytes) if tag.max_size_bytes is not None else ""
        elif tag.min_age_days is not None or tag.max_age_days is not None:
            v1.value = str(tag.min_age_days) if tag.min_age_days is not None else ""
            v2.value = str(tag.max_age_days) if tag.max_age_days is not None else ""
        self.query_one("#tag-requires", Input).value = ", ".join(tag.requires)
        self.query_one("#tag-excludes", Input).value = ", ".join(tag.excludes)
        if tag.kind != "ai":
            self.query_one("#tag-ai-fallback", Input).value = "yes" if tag.ai_fallback else "no"

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "tag-kind":
            self._update_kind_fields(event.value)

    def _update_kind_fields(self, kind: str) -> None:
        self.query_one("#kind-help", Label).update(next(h for k, _, h in TAG_KINDS if k == kind))
        v1 = self.query_one("#tag-value1", Input)
        v2 = self.query_one("#tag-value2", Input)
        if kind in ("ai", "executable"):
            v1.display = False
            v2.display = False
        elif kind in ("size", "date"):
            v1.display = True
            v2.display = True
            v1.placeholder = "min (blank = no minimum)"
            v2.placeholder = "max (blank = no maximum)"
        else:
            v1.display = True
            v2.display = False
            v1.placeholder = _KIND_SINGLE_PLACEHOLDER[kind]
        # "ai" is already always-AI; the fallback toggle only means something
        # for a kind that has its own rule to fall back *from*.
        self.query_one("#tag-ai-fallback", Input).display = kind != "ai"

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id != "confirm":
            self.dismiss(None)
            return

        desc = self.query_one("#tag-desc", Input).value.strip()
        name = self.query_one("#tag-name", Input).value.strip()
        if not name:
            self.app.notify("A tag needs a name.", severity="error")
            return

        kind = self.query_one("#tag-kind", Select).value
        v1 = self.query_one("#tag-value1", Input).value.strip()
        v2 = self.query_one("#tag-value2", Input).value.strip()
        # Start from a clean Tag so switching kind (or editing) drops rules
        # that no longer apply instead of leaving stale fields behind.
        tag = Tag(name=name, description=desc)
        tag.backend = self.query_one("#tag-backend", Select).value or ""
        tag.hidden = self.query_one("#tag-hidden", Input).value.strip().lower() in (
            "yes", "true", "1",
        )
        try:
            if kind == "folder":
                tag.path_prefixes = [v.strip().lower() for v in v1.split(",") if v.strip()]
            elif kind == "format":
                tag.extensions = [
                    (v.strip() if v.strip().startswith(".") else f".{v.strip()}").lower()
                    for v in v1.split(",") if v.strip()
                ]
            elif kind == "name":
                tag.filename_patterns = [re.escape(v.strip()) for v in v1.split(",") if v.strip()]
            elif kind == "content":
                tag.keywords = [v.strip().lower() for v in v1.split(",") if v.strip()]
            elif kind == "size":
                tag.min_size_bytes = parse_size(v1) if v1 else None
                tag.max_size_bytes = parse_size(v2) if v2 else None
            elif kind == "date":
                tag.min_age_days = parse_age_days(v1) if v1 else None
                tag.max_age_days = parse_age_days(v2) if v2 else None
            elif kind == "executable":
                tag.executable = True
            # kind == "ai": no local fields set, the model decides from the description
        except ValueError as e:
            self.app.notify(str(e), severity="error")
            return

        if kind != "ai":
            tag.ai_fallback = self.query_one("#tag-ai-fallback", Input).value.strip().lower() in (
                "yes", "true", "1",
            )

        tag.requires = [
            v.strip() for v in self.query_one("#tag-requires", Input).value.split(",") if v.strip()
        ]
        tag.excludes = [
            v.strip() for v in self.query_one("#tag-excludes", Input).value.split(",") if v.strip()
        ]
        # A tag may not require/exclude itself -- that is the simplest cycle and
        # would make it permanently unscored.
        self_refs = [n for n in tag.requires + tag.excludes if n == tag.name]
        if self_refs:
            self.app.notify("A tag can't require or exclude itself.", severity="error")
            return
        unknown = [n for n in tag.requires + tag.excludes if n not in self.known_tag_names]
        if unknown:
            self.app.notify(
                f"Unknown tag name(s) {', '.join(unknown)} -- saved anyway, but they'll never "
                "match anything until a tag with that name exists.",
                severity="warning",
                timeout=8,
            )

        self.dismiss(tag)


class SettingsScreen(ModalScreen[bool]):
    """Returns True if settings changed."""

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, config: Config):
        super().__init__()
        self.config = config
        self.changed = False

    def compose(self) -> ComposeResult:
        with Vertical(id="settings-dialog"):
            yield Label("Settings")
            yield Label("Decision backend for tags local rules can't resolve:")
            yield Select(
                [
                    ("Jev (TypeSafe hosted API)", "jev"),
                    ("Jev via OpenRouter", "openrouter"),
                    ("Laya (local open model)", "laya"),
                ],
                value=self.config.backend
                if self.config.backend in ("jev", "openrouter", "laya")
                else "jev",
                allow_blank=False,
                id="backend",
            )
            yield Label("TypeSafe (Jev) API key (blank = use TYPESAFE_API_KEY env var):")
            yield Input(value=self.config.api_key, password=True, id="api-key")
            yield Label("OpenRouter API key (blank = use OPENROUTER_API_KEY env var):")
            yield Input(value=self.config.openrouter_api_key, password=True, id="openrouter-key")
            yield Label("Local Laya device (blank = auto, or 'cuda' / 'cpu'):")
            yield Input(value=self.config.laya_device, id="laya-device")
            yield Label("Type 'yes' or 'no' to enable/disable calling the model at all:")
            yield Input(value="yes" if self.config.use_jev else "no", id="use-jev")
            with Horizontal():
                yield Button("Save", id="save", variant="primary")
                yield Button("Close", id="close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self.config.backend = self.query_one("#backend", Select).value
            self.config.api_key = self.query_one("#api-key", Input).value.strip()
            self.config.openrouter_api_key = self.query_one("#openrouter-key", Input).value.strip()
            self.config.laya_device = self.query_one("#laya-device", Input).value.strip()
            self.config.use_jev = self.query_one("#use-jev", Input).value.strip().lower() in ("yes", "true", "1")
            save_config(self.config)
            self.changed = True
            self.dismiss(True)
        else:
            self.dismiss(self.changed)

    def action_close(self) -> None:
        self.dismiss(self.changed)


class FineTuneScreen(ModalScreen[bool]):
    """Build a fine-tuning session from manual corrections and, optionally,
    run the trainer right here.

    Returns True if a trained model was activated (so the caller can re-index).
    Training needs torch, which tagbrowser doesn't bundle -- it's run through
    the `laya-train` command (from the Laya runtime), streamed into the log.
    A local fine-tune is slow and may not fit a small GPU; the reference
    recipe is 2xT4, so this is a convenience, not a promise it will finish.
    """

    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, config: Config, tag_name: str | None = None):
        super().__init__()
        self.config = config
        # Scope: None = pooled across all tags (the default and the point --
        # Laya is conditioned on the question text, so one model handles every
        # tag, and pooling maximises training data). A specific tag is offered
        # for the rare high-volume case.
        self.tag_name = tag_name
        self.session: Path | None = None
        self.out_dir: Path | None = None
        self.meta: dict = {}
        self.trained = False
        self._proc: asyncio.subprocess.Process | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="finetune-dialog"):
            yield Label("Fine-tuning session")
            yield Label("Scope (pooled across tags is recommended):")
            yield Select(
                [("all tags (pooled)", "")]
                + [(t.name, t.name) for t in self.config.tags],
                value=self.tag_name or "",
                allow_blank=False,
                id="ft-scope",
            )
            yield Static("", id="ft-info", markup=False)
            yield RichLog(id="ft-log", markup=False, wrap=True)
            with Horizontal():
                yield Button("Start training", id="start", variant="primary")
                yield Button("Use trained model", id="use")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        self.call_after_refresh(self._init_session)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "ft-scope":
            self.tag_name = event.value or None
            self.query_one("#ft-log", RichLog).clear()
            self._init_session()

    def _trainer_cmd(self) -> list[str] | None:
        if self.session is None or self.out_dir is None:
            return None
        trainer = Path(__file__).with_name("finetune_train.py")
        return [
            "laya-train", str(trainer),
            "--session", str(self.session), "--out", str(self.out_dir),
            "--base", self.config.laya_model,
        ]

    def _init_session(self) -> None:
        from .finetune import create_session

        info = self.query_one("#ft-info", Static)
        try:
            self.session = create_session(self.config, self.tag_name)
        except ValueError as e:
            info.update(f"{e}")
            return
        self.meta = json.loads((self.session / "session.json").read_text())
        self.out_dir = Path(self.meta["output_model_dir"])
        cmd = self._trainer_cmd()
        ready = shutil.which("laya-train") is not None
        scope = self.meta["tag"] if self.meta["tag"] != "all" else "all tags (pooled)"
        lines = [
            f"scope:   {scope}",
            f"cases:   {self.meta['train_cases']} train / {self.meta['val_cases']} val  "
            f"({self.meta['positives']} positive, {self.meta['negatives']} negative)",
            f"session: {self.session}",
            f"output:  {self.out_dir}",
            "",
            "command:" if ready else "laya-train not found -- enable custom.tagbrowser.laya.enable, or run:",
            "  " + " ".join(cmd) if cmd else "",
        ]
        info.update("\n".join(lines))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "start":
            self._start_training()
        elif event.button.id == "use":
            self._use_trained()
        else:
            self.dismiss(self.trained)

    @work(exclusive=True)
    async def _start_training(self) -> None:
        log = self.query_one("#ft-log", RichLog)
        if self.session is None:
            log.write("No session to train (no manual corrections yet).")
            return
        if self._proc is not None and self._proc.returncode is None:
            log.write("Training already running.")
            return
        if shutil.which("laya-train") is None:
            log.write("laya-train not found. Enable custom.tagbrowser.laya.enable, then retry.")
            return
        cmd = self._trainer_cmd()
        log.write("$ " + " ".join(cmd or []))
        log.write("(training runs on the local GPU; this can take a long time)")
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
        except Exception as e:
            log.write(f"failed to start: {e}")
            return
        assert self._proc.stdout is not None
        async for raw in self._proc.stdout:
            log.write(raw.decode("utf-8", "ignore").rstrip())
        rc = await self._proc.wait()
        log.write(f"=== training exited with status {rc} ===")
        if rc == 0:
            log.write("Press 'Use trained model' to start tagging with it.")

    def _use_trained(self) -> None:
        log = self.query_one("#ft-log", RichLog)
        if self.out_dir is None or not (self.out_dir / "model.safetensors").exists():
            log.write("No trained model found yet at the output dir.")
            return
        self.config.laya_finetuned = str(self.out_dir)
        save_config(self.config)
        self.trained = True
        self.notify("tagbrowser will use the fine-tuned model. Press 'r' to re-index.")
        self.dismiss(True)

    def action_close(self) -> None:
        self.dismiss(self.trained)


class ManageTagsScreen(ModalScreen[bool]):
    """Returns True if tags changed (caller should re-index)."""

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("a", "add_tag", "Add"),
        Binding("e", "edit_tag", "Edit"),
        Binding("d", "delete_tag", "Delete"),
    ]

    def __init__(self, config: Config):
        super().__init__()
        self.config = config
        self.changed = False

    def compose(self) -> ComposeResult:
        with Vertical(id="manage-tags-dialog"):
            yield Label("Tags (a: add, e: edit selected, d: delete selected, escape: close)")
            yield Label(
                "The description is the prompt the model is asked to match against. requires/excludes "
                "let a tag skip evaluation entirely based on another tag already found on the "
                f"file. Editing a tag can change its name, kind, rules and description; for anything "
                f"beyond the guided kinds, edit {CONFIG_PATH} directly.",
                id="manage-tags-hint",
            )
            table = DataTable(id="tags-table")
            table.add_columns("name", "kind", "backend", "requires", "excludes", "description")
            yield table
            with Horizontal():
                yield Button("Add tag", id="add")
                yield Button("Edit selected", id="edit")
                yield Button("Delete selected", id="delete")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        self._reload_table()

    def _reload_table(self) -> None:
        table = self.query_one("#tags-table", DataTable)
        table.clear()
        for t in self.config.tags:
            kind_label = KIND_LABELS.get(t.kind, t.kind)
            if t.ai_fallback and t.kind != "ai":
                kind_label += " +AI"
            if t.hidden:
                kind_label += " · hidden"
            table.add_row(
                t.name,
                kind_label,
                t.backend or "(default)",
                ", ".join(t.requires) or "-",
                ", ".join(t.excludes) or "-",
                t.description,
                key=t.name,
            )

    def _selected_tag(self) -> Tag | None:
        table = self.query_one("#tags-table", DataTable)
        if table.cursor_row is None or table.row_count == 0:
            return None
        row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        name = row_key.value
        return next((t for t in self.config.tags if t.name == name), None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        {
            "add": self.action_add_tag,
            "edit": self.action_edit_tag,
            "delete": self.action_delete_tag,
            "close": self.action_close,
        }[event.button.id]()

    @work
    async def action_add_tag(self) -> None:
        known = [t.name for t in self.config.tags]
        new_tag = await self.app.push_screen_wait(AddTagScreen(known_tag_names=known))
        if new_tag and not any(t.name == new_tag.name for t in self.config.tags):
            self.config.tags.append(new_tag)
            save_config(self.config)
            self.changed = True
            self._reload_table()

    @work
    async def action_edit_tag(self) -> None:
        tag = self._selected_tag()
        if tag is None:
            return
        old_name = tag.name
        known = [t.name for t in self.config.tags]
        updated = await self.app.push_screen_wait(
            AddTagScreen(editing=tag, known_tag_names=known)
        )
        if updated is None:
            return
        if updated.name != old_name and any(t.name == updated.name for t in self.config.tags):
            self.app.notify(f"A tag named '{updated.name}' already exists.", severity="error")
            return
        self.config.tags = [updated if t.name == old_name else t for t in self.config.tags]
        save_config(self.config)
        self.changed = True
        self._reload_table()

    def action_delete_tag(self) -> None:
        tag = self._selected_tag()
        if tag is None:
            return
        self.config.tags = [t for t in self.config.tags if t.name != tag.name]
        save_config(self.config)
        self.changed = True
        self._reload_table()

    def action_close(self) -> None:
        self.dismiss(self.changed)


class TagBrowserApp(App):
    # Textual's built-in click-and-drag text selection has a real bug that
    # crashes on some Label placements in this layout (AttributeError:
    # 'NoneType' object has no attribute 'region', deep inside
    # Screen._forward_event's selection-container resolution) -- nothing
    # in this app relies on selecting/copying text out of a widget, so
    # disable the feature entirely rather than working around Textual's
    # own internals.
    ALLOW_SELECT = False

    CSS = """
    #add-tag-dialog, #manage-tags-dialog, #settings-dialog, #finetune-dialog {
        width: 70%;
        height: auto;
        max-height: 80%;
        border: thick $accent;
        background: $surface;
        padding: 1 2;
        overflow-y: auto;
    }
    #ft-log {
        height: 14;
        border: round $accent;
    }
    #tags-table {
        height: 12;
    }
    #main {
        height: 1fr;
    }
    #tag-list {
        width: 22%;
        border-right: solid $accent;
    }
    #file-panel {
        width: 40%;
        border-right: solid $accent;
    }
    #file-header {
        height: auto;
        padding: 0 1;
        background: $panel;
        color: $text;
        text-style: bold;
    }
    #preview-pane {
        width: 1fr;
    }
    #preview {
        height: 1fr;
        padding: 1;
        overflow-y: auto;
    }
    #preview-caption {
        height: auto;
        padding: 1 1 0 1;
    }
    #preview-image {
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "reindex", "Re-index"),
        Binding("t", "manage_tags", "Manage tags"),
        Binding("s", "settings", "Settings"),
        Binding("o", "open_file", "Open file"),
        Binding("/", "focus_search", "Search"),
        # ranger-style navigation: h/l move between the tag/file panes (l on
        # the file table opens, same as ranger entering/opening a listing),
        # j/k move the cursor, g/G jump to the top/bottom of whichever pane
        # is focused. Plain letters, so they only fire when a List/DataTable
        # has focus -- typing in the search Input isn't affected, since
        # Input consumes its own character keys before they reach bindings.
        Binding("h", "nav_left", "Left pane", show=False),
        Binding("j", "nav_down", "Down", show=False),
        Binding("k", "nav_up", "Up", show=False),
        Binding("l", "nav_right", "Right pane / open", show=False),
        Binding("g", "nav_top", "Top", show=False),
        Binding("G", "nav_bottom", "Bottom", show=False),
        # Manual corrections for the selected tag's file list (file pane only):
        # y/n override the model's decision for the highlighted file, u reverts
        # it to auto. R re-runs one whole tag across every file, skipping manual.
        Binding("y", "mark_correct", "Correct", show=True),
        Binding("n", "mark_incorrect", "Incorrect", show=True),
        Binding("u", "clear_manual", "Clear", show=True),
        Binding("R", "retag_tag", "Retag", show=True),
        Binding("F", "finetune", "Finetune", show=True),
        Binding("H", "toggle_hidden", "Hidden", show=True),
        Binding("M", "toggle_rejected", "Rejected", show=True),
        # Reorder tags in the sidebar (tag list focused): J/K move the
        # highlighted tag down/up, within its visible/hidden group.
        Binding("J", "move_tag_down", "Move tag down", show=False),
        Binding("K", "move_tag_up", "Move tag up", show=False),
        Binding("U", "undo", "Undo", show=True),
    ]

    def __init__(self):
        super().__init__()
        from .tuitheme import apply as _apply_theme
        _apply_theme(self)
        self.config = load_config()
        self.current_tag: str | None = None
        self.current_files: list[tuple[str, float, str]] = []
        self.show_hidden = False
        # When true, the file list also shows files the user manually marked as
        # NOT this tag (normally below threshold and therefore invisible), so a
        # wrong click can be spotted and cleared with `u`.
        self.show_rejected = False
        # Reversible actions (manual marks, tag edits/reorder) push an inverse
        # here; `U` (or clicking the footer item) undoes the most recent.
        self._undo_stack: list[tuple[str, callable]] = []

    def _push_undo(self, label: str, undo_fn) -> None:
        self._undo_stack.append((label, undo_fn))
        if len(self._undo_stack) > 100:
            self._undo_stack.pop(0)

    def action_undo(self) -> None:
        while self._undo_stack:
            label, undo_fn = self._undo_stack.pop()
            try:
                undo_fn()
            except Exception as e:
                self.notify(f"Undo failed: {e}", severity="error", timeout=8)
                continue
            self.notify(f"Undid: {label}")
            return
        self.notify("Nothing to undo.")

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="main"):
            yield ListView(id="tag-list")
            with Vertical(id="file-panel"):
                yield Static("", id="file-header", markup=False)
                yield Input(placeholder="filter files...", id="search")
                yield DataTable(id="file-table")
            with Vertical(id="preview-pane"):
                # markup=False: file contents/paths are shown literally and can
                # never be interpreted as Rich markup (which crashed on real
                # files containing "[...]").
                yield Static("", id="preview-caption", markup=False)
                yield Static("", id="preview", markup=False)
                if _HAVE_IMAGE:
                    yield ImagePreview(id="preview-image")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#file-table", DataTable)
        # source and confidence on the LEFT, path last (gets the remaining
        # width). Compact headers keep the two narrow columns from eating the
        # panel.
        table.add_column("src", width=6)
        table.add_column("conf", width=5)
        table.add_column("path")
        table.cursor_type = "row"
        self.refresh_tag_list()
        self.query_one("#tag-list", ListView).focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.action_open_file()

    def action_nav_down(self) -> None:
        focused = self.focused
        if isinstance(focused, (ListView, DataTable)):
            focused.action_cursor_down()

    def action_nav_up(self) -> None:
        focused = self.focused
        if isinstance(focused, (ListView, DataTable)):
            focused.action_cursor_up()

    def action_nav_top(self) -> None:
        focused = self.focused
        if isinstance(focused, ListView):
            if focused.children:
                focused.index = 0
        elif isinstance(focused, DataTable):
            if focused.row_count:
                focused.cursor_coordinate = focused.cursor_coordinate.__class__(0, 0)

    def action_nav_bottom(self) -> None:
        focused = self.focused
        if isinstance(focused, ListView):
            if focused.children:
                focused.index = len(focused.children) - 1
        elif isinstance(focused, DataTable):
            if focused.row_count:
                focused.cursor_coordinate = focused.cursor_coordinate.__class__(focused.row_count - 1, 0)

    def action_nav_left(self) -> None:
        file_table = self.query_one("#file-table", DataTable)
        if self.focused is file_table:
            self.query_one("#tag-list", ListView).focus()

    def action_nav_right(self) -> None:
        tag_list = self.query_one("#tag-list", ListView)
        file_table = self.query_one("#file-table", DataTable)
        if self.focused is tag_list:
            tag_list.action_select_cursor()  # load files for the highlighted tag
            file_table.focus()
        elif self.focused is file_table:
            self.action_open_file()

    def _highlighted_file(self) -> str | None:
        table = self.query_one("#file-table", DataTable)
        if table.cursor_row is None or table.row_count == 0:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    async def _apply_manual(self, assigned: bool | None) -> None:
        """Set (or clear, with None) the user's own decision for the highlighted
        file under the selected tag. Stored in the DB and in the file's own
        metadata, and never overwritten by indexing/retagging afterwards."""
        if self.focused is not self.query_one("#file-table", DataTable):
            return
        if self.current_tag in (None, UNTAGGED):
            self.notify("Select a specific tag first (not 'untagged').", severity="warning")
            return
        path = self._highlighted_file()
        if path is None:
            return
        tag = self.current_tag
        with db.connect() as conn:
            previous = db.manual_decision(conn, path, tag)  # None / True / False
            if assigned is None:
                db.clear_manual_decision(conn, path, tag)
            else:
                db.set_manual_decision(conn, path, tag, assigned)
            manual = db.manual_decisions_for_file(conn, path)
            tags = {
                t for t, prob, _ in db.file_tag_rows(conn, path)
                if prob >= self.config.threshold
            }
        # xattr writes can block for a long time on a network mount (sshfs).
        # They're best-effort metadata, so keep them off the UI thread or the
        # whole TUI freezes while tagging.
        if self.config.write_xattrs:
            p = Path(path)
            await asyncio.to_thread(xattr_sync.write_tags, p, tags)
            await asyncio.to_thread(xattr_sync.write_manual, p, manual)
        what = "cleared" if assigned is None else ("correct" if assigned else "incorrect")
        self.notify(f"'{tag}': marked {Path(path).name} {what}.")

        def undo() -> None:
            with db.connect() as conn2:
                if previous is None:
                    db.clear_manual_decision(conn2, path, tag)
                else:
                    db.set_manual_decision(conn2, path, tag, previous)
                manual2 = db.manual_decisions_for_file(conn2, path)
                tags2 = {
                    t for t, prob, _ in db.file_tag_rows(conn2, path)
                    if prob >= self.config.threshold
                }
            if self.config.write_xattrs:
                xattr_sync.write_tags(Path(path), tags2)
                xattr_sync.write_manual(Path(path), manual2)
            self.load_files_for_tag(tag)

        self._push_undo(f"mark of {Path(path).name} for '{tag}'", undo)
        self.load_files_for_tag(tag)

    async def action_mark_correct(self) -> None:
        await self._apply_manual(True)

    async def action_mark_incorrect(self) -> None:
        await self._apply_manual(False)

    async def action_clear_manual(self) -> None:
        await self._apply_manual(None)

    def action_retag_tag(self) -> None:
        if self.current_tag in (None, UNTAGGED):
            self.notify("Select a specific tag to retag.", severity="warning")
            return
        self.run_retag(self.current_tag)

    @work(exclusive=True)
    async def run_retag(self, tag_name: str) -> None:
        """Re-run one whole tag across every indexed file, skipping the pairs
        the user answered by hand (see indexer.run_index's only_tag)."""
        self.notify(f"Retagging '{tag_name}' across all files (manual decisions kept)...")
        try:
            progress = await run_index(self.config, only_tag=tag_name)
        except Exception as e:  # surfaces a bad backend/config clearly
            self.notify(f"Retag failed: {e}", severity="error", timeout=10)
            return
        self.notify(
            f"Retag '{tag_name}': {progress.done}/{progress.total} files, "
            f"{progress.tagged} tagged, {progress.errors} errors."
        )
        self.refresh_tag_list()
        if self.current_tag:
            self.load_files_for_tag(self.current_tag)

    def action_finetune(self) -> None:
        """Open the fine-tuning screen. Defaults to pooling corrections from
        every tag (the recommended scope); a single tag can be chosen there."""
        self.open_finetune()

    @work
    async def open_finetune(self) -> None:
        activated = await self.push_screen_wait(FineTuneScreen(self.config))
        if activated:
            self.refresh_tag_list()
            if self.current_tag:
                self.load_files_for_tag(self.current_tag)

    def refresh_tag_list(self) -> None:
        lv = self.query_one("#tag-list", ListView)
        lv.clear()
        with db.connect() as conn:
            counts = dict(db.tag_counts(conn, self.config.threshold))
            untagged_count = len(db.untagged_files(conn, self.config.threshold))
        visible = [t for t in self.config.tags if not t.hidden]
        hidden = [t for t in self.config.tags if t.hidden]
        for t in visible:
            lv.append(ListItem(Label(f"{t.name} ({counts.get(t.name, 0)})"), name=t.name))
        if hidden and self.show_hidden:
            # A non-selectable separator, then the hidden tags, so they stay
            # fully usable but out of the way of the everyday list.
            lv.append(ListItem(Label("── hidden ──"), name=None))
            for t in hidden:
                lv.append(ListItem(Label(f"{t.name} ({counts.get(t.name, 0)})"), name=t.name))
        lv.append(ListItem(Label(f"{UNTAGGED} ({untagged_count})"), name=UNTAGGED))

    def action_toggle_hidden(self) -> None:
        self.show_hidden = not self.show_hidden
        self.refresh_tag_list()
        self.notify("Showing hidden tags" if self.show_hidden else "Hidden tags are hidden")

    def action_toggle_rejected(self) -> None:
        self.show_rejected = not self.show_rejected
        self.load_files_for_tag(self.current_tag)
        self.notify(
            "Showing files you marked as NOT this tag (press u to undo one)"
            if self.show_rejected
            else "Hiding manually-rejected files"
        )

    def _selected_tag_item(self) -> ListItem | None:
        lv = self.query_one("#tag-list", ListView)
        if self.focused is not lv:
            return None
        if lv.index is None or not (0 <= lv.index < len(lv.children)):
            return None
        item = lv.children[lv.index]
        return item if item.name not in (None, UNTAGGED) else None

    def action_move_tag_up(self) -> None:
        self._move_tag(-1)

    def action_move_tag_down(self) -> None:
        self._move_tag(1)

    def _move_tag(self, direction: int) -> None:
        """Swap the highlighted tag with the nearest tag in the same
        visible/hidden group, then persist the new order. Moving past a tag of
        the other group is skipped so the reordering stays intuitive (a visible
        tag never jumps over a hidden one into the hidden section)."""
        item = self._selected_tag_item()
        if item is None:
            return
        name = item.name
        tags = self.config.tags
        i = next((k for k, t in enumerate(tags) if t.name == name), None)
        if i is None:
            return
        group = tags[i].hidden
        j = i + direction
        while 0 <= j < len(tags) and tags[j].hidden != group:
            j += direction
        if not (0 <= j < len(tags)):
            self.notify("Already at the edge of that group.", severity="warning")
            return
        before = list(tags)
        tags.insert(j, tags.pop(i))
        save_config(self.config)
        self.refresh_tag_list()

        def undo() -> None:
            self.config.tags = before
            save_config(self.config)
            self.refresh_tag_list()

        self._push_undo(f"reorder of '{name}'", undo)
        # The list rebuild lands on the next refresh, so re-select the moved
        # tag after that rather than against the not-yet-updated children.
        self.call_after_refresh(self._select_tag_in_list, name)

    def _select_tag_in_list(self, name: str) -> None:
        lv = self.query_one("#tag-list", ListView)
        for idx, child in enumerate(lv.children):
            if child.name == name:
                lv.index = idx
                break
        lv.focus()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        name = event.item.name
        if name is None:  # the "── hidden ──" separator
            return
        self.current_tag = name
        self.load_files_for_tag(name)

    def load_files_for_tag(self, tag: str | None, filter_text: str = "") -> None:
        table = self.query_one("#file-table", DataTable)
        header = self.query_one("#file-header", Static)
        table.clear()
        if tag is None:
            header.update("no tag selected")
            return
        with db.connect() as conn:
            if tag == UNTAGGED:
                paths = db.untagged_files(conn, self.config.threshold)
                rows = [(p, 0.0, "auto") for p in paths]
            else:
                rows = db.files_for_tag(conn, tag, self.config.threshold)
                if self.show_rejected:
                    have = {p for p, _, _ in rows}
                    rows = rows + [
                        r for r in db.manual_rejections_for_tag(conn, tag) if r[0] not in have
                    ]
        self.current_files = rows
        shown = 0
        for path, prob, source in rows:
            if filter_text and filter_text.lower() not in path.lower():
                continue
            table.add_row(
                self._source_cell(source, prob),
                self._conf_cell(prob),
                self._path_cell(path),
                key=path,
            )
            shown += 1
        suffix = f" · filter “{filter_text}”" if filter_text else ""
        extra = " · showing rejections" if self.show_rejected and tag != UNTAGGED else ""
        header.update(f"{tag}  ·  {shown} file{'s' if shown != 1 else ''}{suffix}{extra}")

    def _source_cell(self, source: str, prob: float) -> Text:
        if source == "manual":
            if prob >= self.config.threshold:
                return Text("•M", style="bold yellow")   # manually assigned
            return Text("•R", style="bold red")          # manually rejected
        return Text(" auto", style="dim")

    @staticmethod
    def _conf_cell(prob: float) -> Text:
        pct = f"{prob * 100:3.0f}%"
        style = "green" if prob >= 0.8 else ("yellow" if prob >= 0.5 else "dim")
        return Text(pct, style=style)

    # Longest path shown in the file list. Longer ones keep a leading ellipsis;
    # it's fine if this cuts the filename too (the full path is in the preview
    # caption), so the limit can stay small to keep the column narrow.
    PATH_MAX_LEN = 32

    @classmethod
    def _path_cell(cls, path: str) -> Text:
        full = str(Path(path))
        if len(full) > cls.PATH_MAX_LEN:
            # Keep the tail (filename and its immediate parent), mark the cut.
            shown = "…" + full[-(cls.PATH_MAX_LEN - 1):]
        else:
            shown = full
        # Dim the directory, keep the filename readable -- easier to scan than a
        # wall of identical long paths.
        if "/" in shown:
            i = shown.rfind("/")
            return Text.assemble((shown[: i + 1], "dim"), (shown[i + 1:], ""))
        return Text(shown)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search":
            self.load_files_for_tag(self.current_tag, event.value)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key is None:
            return
        path = event.row_key.value
        p = Path(path)
        caption = self.query_one("#preview-caption", Static)
        text = self.query_one("#preview", Static)
        img = self.query_one("#preview-image", ImagePreview) if _HAVE_IMAGE else None

        with db.connect() as conn:
            tags = db.all_tags_scored(conn, path)
        matching = {k: v for k, v in tags.items() if v >= self.config.threshold}
        tag_line = ", ".join(f"{k}={v:.2f}" for k, v in sorted(matching.items(), key=lambda x: -x[1])) or "(none)"

        kind = preview_mod.classify(p)
        image_to_show: Path | None = None
        summary = ""
        body = ""

        if kind == "image":
            size = preview_mod.image_size(p)
            if size:
                image_to_show = p
                summary = f"image {size[0]}x{size[1]}"
            else:
                body = "(not a readable image)"
        elif kind == "video":
            summary = "video: " + preview_mod.media_info(p)
            image_to_show = preview_mod.video_thumbnail(p)
            if image_to_show is None:
                body = summary + "\n(no ffmpeg thumbnail available)"
        elif kind == "audio":
            body = "audio: " + preview_mod.media_info(p)
        elif kind == "pdf":
            try:
                mb = p.stat().st_size / 1e6
            except OSError:
                mb = 0.0
            body = f"PDF ({mb:.1f} MB)\n(no page preview -- install poppler-utils for one)"
        elif kind == "archive":
            body = preview_mod.archive_listing(p)
        elif kind == "document":
            extracted = preview_mod.document_text(p)
            body = extracted or "(could not extract text from this document)"
        elif kind == "text":
            body = preview_mod.text_preview(p)
        else:
            body = "(binary file -- no preview)"

        # Both preview widgets are created with markup=False, so arbitrary file
        # content and paths are shown literally. (rich.markup.escape is NOT
        # relied on here: in this rich version it leaves '[' unescaped, so a
        # file containing e.g. "[&selection=...]]" still crashed the parser.)
        caption.update(
            f"{path}\ntags: {tag_line}" + (f"\n{summary}" if summary else "")
        )

        if image_to_show is not None and img is not None:
            try:
                img.image = image_to_show
                img.display = True
                text.display = False
                return
            except Exception:
                pass  # fall through to the text body
        if img is not None:
            img.display = False
        text.display = True
        text.update(body or "(no preview)")

    def action_focus_search(self) -> None:
        self.query_one("#search", Input).focus()

    def action_open_file(self) -> None:
        table = self.query_one("#file-table", DataTable)
        if table.cursor_row is None or table.row_count == 0:
            return
        row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        path = row_key.value
        opener = "xdg-open" if sys.platform.startswith("linux") else "open"
        subprocess.Popen([opener, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def action_settings(self) -> None:
        self.open_settings()

    @work
    async def open_settings(self) -> None:
        await self.push_screen_wait(SettingsScreen(self.config))

    def action_manage_tags(self) -> None:
        self.open_manage_tags()

    @work
    async def open_manage_tags(self) -> None:
        before = list(self.config.tags)
        changed = await self.push_screen_wait(ManageTagsScreen(self.config))
        if changed:
            # The selected tag may have been renamed or deleted; drop a stale
            # selection so the file pane doesn't keep showing a tag that's gone.
            if self.current_tag and self.current_tag != UNTAGGED and not any(
                t.name == self.current_tag for t in self.config.tags
            ):
                self.current_tag = None
                self.load_files_for_tag(None)
            self.refresh_tag_list()
            self.notify("Tags updated. Press 'r' to re-index for the changed tags.")

            def undo() -> None:
                self.config.tags = before
                save_config(self.config)
                self.refresh_tag_list()

            self._push_undo("tag changes", undo)

    def action_reindex(self) -> None:
        self.run_indexing()

    def _show_scan_progress(self, count: int) -> None:
        # Put it in the top header too, since that's always visible even when
        # the file pane is empty.
        self.sub_title = f"scanning… {count} files"
        self.query_one("#file-header", Static).update(f"scanning… {count} files found")

    @work(exclusive=True)
    async def run_indexing(self) -> None:
        self.sub_title = "scanning…"
        self.notify("Scanning files... (a network mount can make this slow)", timeout=6)

        def on_progress(p: IndexProgress) -> None:
            if p.scanning:
                # Scan runs in a worker thread -> marshal back to the UI thread.
                try:
                    self.call_from_thread(self._show_scan_progress, p.total)
                except Exception:
                    pass
            elif p.done % 25 == 0 or p.done == p.total:
                # Indexing runs on the event loop; direct update, throttled.
                self.sub_title = f"indexing {p.done}/{p.total}"

        try:
            progress = await run_index(self.config, on_progress)
        except Exception as e:  # surfaces auth/config errors clearly
            self.sub_title = ""
            self.notify(f"Indexing failed: {e}", severity="error", timeout=10)
            return
        self.sub_title = f"indexed {progress.done}/{progress.total}"
        self.notify(
            f"Indexed {progress.done}/{progress.total} files, "
            f"{progress.tagged} newly tagged, {progress.errors} errors."
        )
        if progress.jev_skipped_no_key:
            self.notify(
                "No API key set -- only local extension/keyword rules were used. "
                "Press 's' to add your TypeSafe key.",
                severity="warning",
                timeout=8,
            )
        if progress.cyclic_tag_names:
            self.notify(
                "requires/excludes among these tags form a cycle and were ignored: "
                f"{', '.join(progress.cyclic_tag_names)}",
                severity="warning",
                timeout=10,
            )
        self.refresh_tag_list()
        if self.current_tag:
            self.load_files_for_tag(self.current_tag)
        else:
            self.query_one("#file-header", Static).update("no tag selected")


def main() -> None:
    TagBrowserApp().run()


if __name__ == "__main__":
    main()
