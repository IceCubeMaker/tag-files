# tagfiles

Tag-first GUI file manager. `tagfiles` opens its own chromeless Qt window (PySide6
WebEngine) onto a loopback server (`tagfiles.py`, stdlib only) that exits when the
window closes. `tagfiles --serve` runs just the server.

```bash
nix run github:IceCubeMaker/tag-files#tagfiles
```

- Nodes: **tags** (yours, nestable `A/B`), **smart** tags (type/recent/size), **folders** (real dirs).
  All share one icon; click filters (AND/any), Ctrl-click excludes, a file has one folder, many tags.
- Drag files onto a tag to tag them, onto a folder to move them.
- Archives (zip/7z/rar/tar.*) extract in place via 7z: double-click, Enter, or the Extract button.
- Colours: `~/.config/theme/colors.json`, polled so a theme change cross-fades live.
- State: `~/.local/share/tagfiles/tags.json`; roots/ignore: `~/.config/tagfiles/config.json`
  (`{"roots": ["~"], "ignore": ["dirname"]}`). Hidden files/dirs and mount points are never indexed.
- Dev: `TAGFILES_ROOTS=/some/dir TAGFILES_STATE=/tmp/x TAGFILES_RUNTIME=/tmp/x/rt.json python3 tagfiles.py --serve`.
