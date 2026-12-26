import contextlib
import fcntl
import io
import os
from pathlib import Path
import plistlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from rwmn import __main__ as cli
from rwmn.api import MarginNote, Problem, Reader, download, identifier, loopback
from rwmn.matching import PassageIndex
from rwmn.sync import open_document


class Matcher(unittest.TestCase):
    def test_markup_and_entities(self):
        index = PassageIndex("<head>ignore</head><p>A&amp;B <em>in</em> C.</p><script>C.</script>")
        self.assertEqual(index.match("A&B in C."), "A&B in C.")
        self.assertIsNone(index.match("ignore"))

    def test_offset_back_to_original_pdf(self):
        self.assertEqual(PassageIndex("oﬃce  manipu-\n lation").match("office manipulation"),
                         "oﬃce  manipu-\n lation")

    def test_invisible_characters(self):
        self.assertEqual(PassageIndex("a\u200bb\xadcd").match("abcd"), "a\u200bb\xadcd")

    def test_unsafe_matches(self):
        for source, quote in [("aaa", "aa"), ("ﬂ", "l"), ("2²", "22"), ("ONE", "one"),
                              ("1.23", "1.24"), ("text", " "), ("", "a")]:
            with self.subTest(source=source):
                self.assertIsNone(PassageIndex(source).match(quote))

    def test_chinese_text(self):
        self.assertEqual(PassageIndex("<p>深度阅读</p>").match("深度阅读"), "深度阅读")


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_missing_flag_migrates_existing_database_once(self):
        old = sqlite3.connect(self.home / "sync.sqlite3")
        old.executescript("""
            CREATE TABLE docs(reader TEXT PRIMARY KEY, filename TEXT NOT NULL UNIQUE,
                              book TEXT UNIQUE, opened INTEGER DEFAULT 0);
            INSERT INTO docs VALUES('r', 'a.pdf', 'old-book', 1);
        """)
        old.close()
        for _ in range(2):
            db = cli.database(self.home)
            try:
                row = db.execute("SELECT reader, book, opened, missing FROM docs").fetchone()
                self.assertEqual(tuple(row), ("r", "old-book", 1, 0))
            finally:
                db.close()

    def test_private_config_and_credentials(self):
        with patch.object(cli, "HOME", self.home), patch.dict(os.environ, {}, clear=True), \
                patch.object(cli.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", return_value="http://localhost:8666"), \
                patch("getpass.getpass", side_effect=["reader-key", "mn-key"]):
            self.assertEqual(cli.main(["configure"]), 0)
            conf = self.home / "config.json"
            self.assertEqual(conf.stat().st_mode & 0o777, 0o600)
            reader, mn = cli.clients(conf)
            self.assertEqual(reader.auth, "Token reader-key")
            self.assertEqual(mn.auth, "Bearer mn-key")
            conf.chmod(0o644)
            with self.assertRaises(Problem):
                cli.clients(conf)

    def test_overlap_prevented(self):
        with (self.home / "run.lock").open("a") as stream, patch.object(cli, "HOME", self.home), \
                contextlib.redirect_stderr(io.StringIO()):
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.assertEqual(cli.main(["status"]), 1)

    def test_launchd_lifecycle(self):
        target = self.home / "LaunchAgents" / "demo.plist"
        with patch.object(cli.sys, "platform", "darwin"), patch.object(cli, "PLIST", target), \
                patch.object(cli, "HOME", self.home), patch.object(cli.subprocess, "run") as run:
            run.return_value.returncode = 0
            cli.service(True)
            spec = plistlib.loads(target.read_bytes())
            self.assertEqual(spec["StartInterval"], 300)
            self.assertEqual(spec["ProgramArguments"][1:], ["-m", "rwmn", "sync"])
            self.assertNotIn("EnvironmentVariables", spec)
            self.assertEqual(run.call_args.args[0][1], "bootstrap")
            cli.service(False)
            self.assertEqual(run.call_args.args[0][1], "bootout")
            self.assertFalse(target.exists())

    def test_open_argument_handling(self):
        path = self.home / "a b $(echo hello).epub"
        with patch("rwmn.sync.sys.platform", "darwin"), patch("rwmn.sync.subprocess.run") as run:
            open_document(path)
            run.assert_called_once_with(["/usr/bin/open", "-a", "MarginNote 5", str(path)], check=True)

    def test_local_only(self):
        self.assertEqual(loopback("http://localhost:8000/bridge/v1/"), "http://localhost:8000/bridge/v1")
        for url in ["http://localhost.evil:123", "https://example.org:999", "http://127.0.0.1:0",
                    "http://localhost:70000", "http://localhost:999?x", "http://localhost:80/a",
                    "http://localhost:8000@evil.org", None]:
            with self.subTest(url=url), self.assertRaises(Problem):
                loopback(url)

    def test_invalid_ids(self):
        for value in ["../file", "evil/path", "..", "a?b", "a\nb", "", None]:
            with self.assertRaises(Problem):
                identifier(value)

    def test_raw_restrictions(self):
        for url in ["", None, "http://host/doc", "file:///private/path"]:
            with self.assertRaises(Problem):
                download(url, io.BytesIO())
        for limit, length in [(2, 5), (10, 20)]:
            response = io.BytesIO(b"12345")
            response.status = 200
            response.headers = {"Content-Length": str(length)}
            with patch("rwmn.api._opener.open", return_value=response), self.assertRaises(Problem):
                download("https://example.invalid", io.BytesIO(), limit)

    def test_repeated_cursor(self):
        reader = Reader("test")
        with patch.object(reader, "call", return_value=(200, {"nextPageCursor": "x", "results": []})):
            with self.assertRaises(Problem):
                list(reader.list())

    def test_excerpt_pages(self):
        mn = MarginNote("http://localhost:8000", "test")
        pages = [{"bookmd5": "book", "items": [{"noteid": "a"}], "nextCursor": "1", "truncated": True},
                 {"bookmd5": "book", "items": [{"noteid": "b"}], "nextCursor": None}]
        with patch.object(mn, "call", side_effect=pages) as call:
            rows, truncated = mn.excerpts("book")
            self.assertEqual([item["noteid"] for item in rows], ["a", "b"])
            self.assertFalse(truncated)
            self.assertEqual(call.call_args.kwargs["query"]["cursor"], 1)

    def test_stalled_excerpt_cursor(self):
        mn = MarginNote("http://localhost:8000", "test")
        page = {"bookmd5": "book", "items": [], "nextCursor": 1}
        with patch.object(mn, "call", return_value=page), self.assertRaises(Problem):
            mn.excerpts("book")

    def test_throttle(self):
        reader = Reader("test")
        with patch("rwmn.api.request"), patch("rwmn.api.time.monotonic", return_value=25), \
                patch("rwmn.api.time.sleep") as sleep:
            reader.call("list")
            reader.call("list")
            sleep.assert_called_once()
            self.assertAlmostEqual(sleep.call_args.args[0], 1.3)
