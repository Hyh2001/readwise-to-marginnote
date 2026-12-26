"""Minimal HTTP clients. Never include remote bodies, signed URLs or tokens in logs."""
import json
import re
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import (HTTPRedirectHandler, ProxyHandler, Request, build_opener)


class Problem(Exception):
    """A diagnostic safe to print in scheduled jobs."""


class RemoteError(Problem):
    def __init__(self, service, code):
        self.code = code
        super().__init__(f"{service} HTTP {code}")


class DocumentNotFound(RemoteError):
    """Confirmed by the MarginNote bridge, not inferred from HTTP status alone."""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", value):
        raise Problem("Missing or invalid identifier")
    return value


def loopback(url):
    if not isinstance(url, str) or not re.fullmatch(
        r"https?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}(?:/bridge/v1)?/?", url
    ):
        raise Problem("Use a local MarginNote URL with a port, such as http://127.0.0.1:PORT")
    if not 1 <= int(urlsplit(url).netloc.rsplit(":", 1)[1]) <= 65535:
        raise Problem("Invalid local port")
    return url.rstrip("/").removesuffix("/bridge/v1") + "/bridge/v1"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


# Never forward credentials or signed download links on a redirect.
_opener = build_opener(ProxyHandler({}), NoRedirect())


def request(service, url, auth, *, query=None, body=None, method=None):
    if query:
        url += "?" + urlencode(query)
    headers = {"Authorization": auth, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    data = None if body is None else json.dumps(body).encode()
    try:
        with _opener.open(Request(url, data, headers, method=method), timeout=30) as res:
            result = json.load(res)
            status = res.status
    except HTTPError as e:
        with e:
            if service == "MarginNote" and e.code == 404:
                try:
                    body = json.loads(e.read(16384))
                except (ValueError, OSError, HTTPException):
                    body = None
                error = body.get("error") if isinstance(body, dict) else None
                if isinstance(error, dict) and error.get("code") == "DOCUMENT_NOT_FOUND":
                    raise DocumentNotFound(service, e.code) from None
        raise RemoteError(service, e.code) from None
    except (OSError, HTTPException, ValueError, UnicodeError):
        raise Problem(f"{service} unavailable or invalid response") from None
    if not isinstance(result, dict) or result.get("error"):
        raise Problem(f"{service} reported an error")
    return status, result


def download(url, stream, limit=512 * 1024**2):
    if not isinstance(url, str) or not url.startswith("https://"):
        raise Problem("Reader did not return a downloadable source")
    try:
        with _opener.open(url, timeout=60) as res:
            if res.status != 200:
                raise Problem("Incomplete source download")
            size = 0
            while chunk := res.read(1024 * 256):
                size += len(chunk)
                if size > limit:
                    raise Problem("Source exceeds download size limit")
                stream.write(chunk)
            if size != int(res.headers.get("Content-Length", size)):
                raise Problem("Truncated source download")
    except HTTPError as e:
        e.close()
        raise RemoteError("Source download", e.code) from None
    except (OSError, HTTPException, ValueError):
        raise Problem("Source download failed") from None


def objects(data, key):
    rows = data.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise Problem("Missing or invalid " + key)
    return rows


class Reader:
    base = "https://readwise.io/api/v3"

    def __init__(self, token):
        self.auth = "Token " + token
        self.last = {}

    def call(self, path, **kwargs):
        # Leave headroom under the per-endpoint limit. Back off to the next
        # scheduled run on 429 instead of hammering the service.
        route = path.split("/")[0]
        delay = self.last.get(route, -10) + 1.3 - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.last[route] = time.monotonic()
        return request("Reader", f"{self.base}/{path}/", self.auth, **kwargs)

    def list(self, **filters):
        seen = set()
        while True:
            _, page = self.call("list", query=filters)
            yield from objects(page, "results")
            cursor = page.get("nextPageCursor")
            if not cursor:
                return
            if not isinstance(cursor, str) or cursor in seen:
                raise Problem("Invalid Reader pagination")
            seen.add(cursor)
            filters["pageCursor"] = cursor

    def get(self, doc, **filters):
        rows = list(self.list(id=identifier(doc), **filters))
        if len(rows) != 1 or rows[0].get("id") != doc:
            raise Problem("Reader document unavailable")
        return rows[0]

    def selected(self, tag):
        for row in self.list(tag=tag):
            if row.get("category") in ("pdf", "epub"):
                yield row

    def create(self, doc, text):
        # Including notes on POST would overwrite a preexisting Reader note.
        code, res = self.call("save", body={"parent_id": doc, "content": text})
        if code not in (200, 201):
            raise Problem("Unexpected Reader create status")
        return code == 201, identifier(res.get("id"))

    def annotate(self, highlight, fields):
        code, res = self.call("update/" + identifier(highlight), method="PATCH", body=fields)
        if code != 200 or res.get("id") != highlight:
            raise Problem("Reader did not confirm metadata")


class MarginNote:
    def __init__(self, url, token):
        self.base = loopback(url)
        self.auth = "Bearer " + token

    def call(self, path, **kwargs):
        return request("MarginNote", self.base + path, self.auth, **kwargs)[1]

    def search(self, term):
        data = self.call("/search", query={"scope": "documents", "q": term})
        if data.get("truncated"):
            raise Problem("Search truncated. Use a more specific query")
        return objects(data, "documents")

    def excerpts(self, book):
        path = f"/documents/{identifier(book)}/excerpts"
        query = {"pagination": 1, "fields": "texts", "textLimit": 16000}
        rows = []
        while True:
            data = self.call(path, query=query)
            if data.get("bookmd5") != book:
                raise Problem("Unexpected MarginNote document")
            rows.extend(objects(data, "items"))
            cursor = data.get("nextCursor")
            if cursor is None:
                return rows, bool(data.get("truncated") or data.get("countsComplete") is False)
            # MarginNote cursors are increasing decimal offsets.
            if not re.fullmatch(r"[0-9]{1,10}", str(cursor)) or int(cursor) <= query.get("cursor", 0):
                raise Problem("Invalid MarginNote pagination")
            query["cursor"] = int(cursor)

    def cards(self, ids):
        unique = list(dict.fromkeys(ids))
        for offset in range(0, len(unique), 100):
            group = unique[offset:offset + 100]
            result = self.call("/notes/batch-get", body={"noteIds": group, "comments": True})
            for card in objects(result, "items"):
                if card.get("found") and card.get("noteid") in group:
                    if "comments" not in card:
                        extra = self.call(f"/notes/{identifier(card['noteid'])}/comments")
                        card["comments"] = objects(extra, "comments")
                    yield card
