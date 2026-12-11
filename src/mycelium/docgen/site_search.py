"""The search index of an exported site: each page's rendered body as the
plain text a sighted reader sees, by section.

It reads only what it is handed. Which pages and concepts an audience may
see is decided before a body is rendered (`site`)."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser

from . import autolink

_INLINE = frozenset({"a", "code", "em", "s", "span", "strong", "time"})
_VOID = frozenset(
    {"area", "br", "col", "embed", "hr", "img", "input", "source", "track", "wbr"}
)
#: What a search keeps of a flow figure: what its steps, outcomes and
#: conditions state. Its key, group labels, fold summaries, step references
#: and the kinds of its lines only find their way around it. Each part ends in
#: a full stop in text, so that an excerpt does not run them together.
_FLOW_FIGURE = "flow-figure"
_FLOW_KEPT = frozenset({"flow-statement", "flow-if-text"})
#: Table cells and list items end in a full stop in text for the same reason,
#: and so does an item's text before a list nested in it. A body cell after
#: the first is given its column's header, as "Header: cell", so an excerpt of
#: a row still says what each cell is; a header is not text of its own.
_SENTENCE_TAGS = frozenset({"figcaption", "li", "td", "th"})
_LISTS = frozenset({"ol", "ul"})
_ENDED = (".", "!", "?", "…", ":", ";")
#: Punctuation that closes the text before it, as against ".env".
_LEADING_PUNCTUATION = re.compile(r"[:,;.!?)](?!\w)")
#: Where an element starts or ends, which separates words.
_BREAK = "\n"


class _Text(HTMLParser):
    """A rendered body as plain text, by section, as a sighted reader sees
    it: text only a screen reader is given is left out."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        #: Anchor, heading and text; the lead has no anchor.
        self.sections: list[tuple[str, list[str], list[str]]] = [("", [], [])]
        self._in_heading = False
        #: Per open element, its tag and classes.
        self._open: list[tuple[str, set[str]]] = []
        #: A full stop owed after the text so far, given only once more text
        #: follows that does not start with punctuation of its own.
        self._stop_owed = False
        #: A list item has ended and the next one started, so its first letter
        #: follows a full stop of this reader's.
        self._item_ended = False
        self._next_item = False
        #: The current table's column headers, the one being read, and the
        #: column of the body cell being read.
        self._headers: list[str] = []
        self._header: list[str] | None = None
        self._column = 0
        #: A column's header owed before the cell's first text.
        self._label = ""

    def _skipped(self) -> bool:
        in_figure = kept = False
        for tag, classes in self._open:
            if autolink.HIDDEN_CLASS in classes or tag == "thead":
                return True
            in_figure = in_figure or _FLOW_FIGURE in classes
            kept = kept or tag == "figcaption" or bool(classes & _FLOW_KEPT)
        return in_figure and not kept

    def _add(self, text: str) -> None:
        _anchor_id, heading, body = self.sections[-1]
        parts = heading if self._in_heading else body
        if self._skipped():
            # What is left out still keeps the words around it apart.
            if parts and parts[-1] != _BREAK:
                parts.append(_BREAK)
            return
        said = text.lstrip()
        if self._label and said:
            if self._stop_owed:
                self._stop_owed = False
                self._stop(parts)
            parts.append(self._label + " ")
            self._label = ""
        elif _LEADING_PUNCTUATION.match(said):
            # It follows the text before it with no separator of this reader's.
            self._stop_owed = False
            while parts and parts[-1] == _BREAK:
                parts.pop()
        elif self._stop_owed and said:
            self._stop_owed = False
            self._stop(parts)
            first = said[0]
            if (
                self._next_item
                and first.islower()
                and len(first.upper()) == 1
                and self._after_sentence(parts)
                and not self._in_code()
            ):
                start = len(text) - len(said)
                text = text[:start] + first.upper() + said[1:]
        if said:
            self._item_ended = self._next_item = False
        parts.append(text)

    def _in_code(self) -> bool:
        return any(tag in ("code", "pre") for tag, _classes in self._open)

    @staticmethod
    def _after_sentence(parts: list[str]) -> bool:
        said = "".join(parts).rstrip()
        return said.endswith((".", "!", "?"))

    def _settle(self) -> None:
        """Gives the full stop still owed at the end of a section."""
        if self._stop_owed:
            self._stop_owed = False
            self._stop(self.sections[-1][2])

    def close(self) -> None:
        super().close()
        self._settle()

    @staticmethod
    def _stop(parts: list[str]) -> None:
        for at in range(len(parts) - 1, -1, -1):
            said = parts[at].rstrip()
            if said:
                if not said.endswith(_ENDED):
                    parts[at] = said + "." + parts[at][len(said) :]
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        anchor = values.get("id")
        # Only a heading that starts a section was given an anchor.
        if tag == "h2" and anchor:
            self._settle()
            self.sections.append((anchor, [], []))
            self._in_heading = True
        elif tag not in _INLINE:
            self._add(_BREAK)
        if (
            tag in _LISTS
            and any(open_tag == "li" for open_tag, _ in self._open)
            and not self._skipped()
        ):
            self._stop_owed = True
        if tag == "li" and self._item_ended:
            self._next_item = True
        if tag == "table":
            self._headers = []
        elif tag == "tr":
            self._column = 0
        elif tag == "th" and any(open_tag == "thead" for open_tag, _ in self._open):
            self._header = []
        elif tag == "td":
            header = (
                self._headers[self._column] if self._column < len(self._headers) else ""
            )
            self._label = f"{header}:" if self._column and header else ""
            self._column += 1
        if tag not in _VOID:
            self._open.append((tag, set((values.get("class") or "").split())))

    def handle_endtag(self, tag: str) -> None:
        while any(open_tag == tag for open_tag, _classes in self._open):
            open_tag, classes = self._open[-1]
            ends = open_tag in _SENTENCE_TAGS or classes & _FLOW_KEPT
            if ends and not self._skipped():
                self._stop_owed = True
                self._item_ended = open_tag == "li"
            self._open.pop()
            if open_tag == tag:
                break
        if tag == "th" and self._header is not None:
            self._headers.append(" ".join("".join(self._header).split()).rstrip(".:;"))
            self._header = None
        elif tag == "td":
            self._label = ""
        if tag == "h2":
            self._in_heading = False
        elif tag not in _INLINE:
            self._add(_BREAK)

    def handle_data(self, data: str) -> None:
        hidden = any(autolink.HIDDEN_CLASS in classes for _tag, classes in self._open)
        if self._header is not None and not hidden:
            self._header.append(data)
        self._add(data)


def _words(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


def sections(html: str) -> list[dict[str, str]]:
    """The lead and each section of a rendered body: anchor, heading, text."""
    reader = _Text()
    reader.feed(html)
    reader.close()
    return [
        {"anchor": anchor, "heading": _words(heading), "text": _words(text)}
        for anchor, heading, text in reader.sections
    ]


def page_entry(
    title: str, href: str, html: str, aliases: list[str]
) -> dict[str, object]:
    entry: dict[str, object] = {"title": title, "href": href}
    if aliases:
        entry["aliases"] = aliases
    entry["sections"] = sections(html)
    return entry


def stub_entry(
    name: str, href: str, description: str, aliases: list[str]
) -> dict[str, object]:
    """What a generated page shows of the concept besides its name."""
    entry: dict[str, object] = {"title": name, "href": href, "stub": True}
    if aliases:
        entry["aliases"] = aliases
    entry["sections"] = (
        [{"anchor": "", "heading": "", "text": description}] if description else []
    )
    return entry


def script(entries: list[dict[str, object]]) -> str:
    # A script that sets a global, since a page opened from `file://` may not
    # fetch a file beside it.
    return f"window.SITE_SEARCH = {json.dumps(entries, separators=(',', ':'))};\n"
