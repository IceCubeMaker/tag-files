"""Config default creation, parsing and save/load round-trip in an isolated dir."""

import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="tagbrowser-test-config-")
os.environ["TAGBROWSER_CONFIG_DIR"] = str(Path(_TMP) / "config")
os.environ["TAGBROWSER_DATA_DIR"] = str(Path(_TMP) / "data")

from tagbrowser.config import (  # noqa: E402  (env must be set first)
    CONFIG_PATH,
    DEFAULT_CONFIG,
    ensure_config,
    load_config,
    save_config,
)


class EnsureConfigTest(unittest.TestCase):
    def test_writes_default_config_private(self):
        path = ensure_config()
        self.assertEqual(path, CONFIG_PATH)
        self.assertTrue(path.exists())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIn("[[tags]]", path.read_text())

    def test_does_not_clobber_existing_config(self):
        ensure_config()
        CONFIG_PATH.write_text(DEFAULT_CONFIG + "\n# marker\n")
        ensure_config()
        self.assertIn("# marker", CONFIG_PATH.read_text())


class LoadConfigTest(unittest.TestCase):
    def test_defaults(self):
        CONFIG_PATH.write_text(DEFAULT_CONFIG)
        cfg = load_config()
        self.assertEqual(cfg.backend, "jev")
        self.assertAlmostEqual(cfg.threshold, 0.4)
        self.assertGreater(len(cfg.tags), 0)
        self.assertTrue(cfg.write_xattrs)

    def test_roots_default_to_home(self):
        CONFIG_PATH.write_text(DEFAULT_CONFIG)
        self.assertEqual(load_config().root_paths, [Path.home()])

    def test_round_trip(self):
        CONFIG_PATH.write_text(DEFAULT_CONFIG)
        cfg = load_config()
        cfg.threshold = 0.77
        cfg.backend = "laya"
        save_config(cfg)
        again = load_config()
        self.assertAlmostEqual(again.threshold, 0.77)
        self.assertEqual(again.backend, "laya")


if __name__ == "__main__":
    unittest.main()
