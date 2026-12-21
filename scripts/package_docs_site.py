"""Hydrate a trusted docs checkout or package its already-built static site.

Requires Python 3.11+. Only hydrate needs a Mycelium connection. Keep that
credential out of the build environment. This script never runs build code.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

# Run directly from the trusted Mycelium checkout, including with python -I.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from mycelium.site_files import MAX_RELEASE, Pin, package, sources  # noqa: E402


def _server(url: str) -> tuple[type[http.client.HTTPConnection], str, int | None, str]:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            re.fullmatch(r"[a-zA-Z0-9.:-]+", host)
            and not re.search(r"[?#@%\\\s\x00-\x1f]", url)
            and re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)*/?", parts.path)
            and parts.port != 0
        ):
            if parts.scheme == "https":
                return (
                    http.client.HTTPSConnection,
                    host,
                    parts.port,
                    parts.path.rstrip("/"),
                )
            if parts.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}:
                return (
                    http.client.HTTPConnection,
                    host,
                    parts.port,
                    parts.path.rstrip("/"),
                )
    except ValueError:
        pass
    raise ValueError(
        "Use an HTTPS server URL without credentials, or HTTP on loopback."
    )


def _download(server: str, pin: Pin, target: Path) -> None:
    client, host, port, prefix = _server(server)
    token = os.environ.get("MYCELIUM_TOKEN", "")
    if not re.fullmatch(r"[!-~]+", token):
        raise ValueError("Set MYCELIUM_TOKEN for the download.")
    connection = client(host, port, timeout=60)
    # A direct request cannot follow redirects or forward the token to another host.
    try:
        connection.request(
            "GET",
            f"{prefix}/api/media/{pin.id}/content",
            headers={"Authorization": f"Bearer {token}"},
        )
        with (
            connection.getresponse() as response,
            tempfile.NamedTemporaryFile(
                dir=target.parent, suffix=target.suffix
            ) as staged,
        ):
            if response.status != 200:
                raise ValueError(
                    f"Downloading {pin.asset} returned HTTP {response.status}."
                )
            digest = hashlib.sha256()
            while chunk := response.read(128 * 1024):
                if staged.tell() + len(chunk) > MAX_RELEASE:
                    raise ValueError("Media exceeds the release size limit.")
                digest.update(chunk)
                staged.write(chunk)
            if digest.hexdigest() != pin.sha256:
                raise ValueError(f"SHA-256 mismatch for {pin.asset}.")
            staged.flush()
            os.link(staged.name, target)  # Atomic, and never replaces an existing file.
    except (http.client.HTTPException, OSError):
        raise ValueError(f"Could not download or save {pin.asset}.") from None
    finally:
        connection.close()


def hydrate(root: Path, server: str) -> None:
    _server(server)
    _, pins = sources(root)
    assets = root / "src/assets"
    if (root / "src").is_symlink() or assets.is_symlink():
        raise ValueError("Use a local src/assets directory.")
    assets.mkdir(parents=True, exist_ok=True)
    for pin in pins:
        target = assets / pin.asset
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"Expected a regular file at {target}.")
        if (root / ".git").exists():
            ignored = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "check-ignore",
                    "-q",
                    "--",
                    str(target.relative_to(root)),
                ],
                cwd=root,
                env={
                    k: v
                    for k, v in os.environ.items()
                    if k != "MYCELIUM_TOKEN" and not k.startswith("GIT_")
                },
            )
            if ignored.returncode != 0:
                raise ValueError(
                    f"Ensure {target.relative_to(root)} is untracked and ignored by Git."
                )
        if target.exists():
            with target.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != pin.sha256:
                    raise ValueError(f"Refusing to overwrite {target}.")
        else:
            _download(server, pin, target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser(
        "hydrate", help="Download pinned originals for a local build."
    )
    download.add_argument("--server", required=True)
    bundle = commands.add_parser(
        "package", help="Package dist/ without pinned originals."
    )
    bundle.add_argument(
        "--out", type=Path, required=True, help="New ZIP path outside dist/"
    )
    for command in (download, bundle):
        command.add_argument(
            "--root", type=Path, default=Path.cwd(), help="Docs repository root"
        )
    args = parser.parse_args()
    try:
        if args.command == "hydrate":
            hydrate(args.root.resolve(), args.server)
            print("Pinned assets are ready for a local build.")
        else:
            package(args.root.resolve(), args.out)
            print(f"Wrote {args.out}")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
