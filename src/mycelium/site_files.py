"""The static package format shared by the standalone CLI and Astro builds.

Keep this module standard-library only. The CLI must run from a source
checkout on a trusted build machine without installing the server.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

MAX_RELEASE = 256 * 1024 * 1024
MAX_FILES = 10_000
PRIVATE = re.compile(rb"(?:stm|ent|nam|med|drn|gdc)_[0-9a-f]{12,}|/api/media/")
VIDEO = {".mp4", ".webm", ".mov", ".avi", ".m4v", ".mkv", ".ogv"}


@dataclass(frozen=True)
class Pin:
    id: str
    asset: str
    version: int
    sha256: str
    locale: str


def _files(directory: Path) -> Iterator[Path]:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"Expected a local directory at {directory}.")
    for path in sorted(directory.iterdir()):
        if path.is_symlink():
            raise ValueError(f"Remove the symbolic link at {path}.")
        if path.is_dir():
            yield from _files(path)
        elif path.is_file():
            yield path
        else:
            raise ValueError(f"Expected a regular file at {path}.")


def _number(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("Expected a positive version or revision.")
    return value


def _field(pattern: str, value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("Invalid source field.")
    return value


def sources(root: Path) -> tuple[list[dict[str, object]], list[Pin]]:
    documents: dict[str, dict[str, object]] = {}
    pins: dict[tuple[str, str], Pin] = {}
    assets: dict[str, tuple[str, int, str]] = {}
    for path in _files(root / "sources"):
        if path.suffix != ".json":
            continue
        try:
            editions = json.loads(path.read_text(encoding="utf-8")).get("documents", {})
            for locale, doc in editions.items():
                _field(r"[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-[A-Z]{2}|-[0-9]{3})?", locale)
                key = _field(r"gdc_[a-f0-9]{12}", doc["id"])
                entry = dict(id=key, revision=_number(doc["revision"]), locale=locale)
                if documents.setdefault(key, entry) != entry:
                    raise ValueError("Conflicting document pins.")
                for item in doc.get("media", []):
                    pin = Pin(
                        _field(r"med_[a-f0-9]{12}", item["id"]),
                        _field(
                            r"[A-Za-z0-9_-]+\.(?:png|jpg|gif|webp|mp4|webm)",
                            item["asset"],
                        ),
                        _number(item["version"]),
                        _field(r"[a-f0-9]{64}", item["sha256"]),
                        locale,
                    )
                    identity = (pin.id, pin.version, pin.sha256)
                    if assets.setdefault(pin.asset.casefold(), identity) != identity:
                        raise ValueError("Conflicting asset pins.")
                    if pins.setdefault((pin.id, locale), pin) != pin:
                        raise ValueError("Conflicting media pins.")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise ValueError(
                f"Check the document and media pins in {path.relative_to(root)}."
            ) from exc
    if not documents:
        raise ValueError("No reviewed documents were found under sources/.")
    return list(documents.values()), list(pins.values())


def _validate_path(name: str) -> None:
    if (
        any(
            not re.fullmatch(r"[\w-][\w .-]*", part) or part.endswith((".", " "))
            for part in name.split("/")
        )
        or name.startswith("sources/")
        or name in {"site.json", "site-report.html", "images-wanted.html"}
        or PRIVATE.search(name.encode())
    ):
        raise ValueError(f"Unsafe or private build path: {name}.")


def pack(
    root: Path,
    archive: zipfile.ZipFile,
    documents: list[dict[str, object]],
    pins: list[Pin],
) -> None:
    originals: dict[str, list[Pin]] = {}
    for pin in pins:
        originals.setdefault(pin.sha256, []).append(pin)
    dist = root / "dist"
    matched: set[str] = set()
    media = []
    total = 0
    for count, path in enumerate(_files(dist), start=1):
        if count > MAX_FILES:
            raise ValueError("The site exceeds 10,000 files.")
        name = path.relative_to(dist).as_posix()
        _validate_path(name)
        total += path.stat().st_size
        if total > MAX_RELEASE:
            raise ValueError("The expanded site exceeds 256 MiB.")
        data = path.read_bytes()
        if name == "index.html" and not data:
            raise ValueError("Build a non-empty dist/index.html before packaging.")
        digest = hashlib.sha256(data).hexdigest()
        if digest in originals:
            matches = originals[digest]
            for pin in matches:
                if (
                    pin.id != matches[0].id
                    or pin.version != matches[0].version
                    or path.suffix.lower() != Path(pin.asset).suffix
                ):
                    raise ValueError(f"Ambiguous or mismatched media pins for {name}.")
                media.append(
                    dict(
                        id=pin.id,
                        version=pin.version,
                        sha256=digest,
                        locale=pin.locale,
                        path=name,
                    )
                )
            matched.add(digest)
        elif path.suffix.lower() in VIDEO:
            raise ValueError(f"Unpinned recording: {name}.")
        elif PRIVATE.search(data):
            raise ValueError(f"Private Mycelium reference in {name}.")
        else:
            archive.writestr(f"dist/{name}", data)
    if missing := originals.keys() - matched:
        raise ValueError(
            f"No byte-identical original in dist/ for {originals[next(iter(missing))][0].asset}."
        )
    if "dist/index.html" not in archive.namelist():
        raise ValueError("Build dist/index.html before packaging.")
    manifest = json.dumps(dict(documents=documents, media=media))
    if max(len(documents), len(media)) > MAX_FILES or len(manifest) > 4 * 1024 * 1024:
        raise ValueError("The site manifest is too large.")
    archive.writestr("site.json", manifest)


def package(root: Path, out: Path) -> None:
    if out.resolve().is_relative_to((root / "dist").resolve()):
        raise ValueError("Choose an output path outside dist/.")
    if out.exists():
        raise ValueError(f"Choose a new ZIP path. {out} already exists.")
    with tempfile.NamedTemporaryFile(dir=out.parent) as staged:
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            pack(root, archive, *sources(root))
        if staged.tell() > 32 * 1024 * 1024:
            raise ValueError("The website ZIP exceeds 32 MiB.")
        staged.flush()
        os.link(staged.name, out)
