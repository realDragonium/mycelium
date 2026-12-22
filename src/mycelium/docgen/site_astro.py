"""Turn one connected Astro project into a private, reviewed website package.

A project with a sources/ directory pins the document revisions it renders.
Without one, every document with a website page is supplied at its current
revision, and the project turns .mycelium/documents.json into pages.

The checked-out project and uncompressed build tree exist for one job only.
The worker never receives a GitHub token, server token or upload credentials.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .. import errors, media, media_formats, site_files, website_pages
from ..audiences import Audience
from ..site_settings import Destination
from . import astro_worker, site, site_guides, site_package, site_source


@dataclass(frozen=True)
class Artifact:
    commit: str
    package: bytes
    # Titles the profile holds that have no website page, for the review.
    unplaced: tuple[str, ...] = ()
    # The website pages and captions the review showed, by document.
    pages: dict[str, dict[str, object]] = field(default_factory=dict)
    guides: tuple[site_guides.Placed, ...] = ()


@dataclass(frozen=True)
class _Inputs:
    documents: list[dict[str, object]]
    pins: list[site_files.Pin]
    # Per document, what only a project without its own pins needs.
    pages: dict[str, dict[str, object]]
    unplaced: tuple[str, ...] = ()
    guides: tuple[site_guides.Placed, ...] = ()


def enabled() -> bool:
    return bool(os.getenv("MYCELIUM_ASTRO_IMAGE", "").strip())


def _placed_media(row: sqlite3.Row) -> Iterator[tuple[site_files.Pin, str]]:
    """The body's media at its current version, under a public file name."""
    for media_id in media.referenced(row["body"]):
        try:
            item = media.find(media_id)
        except LookupError:
            raise ValueError(
                f"Cannot publish {row['title']!r}: a media item no longer exists."
            ) from None
        extension = media_formats.EXTENSIONS[item["content_type"]]
        asset = f"guide-{str(item['sha256'])[:16]}.{extension}"
        pin = site_files.Pin(
            media_id, asset, item["content_version"], item["sha256"], row["locale"]
        )
        yield pin, item["caption"] or ""


def _from_documents(destination: Destination) -> _Inputs:
    from ..runtime import drafts_db

    placed, unplaced = website_pages.of_profile(drafts_db(), destination.profile)
    if not placed:
        raise ValueError(
            "No document has a website page yet. Give one a page path under Documents."
        )
    documents: list[dict[str, object]] = []
    pins: dict[tuple[str, str], site_files.Pin] = {}
    pages: dict[str, dict[str, object]] = {}
    for row in placed:
        documents.append(
            dict(id=row["id"], revision=row["current_revision"], locale=row["locale"])
        )
        files = {}
        for pin, caption in _placed_media(row):
            pins[pin.id, pin.locale] = pin
            files[pin.id] = {"asset": pin.asset, "caption": caption}
        pages[row["id"]] = {
            "path": row["page_path"],
            "description": row["page_description"],
            "position": row["page_position"],
            "media": files,
        }
    titles = tuple(str(row["title"]) for row in unplaced)
    guides = tuple(
        site_guides.Placed(
            row["id"],
            row["title"],
            row["locale"],
            row["current_revision"],
            row["page_path"],
        )
        for row in placed
    )
    return _Inputs(documents, list(pins.values()), pages, titles, guides)


def check_pages(artifact: Artifact, destination: Destination) -> None:
    """Refuse a reviewed build once a page it shows was moved, removed or reworded.

    A page added since is left for the next build.
    """
    if not artifact.pages:
        return
    current = _from_documents(destination).pages
    if any(current.get(key) != page for key, page in artifact.pages.items()):
        raise errors.Conflict(
            "Website pages or captions changed after this build. Build and review again."
        )


def _inputs(root: Path, destination: Destination) -> _Inputs:
    if (root / "sources").is_dir():
        return _Inputs(*site_files.sources(root), {})
    return _from_documents(destination)


def _populate(root: Path, destination: Destination, audience: Audience) -> _Inputs:
    if (root / ".mycelium").exists() or (root / "dist").exists():
        raise ValueError(
            "Remove committed .mycelium and dist directories before building."
        )
    inputs = _inputs(root, destination)
    manifest = site_package.Manifest.model_validate(
        {
            "documents": inputs.documents,
            "media": [
                dict(
                    id=p.id,
                    path=p.asset,
                    version=p.version,
                    locale=p.locale,
                    sha256=p.sha256,
                )
                for p in inputs.pins
            ],
        }
    )
    assets: dict[str, bytes] = {}
    reviewed = site_package.resolve(manifest, assets, destination.profile, audience)
    directory = root / "src/assets"
    directory.mkdir(exist_ok=True, parents=True)
    for name, data in assets.items():
        path = directory / name
        if path.exists() and path.read_bytes() != data:
            raise ValueError(
                f"Remove the conflicting asset {name} from the repository."
            )
        path.write_bytes(data)
    # The source reader admits only regular files in the snapshot. All writes,
    # including the optional URL module, are confined to this private copy.
    (root / ".mycelium").mkdir()
    (root / ".mycelium/documents.json").write_text(
        json.dumps(
            {
                key: {**document, **inputs.pages.get(key, {})}
                for key, document in reviewed.items()
            }
        ),
        encoding="utf-8",
    )
    if destination.site_module:
        module = root / destination.site_module
        if not module.is_file():
            raise ValueError(
                "The configured site URL module is missing in the repository."
            )
        module.write_text(
            "export const site = "
            + json.dumps(destination.public_url.rstrip("/"))
            + ";\n",
            encoding="utf-8",
        )
    return inputs


def build(
    destination: Destination, audience: Audience, progress: Callable[[str, int], None]
) -> Artifact:
    if not enabled():
        raise ValueError(
            "Configure MYCELIUM_ASTRO_IMAGE to enable the isolated Astro worker."
        )
    try:
        with tempfile.TemporaryDirectory(prefix="mycelium-site-") as directory:
            root = Path(directory)
            progress("Fetching the website repository", 0)
            commit = site_source.checkout(destination.repository, destination.ref, root)
            progress("Checking reviewed articles and loading approved media", 0)
            inputs = _populate(root, destination, audience)
            progress("Preparing the build inputs", 0)
            astro_worker.build(root, destination.public_url, progress)
            progress("Checking the built website", 0)
            archive = io.BytesIO()
            with zipfile.ZipFile(
                archive, "w", compression=zipfile.ZIP_DEFLATED
            ) as bundle:
                site_files.pack(root, bundle, inputs.documents, inputs.pins)
            if archive.tell() > site_package.MAX_UPLOAD:
                raise ValueError(
                    "The compressed build without pinned media exceeds 32 MiB."
                )
            return Artifact(
                commit,
                archive.getvalue(),
                inputs.unplaced,
                inputs.pages,
                inputs.guides,
            )
    except site.SiteRefused as exc:
        raise ValueError(str(exc)) from exc
    except OSError:
        raise ValueError(
            "Cannot prepare the temporary website files. Check paths and available space."
        ) from None
