"""Which built page shows which document, and what a release changes for readers.

The website project decides its public URLs. Mycelium finds each document's
page in the build by page path and language, so it can describe a release by
article and save the address of what it published.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser

from pydantic import Field

from .. import docs_store
from ..site_settings import Model

_INDEX = re.compile(r"(?<![^/])index\.html$")


@dataclass(frozen=True)
class Placed:
    """One document a build was given, at the revision it was given."""

    id: str
    title: str
    locale: str
    revision: int
    path: str


@dataclass(frozen=True)
class Located(Placed):
    file: str
    url: str


class GuideChange(Model):
    title: str
    locale: str
    url: str
    # Set when the article moved, so an old link can be redirected.
    previous_url: str = ""


class GuideChanges(Model):
    new: list[GuideChange] = Field(default_factory=list)
    changed: list[GuideChange] = Field(default_factory=list)
    removed: list[GuideChange] = Field(default_factory=list)
    # The same revision at the same address, in a page file that differs.
    same_text: int = 0
    # HTML files of the project itself that are added, updated or removed.
    other_pages: list[str] = Field(default_factory=list)
    # Documents in the build without a page of their own language.
    missing: list[str] = Field(default_factory=list)


class _Language(HTMLParser):
    """The language the page's own opening tag declares."""

    page: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "html" and self.page is None:
            self.page = dict(attrs).get("lang") or ""


def _in_language(page: bytes, locale: str) -> bool:
    parser = _Language()
    for start in range(0, len(page), 4096):
        parser.feed(page[start : start + 4096].decode("utf-8", "replace"))
        if parser.page is not None:
            break
    return (parser.page or "").split("-")[0].lower() == locale.split("-")[0].lower()


def _file(files: Mapping[str, bytes], path: str, locale: str) -> str | None:
    """A language folder wins over the root, which serves the default language."""
    for folder in (locale, locale.lower(), locale.split("-")[0].lower(), ""):
        base = f"{folder}/{path}" if folder else path
        for name in (f"{base}/index.html", f"{base}.html"):
            if name in files and _in_language(files[name], locale):
                return name
    return None


def locate(
    placed: Collection[Placed], files: Mapping[str, bytes], public_url: str
) -> list[Located]:
    found = [(item, _file(files, item.path, item.locale)) for item in placed]
    # Two languages on one page have no address of their own.
    shared = Counter(name for _, name in found)
    root = public_url.rstrip("/") + "/"
    return [
        Located(
            item.id,
            item.title,
            item.locale,
            item.revision,
            item.path,
            name,
            root + _INDEX.sub("", name),
        )
        for item, name in found
        if name is not None and shared[name] == 1
    ]


def _reported_file(url: str | None, public_url: str) -> str | None:
    root = public_url.rstrip("/") + "/"
    if not url or not (url + "/").startswith(root):
        return None
    name = url.removeprefix(root) if url.startswith(root) else ""
    return (
        name
        if name.endswith(".html")
        else (name.rstrip("/") + "/index.html").lstrip("/")
    )


def withdrawn(
    rows: Collection[sqlite3.Row],
    located: Collection[Located],
    files: Collection[str],
    previous: Collection[str],
    public_url: str,
) -> list[sqlite3.Row]:
    """Documents whose reported page this release takes away.

    Only a page Mycelium itself uploaded before counts: another system may
    serve other addresses on the same host.
    """
    shown = {item.id for item in located}
    owned = {item.file for item in located}
    return [
        row
        for row in rows
        if row["id"] not in shown
        and (name := _reported_file(row["live_url"], public_url)) in previous
        and (name not in files or name in owned)
    ]


def at_files(
    rows: Collection[sqlite3.Row], files: Collection[str], public_url: str
) -> list[sqlite3.Row]:
    return [row for row in rows if _reported_file(row["live_url"], public_url) in files]


def compare(
    rows: Collection[sqlite3.Row],
    placed: Collection[Placed],
    located: Collection[Located],
    removed: Collection[sqlite3.Row],
    touched: Collection[str],
    public_url: str,
) -> GuideChanges:
    """Describe a release by article, against the addresses reported so far."""
    before = {row["id"]: row for row in rows}
    changes = GuideChanges()
    for item in located:
        row = before.get(item.id)
        entry = GuideChange(title=item.title, locale=item.locale, url=item.url)
        old = _reported_file(row["live_url"], public_url) if row else None
        if row is None or old is None:
            changes.new.append(entry)
        elif old != item.file:
            changes.changed.append(
                entry.model_copy(update={"previous_url": row["live_url"]})
            )
        elif row["live_revision"] != item.revision:
            changes.changed.append(entry)
        elif item.file in touched:
            changes.same_text += 1
    changes.removed.extend(
        GuideChange(title=row["title"], locale=row["locale"] or "", url=row["live_url"])
        for row in removed
    )
    owned = {item.file for item in located} | {
        _reported_file(row["live_url"], public_url) for row in rows
    }
    changes.other_pages.extend(
        sorted(name for name in touched if name.endswith(".html") and name not in owned)
    )
    shown = {item.id for item in located}
    changes.missing.extend(
        f"{item.title} ({item.locale})" for item in placed if item.id not in shown
    )
    return changes


def unsaved(
    rows: Collection[sqlite3.Row],
    located: Collection[Located],
    removed: Collection[sqlite3.Row],
) -> bool:
    """Whether publishing has addresses to save, even when no file changes."""
    saved = {row["id"]: (row["live_url"], row["live_revision"]) for row in rows}
    return bool(removed) or any(
        saved.get(item.id) != (item.url, item.revision) for item in located
    )


def save_addresses(
    conn: sqlite3.Connection,
    located: Collection[Located],
    removed: Collection[sqlite3.Row],
) -> None:
    live: dict[str, tuple[str | None, int | None]] = {
        row["id"]: (None, None) for row in removed
    }
    live.update({item.id: (item.url, item.revision) for item in located})
    docs_store.record_release(conn, live)
