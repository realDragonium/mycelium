"""A script-free, self-contained view of a single built page.

All lookups are against the reviewed file map. Never load a site URL or serve
arbitrary executable files from Mycelium's origin. The HTTP response also
enforces a sandbox and blocks network requests.
"""

from __future__ import annotations

import base64
import mimetypes
import posixpath
import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import unquote

_TAGS = frozenset(
    """
html head title body main nav header footer section article aside div span
a abbr address b blockquote br button caption cite code col colgroup data
dd del details dfn dl dt em figcaption figure h1 h2 h3 h4 h5 h6 hr i img
ins kbd label li mark ol p picture pre q s samp small strong sub summary
sup table tbody td tfoot th thead time tr u ul var video wbr style
svg g circle line path rect polygon polyline
""".split()
)
_ATTRIBUTES = frozenset(
    """
class dir lang id title alt width height style role hidden open datetime
colspan rowspan start type fill d viewbox stroke stroke-width stroke-linecap
stroke-linejoin x y x1 y1 x2 y2 cx cy r rx ry points
""".split()
)
_ASSETS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".avif", ".woff", ".woff2"}
_LIMIT = 12 * 1024 * 1024
_URL = re.compile(r"""url\(\s*['"]?([^'"()\s]+)['"]?\s*\)""", re.I)


def _path(page: str, link: str) -> str:
    if ":" in link or link.startswith("//"):
        return ""
    link = unquote(link.split("?", 1)[0].split("#", 1)[0])
    return posixpath.normpath(
        posixpath.join("/", posixpath.dirname(page), link)
    ).lstrip("/")


class _Page(HTMLParser):
    def __init__(self, path: str, files: dict[str, bytes]):
        super().__init__()
        self.path = path
        self.files = files
        self.parts = ["<!doctype html>"]
        self.remaining = _LIMIT
        self.raw = ""

    def asset(self, path: str, url: str) -> str:
        name = _path(path, url)
        data = self.files.get(name)
        if (
            not data
            or posixpath.splitext(name)[1].lower() not in _ASSETS
            or len(data) > self.remaining
        ):
            return ""
        self.remaining -= len(data)
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")

    def css(self, path: str, text: str) -> str:
        return _URL.sub(
            lambda m: 'url("' + self.asset(path, m[1]) + '")', text
        ).replace("<", r"\3c ")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.raw = tag
        values = {k: v or "" for k, v in attrs}
        if tag == "link" and values.get("rel") == "stylesheet":
            name = _path(self.path, values.get("href", ""))
            css = self.files.get(name)
            if name.endswith(".css") and css and len(css) <= self.remaining:
                self.remaining -= len(css)
                self.parts.extend(
                    [
                        "<style>",
                        self.css(name, css.decode("utf-8", "replace")),
                        "</style>",
                    ]
                )
        if tag not in _TAGS:
            return
        self.parts.append("<" + tag)
        for key, value in values.items():
            if (tag, key) in {("img", "src"), ("video", "poster")}:
                value = self.asset(self.path, value)
            elif key not in _ATTRIBUTES and not re.fullmatch(
                r"(?:aria|data)-[\w-]+", key
            ):
                continue
            self.parts.append(f' {key}="{escape(value)}"')
        self.parts.append(">")

    def handle_endtag(self, tag: str) -> None:
        if tag == self.raw:
            self.raw = ""
        if tag in _TAGS:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self.raw != "script":
            self.parts.append(
                self.css(self.path, data) if self.raw == "style" else escape(data)
            )


def page(files: dict[str, bytes], path: str) -> str:
    if not path.endswith(".html") or path not in files:
        raise ValueError("Select an HTML page from this build.")
    if len(files[path]) > 4 * 1024 * 1024:
        raise ValueError(
            "This page is too large to preview. Download the build instead."
        )
    parser = _Page(path, files)
    parser.feed(files[path].decode("utf-8", "replace"))
    parser.close()
    return "".join(parser.parts)
