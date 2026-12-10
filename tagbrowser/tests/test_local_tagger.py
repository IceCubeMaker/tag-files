"""The free, offline rule engine: extension / keyword / size / age matching."""

import time
import unittest
from pathlib import Path

from tagbrowser.config import Tag
from tagbrowser.local_tagger import score_tag_locally, score_tags_locally

NOW = 1_750_000_000.0
DAY = 86_400.0


def score(path, tag, *, size=100, mtime=None, exe=False, snippet=None):
    return score_tag_locally(
        Path(path), snippet, tag, size, NOW if mtime is None else mtime, exe, now=NOW
    )


class LocalRulesTest(unittest.TestCase):
    def test_no_rules_returns_none(self):
        ai_tag = Tag("Anything", "an ai-only tag")
        self.assertIsNone(score("/x/a.jpg", ai_tag))

    def test_extension_match(self):
        tag = Tag("Image", "", extensions=[".jpg", ".png"])
        self.assertGreater(score("/x/a.JPG", tag), 0.5)
        self.assertEqual(score("/x/a.txt", tag), 0.0)

    def test_keyword_match_in_filename(self):
        tag = Tag("Invoice", "", keywords=["invoice", "receipt"])
        self.assertGreater(score("/x/2026-invoice.pdf", tag), 0.5)

    def test_size_bounds(self):
        tiny = Tag("Tiny", "", max_size_bytes=10)
        self.assertGreater(score("/x/a.bin", tiny, size=5), 0.0)
        self.assertEqual(score("/x/a.bin", tiny, size=5000), 0.0)

    def test_age_rule(self):
        recent = Tag("Recent", "", max_age_days=7)
        self.assertGreater(score("/x/a.txt", recent, mtime=NOW - DAY), 0.0)
        self.assertEqual(score("/x/a.txt", recent, mtime=NOW - 30 * DAY), 0.0)

    def test_executable_rule(self):
        tool = Tag("Tool", "", executable=True)
        self.assertGreater(score("/x/run", tool, exe=True), 0.0)
        self.assertEqual(score("/x/run", tool, exe=False), 0.0)

    def test_mixed_tags_split_resolved_and_unresolved(self):
        image = Tag("Image", "", extensions=[".jpg"])
        ai_tag = Tag("Family", "photos of family")
        resolved, unresolved = score_tags_locally(
            Path("/x/a.jpg"), None, [image, ai_tag], 100, NOW, False, now=NOW
        )
        self.assertIn("Image", resolved)
        self.assertEqual([t.name for t in unresolved], ["Family"])


if __name__ == "__main__":
    unittest.main()
