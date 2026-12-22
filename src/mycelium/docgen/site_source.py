"""Fetch a connected GitHub repository at one resolved commit for a site build.

The GitHub credential stays on the API host. The short-lived archive URL
goes only to GitHub's download host. Neither is written to the checkout.
"""

from __future__ import annotations

import http.client
import io
import os
import re
import shutil
import stat
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from .. import github_connections, product_settings, quarantine
from . import github_destination
from .destinations import DestinationError

MAX_ARCHIVE = 64 * 1024 * 1024
MAX_SOURCE = 256 * 1024 * 1024
MAX_ENTRIES = 10_000
_API = "api.github.com"
_DOWNLOAD = "codeload.github.com"
# Tooling metadata can include links to other agent skills. None of it is
# input to the Astro build, so leave those trees out entirely.
_OMIT = {".agents", ".claude", ".github", ".git"}


class _SourceError(ValueError):
    """Only our own messages may cross the boundary to the operator."""


def validate(repository: str, ref: str) -> None:
    """Validate the source coordinates without requiring a network connection."""
    owner, _, repo = repository.partition("/")
    try:
        github_destination.validate_repository("site", owner, repo, ref)
    except DestinationError:
        raise _SourceError(
            "Enter a GitHub repository as owner/repo and a branch, tag or commit."
        ) from None
    if repo.lower().endswith(".git"):
        raise _SourceError("Enter owner/repo without the .git suffix.")


def _token(repository: str) -> str:
    """Reuse only existing access associated with this exact repository."""
    owner, repo = repository.split("/")
    for connection in github_connections.load().values():
        if connection.enabled and (
            f"{connection.owner}/{connection.repo}".lower() == repository.lower()
        ):
            return github_connections.access_token(connection.name, owner, repo)

    settings = product_settings.get(product_settings.DocumentationSettings)
    for destination in settings.destinations:
        if f"{destination.owner}/{destination.repo}".lower() != repository.lower():
            continue
        config = destination.destination()
        if config.host.lower() == "github.com" and config.token_env:
            token = os.environ.get(config.token_env)
            if token:
                return token
    raise _SourceError(
        "Connect this repository under Documentation delivery or configure "
        "a GitHub destination for it with a working server credential."
    )


@contextmanager
def _get(
    host: str,
    path: str,
    *,
    token: str = "",
    accept: str = "application/vnd.github+json",
) -> Iterator[http.client.HTTPResponse]:
    # Do not log signed download URLs or automatically follow redirects.
    headers = {"User-Agent": "Mycelium-site-builder"}
    if host == _API:
        headers.update(
            {
                "Authorization": "Bearer " + token,
                "Accept": accept,
                "X-GitHub-Api-Version": "2022-11-28",
            }
        )
    connection = http.client.HTTPSConnection(host, timeout=60)
    try:
        connection.request("GET", path, headers=headers)
        with connection.getresponse() as response:
            yield response
    finally:
        connection.close()


def _commit(repository: str, ref: str, token: str) -> str:
    path = f"/repos/{repository}/commits/{quote(ref, safe='')}"
    with _get(_API, path, token=token, accept="application/vnd.github.sha") as response:
        if response.status != 200:
            raise _SourceError(
                "GitHub could not resolve the ref. Check the branch, tag or commit "
                "and the repository's Contents read permission."
            )
        sha = response.read(64).strip()
    if not re.fullmatch(rb"[0-9a-f]{40}", sha):
        raise _SourceError("GitHub returned an invalid commit ID.")
    commit = sha.decode("ascii")
    if re.fullmatch(r"[a-fA-F0-9]{40}", ref) and ref.lower() != commit:
        raise _SourceError("GitHub returned a different commit than requested.")
    return commit


def _archive(repository: str, sha: str, token: str) -> bytes:
    with _get(_API, f"/repos/{repository}/zipball/{sha}", token=token) as response:
        if response.status != 302:
            raise _SourceError(
                "GitHub did not provide a download. Check repository access."
            )
        address = urlsplit(response.getheader("Location") or "")
    if (
        address.scheme != "https"
        or address.netloc != _DOWNLOAD
        or address.fragment
        or address.path.lower()
        not in {
            f"/{repository.lower()}/legacy.zip/{sha}",
            f"/{repository.lower()}/zip/{sha}",
        }
    ):
        raise _SourceError("GitHub returned an unexpected archive address.")
    path = address.path + ("?" + address.query if address.query else "")
    with _get(_DOWNLOAD, path) as response:
        if response.status != 200:
            raise _SourceError("GitHub could not serve the archive. Retry the build.")
        data = response.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE:
        raise _SourceError("The GitHub source ZIP exceeds 64 MiB.")
    return data


def _entries(archive: zipfile.ZipFile) -> dict[Path, zipfile.ZipInfo]:
    """Validate the entire archive and strip GitHub's common top-level directory."""
    if len(archive.filelist) > MAX_ENTRIES:
        raise _SourceError("The GitHub source ZIP exceeds 10,000 entries.")
    files: dict[Path, zipfile.ZipInfo] = {}
    seen: set[str] = set()
    total = 0
    prefix = ""
    for entry in archive.infolist():
        name = entry.filename.removesuffix("/")
        parts = name.split("/")
        if (
            entry.filename != entry.orig_filename
            or not name.isprintable()
            or "\\" in name
            or ":" in name
            or any(part in {"", ".", ".."} for part in parts)
            or (prefix and prefix != parts[0])
            or (len(parts) == 1 and not entry.is_dir())
            or name.casefold() in seen
        ):
            raise _SourceError("The GitHub source ZIP has unsafe or duplicate paths.")
        prefix = parts[0]
        seen.add(name.casefold())
        total += entry.file_size
        if total > MAX_SOURCE:
            raise _SourceError("The expanded GitHub source exceeds 256 MiB.")
        if len(parts) == 1 or parts[1] in _OMIT:
            continue
        if entry.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
            raise _SourceError("Unsupported GitHub archive compression.")
        expected = stat.S_IFDIR if entry.is_dir() else stat.S_IFREG
        if stat.S_IFMT(entry.external_attr >> 16) not in (0, expected):
            raise _SourceError(
                "Remove symbolic links and special files from the site source."
            )
        if not entry.is_dir():
            files[Path(*parts[1:])] = entry
    if not files:
        raise _SourceError("The GitHub source archive has no build files.")
    if any(parent in files for path in files for parent in path.parents):
        raise _SourceError("A GitHub source path is both a file and directory.")
    return files


def checkout(repository: str, ref: str, root: Path) -> str:
    """Populate an existing empty private build directory and return the commit SHA."""
    validate(repository, ref)
    if quarantine.active():
        raise _SourceError("GitHub website builds are disabled in quarantine.")
    try:
        if root.is_symlink() or not root.is_dir() or any(root.iterdir()):
            raise _SourceError("Use an empty local directory for the website build.")
        token = _token(repository)
        sha = _commit(repository, ref, token)
        data = _archive(repository, sha, token)
    except _SourceError:
        raise
    except Exception:
        raise _SourceError(
            "Cannot download the site source. Check the GitHub connection and retry."
        ) from None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for path, entry in _entries(archive).items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
    except _SourceError:
        raise
    except Exception:
        raise _SourceError(
            "Cannot unpack the GitHub ZIP. Check the build volume and source paths."
        ) from None
    return sha
