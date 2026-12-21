"""Turn one connected Astro project into a private, reviewed website package.

The checked-out project and uncompressed build tree exist for one job only.
The worker never receives a GitHub token, server token or upload credentials.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .. import site_files
from ..audiences import Audience
from ..site_settings import Destination
from . import astro_worker, site, site_package, site_source


@dataclass(frozen=True)
class Artifact:
    commit: str
    package: bytes


def enabled() -> bool:
    return bool(os.getenv("MYCELIUM_ASTRO_IMAGE", "").strip())


def _populate(root: Path, destination: Destination, audience: Audience) -> None:
    if not (root / "sources").is_dir():
        raise ValueError("Add sources/*.json with document revisions to the project.")
    if (root / ".mycelium").exists() or (root / "dist").exists():
        raise ValueError(
            "Remove committed .mycelium and dist directories before building."
        )
    documents, pins = site_files.sources(root)
    manifest = site_package.Manifest.model_validate(
        {
            "documents": documents,
            "media": [
                dict(
                    id=p.id,
                    path=p.asset,
                    version=p.version,
                    locale=p.locale,
                    sha256=p.sha256,
                )
                for p in pins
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
        json.dumps(reviewed), encoding="utf-8"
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
            _populate(root, destination, audience)
            progress("Preparing the build inputs", 0)
            astro_worker.build(root, destination.public_url, progress)
            progress("Checking the built website", 0)
            archive = io.BytesIO()
            with zipfile.ZipFile(
                archive, "w", compression=zipfile.ZIP_DEFLATED
            ) as bundle:
                site_files.pack(root, bundle)
            if archive.tell() > site_package.MAX_UPLOAD:
                raise ValueError(
                    "The compressed build without pinned media exceeds 32 MiB."
                )
            return Artifact(commit, archive.getvalue())
    except site.SiteRefused as exc:
        raise ValueError(str(exc)) from exc
    except OSError:
        raise ValueError(
            "Cannot prepare the temporary website files. Check paths and available space."
        ) from None
