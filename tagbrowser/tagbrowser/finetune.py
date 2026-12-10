from __future__ import annotations

import json
import random
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import Config, TEXT_EXTENSIONS
from .indexer import read_snippet


def _state_for(path_str: str, config: Config) -> dict:
    """The same shape the indexer sends the model at runtime, so training and
    inference see identical inputs."""
    p = Path(path_str)
    state: dict = {"filename": p.name, "path": path_str}
    if p.suffix.lower() in TEXT_EXTENSIONS:
        snippet = read_snippet(p, config.max_file_size, config.snippet_chars)
        if snippet:
            state["content"] = snippet
    return state


def build_cases(config: Config, tag_name: str | None = None) -> list[dict]:
    """Turn the user's manual yes/no corrections into fine-tuning cases.

    One case per file, each carrying every manual tag decision for that file
    as a `noul` question -- exactly the question text the runtime uses.
    """
    descriptions = {t.name: t.description for t in config.tags}
    with db.connect() as conn:
        decisions = db.all_manual_decisions(conn)
    if tag_name is not None:
        decisions = [d for d in decisions if d[1] == tag_name]

    by_path: dict[str, dict] = {}
    for path_str, tag, assigned in decisions:
        case = by_path.setdefault(path_str, {"state": _state_for(path_str, config), "questions": {}, "gold": {}})
        case["questions"][tag] = {
            "type": "noul",
            "instructions": f"This file matches the tag '{tag}': {descriptions.get(tag, '')}",
        }
        case["gold"][tag] = {
            "type": "noul",
            "noul": 1.0 if assigned else 0.0,
            "label": "true" if assigned else "false",
        }
    return list(by_path.values())


def _split(cases: list[dict], val_fraction: float, seed: int) -> tuple[list[dict], list[dict]]:
    rng = random.Random(seed)
    shuffled = list(cases)
    rng.shuffle(shuffled)
    n_val = max(1, round(len(shuffled) * val_fraction)) if len(shuffled) > 1 else 0
    return shuffled[n_val:], shuffled[:n_val]


def create_session(config: Config, tag_name: str | None = None, val_fraction: float = 0.2) -> Path:
    """Write a self-contained fine-tuning session directory and return it.

    Layout:
        train.jsonl / val.jsonl   cases: {state, questions, gold}
        session.json              metadata + the exact run command
        train_laya.py             the portable trainer (also in the package)
        README.md                 how to run it, and where to put the result
    """
    cases = build_cases(config, tag_name)
    if not cases:
        scope = f"tag '{tag_name}'" if tag_name else "any tag"
        raise ValueError(
            f"No manual corrections for {scope} yet -- mark files correct/incorrect "
            "in the TUI (y/n) first."
        )

    positives = sum(1 for c in cases for g in c["gold"].values() if g["noul"] >= 0.5)
    negatives = sum(1 for c in cases for g in c["gold"].values() if g["noul"] < 0.5)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    session = Path(config.finetune_dir).expanduser() / f"{stamp}-{tag_name or 'all'}"
    session.mkdir(parents=True, exist_ok=True)

    train, val = _split(cases, val_fraction, seed=42)
    for name, rows in (("train.jsonl", train), ("val.jsonl", val)):
        with (session / name).open("w", encoding="utf-8") as f:
            for case in rows:
                f.write(json.dumps(case, ensure_ascii=False) + "\n")

    out_dir = Path(config.models_dir).expanduser() / f"{stamp}-{tag_name or 'all'}"
    trainer = Path(__file__).with_name("finetune_train.py")
    shutil.copyfile(trainer, session / "train_laya.py")

    base = config.laya_finetuned or config.laya_model
    command = f"python train_laya.py --session {session} --out {out_dir} --base {config.laya_model}"
    meta = {
        "created": stamp,
        "tag": tag_name or "all",
        "base_model": config.laya_model,
        "cases": len(cases),
        "train_cases": len(train),
        "val_cases": len(val),
        "positives": positives,
        "negatives": negatives,
        "output_model_dir": str(out_dir),
        "command": command,
    }
    (session / "session.json").write_text(json.dumps(meta, indent=2) + "\n")

    (session / "README.md").write_text(
        f"""# tagbrowser fine-tuning session

Created: {stamp}
Scope:   {tag_name or 'all tags'}
Cases:   {len(cases)} files ({positives} positive, {negatives} negative labels)

This directory is self-contained. To train (on a machine with a real GPU, or
a cloud box -- the reference recipe is 2xT4, ~5 min; a single 4 GB laptop GPU
is not enough for a full fine-tune):

    pip install laya torch transformers
    {command}

Then point tagbrowser at the result and restart its worker:

    tagbrowser finetune-use {out_dir}

`tagbrowser finetune-use` sets `laya_finetuned` in the config, so tagbrowser's
own worker loads this checkpoint. Nothing else on the machine is touched: the
model lives under tagbrowser's `models_dir`, never the shared Hugging Face
cache, so other programs using stock Laya are unaffected. Run
`tagbrowser finetune-use --clear` to go back to the base model.

Inputs are the `noul` questions the runtime itself asks, and the labels are
your manual y/n corrections -- so the fine-tuned model is trained on exactly
the decisions it will be asked to make.
"""
    )
    return session
