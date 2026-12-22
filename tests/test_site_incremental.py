"""Exercise the real upload, cache, journal and retry path with fake AWS clients."""

import json
from unittest.mock import Mock, call

import pytest

from docgen_corpus import db  # noqa: F401
from mycelium import errors, prompt_store
from mycelium.docgen import site, site_publishers
from mycelium.docgen import site_deployments as sites
from mycelium.http.site_deployments import BASE
from test_public_site import library  # noqa: F401
from test_site_deployments import _destination, _save, client  # noqa: F401

VIDEO = "_astro/tour.abc123.mp4"
NAME = "Public help"


@pytest.fixture
def hosting(library, monkeypatch):  # noqa: F811
    _save(_destination(distribution_id="E123"))
    files = {"index.html": b"home", "help/index.html": b"help", VIDEO: b"recording"}
    aws = Mock()
    monkeypatch.setattr(site, "render_public", lambda *a, **k: files)
    monkeypatch.setattr(
        site_publishers,
        "_clients",
        lambda target, invalidate: (
            aws,
            aws if invalidate and target.distribution_id else None,
        ),
    )
    return files, aws


def _publish(*, revision=1, full=False, progress=None):
    plan = sites.plan(NAME, revision, None, full=full)
    return sites.publish(
        NAME, revision, None, plan.digest, "admin", full=full, progress=progress
    )


def test_progress_follows_the_reviewed_transfer_including_full_and_noop(hosting):
    files, _ = hosting
    _publish()
    files["help/index.html"] = b"new"
    progress = Mock()
    _publish(progress=progress)
    assert progress.call_args_list == [
        call("Preparing to publish", 0, 1, 0, 3),
        call("Uploading website files", 0, 1, 0, 3),
        call("Uploading website files", 1, 1, 3, 3),
        call("Requesting cache refresh", 1, 1, 3, 3),
        call("Saving the deployment receipt", 1, 1, 3, 3),
    ]

    progress.reset_mock()
    full = _publish(full=True, progress=progress)
    assert progress.call_args_list == [
        call("Preparing to publish", 0, 3, 0, 16),
        call("Uploading website files", 0, 3, 0, 16),
        call("Uploading website files", 1, 3, 9, 16),
        call("Uploading website files", 2, 3, 12, 16),
        call("Uploading website files", 3, 3, 16, 16),
        call("Requesting cache refresh", 3, 3, 16, 16),
        call("Saving the deployment receipt", 3, 3, 16, 16),
    ]

    progress.reset_mock()
    assert _publish(progress=progress) == full
    progress.assert_called_once_with("No website changes to publish", 0, 0, 0, 0)


def test_noop_preserves_receipt_and_article_edit_reuses_video(hosting, monkeypatch):
    files, aws = hosting
    first = _publish()
    assert first.uploaded == first.files == 3
    assert first.upload_bytes == first.bytes == 17
    aws.create_invalidation.assert_called_once()
    aws.reset_mock()
    with monkeypatch.context() as local:
        local.setattr(
            site_publishers, "_clients", lambda *a, **kw: pytest.fail("unnecessary I/O")
        )
        plan = sites.plan(NAME, 1, None)
        assert not plan.needs_publish and not plan.upload_bytes and not plan.cache_paths
        assert _publish() == first

    files["help/index.html"] = b"new"
    plan = sites.plan(NAME, 1, None)
    assert plan.updates == ["help/index.html"] and plan.cache_paths
    assert plan.upload_bytes == 3
    second = _publish()
    assert second.uploaded == 1 and second.upload_bytes == 3
    aws.put_object.assert_called_once()
    assert aws.put_object.call_args.kwargs["Key"] == "help/index.html"
    aws.create_invalidation.assert_called_once()
    aws.delete_object.assert_not_called()


def test_deletion_only_and_retired_asset_inventory(hosting):
    files, aws = hosting
    _publish()
    aws.reset_mock()
    video = files.pop(VIDEO)
    del files["help/index.html"]
    plan = sites.plan(NAME, 1, None)
    assert plan.retained == {VIDEO: ""} and plan.removals == ["help/index.html"]
    progress = Mock()
    result = _publish(progress=progress)
    assert progress.call_args_list == [
        call("Preparing to publish", 0, 0, 0, 0),
        call("Deleting obsolete files (0 of 1)", 0, 0, 0, 0),
        call("Deleting obsolete files (1 of 1)", 0, 0, 0, 0),
        call("Requesting cache refresh", 0, 0, 0, 0),
        call("Saving the deployment receipt", 0, 0, 0, 0),
    ]
    assert result.uploaded == result.upload_bytes == 0
    aws.put_object.assert_not_called()
    aws.delete_object.assert_called_once_with(
        Bucket="example-public", Key="help/index.html"
    )
    aws.create_invalidation.assert_called_once()
    aws.reset_mock()

    assert sites.plan(NAME, 1, None).retained == {VIDEO: result.published_at}
    files[VIDEO] = video
    plan = sites.plan(NAME, 1, None)
    assert plan.additions == [VIDEO] and not plan.retained and not plan.cache_paths
    _publish()
    aws.put_object.assert_called_once()
    aws.create_invalidation.assert_not_called()
    del files[VIDEO]
    aws.reset_mock()
    assert sites.plan(NAME, 1, None).needs_publish
    _publish()
    assert not aws.method_calls and not sites.plan(NAME, 1, None).needs_publish


def test_cache_failure_retries_without_reuploading_and_keeps_last_receipt(hosting):
    files, aws = hosting
    first = _publish()
    files["index.html"] = b"edit"
    del files["help/index.html"]
    aws.create_invalidation.side_effect = RuntimeError
    with pytest.raises(site_publishers.PublisherError, match="cache refresh failed"):
        _publish()
    assert sites.view().receipts[NAME] == first
    aws.reset_mock()
    aws.create_invalidation.side_effect = None
    retry = sites.plan(NAME, 1, None)
    assert retry.incomplete and retry.cache_paths and retry.needs_publish
    assert retry.upload_bytes == retry.removed == 0
    assert _publish().uploaded == 0
    assert [action[0] for action in aws.method_calls] == ["create_invalidation"]
    assert not sites.plan(NAME, 1, None).incomplete


def test_partial_upload_does_not_repeat_acknowledged_writes(hosting):
    _, aws = hosting

    def reject_home(**values):
        if values["Key"] == "index.html":
            raise RuntimeError

    aws.put_object.side_effect = reject_home
    progress = Mock()
    with pytest.raises(site_publishers.PublisherError):
        _publish(progress=progress)
    assert progress.call_args == call("Uploading website files", 2, 3, 13, 17)
    assert not sites.view().receipts
    aws.reset_mock()
    aws.put_object.side_effect = None
    plan = sites.plan(NAME, 1, None)
    assert plan.additions == ["index.html"] and plan.incomplete
    progress.reset_mock()
    assert _publish(progress=progress).uploaded == 1
    assert progress.call_args == call("Saving the deployment receipt", 1, 1, 4, 4)
    aws.put_object.assert_called_once()
    assert aws.put_object.call_args.kwargs["Key"] == "index.html"
    aws.create_invalidation.assert_called_once()


def test_interrupted_write_never_reuses_a_possibly_overwritten_file(
    hosting, monkeypatch
):
    files, aws = hosting
    _publish()
    aws.reset_mock()
    files["index.html"] = b"bad"
    files["unconfirmed.html"] = b"unknown"
    del files["help/index.html"]
    with monkeypatch.context() as local:
        local.setattr(site_publishers, "publish", Mock(side_effect=RuntimeError))
        with pytest.raises(RuntimeError):
            _publish()
    del files["unconfirmed.html"]
    files["index.html"] = b"home"
    files["help/index.html"] = b"help"
    plan = sites.plan(NAME, 1, None)
    assert plan.incomplete and not plan.removals
    assert plan.updates == ["help/index.html", "index.html"]
    assert _publish().uploaded == 2
    aws.delete_object.assert_not_called()


def test_repair_is_bound_to_the_review_and_does_not_persist(client, hosting):  # noqa: F811
    _, aws = hosting
    params = {"name": NAME, "revision": 1}
    _publish()
    aws.reset_mock()
    full = params | {"full": "true"}
    plan = client.post(BASE + "/plan", params=full).json()
    assert plan["full"] and plan["upload_bytes"] == plan["bytes"]
    confirmed = params | {"digest": plan["digest"]}
    assert client.post(BASE + "/publish", params=confirmed).status_code == 409
    assert not aws.method_calls
    result = client.post(BASE + "/publish", params=confirmed | full)
    assert result.status_code == 200 and result.json()["uploaded"] == 3
    assert aws.put_object.call_count == 3
    assert not client.post(BASE + "/plan", params=params).json()["needs_publish"]


def test_switching_distribution_refreshes_only_the_new_cache(hosting):
    _, aws = hosting
    _publish()
    aws.reset_mock()
    _save(_destination(distribution_id="E456"), revision=1)
    assert _publish(revision=2).uploaded == 0
    aws.create_invalidation.assert_called_once()
    assert aws.create_invalidation.call_args.kwargs["DistributionId"] == "E456"
    aws.put_object.assert_not_called()
    _save(_destination(prefix="different", distribution_id="E456"), revision=2)
    assert _publish(revision=3).uploaded == 3


def test_flat_inventory_compatibility_and_stale_plan(hosting):
    files, aws = hosting
    first = _publish()
    aws.reset_mock()
    files["index.html"] = b"new"
    plan = sites.plan(NAME, 1, None)
    conn = prompt_store.connection()
    previous = json.loads(conn.execute("SELECT files FROM site_uploads").fetchone()[0])[
        "active"
    ]
    previous["removed.html"] = "0" * 64
    conn.execute("UPDATE site_uploads SET files=?", (json.dumps(previous),))
    with pytest.raises(errors.Conflict):
        sites.publish(NAME, 1, None, plan.digest, "admin")
    assert sites.view().receipts[NAME] == first and not aws.method_calls
    assert _publish().uploaded == 1
    assert aws.delete_object.call_args == call(
        Bucket="example-public", Key="removed.html"
    )


def test_directory_index_refresh_excludes_unchanged_videos(hosting):
    files, aws = hosting
    _save(_destination(distribution_id="E123", selective_invalidation=True), revision=1)
    _publish(revision=2)
    assert aws.create_invalidation.call_args.kwargs["InvalidationBatch"]["Paths"][
        "Items"
    ] == ["/*"]
    files["help/index.html"] = b"changed"
    files["index.html"] = b"new home"
    files["_astro/another.mp4"] = b"recording"
    files["één page.html"] = b"document"
    expected = [
        "/",
        "/%C3%A9%C3%A9n%20page.html",
        "/help",
        "/help/",
        "/help/index.html",
        "/index.html",
    ]
    assert sites.plan(NAME, 2, None).cache_paths == expected
    _publish(revision=2)
    assert aws.create_invalidation.call_args.kwargs["InvalidationBatch"]["Paths"] == {
        "Quantity": len(expected),
        "Items": expected,
    }
    del files["help/index.html"]
    assert sites.plan(NAME, 2, None).cache_paths == [
        "/help",
        "/help/",
        "/help/index.html",
    ]
    files["404.html"] = b"error"
    assert sites.plan(NAME, 2, None).cache_paths == ["/*"]
    del files["404.html"]
    files.update({f"{index}.html": b"demo" for index in range(101)})
    assert sites.plan(NAME, 2, None).cache_paths == ["/*"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"distribution_id": ""},
        {"prefix": "somewhere"},
        {"public_url": "https://example.org/help/"},
    ],
)
def test_selective_cache_requires_root_website(library, overrides):  # noqa: F811
    with pytest.raises(ValueError):
        _save(
            _destination(distribution_id="E123", selective_invalidation=True)
            | overrides
        )
