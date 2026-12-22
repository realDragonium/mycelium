"""Build a static Astro project in two disposable Docker containers.

The online installer gets only the dependency manifests. Project code runs
offline. Transfer tar streams over the Docker client, never a host mount.
Dependency links stay inside Docker. Only ordinary output files come back.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import math
import os
import re
import selectors
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from .. import quarantine
from . import site_package, site_publishers

_MIB = 1024 * 1024
_TIMEOUT = 240
_WAKE_TIMEOUT = 180
_Progress = Callable[[str, int], None]
_INSTALL = """
mkdir site && cd site
tar -xf -
bun install --ignore-scripts --frozen-lockfile --registry=https://registry.npmjs.org >&2
tar -cf - node_modules
"""
_BUILD = r"""
mkdir site && cd site
# Dependency archive followed by project archive.
tar --ignore-zeros -xf -
# Only this shell writes progress. Its random marker stays out of argv and
# the project environment. Never forward test or build logs to the client.
marker=$(od -An -N16 -tx1 /dev/urandom | tr -d ' ')
printf 'tests:%s\n' "$marker" >&2
bun test --pass-with-no-tests >/dev/null 2>&1 || exit 40
printf 'build:%s\n' "$marker" >&2
bun run build >/dev/null 2>&1 || exit 41
tar -cf - dist
"""
_NAME = r"(?:@[\w-][\w.-]*/)?[\w-][\w.-]*"
_MANIFESTS = ("package.json", "bun.lock")


_GROUPS = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
)


def _check_ranges(value: dict[str, dict[str, str]]) -> None:
    for group in _GROUPS:
        for name, version in value.get(group, {}).items():
            if not re.fullmatch(_NAME, name) or not re.fullmatch(
                r"[\w.~^*+<>= |\-]+", version
            ):
                raise ValueError


def _dependencies(root: Path) -> dict[str, bytes]:
    """Accept only a single project locked to public npm packages.

    Bun's text lock is JSON with trailing commas. Re-encode both inputs so
    the installer sees exactly the parsed values. No lifecycle scripts,
    registry configuration, overrides or custom download locations.
    """
    try:
        package, lock = (root / name for name in _MANIFESTS)
        if any(
            p.is_symlink() or not p.is_file() or p.stat().st_size > 4 * _MIB
            for p in (package, lock)
        ):
            raise ValueError
        manifest = json.loads(package.read_bytes())
        frozen = json.loads(re.sub(r",(\s*[}\]])", r"\1", lock.read_text("utf-8")))
        spec = {"name": manifest["name"]}
        if not re.fullmatch(_NAME, spec["name"]) or "workspaces" in manifest:
            raise ValueError
        _check_ranges(manifest)
        spec.update({group: manifest[group] for group in _GROUPS if group in manifest})
        if set(frozen) - {
            "lockfileVersion",
            "configVersion",
            "workspaces",
            "packages",
        } or set(frozen["workspaces"]) != {""}:
            raise ValueError
        _check_ranges(frozen["workspaces"][""])
        for path, (identity, url, metadata, integrity) in frozen["packages"].items():
            _check_ranges(metadata)
            if (
                url != ""
                or not re.fullmatch(f"{_NAME}(?:/{_NAME})*", path)
                or not re.fullmatch(_NAME + r"@[0-9][\w.+-]*", identity)
                or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", integrity)
            ):
                raise ValueError
        return {
            "package.json": json.dumps(spec).encode(),
            "bun.lock": json.dumps(frozen).encode(),
        }
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError(
            "Provide package.json and a frozen bun.lock for a standalone project "
            "with integrity-pinned dependencies from the default npm registry."
        ) from None


def _project_files(root: Path) -> list[Path]:
    files = []
    total = 0
    for path in root.rglob("*"):
        name = path.relative_to(root)
        if name.as_posix() != ".mycelium/documents.json" and (
            any(p.startswith(".") or p == "node_modules" for p in name.parts)
            or name.parts[0] in {"dist", "sources"}
            or path.suffix.lower() in {".pem", ".key"}
        ):
            continue
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("The Astro project may contain only regular files.")
        if path.is_dir():
            continue
        files.append(path)
        total += path.stat().st_size
        if total > site_package.MAX_RELEASE or len(files) > site_package.MAX_FILES:
            raise ValueError("The Astro project exceeds 256 MiB or 10,000 files.")
    return files


def _command(image: str, name: str, public_url: str | None) -> list[str]:
    online = public_url is None
    return [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--interactive",
        "--name",
        name,
        "--user=1000:1000",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=1536m,mode=1777",
        "--memory=2g",
        "--memory-swap=2g",
        "--cpus=2",
        "--pids-limit=160",
        "--workdir=/tmp",
        "--log-driver=none",
        "--network=bridge" if online else "--network=none",
        "--entrypoint=/usr/bin/env",
        image,
        "-i",
        "HOME=/tmp",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "ASTRO_TELEMETRY_DISABLED=1",
        *([] if online else [f"SITE_URL={public_url}"]),
        "timeout",
        "-k",
        "5",
        str(_TIMEOUT),
        "/bin/sh",
        "-ec",
        _INSTALL if online else _BUILD,
    ]


def _stage_reader(progress: _Progress, deadline: float) -> Callable[[bytes], None]:
    """Recognize only the wrapper's two ordered signals, never a success state."""
    messages = bytearray()
    stage = 0

    def read(data: bytes) -> None:
        nonlocal stage
        if len(messages) + len(data) > 4096:
            raise ValueError("The Astro worker exceeded its diagnostic output limit.")
        messages.extend(data)
        first = re.search(rb"(?m)^tests:([0-9a-f]{32})\n", messages)
        if first is None:
            return
        remaining = max(1, math.ceil(deadline - time.monotonic()))
        if stage == 0:
            progress("Running project tests offline", remaining)
            stage = 1
        if stage == 1 and messages[first.end() :].startswith(
            b"build:" + first[1] + b"\n"
        ):
            progress("Building the Astro website", remaining)
            stage = 2

    return read


def _transfer(
    process: subprocess.Popen[bytes],
    output: BinaryIO,
    limit: int,
    progress: _Progress | None = None,
) -> int:
    """Bound even a process that never closes stdout or prints forever."""
    assert process.stdout is not None
    deadline = time.monotonic() + _TIMEOUT
    end = deadline + 15
    events = _stage_reader(progress, deadline) if progress else None
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ)
        if process.stderr is not None:
            streams.register(process.stderr, selectors.EVENT_READ)
        while (remaining := end - time.monotonic()) > 0:
            if not streams.get_map():
                return process.wait(timeout=max(0, end - time.monotonic()))
            for key, _ in streams.select(remaining):
                chunk = os.read(key.fd, 128 * 1024)
                if not chunk:
                    streams.unregister(key.fd)
                elif key.fileobj is process.stderr:
                    if events:
                        events(chunk)
                else:
                    if output.tell() + len(chunk) > limit:
                        raise ValueError("Astro worker output exceeded its size limit.")
                    output.write(chunk)
    raise ValueError("The Astro worker timed out. Check the project and Docker host.")


def _docker_env() -> dict[str, str]:
    # Keep Docker's own connection settings, never app credentials.
    return {
        key: value
        for key, value in os.environ.items()
        if key
        in {
            "PATH",
            "HOME",
            "USER",
            "SSH_AUTH_SOCK",
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
            "DOCKER_CONFIG",
        }
    }


def _start_instance(instance: str, region: str) -> bool:
    """Retry a start refused while an idle worker is still shutting down."""
    if quarantine.active():
        raise ValueError("Astro worker startup is disabled in quarantine.")
    try:
        boto3 = importlib.import_module("boto3")
        config = importlib.import_module("botocore.config").Config
        client = boto3.client(
            "ec2",
            region_name=region,
            config=config(
                ignore_configured_endpoint_urls=True,
                connect_timeout=3,
                read_timeout=5,
                retries={"total_max_attempts": 1},
            ),
        )
        client.start_instances(InstanceIds=[instance])
    except ImportError:
        raise ValueError("Install the s3 extra for EC2 Astro workers.") from None
    except Exception as exc:
        response = getattr(exc, "response", None)
        if (
            isinstance(response, dict)
            and response.get("Error", {}).get("Code") == "IncorrectInstanceState"
        ):
            return False
        raise ValueError(
            "Check the Astro EC2 instance, region and ec2:StartInstances permission."
        ) from None
    return True


def _ec2_target(env: dict[str, str]) -> tuple[str, str] | None:
    instance = os.getenv("MYCELIUM_ASTRO_EC2_INSTANCE_ID", "").strip()
    region = os.getenv("MYCELIUM_ASTRO_EC2_REGION", "").strip()
    if not instance and not region:
        return None
    if not re.fullmatch(
        r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", instance
    ) or not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-[1-9][0-9]*", region):
        raise ValueError(
            "Set both MYCELIUM_ASTRO_EC2_INSTANCE_ID and MYCELIUM_ASTRO_EC2_REGION."
        )
    certs = Path(env.get("DOCKER_CERT_PATH", ""))
    host = re.fullmatch(
        r"tcp://(?:[\w.-]+|\[[0-9a-fA-F:]+\]):([0-9]{1,5})", env.get("DOCKER_HOST", "")
    )
    if (
        not host
        or not 1 <= int(host[1]) <= 65535
        or env.get("DOCKER_CONTEXT")
        or env.get("DOCKER_TLS_VERIFY") != "1"
        or not certs.is_absolute()
        or not all(
            (certs / name).is_file() for name in ("ca.pem", "cert.pem", "key.pem")
        )
    ):
        raise ValueError(
            "EC2 requires a TCP DOCKER_HOST and verified Docker client TLS credentials."
        )
    return instance, region


def _wake_worker(
    env: dict[str, str], deadline: float, progress: _Progress | None = None
) -> bool:
    """Use Docker readiness instead of asking for EC2 status permissions."""
    target = _ec2_target(env)
    if target is None:
        return False
    if progress:
        progress("Checking the Docker TLS connection", 5)
    started = False
    requested = False
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            probe = subprocess.run(
                ["docker", "version", "--format", "{{.Server.Version}}"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=min(5, remaining),
                check=False,
            )
            if probe.returncode == 0:
                return started
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            raise ValueError(
                "Check Docker CLI access on the Mycelium server."
            ) from None
        if not started and deadline - time.monotonic() > 8:
            if progress and not requested:
                progress("Requesting EC2 worker start", 8)
            started = _start_instance(*target)
            if progress and (started or not requested):
                progress(
                    "Waiting for Docker to accept TLS connections"
                    if started
                    else "Waiting for the EC2 worker to finish stopping",
                    max(1, math.ceil(deadline - time.monotonic())),
                )
            requested = True
        time.sleep(max(0, min(5, deadline - time.monotonic())))
    raise ValueError(
        "The EC2 Astro worker did not become ready. Check Docker access and TLS."
    )


def _invoke(
    image: str,
    source: BinaryIO,
    output: BinaryIO,
    public_url: str | None,
    env: dict[str, str],
    progress: _Progress | None = None,
) -> int:
    source.seek(0)
    name = "mycelium-astro-" + uuid.uuid4().hex
    limit = 512 * _MIB if public_url is None else site_package.MAX_RELEASE + 32 * _MIB
    if progress:
        progress(
            "Installing dependencies"
            if public_url is None
            else "Sending the project to the offline worker",
            _TIMEOUT,
        )
    events = progress if public_url is not None else None
    try:
        with subprocess.Popen(
            _command(image, name, public_url),
            stdin=source,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if events else subprocess.DEVNULL,
            env=env,
        ) as process:
            try:
                return _transfer(process, output, limit, events)
            except BaseException:
                process.kill()
                # Killing the client does not guarantee a remote container stops.
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(
                        ["docker", "rm", "--force", name],
                        env=env,
                        timeout=15,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                raise
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(
            "Check Docker CLI access and the Astro worker daemon."
        ) from None


def _run(
    image: str,
    source: BinaryIO,
    output: BinaryIO,
    *,
    public_url: str | None = None,
    progress: _Progress | None = None,
) -> None:
    env = _docker_env()
    deadline = time.monotonic() + _WAKE_TIMEOUT
    if public_url is None:
        _wake_worker(env, deadline, progress)
    status = _invoke(image, source, output, public_url, env, progress)
    # Idle shutdown can race a successful probe. Retry a Docker launch failure
    # once, and only if the daemon really went away and needed another start.
    if status == 125 and _wake_worker(env, deadline, progress):
        output.seek(0)
        output.truncate()
        status = _invoke(image, source, output, public_url, env, progress)
    if status == 124:
        phase = (
            "Dependency installation"
            if public_url is None
            else "Offline tests and build"
        )
        raise ValueError(f"{phase} exceeded the {_TIMEOUT}-second worker timeout.")
    if status in {125, 126, 127}:
        raise ValueError(
            "Check Docker access and load MYCELIUM_ASTRO_IMAGE on the worker host."
        )
    if status:
        if public_url is None:
            raise ValueError(
                "Frozen dependency installation failed. Check bun.lock and npm access."
            )
        if status == 40:
            raise ValueError("Offline project tests failed. Run bun test locally.")
        if status == 41:
            raise ValueError("The Astro build failed. Run bun run build locally.")
        raise ValueError(
            "The offline Astro worker failed. Check the image and dist/ output."
        )


def _extract(archive: tarfile.TarFile, target: Path) -> None:
    total = files = 0
    for count, item in enumerate(archive, 1):
        if count > 2 * site_package.MAX_FILES:
            raise ValueError("Too many Astro output entries.")
        if item.name == "dist" and item.isdir():
            continue
        name = item.name.removeprefix("dist/")
        if item.name == name or not site_publishers.safe_path(name):
            raise ValueError("Unsafe path in Astro output.")
        if item.isdir():
            continue
        if not item.isreg() or item.issparse() or item.size < 0:
            raise ValueError("Astro output must contain only regular files.")
        files += 1
        total += item.size
        if total > site_package.MAX_RELEASE or files > site_package.MAX_FILES:
            raise ValueError("Astro output exceeds 256 MiB or 10,000 files.")
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = archive.extractfile(item)
        assert data is not None
        with data, path.open("xb") as file:
            shutil.copyfileobj(data, file)
    if not (target / "index.html").is_file():
        raise ValueError("The Astro build did not produce dist/index.html.")


def build(root: Path, public_url: str, progress: _Progress | None = None) -> None:
    """Build a clean, hydrated project. Only a new dist/ is written to root."""
    image = os.environ.get("MYCELIUM_ASTRO_IMAGE", "").strip()
    if not re.fullmatch(r"[\w][\w.:@/-]*", image):
        raise ValueError("Configure MYCELIUM_ASTRO_IMAGE to enable Astro builds.")
    if (root / "dist").exists() or (root / "dist").is_symlink():
        raise ValueError("The Astro project must start without dist/.")
    try:
        with tempfile.TemporaryFile() as manifests, tempfile.TemporaryFile() as project:
            with tarfile.open(fileobj=manifests, mode="w") as archive:
                for name, content in _dependencies(root).items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(content)
                    archive.addfile(entry, io.BytesIO(content))
            files = _project_files(root)
            _run(image, manifests, project, progress=progress)
            if progress:
                progress("Preparing the offline project files", 0)
            with tarfile.open(fileobj=project, mode="w") as archive:
                for path in files:
                    archive.add(
                        path, arcname=path.relative_to(root).as_posix(), recursive=False
                    )
            with (
                tempfile.TemporaryFile() as output,
                tempfile.TemporaryDirectory(dir=root) as work,
            ):
                _run(image, project, output, public_url=public_url, progress=progress)
                if progress:
                    progress("Checking the Astro output", 0)
                output.seek(0)
                with tarfile.open(fileobj=output, mode="r:") as archive:
                    _extract(archive, Path(work))
                Path(work).rename(root / "dist")
    except (OSError, tarfile.TarError):
        raise ValueError(
            "Cannot transfer the Astro project. Check file types, names and disk space."
        ) from None
