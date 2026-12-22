"""Exercise the S3 site publisher without installing the SDK or contacting AWS."""

from __future__ import annotations

import sys
import threading
from dataclasses import replace
from unittest.mock import Mock, call

import pytest

from mycelium.docgen.site_publishers import (
    PublisherError,
    S3Target,
    check,
    publish,
    retained,
    validate_paths,
    validate_target,
)

TARGET = S3Target("docs-site", "eu-central-1", "public/en", "EABC123")
COMPATIBLE = S3Target(
    "guides",
    "auto",
    endpoint="https://storage.example:9443",
    access_key_env="SITE_ACCESS",
    secret_key_env="SITE_SECRET",
)
VIDEO = "media/" + "a" * 64 + ".mp4"
OLD_VIDEO = "media/" + "b" * 64 + ".webm"


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> Mock:
    sdk = Mock()
    sdk.Session.return_value = sdk
    sdk.client.return_value = sdk.service
    monkeypatch.setitem(sys.modules, "boto3", sdk)
    monkeypatch.setitem(sys.modules, "botocore.config", Mock(Config=dict))
    monkeypatch.delenv("MYCELIUM_QUARANTINE", raising=False)
    return sdk


def test_probe_only_lists_the_selected_prefix(sdk: Mock) -> None:
    result = check(TARGET)

    assert "not tested" in result
    sdk.client.assert_called_once()
    assert sdk.client.call_args.args == ("s3",)
    options = sdk.client.call_args.kwargs
    assert options["region_name"] == TARGET.region
    assert options["endpoint_url"] is None
    assert options["config"]["ignore_configured_endpoint_urls"]
    assert not {"aws_access_key_id", "aws_secret_access_key"}.intersection(options)
    assert sdk.service.method_calls == [
        call.list_objects_v2(Bucket="docs-site", Prefix="public/en/", MaxKeys=1)
    ]


def test_assets_before_pages_then_scoped_cleanup_then_cache(sdk: Mock) -> None:
    files = {
        "index.html": b"home",
        "help/topic.html": b"topic",
        "site.css": b"styles",
        VIDEO: b"recording",
        "_astro/code.AbC01.js": b"bundle",
    }
    previous = ["index.html", "old.html", OLD_VIDEO, "_astro/old.0123.js", VIDEO]
    publish(TARGET, files, previous=previous)

    service = sdk.service
    assert [action[0] for action in service.method_calls] == [
        *(["put_object"] * 5),
        "delete_object",
        "create_invalidation",
    ]
    uploads = [request.kwargs for request in service.put_object.call_args_list]
    assert {item["Key"] for item in uploads[:2]} == {
        "public/en/_astro/code.AbC01.js",
        "public/en/" + VIDEO,
    }
    assert [item["Key"] for item in uploads[2:]] == [
        "public/en/site.css",
        "public/en/help/topic.html",
        "public/en/index.html",
    ]
    assert all(item["Bucket"] == TARGET.bucket for item in uploads)
    video = next(item for item in uploads if item["Key"].endswith(".mp4"))
    assert video["ContentType"] == "video/mp4"
    assert video["Body"] == b"recording"
    assert uploads[2]["ContentType"] == "text/css"
    assert uploads[3]["ContentType"] == "text/html"
    assert [item["CacheControl"] for item in uploads] == [
        *(["public, max-age=31536000, immutable"] * 2),
        *(["public, max-age=300"] * 3),
    ]
    service.delete_object.assert_called_once_with(
        Bucket="docs-site", Key="public/en/old.html"
    )
    assert retained(OLD_VIDEO) and not retained("media/walkthrough.webm")
    request = service.create_invalidation.call_args.kwargs
    assert request["DistributionId"] == TARGET.distribution_id
    assert request["InvalidationBatch"]["Paths"] == {"Quantity": 1, "Items": ["/*"]}
    assert request["InvalidationBatch"]["CallerReference"]


def test_compatible_service_uses_its_own_credentials_and_path_addressing(
    sdk: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SITE_ACCESS", "access")
    monkeypatch.setenv("SITE_SECRET", "secret")
    publish(COMPATIBLE, {"index.html": b"home", "media/guide.webm": b"video"})
    sdk.client.assert_called_once()
    arguments = sdk.client.call_args.kwargs
    assert arguments["endpoint_url"] == COMPATIBLE.endpoint
    assert arguments["aws_access_key_id"] == "access"
    assert arguments["aws_secret_access_key"] == "secret"
    assert arguments["config"]["s3"] == {"addressing_style": "path"}
    assert arguments["config"]["request_checksum_calculation"] == "when_required"
    first = sdk.service.put_object.call_args_list[0].kwargs
    assert first["Key"] == "media/guide.webm"
    assert first["ContentType"] == "video/webm"
    sdk.service.delete_object.assert_not_called()
    sdk.service.create_invalidation.assert_not_called()


def test_missing_endpoint_credentials_never_fall_back_to_aws(
    sdk: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SITE_ACCESS", "access")
    monkeypatch.delenv("SITE_SECRET", raising=False)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "do-not-use")
    validate_target(COMPATIBLE)
    validate_paths(COMPATIBLE, ["index.html", "how-to/één.html"])
    assert "SITE_" not in repr(COMPATIBLE)
    with pytest.raises(PublisherError, match="missing credentials"):
        check(COMPATIBLE)
    with pytest.raises(PublisherError, match="missing credentials"):
        publish(COMPATIBLE, {"index.html": b"home"})
    sdk.Session.assert_not_called()


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/index.html",
        "nested//page",
        "a/../secret",
        "a/./b",
        ".env",
        r"a\b",
        "folder/",
        "%2e%2e/file",
        "file\x00",
        "é" * 510,
    ],
)
def test_validate_all_new_and_previous_paths_before_io(sdk: Mock, path: str) -> None:
    with pytest.raises(PublisherError, match="paths"):
        publish(TARGET, {"index.html": b"home", path: b"bad"})
    with pytest.raises(PublisherError, match="paths"):
        publish(TARGET, {"index.html": b"home"}, previous=[path])
    sdk.client.assert_not_called()


@pytest.mark.parametrize(
    "target",
    [
        replace(TARGET, bucket="bucket/other"),
        replace(TARGET, prefix="../other"),
        replace(TARGET, prefix="help/"),
        replace(TARGET, region="bad region"),
        replace(TARGET, distribution_id="bad/id"),
        replace(TARGET, secret_key_env="SITE_SECRET"),
        replace(COMPATIBLE, endpoint="https://user:token@bucket.example"),
        replace(COMPATIBLE, endpoint="https://bucket.example/?key=token"),
        replace(COMPATIBLE, endpoint="http://bucket.example"),
        replace(COMPATIBLE, endpoint="https://bucket.example:notaport"),
        replace(COMPATIBLE, distribution_id="EABC123"),
        replace(COMPATIBLE, secret_key_env=""),
        replace(COMPATIBLE, access_key_env="SITE_SECRET"),
        replace(COMPATIBLE, access_key_env="a key"),
    ],
)
def test_invalid_targets_never_reach_the_client(sdk: Mock, target: S3Target) -> None:
    with pytest.raises(PublisherError):
        validate_target(target)
    with pytest.raises(PublisherError):
        check(target)
    with pytest.raises(PublisherError):
        publish(target, {"index.html": b"home"})
    sdk.client.assert_not_called()


def test_no_empty_release_or_network_access_in_quarantine(
    sdk: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(PublisherError, match="empty"):
        publish(TARGET, {}, previous=["old.html"])
    monkeypatch.setenv("MYCELIUM_QUARANTINE", "1")
    with pytest.raises(PublisherError, match="quarantine"):
        publish(TARGET, {"index.html": b"home"})
    with pytest.raises(PublisherError, match="quarantine"):
        check(TARGET)
    sdk.client.assert_not_called()


def test_missing_optional_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MYCELIUM_QUARANTINE", raising=False)
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(PublisherError, match="s3 extra"):
        check(TARGET)


@pytest.mark.parametrize(
    ("stage", "hint"),
    [
        ("client", "credentials"),
        ("list_objects_v2", "ListBucket"),
        ("put_object", "PutObject"),
        ("delete_object", "DeleteObject"),
        ("create_invalidation", "CreateInvalidation"),
    ],
)
def test_failure_stops_the_release_and_hides_provider_details(
    sdk: Mock, stage: str, hint: str
) -> None:
    failing = sdk.client if stage == "client" else getattr(sdk.service, stage)
    failing.side_effect = RuntimeError("sensitive provider response")
    with pytest.raises(PublisherError, match=hint) as error:
        if stage == "list_objects_v2":
            check(TARGET)
        else:
            publish(
                TARGET, {"index.html": b"home", VIDEO: b"data"}, previous=["old.html"]
            )
    assert "sensitive" not in str(error.value)
    assert isinstance(error.value.uploaded, frozenset)
    assert isinstance(error.value.deleted, frozenset)
    assert error.value.uploaded == (
        {VIDEO, "index.html"}
        if stage in {"delete_object", "create_invalidation"}
        else set()
    )
    assert error.value.deleted == (
        {"old.html"} if stage == "create_invalidation" else set()
    )
    if stage == "put_object":
        sdk.service.put_object.assert_called_once()
        sdk.service.delete_object.assert_not_called()
    if stage != "create_invalidation":
        sdk.service.create_invalidation.assert_not_called()


def test_failed_upload_records_successes_from_every_worker(sdk: Mock) -> None:
    sibling = threading.Barrier(2, timeout=5)
    progress = Mock()

    def upload(*, Key: str, **kwargs: object) -> None:
        if Key.endswith(".html"):
            sibling.wait()
            if Key.endswith("a.html"):
                raise RuntimeError("upload failed")

    sdk.service.put_object.side_effect = upload
    files = {"a.html": b"a", "b.html": b"b", VIDEO: b"media", "index.html": b"home"}
    with pytest.raises(PublisherError) as error:
        publish(TARGET, files, previous=["old.html"], progress=progress)

    assert error.value.uploaded == {VIDEO, "b.html"}
    assert progress.call_args_list == [
        call("Uploading website files", 0, 4, 0, 11),
        call("Uploading website files", 1, 4, 5, 11),
        call("Uploading website files", 2, 4, 6, 11),
    ]
    assert not error.value.deleted
    sdk.service.delete_object.assert_not_called()
    sdk.service.create_invalidation.assert_not_called()


def test_failed_cleanup_records_only_acknowledged_deletes(sdk: Mock) -> None:
    sdk.service.delete_object.side_effect = [None, RuntimeError("delete failed")]
    progress = Mock()
    with pytest.raises(PublisherError) as error:
        publish(
            TARGET,
            {"index.html": b"home"},
            previous=[OLD_VIDEO, "a.html", "b.html"],
            progress=progress,
        )
    assert error.value.uploaded == {"index.html"}
    assert error.value.deleted == {"a.html"}
    assert progress.call_args_list[-2:] == [
        call("Deleting obsolete files (0 of 2)", 1, 1, 4, 4),
        call("Deleting obsolete files (1 of 2)", 1, 1, 4, 4),
    ]
    sdk.service.create_invalidation.assert_not_called()


def test_parallel_progress_counts_each_body_once(sdk: Mock) -> None:
    progress = Mock()
    reads = []

    class Files(dict[str, bytes]):
        def __getitem__(self, path: str) -> bytes:
            reads.append(path)
            return super().__getitem__(path)

    files = Files({f"topic-{n}.html": b"page" for n in range(32)})
    files[VIDEO] = b"unchanged recording"
    publish(TARGET, files, previous=[VIDEO], unchanged=[VIDEO], progress=progress)
    assert VIDEO not in reads and len(reads) == len(set(reads)) == 32
    assert progress.call_args_list == [
        *(call("Uploading website files", n, 32, n * 4, 128) for n in range(33)),
        call("Requesting cache refresh", 32, 32, 128, 128),
    ]
