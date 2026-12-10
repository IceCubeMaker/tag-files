# tag-files

Browse files by **tag** instead of by folder. Two independent frontends, one idea:

| package | what | stack |
|---|---|---|
| **`tagbrowser`** | TUI file browser; tags come from free offline rules (extension, MIME type, path segment, size, age, executable bit) and, for whatever those can't resolve, from a decision model (hosted Jev/OpenRouter, or the local open-weights Laya) | Python, textual |
| **`tagfiles`** | GUI file manager; tags and folders are the same kind of node, drag-and-drop tagging, archive extraction in place, live theme | Python (stdlib server) + PySide6/Qt WebEngine |

They share the concept, not the code: `tagbrowser` keeps an SQLite index and
writes tags into the files' own `user.xdg.tags` xattr; `tagfiles` keeps a small
JSON store. Use either.

## Install

```bash
nix run github:IceCubeMaker/tag-files#tagbrowser
nix run github:IceCubeMaker/tag-files#tagfiles

nix profile install github:IceCubeMaker/tag-files#tagbrowser
```

Or from a checkout:

```bash
nix build .#tagbrowser && ./result/bin/tagbrowser --help
nix build .#tagfiles   && ./result/bin/tagfiles --serve   # or no args for the window
```

Plain Python also works: `pip install ./tagbrowser` (needs textual, textual-image,
pillow, httpx, tomli_w) and `python3 tagfiles/tagfiles.py` (stdlib; the GUI window
additionally needs PySide6).

## Use

```bash
tagbrowser index      # build/refresh the index under ~/.local/share/tagbrowser
tagbrowser tui        # browse by tag; 's' = settings, y/n = correct a tag
tagfiles              # the GUI
```

- `tagbrowser` config: `~/.config/tagbrowser/config.toml` (created on first run)
- `tagfiles` state: `~/.local/share/tagfiles/tags.json`, roots in
  `~/.config/tagfiles/config.json`
- Each subdirectory's README documents its own keys, backends and files.

## Layout

```
tagbrowser/   the TUI package (pyproject.toml, tagbrowser/, tests/, README)
tagfiles/     the GUI (tagfiles.py, index.html, tagfiles.svg, tests/, README)
flake.nix     packages.tagbrowser, packages.tagfiles, checks, devShell
```

## Tests

```bash
nix develop -c bash -c 'cd tagbrowser && python -m unittest discover -s tests'
cd tagfiles && python3 -m unittest discover -s tests    # stdlib only
```

CI runs both, plus `nix build .#tagbrowser` and an evaluation of the (heavy,
Qt-WebEngine) `tagfiles` derivation.

## License

MIT.
