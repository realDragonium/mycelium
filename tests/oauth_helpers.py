"""The OAuth authorization-code flow, driven through the HTTP endpoints."""

import base64
import hashlib
import re
import secrets


def _consent_id(html: str) -> str:
    """Read the consent id out of the rendered page.

    The form carries nothing else, so a test that wants to answer a consent
    has to go through the page — the same as a browser.
    """
    m = re.search(r'name="consent_id" value="([^"]+)"', html)
    assert m, f"no consent_id in consent page: {html[:400]}"
    return m.group(1)


def _pkce_pair() -> tuple[str, str]:
    """Returns (code_verifier, code_challenge_S256)."""
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


def _full_flow(
    client,
    *,
    admin_bearer: str,
    redirect_uri: str = "http://localhost:6274/cb",
    resource: str | None = None,
    token_resource: str | None = None,
):
    """Drive the OAuth flow end-to-end as a logged-in admin. Returns the
    raw token response — the caller asserts its status, so failure modes
    can be driven through the same path as the happy one."""
    consent, client_id, verifier = _consent(
        client, admin_bearer=admin_bearer, redirect_uri=redirect_uri, resource=resource
    )
    from urllib.parse import parse_qs, urlparse

    code = parse_qs(urlparse(consent.headers["location"]).query)["code"][0]
    r = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
            **(
                {"resource": token_resource if token_resource else resource}
                if (resource or token_resource)
                else {}
            ),
        },
    )
    return r, client_id, verifier, code


def _consent(
    client,
    *,
    admin_bearer: str,
    redirect_uri: str = "http://localhost:6274/cb",
    resource: str | None = None,
):
    """Register a client and drive it through consent. Returns the consent
    redirect unasserted, so a test can inspect an authorization-stage
    rejection as easily as a successful code."""
    # Register the client (anonymous).
    reg = client.post(
        "/register",
        json={"client_name": "Test client", "redirect_uris": [redirect_uri]},
    ).json()
    client_id = reg["client_id"]

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(8)

    # /authorize as the authenticated user (admin bearer impersonates the
    # session — bearer auth and cookie auth both populate the principal).
    r = client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": "mcp",
            **({"resource": resource} if resource else {}),
        },
        headers={"Authorization": f"Bearer {admin_bearer}"},
    )
    assert r.status_code == 200, r.text
    # Approve. The form carries only the consent id; everything else is read
    # back from the row written when the page was rendered.
    r = client.post(
        "/authorize/decide",
        data={"consent_id": _consent_id(r.text), "decision": "allow"},
        headers={"Authorization": f"Bearer {admin_bearer}"},
        follow_redirects=False,
    )
    assert r.status_code == 302, r.text
    assert r.headers["location"].startswith(redirect_uri)
    return r, client_id, verifier


def _refresh(client, refresh_token: str, client_id: str):
    return client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
