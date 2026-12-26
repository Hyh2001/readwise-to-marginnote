"""Append-only document registration and highlight delivery."""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

from .api import DocumentNotFound, Problem, RemoteError, download, identifier, objects
from .matching import PassageIndex


def database(home):
    db = sqlite3.connect(home / "sync.sqlite3")
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS docs(
            reader TEXT PRIMARY KEY, filename TEXT NOT NULL UNIQUE,
            book TEXT UNIQUE, opened INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS highlights(
            reader TEXT REFERENCES docs(reader), note TEXT, stage TEXT NOT NULL,
            remote TEXT, payload TEXT, PRIMARY KEY(reader, note)
        );
        CREATE TABLE IF NOT EXISTS passages(
            reader TEXT REFERENCES docs(reader), digest BLOB NOT NULL,
            remote TEXT NOT NULL, PRIMARY KEY(reader, digest)
        );
    """)
    # Upgrade existing databases in place, preserving links and queued metadata.
    if "missing" not in {row["name"] for row in db.execute("PRAGMA table_info(docs)")}:
        with db:
            db.execute("ALTER TABLE docs ADD COLUMN missing INTEGER NOT NULL DEFAULT 0")
    return db


def valid_file(path, kind):
    if kind == "pdf":
        with path.open("rb") as stream:
            if b"%PDF-" not in stream.read(1024):
                return False
            stream.seek(max(0, path.stat().st_size - 2048))
            return b"%%EOF" in stream.read()
    try:
        with zipfile.ZipFile(path) as archive:
            with archive.open("mimetype") as stream:
                return (stream.read(64).strip() == b"application/epub+zip"
                        and "META-INF/container.xml" in archive.namelist())
    except (zipfile.BadZipFile, KeyError, RuntimeError):
        return False


def open_document(path):
    if sys.platform != "darwin":
        raise Problem("Opening a document requires macOS")
    subprocess.run(["/usr/bin/open", "-a", "MarginNote 5", str(path)], check=True)


def register(db, mn, reader_id, book):
    identifier(book)
    row = db.execute("SELECT book,missing FROM docs WHERE reader=?", (reader_id,)).fetchone()
    if row is None or (not row["missing"] and row["book"] not in (None, book)):
        raise Problem("Only pending or missing documents can be linked")
    mn.excerpts(book)  # Verify the book is reachable before enabling background sync.
    with db:
        try:
            db.execute("UPDATE docs SET book=?, missing=0 WHERE reader=?", (book, reader_id))
        except sqlite3.IntegrityError:
            raise Problem("This MarginNote book is already linked") from None


def auto_link(db, mn, doc, *, before_reimport=False):
    stem = Path(doc["filename"]).stem
    hits = mn.search(doc["reader"])
    matches = {identifier(hit.get("bookmd5")) for hit in hits
               if hit.get("title") in (stem, doc["filename"])}
    if before_reimport:
        # The search index can still contain the confirmed missing book.
        matches.discard(doc["book"])
        if len(matches) > 1:
            raise Problem("Multiple matching documents. Use search and link to select one")
    if len(matches) == 1:
        register(db, mn, doc["reader"], matches.pop())
        return True
    return False


def stage_file(folder, reader, rid, filename=None):
    item = reader.get(rid, withRawSourceUrl="true")
    kind = item.get("category")
    if kind not in {"pdf", "epub"}:
        raise Problem("Only PDFs and EPUBs can be imported")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if filename is None:
        title = re.sub(r"[^\w .-]", "_", item.get("title") or "Reader")[:55].strip(". ")
        while len(title.encode()) > 80:
            title = title[:-1]
        filename = f"{title or 'Reader'} - {rid}.{kind}"
        if (folder / filename).exists():
            raise Problem("Untracked local file already exists")
    elif Path(filename).suffix != "." + kind:
        raise Problem("Reader format changed")
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("wb") as stream:
            download(item.get("raw_source_url"), stream)
        if not valid_file(tmp, kind):
            raise Problem("Invalid or incomplete document")
        os.replace(tmp, folder / filename)
    finally:
        tmp.unlink(missing_ok=True)
    return filename


def mark_missing(db, rid):
    with db:
        db.execute("UPDATE docs SET missing=1 WHERE reader=?", (rid,))


def import_one(db, folder, reader, mn, rid, reopen=False, reimport=False):
    rid = identifier(rid)
    doc = db.execute("SELECT * FROM docs WHERE reader=?", (rid,)).fetchone()
    if reimport:
        if not doc:
            raise Problem("Unknown document. Use import for a new Reader ID")
        if doc["book"]:
            # The user may have restored the original since the last sync.
            try:
                mn.excerpts(doc["book"])
            except DocumentNotFound:
                mark_missing(db, rid)
            else:
                with db:
                    db.execute("UPDATE docs SET missing=0 WHERE reader=?", (rid,))
                return "linked" if doc["missing"] else "already linked"
        if auto_link(db, mn, doc, before_reimport=True):
            return "linked"
        reopen = True
    elif doc and doc["missing"]:
        return "missing (use reimport --id " + rid + ")"
    elif doc and doc["book"]:
        return "already linked"

    if not doc:
        filename = stage_file(folder, reader, rid)
        with db:
            db.execute("INSERT INTO docs(reader,filename) VALUES(?,?)", (rid, filename))
        doc = db.execute("SELECT * FROM docs WHERE reader=?", (rid,)).fetchone()
    if not doc["opened"] or reopen:
        path = folder / doc["filename"]
        if reimport and (not path.is_file() or not valid_file(path, path.suffix[1:])):
            stage_file(folder, reader, rid, doc["filename"])
        open_document(path)
        # Only a successful open can move a missing book back to pending.
        with db:
            db.execute("UPDATE docs SET opened=1, book=NULL, missing=0 WHERE reader=?", (rid,))
    try:
        if auto_link(db, mn, doc):
            return "linked"
    except DocumentNotFound:
        # A stale search hit is not proof that a pending import has failed.
        pass
    return "pending confirmation or indexing (retry import, or use search and link)"


def fields_for(card, *copies):
    comments, tags = {}, {}
    for source in (card, *copies):
        hashtags = source.get("hashtags")
        if not isinstance(hashtags, list) or not all(isinstance(tag, str) for tag in hashtags):
            raise Problem("Missing MarginNote hashtags")
        for tag in hashtags:
            tag = tag.strip().lstrip("#")
            if tag:
                tags[tag] = None
        for item in objects(source, "comments"):
            text = item.get("text")
            if (isinstance(text, str) and text.strip()
                    and item.get("type") not in {"practice", "image", "ink", "handwriting"}):
                comments[text.strip()] = None
    # MarginNote may also represent a tag as a standalone TextNote.
    for tag in tags:
        comments.pop("#" + tag, None)
    fields = {}
    if comments:
        fields["notes"] = "\n\n".join(comments)
    if tags:
        fields["tags"] = list(tags)
    return fields


def binary_only(card):
    media = any(p.get("excerpt") or p.get("kind") == "excerpt_image"
                for p in card.get("parts", []))
    return media and not any(t.get("excerpt") and t.get("text") for t in card.get("texts", []))


def excerpt_text(card, note):
    # The document list contains only a preview. A merged card can hold
    # several excerpts and comments, so match the original note ID exactly.
    matches = [part for part in card.get("texts", [])
               if part.get("excerpt") and part.get("noteid") == note]
    if len(matches) != 1 or matches[0].get("textTruncated"):
        return None
    text = matches[0].get("text")
    return text if isinstance(text, str) and text.strip() else None


class Sync:
    def __init__(self, db, reader, mn, dry=False):
        self.db, self.reader, self.mn, self.dry = db, reader, mn, dry
        self.counts = Counter()

    def record(self, key, stage, remote=None, payload=None):
        with self.db:
            self.db.execute("""INSERT OR REPLACE INTO highlights
                (reader,note,stage,remote,payload) VALUES(?,?,?,?,?)""",
                            (*key, stage, remote, payload))

    def metadata(self, key, remote, fields):
        # A previous PATCH might have succeeded before a timeout. Never
        # overwrite annotations or tags added meanwhile in Reader.
        current = self.reader.get(remote)
        if current.get("category") != "highlight" or current.get("parent_id") != key[0]:
            raise Problem("Reader highlight identity mismatch")
        if "notes" not in current or "tags" not in current:
            raise Problem("Cannot check existing metadata")
        if current["notes"] or current["tags"]:
            self.record(key, "protected", remote)
            self.counts["protected"] += 1
            return
        self.reader.annotate(remote, fields)
        self.record(key, "synced", remote)
        self.counts["synced"] += 1

    def send(self, rid, passage, sources):
        # Uniqueness is established by PassageIndex before grouping. Never
        # deduplicate on the document preview or across Reader documents.
        digest = hashlib.sha256(passage.encode()).digest()
        prior = self.db.execute("SELECT remote FROM passages WHERE reader=? AND digest=?",
                                (rid, digest)).fetchone()
        fields = fields_for(*sources.values()) if not prior else {}
        if self.dry:
            if not prior:
                self.counts["would_submit"] += 1
            return
        if prior:
            remote = prior["remote"]
            created = False
        else:
            try:
                created, remote = self.reader.create(rid, passage)
            except RemoteError as exc:
                if exc.code != 400:
                    raise
                with self.db:
                    self.db.executemany(
                        "INSERT OR REPLACE INTO highlights(reader,note,stage) VALUES(?,?,'rejected')",
                        ((rid, note) for note in sources))
                self.counts["rejected"] += len(sources)
                return

        # Save every source ID before the optional PATCH so a failure
        # leaves exactly one metadata retry with the original merged fields.
        primary = next(iter(sources)) if created else None
        aliases = [n for n in sources if n != primary]
        with self.db:
            if not prior:
                self.db.execute("INSERT INTO passages(reader,digest,remote) VALUES(?,?,?)",
                                (rid, digest, remote))
            if created:
                stage = "metadata" if fields else "synced"
                self.db.execute("""INSERT OR REPLACE INTO highlights
                    (reader,note,stage,remote,payload) VALUES(?,?,?,?,?)""",
                    (rid, primary, stage, remote, json.dumps(fields) if fields else None))
            self.db.executemany(
                "INSERT OR REPLACE INTO highlights(reader,note,stage,remote) VALUES(?,?,'existing',?)",
                ((rid, note, remote) for note in aliases))
        if aliases:
            self.counts["existing"] += len(aliases)
        if created and fields:
            self.metadata((rid, primary), remote, fields)
        elif created:
            self.counts["synced"] += 1

    def document(self, doc, retry):
        rid = doc["reader"]
        if doc["missing"]:
            self.counts["missing"] += 1
            return
        # Check existence before retrying any queued Reader writes.
        try:
            excerpts, truncated = self.mn.excerpts(doc["book"])
        except DocumentNotFound:
            if not self.dry:
                mark_missing(self.db, rid)
            self.counts["missing"] += 1
            return
        known = {row["note"]: row for row in self.db.execute(
            "SELECT * FROM highlights WHERE reader=?", (rid,))}
        for row in known.values():
            if row["stage"] == "metadata":
                if self.dry:
                    self.counts["metadata_pending"] += 1
                else:
                    self.metadata((rid, row["note"]), row["remote"], json.loads(row["payload"]))
        if truncated:
            self.counts["truncated"] += 1
        fresh = {}
        for item in excerpts:
            if not isinstance(item.get("text"), str) or not item["text"].strip():
                continue
            note = identifier(item.get("noteid"))
            if note in known and not (retry and known[note]["stage"] in ("unmatched", "rejected")):
                continue
            fresh[note] = item
        if not fresh:
            return
        hosts = {n: identifier(item.get("cardNoteId") or n) for n, item in fresh.items()}
        cards = {c["noteid"]: c for c in self.mn.cards(hosts.values())}
        parent = self.reader.get(rid, withHtmlContent="true")
        if parent.get("category") != Path(doc["filename"]).suffix[1:]:
            raise Problem("Reader format changed")
        html = parent.get("html_content")
        if not isinstance(html, str) or not html.strip():
            raise Problem("Reader text unavailable. No highlights sent")
        index = PassageIndex(html)
        groups = {}
        for note, cid in hosts.items():
            key = (rid, note)
            if cid not in cards:
                self.counts["card_unavailable"] += 1
                continue
            card = cards[cid]
            text = excerpt_text(fresh[note], note) or excerpt_text(card, note)
            if text is None and binary_only(card):
                self.counts["skipped_media"] += 1
                continue
            if text is None:
                self.counts["text_unavailable"] += 1
                continue
            passage = index.match(text)
            if passage is None:
                if not self.dry:
                    self.record(key, "unmatched")
                self.counts["unmatched"] += 1
                continue
            groups.setdefault(passage, {})[note] = card
        for passage, sources in groups.items():
            self.send(rid, passage, sources)

    def run(self, retry=False, only=None):
        # macOS open returns before MarginNote finishes indexing. Only an exact
        # filename match containing the unique Reader id can resolve this later.
        if not self.dry:
            for row in self.db.execute("SELECT * FROM docs WHERE opened=1 AND book IS NULL").fetchall():
                if only and row["reader"] != only:
                    continue
                try:
                    if not auto_link(self.db, self.mn, row):
                        self.counts["pending"] += 1
                except DocumentNotFound:
                    self.counts["pending"] += 1
                except Problem as exc:
                    self.counts["errors"] += 1
                    print(row["reader"], exc, file=sys.stderr)
                    if isinstance(exc, RemoteError) and exc.code in (401, 403, 429):
                        return dict(self.counts)
        docs = self.db.execute("SELECT * FROM docs WHERE book IS NOT NULL").fetchall()
        for doc in docs:
            if only and doc["reader"] != only:
                continue
            self.counts["documents"] += 1
            try:
                self.document(doc, retry)
            except Problem as e:
                self.counts["errors"] += 1
                print(doc["reader"], e, file=sys.stderr)
                if isinstance(e, RemoteError) and e.code in (401, 403, 429):
                    break
        if only and not self.counts["documents"]:
            raise Problem("No linked document with this Reader id")
        return dict(self.counts)
