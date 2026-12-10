from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .config import CONFIG_PATH, ensure_config, load_config, save_config
from .indexer import IndexProgress, run_index, sync_all_xattrs


def cmd_index(_args: argparse.Namespace) -> None:
    config = load_config()
    if not config.tags:
        print(f"No tags configured. Edit {CONFIG_PATH} and add [[tags]] entries first.")
        sys.exit(1)

    def on_progress(p: IndexProgress) -> None:
        if p.scanning:
            print(f"\rScanning files... {p.total} found  ", end="", flush=True)
        else:
            print(f"\r{p.done}/{p.total} indexed, {p.tagged} tagged, {p.errors} errors  ", end="", flush=True)

    progress = asyncio.run(run_index(config, on_progress))
    print(f"\nDone: {progress.done}/{progress.total} files, {progress.tagged} newly tagged, {progress.errors} errors.")
    if progress.jev_skipped_no_key:
        print(
            "No TypeSafe API key found (config.api_key / TYPESAFE_API_KEY) -- "
            "only local extension/keyword rules were used. Run "
            "`tagbrowser set-key <key>` to enable Jev for the rest."
        )
    if progress.cyclic_tag_names:
        print(
            "Warning: requires/excludes among these tags form a cycle and were "
            f"ignored (evaluated with no gating instead): {', '.join(progress.cyclic_tag_names)}"
        )


def cmd_sync_xattrs(_args: argparse.Namespace) -> None:
    config = load_config()
    count = sync_all_xattrs(config)
    print(
        f"Wrote tags into extended attributes (user.xdg.tags) for {count} files. "
        "This only survives same-filesystem copies, `rsync -avX`, or `tar --xattrs` -- "
        "not FAT32/exFAT drives, zip files, or cloud-sync/email transfers."
    )


def cmd_set_key(args: argparse.Namespace) -> None:
    config = load_config()
    config.api_key = args.key
    save_config(config)
    print(f"API key saved to {CONFIG_PATH} (mode 600).")


def cmd_set_openrouter_key(args: argparse.Namespace) -> None:
    config = load_config()
    config.openrouter_api_key = args.key
    save_config(config)
    print(
        f"OpenRouter API key saved to {CONFIG_PATH} (mode 600). "
        "Set backend = \"openrouter\" (TUI: 's') to use it."
    )


def cmd_laya_prefetch(_args: argparse.Namespace) -> None:
    from .laya_client import LayaClient

    config = load_config()
    client = LayaClient(
        command=config.laya_worker,
        model=config.laya_model,
        subfolder=config.laya_subfolder,
        device=config.laya_device,
    )

    async def run() -> None:
        try:
            print(
                f"Loading Laya ({config.laya_model}"
                f"{'/' + config.laya_subfolder if config.laya_subfolder else ''}) "
                "-- first run downloads ~850 MB of weights..."
            )
            await client.warmup()
            print("Laya is ready and its weights are cached.")
        finally:
            await client.aclose()

    asyncio.run(run())


def cmd_retag(args: argparse.Namespace) -> None:
    config = load_config()
    if args.tag not in {t.name for t in config.tags}:
        print(f"No tag named {args.tag!r} in {CONFIG_PATH}.")
        sys.exit(1)

    def on_progress(p: IndexProgress) -> None:
        print(f"\r{p.done}/{p.total} files, {p.tagged} tagged, {p.errors} errors  ", end="", flush=True)

    progress = asyncio.run(run_index(config, on_progress, only_tag=args.tag))
    print(
        f"\nRetagged '{args.tag}': {progress.done}/{progress.total} files, "
        f"{progress.tagged} tagged, {progress.errors} errors. "
        "Manually-set files for this tag were left untouched."
    )


def cmd_export_labels(args: argparse.Namespace) -> None:
    """Dump every manual yes/no as JSONL -- the gold set for fine-tuning a
    local model later. One object per line:
    {"path", "tag", "tag_description", "assigned"}."""
    from . import db

    config = load_config()
    descriptions = {t.name: t.description for t in config.tags}
    with db.connect() as conn:
        rows = db.all_manual_decisions(conn)

    def line(path: str, tag: str, assigned: bool) -> str:
        return json.dumps(
            {
                "path": path,
                "tag": tag,
                "tag_description": descriptions.get(tag, ""),
                "assigned": assigned,
            }
        )

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            for path, tag, assigned in rows:
                f.write(line(path, tag, assigned) + "\n")
        print(f"Wrote {len(rows)} manual label(s) to {args.out}.")
    else:
        for path, tag, assigned in rows:
            print(line(path, tag, assigned))


def cmd_finetune(args: argparse.Namespace) -> None:
    from .finetune import create_session

    config = load_config()
    tag = None if args.tag in (None, "", "all") else args.tag
    try:
        session = create_session(config, tag)
    except ValueError as e:
        print(e)
        sys.exit(1)
    meta = json.loads((session / "session.json").read_text())
    print(f"Fine-tuning session ready: {session}")
    print(
        f"  {meta['train_cases']} train / {meta['val_cases']} val cases, "
        f"{meta['positives']} positive + {meta['negatives']} negative labels."
    )
    print("  Train it (on a machine with a real GPU):")
    print(f"    pip install laya torch transformers")
    print(f"    python {session}/train_laya.py --session {session} --out {meta['output_model_dir']}")
    print(f"  Then: tagbrowser finetune-use {meta['output_model_dir']}")


def cmd_finetune_use(args: argparse.Namespace) -> None:
    config = load_config()
    if args.clear:
        config.laya_finetuned = ""
        save_config(config)
        print("Cleared laya_finetuned -- tagbrowser will use the base model again.")
        return
    if not args.path:
        print("Pass a checkpoint directory (from train_laya.py --out), or --clear.")
        sys.exit(1)
    p = Path(args.path).expanduser()
    if not (p / "model.safetensors").exists() or not (p / "rl_agent_config.json").exists():
        print(f"{p} doesn't look like a Laya checkpoint (need model.safetensors + rl_agent_config.json).")
        sys.exit(1)
    config.laya_finetuned = str(p)
    save_config(config)
    print(
        f"tagbrowser will use the fine-tuned model at {p}.\n"
        "It is kept in tagbrowser's own models dir, so other programs using "
        "stock Laya are unaffected. Restart the TUI / next index to pick it up."
    )


def cmd_tui(_args: argparse.Namespace) -> None:
    from .tui import main as tui_main
    tui_main()


def cmd_config_path(_args: argparse.Namespace) -> None:
    ensure_config()
    print(CONFIG_PATH)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tagbrowser")
    parser.set_defaults(func=cmd_tui)
    sub = parser.add_subparsers(dest="command")

    p_index = sub.add_parser("index", help="Scan configured roots and tag files (local rules + the configured backend)")
    p_index.set_defaults(func=cmd_index)

    p_tui = sub.add_parser("tui", help="Launch the tag-based file browser")
    p_tui.set_defaults(func=cmd_tui)

    p_cfg = sub.add_parser("config-path", help="Print the config file path")
    p_cfg.set_defaults(func=cmd_config_path)

    p_key = sub.add_parser("set-key", help="Save your TypeSafe (Jev) API key into the config file")
    p_key.add_argument("key", help="API key from console.typesafe.ai/settings/keys")
    p_key.set_defaults(func=cmd_set_key)

    p_orkey = sub.add_parser(
        "set-openrouter-key",
        help="Save an OpenRouter API key (used by backend = \"openrouter\")",
    )
    p_orkey.add_argument("key", help="API key from openrouter.ai/keys (sk-or-v1-...)")
    p_orkey.set_defaults(func=cmd_set_openrouter_key)

    p_prefetch = sub.add_parser(
        "laya-prefetch",
        help="Load the local Laya model once to download/cache its weights (~850 MB)",
    )
    p_prefetch.set_defaults(func=cmd_laya_prefetch)

    p_retag = sub.add_parser(
        "retag",
        help="Re-run ONE tag across every file (keeps manual decisions, ignores its old auto ones)",
    )
    p_retag.add_argument("tag", help="Tag name to re-evaluate everywhere")
    p_retag.set_defaults(func=cmd_retag)

    p_export = sub.add_parser(
        "export-labels",
        help="Export your manual yes/no corrections as JSONL (fine-tuning data)",
    )
    p_export.add_argument("-o", "--out", help="Write to this file instead of stdout")
    p_export.set_defaults(func=cmd_export_labels)

    p_ft = sub.add_parser(
        "finetune",
        help="Build a self-contained fine-tuning session from your manual corrections",
    )
    p_ft.add_argument("tag", nargs="?", default="all", help="Tag to build a session for (default: all)")
    p_ft.set_defaults(func=cmd_finetune)

    p_ftu = sub.add_parser(
        "finetune-use",
        help="Use a tagbrowser-trained model (isolated from other Laya users)",
    )
    p_ftu.add_argument("path", nargs="?", help="Checkpoint dir from train_laya.py --out")
    p_ftu.add_argument("--clear", action="store_true", help="Revert to the base model")
    p_ftu.set_defaults(func=cmd_finetune_use)

    p_sync = sub.add_parser(
        "sync-xattrs",
        help="Backfill extended attributes for every already-indexed file (one-time catch-up)",
    )
    p_sync.set_defaults(func=cmd_sync_xattrs)

    return parser


def main() -> None:
    ensure_config()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
