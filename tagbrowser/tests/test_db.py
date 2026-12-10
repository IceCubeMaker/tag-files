"""Index database: schema creation, upserts, and manual-decision stickiness."""

import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="tagbrowser-test-db-")
os.environ["TAGBROWSER_CONFIG_DIR"] = str(Path(_TMP) / "config")
os.environ["TAGBROWSER_DATA_DIR"] = str(Path(_TMP) / "data")

from tagbrowser import db  # noqa: E402  (env must be set first)


class DbTest(unittest.TestCase):
    def setUp(self):
        with db.connect() as conn:
            conn.execute("DELETE FROM file_tags")
            conn.execute("DELETE FROM files")
            conn.execute("DELETE FROM extracted_text")

    def test_schema_is_idempotent(self):
        with db.connect() as conn:
            for _ in range(3):
                db._migrate(conn)
            self.assertEqual(db.indexed_paths(conn), [])

    def test_upsert_and_read_back(self):
        with db.connect() as conn:
            db.upsert_file(conn, "/x/a.jpg", 1.0, 100, 2.0)
            db.upsert_file(conn, "/x/a.jpg", 3.0, 200, 4.0)
            self.assertEqual(db.get_file_state(conn, "/x/a.jpg"), (3.0, 200))
            self.assertEqual(db.indexed_paths(conn), ["/x/a.jpg"])

    def test_tag_scores(self):
        with db.connect() as conn:
            db.upsert_file(conn, "/x/a.jpg", 1.0, 100, 2.0)
            db.set_file_tag_scores(conn, "/x/a.jpg", {"Image": 0.9, "Video": 0.0})
            rows = {
                tag: prob for tag, prob, _source in db.file_tag_rows(conn, "/x/a.jpg")
            }
            self.assertAlmostEqual(rows["Image"], 0.9)
            self.assertAlmostEqual(rows["Video"], 0.0)

    def test_manual_decision_beats_auto_scores(self):
        with db.connect() as conn:
            db.upsert_file(conn, "/x/a.jpg", 1.0, 100, 2.0)
            db.set_manual_decision(conn, "/x/a.jpg", "Image", assigned=False)
            db.set_file_tag_scores(conn, "/x/a.jpg", {"Image": 0.99})
            self.assertEqual(db.manual_decision(conn, "/x/a.jpg", "Image"), False)
            rows = {tag: prob for tag, prob, _s in db.file_tag_rows(conn, "/x/a.jpg")}
            self.assertAlmostEqual(rows["Image"], 0.0)

    def test_prune_missing(self):
        with db.connect() as conn:
            db.upsert_file(conn, "/x/gone.jpg", 1.0, 1, 1.0)
            db.upsert_file(conn, "/x/kept.jpg", 1.0, 1, 1.0)
            self.assertEqual(db.prune_missing(conn, {"/x/kept.jpg"}), 1)
            self.assertEqual(db.indexed_paths(conn), ["/x/kept.jpg"])


if __name__ == "__main__":
    unittest.main()
