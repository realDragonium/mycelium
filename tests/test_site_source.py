"""GitHub source checkout with in-memory HTTPS responses and a real ZIP."""

from __future__ import annotations

import http.client
import io
import stat
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from mycelium import github_connections, product_settings
from mycelium.docgen import site_source

REPOSITORY = "example/user-docs"
SHA = "1" * 40
URL = f"https://codeload.github.com/{REPOSITORY}/legacy.zip/{SHA}?token=signed"
APP = github_connections.Connection(
    app_id=7, installation_id=8, repository_id=9, owner="Example", repo="user-docs"
)


def _zip(*names: str, link: str = "") -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("source/", b"")
        for name in names:
            archive.writestr(name, b"file data")
        if link:
            symlink = zipfile.ZipInfo(link)
            symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(symlink, b"../../target")
    return data.getvalue()


class _Response(io.BytesIO):
    def __init__(self, status: int, data: bytes = b"", location: str = ""):
        super().__init__(data)
        self.status = status
        self.location = location

    def getheader(self, name: str) -> str:
        assert name == "Location"
        return self.location


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> list[Mock]:
    archive = _zip(
        "source/package.json",
        "source/src/pages/index.astro",
        "source/.github/test",
        link="source/.agents/skills/write-page",
    )
    connections = [Mock(), Mock(), Mock()]
    for connection, response in zip(
        connections,
        [
            _Response(200, SHA.encode()),
            _Response(302, location=URL),
            _Response(200, archive),
        ],
        strict=True,
    ):
        connection.getresponse.return_value = response
    monkeypatch.delenv("MYCELIUM_QUARANTINE", raising=False)
    monkeypatch.setattr(github_connections, "load", lambda: {APP.name: APP})
    monkeypatch.setattr(
        github_connections, "access_token", Mock(return_value="app-token")
    )
    monkeypatch.setattr(http.client, "HTTPSConnection", Mock(side_effect=connections))
    return connections


def test_pins_branch_to_commit_and_only_authorizes_api_calls(
    tmp_path: Path, github: list[Mock], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    assert site_source.checkout(REPOSITORY, "release/next", tmp_path) == SHA
    token = github_connections.access_token
    assert isinstance(token, Mock)
    token.assert_called_once_with(APP.name, "example", "user-docs")
    constructor = http.client.HTTPSConnection
    assert isinstance(constructor, Mock)
    assert [c.args[0] for c in constructor.call_args_list] == [
        "api.github.com",
        "api.github.com",
        "codeload.github.com",
    ]
    calls = [connection.request.call_args for connection in github]
    assert calls[0].args == ("GET", f"/repos/{REPOSITORY}/commits/release%2Fnext")
    assert calls[1].args == ("GET", f"/repos/{REPOSITORY}/zipball/{SHA}")
    assert calls[2].args == ("GET", URL.removeprefix("https://codeload.github.com"))
    assert calls[0].kwargs["headers"]["Accept"] == "application/vnd.github.sha"
    for request in calls[:2]:
        assert request.kwargs["headers"]["Authorization"] == "Bearer app-token"
    assert "Authorization" not in calls[2].kwargs["headers"]
    assert "signed" not in caplog.text and "app-token" not in caplog.text
    assert (tmp_path / "src/pages/index.astro").read_bytes() == b"file data"
    assert {p.name for p in tmp_path.iterdir()} == {"src", "package.json"}
    assert all(c.close.called for c in github)


def test_uses_a_saved_token_binding_only_for_its_repo_on_github_dot_com(
    tmp_path: Path, github: list[Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_connections, "load", lambda: {})
    monkeypatch.setenv("DOCS_TOKEN", "repo-token")
    destination = product_settings.DestinationSettings(
        name="docs",
        owner="Example",
        repo="user-docs",
        base_branch="main",
        path_template="docs/{slug}.md",
        binding="docs",
    )
    settings = product_settings.DocumentationSettings(destinations=(destination,))
    monkeypatch.setattr(product_settings, "get", lambda _: settings)
    monkeypatch.setenv(
        "MYCELIUM_GITHUB_CREDENTIALS",
        '{"docs":{"host":"internal.example","token_env":"DOCS_TOKEN"}}',
    )
    with pytest.raises(ValueError, match="Connect this repository"):
        site_source.checkout(REPOSITORY, "main", tmp_path)
    monkeypatch.setenv(
        "MYCELIUM_GITHUB_CREDENTIALS", '{"docs":{"token_env":"DOCS_TOKEN"}}'
    )
    with pytest.raises(ValueError, match="Connect this repository"):
        site_source.checkout("different/user-docs", "main", tmp_path)
    site_source.checkout(REPOSITORY, "v1.0", tmp_path)
    headers = github[0].request.call_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer repo-token"


@pytest.mark.parametrize(
    ("repository", "ref"),
    [
        ("example", "main"),
        ("example/user-docs.git", "main"),
        ("https://github.com/example/user-docs", "main"),
        ("example/repo/nested", "main"),
        ("someone@host/repo", "main"),
        (REPOSITORY, ""),
        (REPOSITORY, "../other"),
        (REPOSITORY, "refs//tags"),
        (REPOSITORY, "main\n"),
    ],
)
def test_invalid_coordinates(repository: str, ref: str) -> None:
    with pytest.raises(ValueError):
        site_source.validate(repository, ref)


def test_disconnected_repositories_and_quarantine_do_not_download(
    tmp_path: Path, github: list[Mock], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_QUARANTINE", "1")
    with pytest.raises(ValueError, match="quarantine"):
        site_source.checkout(REPOSITORY, "main", tmp_path)
    monkeypatch.delenv("MYCELIUM_QUARANTINE")
    disconnected = APP.model_copy(update={"enabled": False})
    monkeypatch.setattr(github_connections, "load", lambda: {APP.name: disconnected})
    with pytest.raises(ValueError, match="Connect this repository"):
        site_source.checkout(REPOSITORY, "main", tmp_path)
    github[0].request.assert_not_called()


@pytest.mark.parametrize(
    "redirect",
    [
        URL.replace("https:", "http:"),
        URL.replace(".com", ".com.example"),
        URL.replace(SHA, "2" * 40),
        URL.replace(REPOSITORY, "other/user-docs"),
        URL.replace("https://", "https://user@"),
        "/user-docs.zip",
        "",
    ],
)
def test_rejects_unexpected_redirect_before_sending_a_second_host_a_request(
    tmp_path: Path, github: list[Mock], redirect: str
) -> None:
    github[1].getresponse.return_value = _Response(302, location=redirect)
    with pytest.raises(ValueError, match="archive address") as error:
        site_source.checkout(REPOSITORY, SHA, tmp_path)
    assert "signed" not in str(error.value)
    github[2].request.assert_not_called()


@pytest.mark.parametrize("step", [0, 1, 2])
def test_errors_never_expose_tokens_or_signed_links(
    tmp_path: Path, github: list[Mock], step: int
) -> None:
    github[step].request.side_effect = OSError("app-token " + URL)
    with pytest.raises(ValueError, match="connection") as error:
        site_source.checkout(REPOSITORY, "main", tmp_path)
    assert "signed" not in str(error.value) and "app-token" not in str(error.value)


@pytest.mark.parametrize("sha", [b"invalid", b"2" * 40])
def test_invalid_or_different_commit_is_refused(
    tmp_path: Path, github: list[Mock], sha: bytes
) -> None:
    github[0].getresponse.return_value = _Response(200, sha)
    with pytest.raises(ValueError, match="commit"):
        site_source.checkout(REPOSITORY, SHA, tmp_path)
    github[1].request.assert_not_called()


@pytest.mark.parametrize(
    "archive",
    [
        _zip("source/index", "source/../outside"),
        _zip("source/index", "other/file"),
        _zip("source/abc", "source/ABC"),
        _zip("source/file", "source/file/child"),
        _zip("source//file"),
        _zip("/source/file"),
        _zip(r"source/back\slash"),
        _zip("source/file", link="source/shortcut"),
        _zip("source/file", link="source/src"),
        _zip(),
        b"broken ZIP",
    ],
    # ZIP bytes hold the time, which would differ between parallel workers.
    ids=[
        "parent",
        "other-root",
        "case",
        "file-as-folder",
        "empty-part",
        "absolute",
        "backslash",
        "link",
        "linked-folder",
        "empty",
        "broken",
    ],
)
def test_unsafe_archive_is_refused_before_writing_files(
    tmp_path: Path, github: list[Mock], archive: bytes
) -> None:
    github[2].getresponse.return_value = _Response(200, archive)
    with pytest.raises(ValueError):
        site_source.checkout(REPOSITORY, "main", tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("limit", ["MAX_ARCHIVE", "MAX_SOURCE", "MAX_ENTRIES"])
def test_archive_limits(
    tmp_path: Path, github: list[Mock], monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setattr(site_source, limit, 2)
    with pytest.raises(ValueError, match="exceeds"):
        site_source.checkout(REPOSITORY, "main", tmp_path)
    assert not list(tmp_path.iterdir())


def test_no_overwrites_or_linked_roots(tmp_path: Path, github: list[Mock]) -> None:
    original = tmp_path / "package.json"
    original.write_text("existing")
    target = tmp_path / "empty"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    for root in (tmp_path, link):
        with pytest.raises(ValueError, match="empty local directory"):
            site_source.checkout(REPOSITORY, "main", root)
    assert original.read_text() == "existing" and not list(target.iterdir())
    github[0].request.assert_not_called()
