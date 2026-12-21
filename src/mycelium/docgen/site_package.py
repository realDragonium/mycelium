"""Read a trusted static build without extracting or executing it.

Only dist/ is public. The manifest binds reviewed revisions and the paths
where Mycelium supplies original media. Static HTML, JavaScript and image
derivatives remain the responsibility of the administrator's build.
"""

from __future__ import annotations

import hashlib
import io
import sqlite3
import stat
import zipfile
import zlib
from pathlib import PurePosixPath

from pydantic import Field, ValidationError

from .. import locales, media, media_formats
from ..audiences import Audience
from ..site_settings import Model
from . import site, site_publishers

MAX_UPLOAD = 32 * 1024 * 1024
MAX_FILES = 10_000
MAX_RELEASE = site.MAX_RELEASE


class DocumentPin(Model):
    id: str = Field(pattern=r"^gdc_[a-f0-9]{12}$")
    revision: int = Field(gt=0)
    locale: locales.Locale


class MediaPin(Model):
    id: str = Field(pattern=r"^med_[a-f0-9]{12}$")
    version: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    locale: locales.Locale
    path: str = Field(min_length=1, max_length=1024)


class Manifest(Model):
    documents: list[DocumentPin] = Field(min_length=1, max_length=MAX_FILES)
    media: list[MediaPin] = Field(max_length=MAX_FILES)


def _manifest(bundle: zipfile.ZipFile) -> Manifest:
    if bundle.getinfo("site.json").file_size > 4 * 1024 * 1024:
        raise ValueError("The site manifest is too large.")
    try:
        return Manifest.model_validate_json(bundle.read("site.json"))
    except ValidationError:
        raise ValueError("Invalid site.json. Rebuild the website package.") from None


def _public_path(path: str) -> bool:
    return (
        site_publishers.safe_path(path)
        and not path.startswith("sources/")
        and path not in {"site.json", "site-report.html", "images-wanted.html"}
        and not site.PRIVATE_ID.search(path.encode())
    )


def _static_files(bundle: zipfile.ZipFile) -> dict[str, bytes]:
    if len(bundle.filelist) > MAX_FILES + 1:
        raise ValueError("Too many files in the website package.")
    files: dict[str, bytes] = {}
    total = 0
    for entry in bundle.infolist():
        name = entry.filename
        if entry.orig_filename != name or stat.S_ISLNK(entry.external_attr >> 16):
            raise ValueError("Invalid website file or symbolic link.")
        if entry.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
            raise ValueError("Unsupported website ZIP compression.")
        if name == "site.json":
            continue
        path = name.removeprefix("dist/")
        if name == path or not _public_path(path):
            raise ValueError("Only regular static files under dist/ are allowed.")
        if PurePosixPath(path).suffix.lower() in {
            ".mp4",
            ".webm",
            ".mov",
            ".avi",
            ".m4v",
            ".mkv",
            ".ogv",
        }:
            raise ValueError("Pin recordings in site.json instead of uploading them.")
        total += entry.file_size
        if total > MAX_RELEASE:
            raise ValueError("The expanded site exceeds 256 MiB.")
        data = bundle.read(entry)
        if site.PRIVATE_ID.search(data):
            raise ValueError("Remove private Mycelium references from the built site.")
        files[path] = data
    if not files.get("index.html"):
        raise ValueError("The website package needs dist/index.html.")
    return files


def _unpack(data: bytes) -> tuple[Manifest, dict[str, bytes]]:
    if len(data) > MAX_UPLOAD:
        raise ValueError("The website package exceeds 32 MiB.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            if len(set(bundle.namelist())) != len(bundle.filelist):
                raise ValueError("Duplicate paths in the website package.")
            files = _static_files(bundle)
            return _manifest(bundle), files
    except (KeyError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error):
        raise ValueError(
            "Use the ZIP created by scripts/package_docs_site.py."
        ) from None


def _approved_row(pin: MediaPin, audience: Audience) -> sqlite3.Row:
    try:
        row = media.find(pin.id)
    except LookupError:
        raise ValueError(f"Missing media for {pin.path}.") from None
    if (
        row["content_version"] != pin.version
        or row["sha256"] != pin.sha256
        or not row["alt_text"]
        or row["labelled_at"] is None
        or row["content_changed_at"] is not None
        or not media.visible_to(row, audience)
        or not media.matches_locale(row, pin.locale)
        or not pin.path.lower().endswith(
            "." + media_formats.EXTENSIONS[row["content_type"]]
        )
    ):
        raise ValueError(f"Check the version, approval, type and locale of {pin.path}.")
    return row


def _approved(
    pin: MediaPin, audience: Audience, remaining: int, cached: bytes | None
) -> bytes:
    row = _approved_row(pin, audience)
    if cached is not None:
        return cached
    if row["byte_size"] > remaining:
        raise ValueError("The expanded site exceeds 256 MiB.")
    try:
        data = media.stored_bytes(row)
    except Exception:
        raise ValueError(f"Cannot read private media for {pin.path}.") from None
    if (
        data is None
        or len(data) != row["byte_size"]
        or hashlib.sha256(data).hexdigest() != pin.sha256
        or not (kind := media_formats.sniff(data))
        or media_formats.CONTENT_TYPES[kind] != row["content_type"]
    ):
        raise ValueError(f"Missing or changed media for {pin.path}.")
    return data


def _reviewed(
    manifest: Manifest, profile: str, audience: Audience
) -> dict[str, dict[str, str | int]]:
    if audience.internal:
        raise ValueError("Choose an external audience.")
    documents = {p.id: (p.revision, p.locale) for p in manifest.documents}
    if len(documents) != len(manifest.documents):
        raise ValueError("Duplicate document pins in the website package.")
    return site.validate_documents(
        profile, documents, media_pins={(p.id, p.locale) for p in manifest.media}
    )


def revalidate(data: bytes, profile: str, audience: Audience) -> None:
    """Recheck live permissions for a previously rendered, immutable package.

    The build already verified the cached files against these pins. Read only
    the manifest here, including pins for media used outside the article body.
    """
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        manifest = _manifest(bundle)
    try:
        _reviewed(manifest, profile, audience)
    except site.SiteRefused as exc:
        raise ValueError(str(exc)) from exc
    for pin in manifest.media:
        _approved_row(pin, audience)


def resolve(
    manifest: Manifest,
    files: dict[str, bytes],
    profile: str,
    audience: Audience,
) -> dict[str, dict[str, str | int]]:
    """Validate documents and add approved originals to a build or release."""
    reviewed = _reviewed(manifest, profile, audience)
    languages = {p.locale for p in manifest.documents}
    pinned: dict[str, tuple[str, str]] = {}
    remaining = MAX_RELEASE - sum(map(len, files.values()))
    for pin in manifest.media:
        if pin.locale not in languages or not _public_path(pin.path):
            raise ValueError("Invalid media path or language.")
        if pin.path in files and pinned.get(pin.path) != (pin.id, pin.sha256):
            raise ValueError("Conflicting website and media paths.")
        shared = pin.path in pinned
        content = _approved(pin, audience, remaining, files.get(pin.path))
        if not shared:
            remaining -= len(content)
        files[pin.path] = content
        pinned[pin.path] = pin.id, pin.sha256
    return reviewed


def render(data: bytes, profile: str, audience: Audience) -> dict[str, bytes]:
    """Resolve every pin for this release. A newer file is never substituted."""
    manifest, files = _unpack(data)
    resolve(manifest, files, profile, audience)
    return files
