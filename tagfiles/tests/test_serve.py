"""Smoke test for the tagfiles server: start it, page + API over loopback, stop it."""

import http.cookiejar
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "tagfiles.py"


class ServeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="tagfiles-test-"))
        root = cls.tmp / "files"
        root.mkdir()
        (root / "a.txt").write_text("hello")
        runtime = cls.tmp / "rt.json"
        env = dict(
            os.environ,
            TAGFILES_ROOTS=str(root),
            TAGFILES_STATE=str(cls.tmp / "state"),
            TAGFILES_RUNTIME=str(runtime),
        )
        cls.proc = subprocess.Popen(
            [sys.executable, "-I", str(SCRIPT), "--serve"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.time() + 20
        cls.info = None
        while time.time() < deadline and cls.info is None:
            if cls.proc.poll() is not None:
                raise RuntimeError("server exited: " + cls.proc.stderr.read().decode())
            try:
                cls.info = json.loads(runtime.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.05)
        if cls.info is None:
            raise RuntimeError("server did not write its runtime file")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.info["port"], path)

    def test_page_loads_after_token_handshake(self):
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        with opener.open(self.url("/?t=" + self.info["token"]), timeout=10) as r:
            body = r.read()
            self.assertEqual(r.status, 200)
        self.assertIn(b"<html", body.lower())

    def test_api_rejects_missing_token(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(self.url("/api/ping"), timeout=10)
        self.assertEqual(cm.exception.code, 403)

    def test_api_ping_ok(self):
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        opener.open(self.url("/?t=" + self.info["token"]), timeout=10).close()
        with opener.open(self.url("/api/ping"), timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertIsInstance(json.loads(r.read()), dict)


if __name__ == "__main__":
    unittest.main()
