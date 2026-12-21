"""Boundary between a private repository checkout and disposable workers."""

import io
import json
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from mycelium.docgen import astro_worker as worker

IMAGE = "example/astro:1"
URL = "https://help.example.org/"
INTEGRITY = "sha512-" + "a" * 86 + "=="


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCELIUM_ASTRO_IMAGE", IMAGE)
    monkeypatch.delenv("MYCELIUM_ASTRO_EC2_INSTANCE_ID", raising=False)
    monkeypatch.delenv("MYCELIUM_ASTRO_EC2_REGION", raising=False)
    spec = {"name": "help", "dependencies": {"astro": "1.0.0"}}
    lock = {
        "lockfileVersion": 2,
        "workspaces": {"": spec},
        "packages": {"astro": ["astro@1.0.0", "", {}, INTEGRITY]},
    }
    (tmp_path / "package.json").write_text(
        json.dumps(
            {**spec, "scripts": {"preinstall": "never online", "build": "astro build"}}
        )
    )
    (tmp_path / "bun.lock").write_text(json.dumps(lock)[:-1] + ",\n}")
    for path in (
        ".env",
        ".npmrc",
        ".mycelium/documents.json",
        "sources/test.json",
        "astro.config.mjs",
        "src/components/CustomHeader.astro",
        "src/styles/theme.css",
        "src/content/docs/index.mdx",
        "public/logo.svg",
        "src/assets/demo.mp4",
        "tests/site.ts",
    ):
        target = tmp_path / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(path)
    return tmp_path


def _member(archive, path, kind=tarfile.REGTYPE):
    item = tarfile.TarInfo(path)
    item.type = kind
    item.size = 4 if item.isreg() else 0
    archive.addfile(item, io.BytesIO(b"site"))


def test_separate_installer_and_offline_inputs(project, monkeypatch):
    calls = []

    def run(image, source, output, *, public_url=None, progress=None):
        calls.append((image, public_url))
        source.seek(0)
        with tarfile.open(fileobj=source, mode="r:", ignore_zeros=True) as archive:
            if public_url is None:
                assert set(archive.getnames()) == {"package.json", "bun.lock"}
                assert b"scripts" not in archive.extractfile("package.json").read()
            else:
                assert set(archive.getnames()) == {
                    "package.json",
                    "bun.lock",
                    ".mycelium/documents.json",
                    "node_modules/astro",
                    "astro.config.mjs",
                    "src/components/CustomHeader.astro",
                    "src/styles/theme.css",
                    "src/content/docs/index.mdx",
                    "public/logo.svg",
                    "src/assets/demo.mp4",
                    "tests/site.ts",
                }
                assert b"astro build" in archive.extractfile("package.json").read()
        with tarfile.open(fileobj=output, mode="w") as archive:
            _member(
                archive,
                "node_modules/astro" if public_url is None else "dist/index.html",
            )

    monkeypatch.setattr(worker, "_run", run)
    worker.build(project, URL)
    assert calls == [(IMAGE, None), (IMAGE, URL)]
    assert (project / "dist/index.html").read_bytes() == b"site"
    assert not (project / "node_modules").exists()


def test_both_workers_are_disposable_and_only_install_has_network():
    install = worker._command(IMAGE, "installer", None)
    build = worker._command(IMAGE, "builder", URL)
    for command in [install, build]:
        assert {
            "--read-only",
            "--rm",
            "--user=1000:1000",
            "--cap-drop=ALL",
            "--log-driver=none",
            "--security-opt=no-new-privileges",
            "--memory=2g",
            "--pids-limit=160",
            "--pull=never",
        } <= set(command)
        assert not any(
            part.startswith(("-v", "--mount", "--volume")) for part in command
        )
        assert "docker.sock" not in " ".join(command)
    assert "--network=bridge" in install and "--ignore-scripts" in install[-1]
    assert "--frozen-lockfile" in install[-1]
    assert "--network=none" in build and f"SITE_URL={URL}" in build
    assert "ASTRO_TELEMETRY_DISABLED=1" in build
    assert build[-1].index("bun test") < build[-1].index("bun run build")


@pytest.mark.parametrize("image", ["", "--privileged", "image other"])
def test_worker_must_be_enabled(project, monkeypatch, image):
    monkeypatch.setenv("MYCELIUM_ASTRO_IMAGE", image)
    with pytest.raises(ValueError, match="MYCELIUM_ASTRO_IMAGE"):
        worker.build(project, URL)


@pytest.mark.parametrize("file", ["package.json", "bun.lock", "nested", "integrity"])
def test_reject_custom_dependency_sources_before_install(project, monkeypatch, file):
    monkeypatch.setattr(
        worker, "_run", lambda *a, **k: pytest.fail("unexpected worker")
    )
    if file == "package.json":
        path = project / file
        path.write_text(path.read_text().replace("1.0.0", "git+https://host/project"))
    else:
        path = project / "bun.lock"
        content = path.read_text()
        if file == "nested":
            content = content.replace(
                "{}", '{"dependencies":{"pkg":"http://host/tar"}}'
            )
        if file == "bun.lock":
            content = content.replace(
                '"astro@1.0.0", ""', '"astro@1.0.0", "https://host/secret"'
            )
        if file == "integrity":
            content = content.replace(INTEGRITY, "")
        path.write_text(content)
    with pytest.raises(ValueError, match="npm registry") as error:
        worker.build(project, URL)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("dist/../outside", tarfile.REGTYPE),
        ("/tmp/file", tarfile.REGTYPE),
        ("dist/.env", tarfile.REGTYPE),
        ("dist/link", tarfile.SYMTYPE),
        ("dist/link", tarfile.LNKTYPE),
        ("dist/file", tarfile.FIFOTYPE),
        ("dist/index.html", tarfile.REGTYPE),
    ],
)
def test_bad_archive_is_discarded_without_writing_dist(
    project, monkeypatch, path, kind
):
    def run(image, source, output, *, public_url=None, progress=None):
        if public_url is not None:
            with tarfile.open(fileobj=output, mode="w") as archive:
                _member(archive, "dist/index.html")
                _member(archive, path, kind)

    monkeypatch.setattr(worker, "_run", run)
    before = set(project.iterdir())
    with pytest.raises(ValueError):
        worker.build(project, URL)
    assert set(project.iterdir()) == before


def test_a_failed_worker_does_not_forward_logs_or_app_secrets(
    project, monkeypatch, capfd
):
    # Stand in for the Docker CLI without requiring a daemon or network.
    monkeypatch.setenv("MYCELIUM_TOKEN", "test-token")
    monkeypatch.setattr(
        worker,
        "_command",
        lambda *_: [
            sys.executable,
            "-c",
            "import os,sys; print('test-token', file=sys.stderr); sys.exit(0 if 'MYCELIUM_TOKEN' in os.environ else 2)",
        ],
    )
    with pytest.raises(ValueError, match="Frozen dependency") as error:
        worker.build(project, URL)
    assert "test-token" not in str(error.value)
    assert capfd.readouterr() == ("", "")


def test_transfers_stop_at_the_limit():
    with (
        tempfile.TemporaryFile() as output,
        subprocess.Popen(
            [sys.executable, "-c", "print('output')"], stdout=subprocess.PIPE
        ) as process,
    ):
        with pytest.raises(ValueError, match="size limit"):
            worker._transfer(process, output, 3)
        assert output.tell() == 0


def test_timeouts_remove_remote_containers(project, monkeypatch):
    monkeypatch.setattr(
        worker,
        "_command",
        lambda *_: [sys.executable, "-c", "import time; time.sleep(20)"],
    )
    monkeypatch.setattr(worker, "_TIMEOUT", -15)
    cleaned = []
    monkeypatch.setattr(
        subprocess, "run", lambda command, **kw: cleaned.append(command)
    )
    with pytest.raises(ValueError, match="timed out"):
        worker.build(project, URL)
    assert cleaned[0][:3] == ["docker", "rm", "--force"]
    assert cleaned[0][-1].startswith("mycelium-astro-")


INSTANCE = "i-0123456789abcdef0"


@pytest.fixture
def ec2(project, monkeypatch):
    certs = project / ".docker"
    certs.mkdir()
    for name in ("ca.pem", "cert.pem", "key.pem"):
        (certs / name).write_text("test")
    monkeypatch.setenv("MYCELIUM_ASTRO_EC2_INSTANCE_ID", INSTANCE)
    monkeypatch.setenv("MYCELIUM_ASTRO_EC2_REGION", "eu-west-1")
    monkeypatch.setenv("DOCKER_HOST", "tcp://worker.internal:2376")
    monkeypatch.setenv("DOCKER_CERT_PATH", str(certs))
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "never-forward")
    monkeypatch.setenv("MYCELIUM_TOKEN", "never-forward")
    sdk = Mock()
    modules = {"boto3": sdk, "botocore.config": Mock()}
    monkeypatch.setattr(
        worker, "importlib", SimpleNamespace(import_module=modules.__getitem__)
    )
    probe = Mock(return_value=SimpleNamespace(returncode=1))
    monkeypatch.setattr(subprocess, "run", probe)
    state = SimpleNamespace(sdk=sdk, api=sdk.client.return_value, probe=probe, now=0)

    def sleep(seconds):
        state.now += seconds

    monkeypatch.setattr(
        worker, "time", SimpleNamespace(monotonic=lambda: state.now, sleep=sleep)
    )
    return state


def test_ready_worker_needs_no_aws_access(ec2):
    ec2.probe.return_value.returncode = 0
    progress = Mock()
    assert not worker._wake_worker(worker._docker_env(), 180, progress)
    progress.assert_called_once_with("Checking the Docker TLS connection", 5)
    ec2.sdk.client.assert_not_called()
    (command,) = ec2.probe.call_args.args
    options = ec2.probe.call_args.kwargs
    assert command[:2] == ["docker", "version"]
    assert options["env"]["DOCKER_TLS_VERIFY"] == "1"
    assert "never-forward" not in options["env"].values()
    assert options["stdout"] == options["stderr"] == subprocess.DEVNULL


def test_worker_start_retries_stopping_then_waits_for_docker(ec2):
    class Stopping(Exception):
        response = {"Error": {"Code": "IncorrectInstanceState"}}

    ec2.api.start_instances.side_effect = [Stopping(), {}]
    ec2.probe.side_effect = [
        subprocess.TimeoutExpired("docker", 5),
        *(SimpleNamespace(returncode=n) for n in (1, 1, 0)),
    ]
    progress = Mock()
    assert worker._wake_worker(worker._docker_env(), 180, progress)
    assert progress.call_args_list == [
        call("Checking the Docker TLS connection", 5),
        call("Requesting EC2 worker start", 8),
        call("Waiting for the EC2 worker to finish stopping", 180),
        call("Waiting for Docker to accept TLS connections", 175),
    ]
    assert ec2.sdk.client.call_args.args == ("ec2",)
    assert ec2.sdk.client.call_args.kwargs["region_name"] == "eu-west-1"
    assert ec2.api.method_calls == [call.start_instances(InstanceIds=[INSTANCE])] * 2
    assert ec2.now == 15


def test_worker_start_is_bounded_and_errors_are_safe(ec2):
    with pytest.raises(ValueError, match="did not become ready"):
        worker._wake_worker(worker._docker_env(), 180)
    assert ec2.now == 180
    ec2.api.start_instances.assert_called_once_with(InstanceIds=[INSTANCE])
    ec2.api.start_instances.side_effect = RuntimeError("sensitive cloud error")
    with pytest.raises(ValueError, match="ec2:StartInstances") as error:
        worker._wake_worker(worker._docker_env(), ec2.now + 180)
    assert "sensitive" not in str(error.value)


def test_missing_docker_cli_or_sdk_cannot_start_a_host(ec2, monkeypatch):
    ec2.probe.side_effect = FileNotFoundError
    with pytest.raises(ValueError, match="Docker CLI"):
        worker._wake_worker(worker._docker_env(), 180)
    ec2.probe.side_effect = None
    monkeypatch.setattr(
        worker.importlib, "import_module", Mock(side_effect=ModuleNotFoundError)
    )
    with pytest.raises(ValueError, match="s3 extra"):
        worker._wake_worker(worker._docker_env(), 180)
    ec2.sdk.client.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("MYCELIUM_ASTRO_EC2_INSTANCE_ID", "i-1234"),
        ("MYCELIUM_ASTRO_EC2_REGION", ""),
        ("DOCKER_HOST", "unix:///var/run/docker.sock"),
        ("DOCKER_CONTEXT", "override"),
        ("DOCKER_TLS_VERIFY", "0"),
        ("DOCKER_CERT_PATH", "/missing-certs"),
    ],
)
def test_invalid_worker_config_cannot_start_a_host(
    project, ec2, monkeypatch, key, value
):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="EC2"):
        worker.build(project, URL)
    ec2.probe.assert_not_called()
    ec2.sdk.client.assert_not_called()


def test_rejected_project_cannot_wake_a_host(project, ec2):
    (project / "link").symlink_to(project / "package.json")
    with pytest.raises(ValueError, match="regular files"):
        worker.build(project, URL)
    ec2.probe.assert_not_called()
    ec2.sdk.client.assert_not_called()


def test_idle_shutdown_after_readiness_retries_launch_once(ec2, monkeypatch):
    ec2.probe.side_effect = [SimpleNamespace(returncode=n) for n in (0, 1, 0)]
    invoke = Mock(side_effect=[125, 0])
    monkeypatch.setattr(worker, "_invoke", invoke)
    output = io.BytesIO(b"partial")
    worker._run(IMAGE, io.BytesIO(), output)
    assert invoke.call_count == 2 and output.getvalue() == b""
    ec2.api.start_instances.assert_called_once_with(InstanceIds=[INSTANCE])


@pytest.mark.parametrize("fail_at", ["", "test", "run"])
def test_offline_progress_comes_from_the_shell_and_never_logs(
    project, tmp_path_factory, monkeypatch, capfd, fail_at
):
    # Exercise the actual shell wrapper and both pipes without a Docker daemon.
    # The installer returns no dependencies, so BSD tar needs no --ignore-zeros.
    work = tmp_path_factory.mktemp("offline")
    bun = work / "bun"
    bun.write_text(
        "#!/bin/sh\n"
        "echo 'repository secret'\n"
        "echo 'build:00000000000000000000000000000000' >&2\n"
        "echo 'private test log' >&2\n"
        f'[ "$1" != "{fail_at}" ] || exit 1\n'
        'if [ "$1" = run ]; then mkdir dist && echo hello > dist/index.html; fi\n'
    )
    bun.chmod(0o700)

    def command(image, name, public_url):
        if public_url is None:
            return ["/bin/sh", "-ec", "cat >/dev/null"]
        script = 'cd "$1"; export PATH="$1:$PATH"\n' + worker._BUILD.replace(
            "tar --ignore-zeros", "tar"
        )
        return ["/bin/sh", "-ec", script, "offline", str(work)]

    monkeypatch.setattr(worker, "_command", command)
    stages = []

    def progress(label, timeout):
        stages.append((label, timeout))

    if fail_at:
        message = (
            "Offline project tests failed"
            if fail_at == "test"
            else "Astro build failed"
        )
        with pytest.raises(ValueError, match=message):
            worker.build(project, URL, progress)
        assert not (project / "dist").exists()
    else:
        worker.build(project, URL, progress)
        assert (project / "dist/index.html").read_text() == "hello\n"
    labels = [
        "Installing dependencies",
        "Preparing the offline project files",
        "Sending the project to the offline worker",
        "Running project tests offline",
    ]
    if fail_at != "test":
        labels.append("Building the Astro website")
    if not fail_at:
        labels.append("Checking the Astro output")
    assert [label for label, _ in stages] == labels
    assert 0 < stages[3][1] <= stages[2][1] == worker._TIMEOUT
    assert capfd.readouterr() == ("", "")


def test_stage_markers_are_ordered_and_share_one_offline_deadline(ec2):
    progress = Mock()
    feed = worker._stage_reader(progress, 240)
    token = b"1" * 32
    feed(b"build:" + token + b"\ntests:" + token[:8])
    progress.assert_not_called()
    ec2.now = 12
    feed(token[8:] + b"\nbui")
    progress.assert_called_once_with("Running project tests offline", 228)
    ec2.now = 30
    feed(b"ld:" + token + b"\n")
    feed(b"build:" + token + b"\n")
    assert progress.call_args_list[-1] == call("Building the Astro website", 210)
    assert progress.call_count == 2
    with pytest.raises(ValueError, match="diagnostic output limit"):
        feed(b"X" * 4097)


def test_docker_timeout_has_a_phase_specific_message(project, monkeypatch):
    monkeypatch.setattr(worker, "_invoke", Mock(return_value=124))
    with pytest.raises(ValueError, match="Dependency installation exceeded"):
        worker.build(project, URL)
