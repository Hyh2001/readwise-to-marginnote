"""Conservative passage matching with offsets back to Reader's original text."""
import re
import unicodedata
from html.parser import HTMLParser


class Text(HTMLParser):
    blocks = set("p div section article aside br hr li tr td h1 h2 h3 h4 h5 h6 blockquote pre".split())
    hidden = {"style", "script", "head", "noscript"}

    def __init__(self):
        super().__init__()
        self.chunks = []
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.depth += 1
        if tag in self.blocks and not self.depth:
            self.chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            self.depth = max(0, self.depth - 1)
        if tag in self.blocks and not self.depth:
            self.chunks.append("\n")

    def handle_data(self, data):
        if not self.depth:
            self.chunks.append(data)


def plain(html):
    parser = Text()
    parser.feed(html)
    parser.close()
    return "".join(parser.chunks)


def normalize(value):
    chars, indexes = [], []
    breaks = re.compile(r"(?<=[^\W\d_])[-\u2010\xad][ \t]*[\r\n]+\s*(?=[^\W\d_])")
    skip = 0
    for i, c in enumerate(value):
        if i < skip:
            continue
        if c in "-\u2010\xad" and (match := breaks.match(value, i)):
            skip = match.end()
            continue
        if c in "\xad\u200b\ufeff":
            continue
        if c.isspace():
            if not chars or chars[-1] == " ":
                continue
            c = " "
        # Expand common typographical ligatures without folding mathematical symbols.
        for char in unicodedata.normalize("NFKC", c) if "\ufb00" <= c <= "\ufb06" else c:
            chars.append(char)
            indexes.append(i)
    return "".join(chars).rstrip(), indexes


class PassageIndex:
    def __init__(self, html):
        self.source = plain(html)
        self.key, self.positions = normalize(self.source)

    def match(self, excerpt):
        needle = normalize(excerpt)[0]
        start = self.key.find(needle)
        if not needle or start < 0 or self.key.find(needle, start + 1) >= 0:
            return None
        end = start + len(needle)
        # Reject partial matches inside an expanded ligature.
        left, right = self.positions[start], self.positions[end - 1]
        result = self.source[left:right + 1]
        return result if normalize(result)[0] == needle else None
