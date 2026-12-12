"""A GitHub API double that accepts one document delivered as a pull request."""

import hashlib
import json
from collections.abc import Callable

import httpx

from mycelium.docgen.destinations import DeliveryDocument

BASE_COMMIT_SHA = "1" * 40
BASE_TREE_SHA = "2" * 40
TREE_SHA = "4" * 40
DELIVERY_SHA = "5" * 40


def _blob_id(content: str) -> str:
    encoded = content.encode("utf-8")
    header = f"blob {len(encoded)}\0".encode()
    return hashlib.sha1(header + encoded, usedforsecurity=False).hexdigest()


CONTENT_SHA = _blob_id("# Configuring SSO\n")


def _document() -> DeliveryDocument:
    return DeliveryDocument(
        id="gdc_123",
        slug="configuring-sso",
        title="Configuring SSO",
        body="# Configuring SSO\n",
        guideline_set="kb-authoring",
        document_type="how-to",
        statement_ids=("stm_1", "stm_2"),
    )


def _pull(
    reference: str, branch: str = "mycelium/docs/configuring-sso-gdc_123"
) -> dict:
    return {
        "html_url": reference,
        "state": "open",
        "base": {"ref": "docs-main"},
        "head": {
            "ref": branch,
            "repo": {"full_name": "acme/handbook"},
        },
    }


def _ref(branch: str, sha: str) -> dict:
    return {
        "ref": f"refs/heads/{branch}",
        "object": {"type": "commit", "sha": sha},
    }


def _responses(
    *,
    blob_sha: str = CONTENT_SHA,
    reference: str | None = None,
    existing_reference: str | None = None,
) -> tuple[list[httpx.Request], Callable[[httpx.Request], httpx.Response]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if "/git/ref/heads/" in path and request.method == "GET":
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/branches/docs-main"):
            return httpx.Response(
                200,
                json={
                    "commit": {
                        "sha": BASE_COMMIT_SHA,
                        "commit": {"tree": {"sha": BASE_TREE_SHA}},
                    }
                },
            )
        if path.endswith("/git/blobs"):
            return httpx.Response(201, json={"sha": blob_sha})
        if path.endswith("/git/trees"):
            return httpx.Response(201, json={"sha": TREE_SHA})
        if path.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": DELIVERY_SHA})
        if path.endswith("/git/refs"):
            ref_request = _request_json(request)
            return httpx.Response(
                201,
                json=_ref(
                    ref_request["ref"].removeprefix("refs/heads/"),
                    ref_request["sha"],
                ),
            )
        if path.endswith("/pulls") and request.method == "GET":
            pulls = [] if existing_reference is None else [_pull(existing_reference)]
            return httpx.Response(200, json=pulls)
        if path.endswith("/pulls"):
            branch = _request_json(request)["head"]
            return httpx.Response(
                201,
                json=_pull(
                    reference or "https://github.com/acme/handbook/pull/17", branch
                ),
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    return requests, handler


def _request_json(request: httpx.Request) -> dict:
    return json.loads(request.content)
