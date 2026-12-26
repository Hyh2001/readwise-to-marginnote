"""Exercise both HTTP clients, real SQLite, file staging and the CLI without accounts."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, HTTPServer
from zipfile import ZipFile

from rwmn import __main__ as cli
from rwmn import api, sync


def epub():
    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", "<container/>")
    return data.getvalue()


PDF = b"%PDF-1.7\n% synthetic fixture\n%%EOF\n"
TEXT = "A difficult passage about manipulation."
COMMENT = "Check the method."
HTML = "<p>A dif<strong>ficult</strong> passage about manipulation.</p><p>Again. Again.</p>"


class FakeAPI(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, data, status=200):
        raw = json.dumps(data).encode() if isinstance(data, dict) else data
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        state = self.server.state
        path = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(path.query).items()}
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        auth = self.headers.get("Authorization")
        route = path.path
        state.calls.append((self.command, route, q, body, auth))
        if route.startswith("/source/"):
            return self.respond(state.files[route.split("/")[-1]])
        if route == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/source/pdf")
            self.end_headers()
            return
        expected = "Token reader-key" if route.startswith("/api/") else "Bearer mn-key"
        if auth != expected:
            return self.respond({}, 401)
        if route in state.failure:
            return self.respond(state.error_body, state.failure[route])
        if route == "/api/v3/list/":
            rid = q.get("id")
            if rid in state.highlights:
                return self.respond({"results": [state.highlights[rid]]})
            if not rid:
                if "tag" in q and "pageCursor" not in q:
                    return self.respond({"results": [{"id": "x", "category": "article"},
                                                     {"id": "pdf", "category": "pdf"}],
                                         "nextPageCursor": "cursor/+"})
                return self.respond({"results": [{"id": "epub", "category": "epub"}]})
            doc = {"id": rid, "title": "../../Test/Book", "category": rid}
            if q.get("withRawSourceUrl") == "true":
                doc["raw_source_url"] = "https://storage.example/source/" + rid
            if q.get("withHtmlContent") == "true":
                doc["html_content"] = state.html
            return self.respond({"results": [doc]})
        if route == "/bridge/v1/status":
            return self.respond({"bridgeApiVersion": "0.91"})
        if route == "/bridge/v1/search":
            matches = [{"title": f"_.._Test_Book - {q['q']}", "bookmd5": "mn-" + q["q"]}]
            return self.respond({"documents": matches if state.indexed else []})
        if route.endswith("/excerpts"):
            return self.respond({"items": state.excerpts, "truncated": state.truncated,
                                 "bookmd5": route.split("/")[-2]})
        if route == "/bridge/v1/notes/batch-get":
            return self.respond({"items": [dict(state.card, noteid=k) for k in body["noteIds"]]})
        if route.endswith("/comments"):
            return self.respond({"comments": [{"text": "fallback"}]})
        if route == "/api/v3/save/":
            for existing in state.highlights.values():
                if existing["parent_id"] == body["parent_id"] and existing["content"] == body["content"]:
                    return self.respond({"id": existing["id"]}, 200)
            hid = "h" + str(len(state.highlights))
            state.highlights[hid] = dict(body, id=hid, category="highlight", notes="", tags={})
            return self.respond({"id": hid}, 201)
        if route.startswith("/api/v3/update/"):
            hid = route.split("/")[-2]
            state.highlights[hid].update(body)
            return self.respond({"id": hid})
        self.respond({}, 404)

    do_PATCH = do_POST = do_GET


class Flow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeAPI)
        cls.url = "http://127.0.0.1:" + str(cls.server.server_port)
        cls.worker = Thread(target=cls.server.serve_forever, daemon=True)
        cls.worker.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.worker.join()
        cls.server.server_close()

    def setUp(self):
        self.server.state = self
        self.calls, self.highlights, self.failure = [], {}, {}
        self.error_body = {"error": "not logged"}
        self.files = {"pdf": PDF, "epub": epub()}
        self.html, self.truncated, self.indexed = HTML, False, True
        self.excerpts = [{"noteid": "n1", "cardNoteId": "c1",
                          "text": "A diﬃcult passage about manipu-\nlation."}]
        self.card = {"texts": [{"noteid": "n1", "excerpt": True, "text": self.excerpts[0]["text"]}],
                     "found": True, "hashtags": ["#control", "control", "论文"],
                     "comments": [{"text": COMMENT}, {"text": "second"}, {"text": ""}]}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.opened = []
        original = api._opener.open

        def local(url, **kwargs):
            if isinstance(url, str):
                url = url.replace("https://storage.example", self.url)
            target = url if isinstance(url, str) else url.full_url
            if not target.startswith(self.url + "/"):
                raise AssertionError("Unexpected network request")
            return original(url, **kwargs)

        for p in (patch.object(cli, "HOME", self.home),
                  patch.object(api.Reader, "base", self.url + "/api/v3"),
                  patch.object(api._opener, "open", local),
                  patch.object(sync, "open_document", self.opened.append),
                  patch.object(api.time, "sleep"),
                  patch.dict(os.environ, READWISE_TOKEN="reader-key",
                             MARGINNOTE_TOKEN="mn-key", MARGINNOTE_URL=self.url)):
            p.start()
            self.addCleanup(p.stop)

    def cmd(self, *args, code=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = cli.main(args)
        self.assertEqual(result, code, output.getvalue())
        return output.getvalue()

    def prepare(self):
        result = self.cmd("import", "--id", "pdf")
        self.assertIn("pdf linked", result)

    def test_both_formats_manual_then_auto(self):
        self.cmd("doctor")
        self.cmd("import", "--tag", "study")
        self.assertEqual([p.read_bytes() for p in self.opened], [PDF, self.files["epub"]])
        self.assertTrue(all(p.parent == self.home / "files" for p in self.opened))
        self.assertTrue(any(q.get("pageCursor") == "cursor/+" for _, _, q, _, _ in self.calls))
        self.assertTrue(all(auth is None for _, path, _, _, auth in self.calls if "/source/" in path))
        self.assertFalse(self.highlights)
        self.assertIn('"synced": 2', self.cmd("sync"))
        self.assertEqual({h["parent_id"] for h in self.highlights.values()}, {"pdf", "epub"})
        for h in self.highlights.values():
            self.assertEqual(h["notes"], COMMENT + "\n\nsecond")
            self.assertEqual(h["tags"], ["control", "论文"])
            self.assertEqual(h["content"], TEXT)
        self.assertTrue(any(body == {"comments": True, "noteIds": ["c1"]}
                            for _, _, _, body, _ in self.calls))
        self.assertEqual(sum(m == "PATCH" for m, *_ in self.calls), 2)
        self.assertIn("synced 2", self.cmd("status"))

    def test_full_passage_survives_preview(self):
        self.prepare()
        passage = ("The passage has a distinctive beginning followed by a second clause "
                   "explaining why the final words of this long highlight matter.")
        self.html = f"<p>{passage}</p>"
        self.excerpts[0]["text"] = passage[:80]
        self.card["texts"][0]["text"] = passage
        self.cmd("sync")
        self.assertEqual(self.highlights["h0"]["content"], passage)
        self.cmd("sync")
        self.assertEqual(sum(path.endswith("/save/") for _, path, *_ in self.calls), 1)

    def test_shared_card_with_identical_previews(self):
        self.prepare()
        prefix = "Shared introduction " * 4
        passages = [prefix + "first ending.", prefix + "second ending."]
        self.html = "".join(f"<p>{text}</p>" for text in passages)
        self.excerpts = [{"noteid": n, "cardNoteId": "c1", "text": prefix} for n in ("n1", "n2")]
        self.card["texts"] = [
            {"noteid": "n2", "excerpt": True, "text": passages[1]},
            {"noteid": "n1", "excerpt": True, "text": passages[0]},
        ]
        self.cmd("sync")
        self.assertEqual([h["content"] for h in self.highlights.values()], passages)

    def test_missing_or_partial_text_retries_without_sending_preview(self):
        self.prepare()
        full = self.card["texts"][0]
        for parts in ([], [dict(full, noteid="other")], [dict(full, excerpt=False)],
                      [dict(full, textTruncated=True)], [full, full]):
            with self.subTest(parts=parts):
                self.card["texts"] = parts
                self.assertIn("text_unavailable", self.cmd("sync", code=1))
                self.assertFalse(self.highlights)
        self.card["texts"] = [full]
        self.assertIn('"synced": 1', self.cmd("sync"))

    def add_copy(self, note="n2"):
        self.excerpts.append(dict(self.excerpts[0], noteid=note))
        self.card["texts"].append(dict(self.card["texts"][0], noteid=note, text=TEXT))

    def test_duplicate_passage_across_ids_and_runs(self):
        self.prepare()
        self.add_copy()
        self.assertIn('"would_submit": 1', self.cmd("sync", "--dry-run"))
        self.assertFalse(self.highlights)
        self.assertIn('"synced": 1', self.cmd("sync"))
        self.add_copy("n3")
        self.assertNotIn("would_submit", self.cmd("sync", "--dry-run"))
        self.cmd("sync")
        self.assertIn("existing 2", self.cmd("status"))
        self.assertEqual(sum(path.endswith("/save/") for _, path, *_ in self.calls), 1)
        self.assertEqual(sum(m == "PATCH" for m, *_ in self.calls), 1)

    def test_duplicate_passage_metadata_retry(self):
        self.prepare()
        self.add_copy()
        self.failure["/api/v3/update/h0/"] = 503
        self.cmd("sync", code=1)
        self.failure.clear()
        self.cmd("sync")
        self.assertEqual(self.highlights["h0"]["notes"], COMMENT + "\n\nsecond")
        self.assertEqual(sum(path.endswith("/save/") for _, path, *_ in self.calls), 1)

    def test_duplicate_passage_rejected_then_retried_once(self):
        self.prepare()
        self.add_copy()
        self.failure["/api/v3/save/"] = 400
        self.cmd("sync")
        self.assertIn("rejected 2", self.cmd("status"))
        self.failure.clear()
        self.cmd("sync", "--retry")
        self.assertEqual(sum(path.endswith("/save/") for _, path, *_ in self.calls), 2)
        self.assertIn("existing 1", self.cmd("status"))

    def test_inline_excerpt_survives_different_host_id(self):
        self.prepare()
        self.excerpts[0]["texts"] = self.card["texts"]
        self.card["texts"] = [dict(self.card["texts"][0], noteid="other")]
        self.cmd("sync")
        self.assertEqual(self.highlights["h0"]["content"], TEXT)
        self.assertTrue(any(q.get("pagination") == "1" and q.get("fields") == "texts"
                            for _, path, q, *_ in self.calls if path.endswith("/excerpts")))

    def test_only_standalone_known_hashtags_are_removed(self):
        self.prepare()
        keep = ["see #control", "#other", "control", "#control plus text", "#control\nbody"]
        self.card["comments"] = [{"text": t} for t in [" #control ", *keep, "#论文"]]
        self.cmd("sync")
        self.assertEqual(self.highlights["h0"]["notes"], "\n\n".join(keep))
        self.assertEqual(self.highlights["h0"]["tags"], ["control", "论文"])

    def test_tag_only_comment_omits_notes(self):
        self.prepare()
        self.card["comments"] = [{"text": "#control"}]
        self.cmd("sync")
        self.assertEqual([body for method, _, _, body, _ in self.calls if method == "PATCH"],
                         [{"tags": ["control", "论文"]}])

    def test_duplicate_cards_combine_distinct_annotations(self):
        self.prepare()
        self.add_copy()
        self.excerpts[1]["cardNoteId"] = "c2"
        other = dict(self.card, noteid="c2", hashtags=["#more"],
                     comments=[{"text": COMMENT}, {"text": "#more"}, {"text": "extra"}])
        with patch.object(api.MarginNote, "cards", return_value=[dict(self.card, noteid="c1"), other]):
            self.cmd("sync")
        self.assertEqual(self.highlights["h0"]["notes"], COMMENT + "\n\nsecond\n\nextra")
        self.assertEqual(self.highlights["h0"]["tags"], ["control", "论文", "more"])

    def test_repeat_edit_and_delete(self):
        self.prepare()
        self.cmd("sync")
        self.excerpts[0]["text"] = "edited"
        self.card["comments"] = []
        self.calls.clear()
        self.cmd("import", "--id", "pdf")
        self.cmd("sync")
        self.excerpts.clear()
        self.cmd("sync")
        self.assertEqual(len(self.opened), 1)
        self.assertTrue(all(m == "GET" and p.endswith("/excerpts") for m, p, *_ in self.calls))
        self.assertIn(COMMENT, self.highlights["h0"]["notes"])

    def test_existing_reader_highlight_never_modified(self):
        self.prepare()
        self.highlights["prior"] = dict(id="prior", parent_id="pdf", content=TEXT, notes="mine")
        self.assertIn("existing", self.cmd("sync"))
        self.assertEqual(self.highlights["prior"]["notes"], "mine")
        self.assertEqual([b for _, p, _, b, _ in self.calls if p.endswith("/save/")],
                         [{"parent_id": "pdf", "content": TEXT}])
        self.assertFalse(any(m == "PATCH" for m, *_ in self.calls))

    def test_dry_run_and_document_scope(self):
        self.cmd("import", "--tag", "study")
        self.assertIn('"would_submit": 2', self.cmd("sync", "--dry-run"))
        self.assertFalse(self.highlights)
        self.cmd("sync", "--id", "epub")
        self.assertEqual(self.highlights["h0"]["parent_id"], "epub")
        self.cmd("sync", "--id", "unknown", code=1)

    def test_recovery_after_failure(self):
        self.prepare()
        self.failure["/api/v3/update/h0/"] = 503
        self.cmd("sync", code=1)
        self.assertIn("metadata", self.cmd("status"))
        self.failure.clear()
        self.card["comments"] = []
        self.cmd("sync")
        self.assertIn(COMMENT, self.highlights["h0"]["notes"])
        self.assertEqual(sum(path.endswith("/save/") for _, path, *_ in self.calls), 1)

    def test_intervening_reader_note(self):
        self.prepare()
        self.failure["/api/v3/update/h0/"] = 503
        self.cmd("sync", code=1)
        self.failure.clear()
        self.highlights["h0"]["notes"] = "user edited"
        self.assertIn("protected", self.cmd("sync"))
        self.assertEqual(self.highlights["h0"]["notes"], "user edited")

    def test_nontext_and_binary(self):
        self.prepare()
        self.excerpts.extend([{"text": ""}, {"text": None}])
        self.card["texts"] = []
        self.card["parts"] = [{"kind": "excerpt_image", "excerpt": True}]
        self.assertIn("skipped_media", self.cmd("sync"))
        self.assertFalse(self.highlights)

    def test_comments_fallback(self):
        self.prepare()
        del self.card["comments"]
        self.cmd("sync")
        self.assertEqual(self.highlights["h0"]["notes"], "fallback")

    def test_plain_text_only(self):
        self.prepare()
        self.card.update(hashtags=[], comments=[])
        self.cmd("sync")
        self.assertFalse(any(m == "PATCH" for m, *_ in self.calls))
        self.assertIn("synced 1", self.cmd("status"))

    def test_ambiguous_queue(self):
        self.prepare()
        self.excerpts[0]["text"] = self.card["texts"][0]["text"] = "Again."
        self.cmd("sync")
        self.assertIn("unmatched", self.cmd("status"))
        self.html = "Again."
        self.cmd("sync")
        self.assertFalse(self.highlights)
        self.cmd("sync", "--retry")
        self.assertEqual(len(self.highlights), 1)

    def test_bad_passage_review(self):
        self.prepare()
        self.failure["/api/v3/save/"] = 400
        self.assertIn("rejected", self.cmd("sync"))
        self.failure.clear()
        self.cmd("sync")
        self.assertFalse(self.highlights)
        self.cmd("sync", "--retry")
        self.assertIn("synced", self.cmd("status"))

    def test_offline_then_rate_limit(self):
        self.prepare()
        for path, code in [("/bridge/v1/documents/mn-pdf/excerpts", 401),
                           ("/api/v3/save/", 429), ("/api/v3/save/", 503)]:
            self.failure = {path: code}
            self.assertIn(str(code), self.cmd("sync", code=1))
            self.assertFalse(self.highlights)
        self.failure.clear()
        self.assertIn("synced", self.cmd("sync"))

    def test_missing_text(self):
        self.prepare()
        self.html = ""
        self.cmd("sync", code=1)
        self.assertFalse(self.highlights)

    def test_incomplete_result(self):
        self.prepare()
        self.truncated = True
        self.card["found"] = False
        result = self.cmd("sync", code=1)
        self.assertIn("truncated", result)
        self.assertIn("card_unavailable", result)
        self.assertFalse(self.highlights)

    def mark_deleted(self, book="mn-pdf"):
        self.failure[f"/bridge/v1/documents/{book}/excerpts"] = 404
        self.error_body = {"error": {"code": "DOCUMENT_NOT_FOUND"}}
        self.indexed = False

    def test_missing_is_previewed_then_paused_and_other_docs_continue(self):
        self.cmd("import", "--tag", "study")
        self.mark_deleted()
        self.assertIn('"missing": 1', self.cmd("sync", "--dry-run"))
        self.assertNotIn("pdf missing", self.cmd("status"))
        self.assertIn('"missing": 1', self.cmd("sync"))
        self.assertIn("pdf missing", self.cmd("status"))
        self.assertEqual([h["parent_id"] for h in self.highlights.values()], ["epub"])
        self.calls.clear()
        self.assertIn('"missing": 1', self.cmd("sync", "--id", "pdf"))
        self.assertFalse(self.calls)
        self.cmd("import", "--tag", "study")
        self.assertEqual(len(self.opened), 2)

    def test_transient_errors_and_empty_excerpts_never_pause(self):
        self.prepare()
        for code, reason in [(404, "ROUTE_NOT_FOUND"), (503, "DOCUMENT_NOT_FOUND"),
                             (401, "UNAUTHORIZED"), (404, None)]:
            self.failure["/bridge/v1/documents/mn-pdf/excerpts"] = code
            self.error_body = {"error": {"code": reason}} if reason else b"not JSON"
            self.cmd("sync", code=1)
            self.assertNotIn("pdf missing", self.cmd("status"))
        self.failure.clear()
        self.excerpts.clear()
        self.cmd("sync")
        self.assertNotIn("pdf missing", self.cmd("status"))

    def test_reimport_after_delete_preserves_history_with_new_ids(self):
        self.prepare()
        self.cmd("sync")
        self.mark_deleted()
        self.cmd("sync")
        self.assertIn("pending", self.cmd("reimport", "--id", "pdf"))
        self.assertEqual(self.opened, [self.opened[0]] * 2)
        self.assertEqual(sum(p.startswith("/source/") for _, p, *_ in self.calls), 1)
        self.cmd("link", "pdf", "new-book")
        self.excerpts[0]["noteid"] = self.card["texts"][0]["noteid"] = "new-note"
        self.cmd("sync")
        self.assertEqual(sum(p.endswith("/save/") for _, p, *_ in self.calls), 1)
        self.assertIn("synced 1", self.cmd("status"))
        self.assertIn("existing 1", self.cmd("status"))
        self.assertIn("pdf new-book", self.cmd("status"))

    def test_reimport_checks_for_restored_book_and_never_opens_active_copy(self):
        self.prepare()
        self.cmd("reimport", "--id", "pdf")
        self.mark_deleted()
        self.cmd("sync")
        self.failure.clear()
        self.cmd("reimport", "--id", "pdf")
        self.assertIn("pdf mn-pdf", self.cmd("status"))
        self.assertEqual(len(self.opened), 1)
        self.cmd("reimport", "--id", "unknown", code=1)

    def test_reimport_before_sync_redownloads_missing_cache_and_relinks(self):
        self.cmd("import", "--id", "epub")
        self.opened[0].unlink()
        self.mark_deleted("mn-epub")
        self.assertIn("pending", self.cmd("reimport", "--id", "epub"))
        self.assertEqual(self.opened[1].read_bytes(), self.files["epub"])
        self.failure.clear()
        self.indexed = True
        self.assertIn('"synced": 1', self.cmd("sync"))
        self.assertIn("epub mn-epub", self.cmd("status"))

    def test_reimport_handles_stale_search_during_indexing(self):
        self.prepare()
        self.mark_deleted()
        self.indexed = True
        self.assertIn("pending", self.cmd("reimport", "--id", "pdf"))
        self.assertIn('"pending": 1', self.cmd("sync"))
        self.failure.clear()
        self.assertIn('"synced": 1', self.cmd("sync"))
        self.assertEqual(len(self.opened), 2)

    def test_reimport_existing_replacement_or_ambiguous_matches(self):
        self.prepare()
        self.mark_deleted()
        matches = [{"title": self.opened[0].stem, "bookmd5": bid} for bid in ("a", "b")]
        with patch.object(api.MarginNote, "search", return_value=matches):
            self.cmd("reimport", "--id", "pdf", code=1)
            self.assertIn("pdf missing", self.cmd("status"))
            matches.pop()
            self.cmd("reimport", "--id", "pdf")
        self.assertIn("pdf a ", self.cmd("status"))
        self.assertEqual(len(self.opened), 1)

    def test_invalid_replacement_never_opens_or_unpauses(self):
        self.prepare()
        self.mark_deleted()
        self.opened[0].write_bytes(b"bad cache")
        self.files["pdf"] = b"bad replacement"
        self.cmd("reimport", "--id", "pdf", code=1)
        self.assertEqual(self.opened[0].read_bytes(), b"bad cache")
        self.assertEqual(len(self.opened), 1)
        self.assertIn("pdf missing", self.cmd("status"))

    def test_failed_reimport_stays_paused(self):
        self.prepare()
        self.mark_deleted()
        self.cmd("sync")
        with patch.object(sync, "open_document", side_effect=OSError):
            self.cmd("reimport", "--id", "pdf", code=1)
        self.assertIn("pdf missing", self.cmd("status"))
        self.calls.clear()
        self.cmd("sync")
        self.assertFalse(self.calls)

    def test_pause_before_metadata_retry_then_resume(self):
        self.prepare()
        self.failure["/api/v3/update/h0/"] = 503
        self.cmd("sync", code=1)
        self.failure.clear()
        self.mark_deleted()
        self.cmd("sync")
        self.assertFalse(self.highlights["h0"]["notes"])
        self.assertIn("metadata 1", self.cmd("status"))
        self.failure.clear()
        self.cmd("reimport", "--id", "pdf")
        self.cmd("sync")
        self.assertIn(COMMENT, self.highlights["h0"]["notes"])

    def test_delayed_index_recheck(self):
        self.indexed = False
        self.assertIn("pending", self.cmd("import", "--id", "pdf"))
        self.cmd("sync")
        self.assertFalse(self.highlights)
        self.indexed = True
        self.prepare()
        self.assertEqual(len(self.opened), 1)

    def test_manual_link_only_for_pending(self):
        self.indexed = False
        self.cmd("link", "pdf", "abc", code=1)
        self.cmd("import", "--tag", "pending")
        self.cmd("link", "pdf", "abc")
        self.cmd("link", "epub", "abc", code=1)
        self.cmd("link", "pdf", "different", code=1)
        self.cmd("sync")
        self.assertEqual(len(self.highlights), 1)

    def test_corrupt_sources_never_open(self):
        self.files = {"pdf": b"not a pdf", "epub": b"not a zip"}
        self.cmd("import", "--tag", "test", code=1)
        self.assertFalse(self.opened)
        self.assertFalse(list((self.home / "files").iterdir()))
        self.cmd("import", "--id", "article", code=1)

    def test_credentials_never_redirected(self):
        with self.assertRaises(api.RemoteError):
            api.request("example", self.url + "/redirect", "Token placeholder")
        self.assertEqual(len(self.calls), 1)

    def test_batch_limit(self):
        mn = api.MarginNote(self.url, "mn-key")
        self.assertEqual(len(list(mn.cards([str(i) for i in range(205)]))), 205)
        self.assertEqual([len(b["noteIds"]) for _, _, _, b, _ in self.calls], [100, 100, 5])

    def test_delayed_auto_link(self):
        self.indexed = False
        self.cmd("import", "--id", "pdf")
        self.assertIn("pending", self.cmd("sync"))
        self.indexed = True
        self.cmd("sync", "--dry-run")
        self.assertIn("pending", self.cmd("status"))
        self.assertIn("synced", self.cmd("sync"))
        self.assertEqual(len(self.opened), 1)

    def test_duplicate_note_in_source(self):
        self.prepare()
        self.excerpts *= 2
        self.cmd("sync")
        self.assertEqual(sum(p.endswith("/save/") for _, p, *_ in self.calls), 1)

    def test_mismatched_parent_never_patched(self):
        self.prepare()
        self.failure["/api/v3/update/h0/"] = 500
        self.cmd("sync", code=1)
        self.failure.clear()
        self.highlights["h0"]["parent_id"] = "other"
        self.calls.clear()
        self.cmd("sync", code=1)
        self.assertFalse(any(m == "PATCH" for m, *_ in self.calls))

    def test_search_and_listing(self):
        self.assertIn("mn-book", self.cmd("search", "book"))
        self.assertNotIn("article", self.cmd("list"))

    def test_ambiguous_title_never_links(self):
        matches = [{"title": "_.._Test_Book - pdf", "bookmd5": bid} for bid in ("a", "b")]
        with patch.object(api.MarginNote, "search", return_value=matches):
            self.assertIn("pending", self.cmd("import", "--id", "pdf"))
            self.cmd("sync")
        self.assertFalse(self.highlights)

    def test_search_title_without_reader_id_never_links(self):
        with patch.object(api.MarginNote, "search", return_value=[
                {"title": "_.._Test_Book", "bookmd5": "other"}]):
            self.assertIn("pending", self.cmd("import", "--id", "pdf"))
            self.cmd("sync")
        self.assertFalse(self.highlights)

    def test_new_excerpt_after_restart(self):
        self.prepare()
        self.cmd("sync")
        self.html += "<p>Fresh text!</p>"
        self.excerpts.append({"noteid": "n2", "text": "Fresh text!"})
        self.card["texts"] = [{"noteid": "n2", "excerpt": True, "text": "Fresh text!"}]
        self.assertIn('"synced": 1', self.cmd("sync"))
        self.assertEqual(len(self.highlights), 2)
