"""Admin settings and one explicit site release at a time."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from .. import site_settings
from ..docgen import site, site_builds, site_preview, site_uploads
from ..docgen import site_deployments as sites
from ..docgen.site_package import MAX_UPLOAD
from ..request_timing import TimedRoute
from .access import _require_admin

BASE = "/api/documentation/deployments"
UPLOAD_PATHS = {BASE + "/plan", BASE + "/publish"}
router = APIRouter(prefix=BASE, route_class=TimedRoute)
# The UI can retain the lookup key before sending a request. The key alone
# never authorizes status reads, preview access or publication.
OperationId = Annotated[str | None, Query(pattern=r"^[0-9a-f]{32}$")]


class Selection(site_settings.Model):
    name: site_settings.Name
    revision: int


@router.get("")
def website_destinations(request: Request) -> sites.View:
    _require_admin(request)
    return sites.view()


@router.put("")
def save_destinations(request: Request, body: site_settings.Settings) -> sites.View:
    _require_admin(request)
    return sites.save(body)


@router.post("/check")
def check_website_access(request: Request, body: Selection) -> dict[str, str]:
    _require_admin(request)
    return {"message": sites.check(body.name, body.revision)}


@router.post("/build")
def build_website(
    request: Request,
    body: Selection,
    full: bool = False,
    operation_id: OperationId = None,
) -> site_builds.Status:
    return site_builds.start(
        body.name, body.revision, _require_admin(request).id, full, operation_id
    )


@router.get("/build/{build_id}")
def build_status(
    request: Request, build_id: str, response: Response
) -> site_builds.Status:
    response.headers["Cache-Control"] = "private, no-store"
    return site_builds.status(build_id, _require_admin(request).id)


@router.get("/build/{build_id}/preview")
def preview_page(request: Request, build_id: str, path: str = "index.html") -> Response:
    files = site_builds.preview(build_id, _require_admin(request).id)
    return Response(
        site_preview.page(files, path),
        media_type="text/html",
        headers={
            "Cache-Control": "private, no-store",
            "X-Frame-Options": "SAMEORIGIN",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "sandbox; default-src 'none'; frame-ancestors 'self'; base-uri 'none'; "
                "form-action 'none'; style-src 'unsafe-inline'; font-src data:; img-src data:"
            ),
        },
    )


@router.get("/build/{build_id}/download")
def download_build(request: Request, build_id: str) -> Response:
    files = site_builds.preview(build_id, _require_admin(request).id)
    return Response(
        site.archive(files),
        media_type="application/zip",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": 'attachment; filename="website-preview.zip"',
        },
    )


async def _package(request: Request) -> bytes | None:
    if request.headers.get("content-type", "").split(";")[0] != "application/zip":
        return None
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_UPLOAD:
            raise HTTPException(413, "The website package exceeds 32 MiB.")
        data.extend(chunk)
    return bytes(data)


@router.post("/plan")
async def plan_website(
    request: Request, name: str, revision: int, full: bool = False
) -> sites.Plan:
    _require_admin(request)
    return await run_in_threadpool(
        sites.plan, name, revision, await _package(request), full
    )


@router.post("/publish")
async def publish_website(
    request: Request,
    name: str,
    revision: int,
    digest: str,
    build_id: str | None = None,
    full: bool = False,
    background: bool = False,
    operation_id: OperationId = None,
) -> sites.Receipt | site_uploads.Status:
    actor = _require_admin(request)
    artifact = (
        site_builds.confirmed(build_id, actor.id, name, revision, digest)
        if build_id is not None
        else None
    )
    package = await _package(request)
    if background:
        return site_uploads.start(
            name, revision, package, digest, actor.id, artifact, full, operation_id
        )
    return await run_in_threadpool(
        sites.publish, name, revision, package, digest, actor.id, artifact, full
    )


@router.get("/publish/{publish_id}")
def publish_status(
    request: Request, publish_id: str, response: Response
) -> site_uploads.Status:
    response.headers["Cache-Control"] = "private, no-store"
    return site_uploads.status(publish_id, _require_admin(request).id)
