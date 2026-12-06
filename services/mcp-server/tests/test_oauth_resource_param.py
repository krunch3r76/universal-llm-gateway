"""RFC 8707 resource parameter accept-and-store (R1)."""

from __future__ import annotations

import base64
import hashlib
import secrets
import tempfile
from pathlib import Path

import pytest
from oauth_config import OAuthClientConfig, OAuthServerConfig
from oauth_service import OAuthError, OAuthService, optional_oauth_resource
from oauth_store import OAuthStore

_RESOURCE = "https://mcp.askapharmd.me/mcp/code"


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("utf-8").rstrip("=")
    return verifier, challenge


def _service(*, db_path: str | None = None) -> OAuthService:
    return OAuthService(
        config=OAuthServerConfig(
            issuer="https://mcp.askapharmd.me",
            resource_server_url="https://mcp.askapharmd.me/mcp",
            supported_scopes=["mcp"],
            dynamic_client_redirect_hosts=["grok.com"],
            clients=[
                OAuthClientConfig(
                    client_id="pub-client",
                    redirect_uris=["https://grok.com/cb"],
                )
            ],
        ),
        store=OAuthStore(db_path=db_path),
    )


def test_optional_oauth_resource_normalizes_blank() -> None:
    assert optional_oauth_resource(None) is None
    assert optional_oauth_resource("") is None
    assert optional_oauth_resource("   ") is None
    assert optional_oauth_resource(_RESOURCE) == _RESOURCE


def test_authorize_stores_resource_on_code() -> None:
    svc = _service()
    _, challenge = _pkce_pair()
    auth_req = svc.validate_authorization_request(
        response_type="code",
        client_id="pub-client",
        redirect_uri="https://grok.com/cb",
        scope="mcp",
        state=None,
        code_challenge=challenge,
        code_challenge_method="S256",
        resource=_RESOURCE,
    )
    assert auth_req.resource == _RESOURCE
    code = svc.issue_authorization_code(auth_req)
    stored = svc._store.fetch_authorization_code(code)  # noqa: SLF001
    assert stored is not None
    assert stored.resource == _RESOURCE


def test_code_exchange_persists_resource_on_access_token() -> None:
    svc = _service()
    verifier, challenge = _pkce_pair()
    auth_req = svc.validate_authorization_request(
        response_type="code",
        client_id="pub-client",
        redirect_uri="https://grok.com/cb",
        scope="mcp",
        state=None,
        code_challenge=challenge,
        code_challenge_method="S256",
        resource=_RESOURCE,
    )
    code = svc.issue_authorization_code(auth_req)
    exchange_req = svc.validate_token_exchange(
        grant_type="authorization_code",
        code=code,
        redirect_uri="https://grok.com/cb",
        client_id="pub-client",
        code_verifier=verifier,
        client_secret=None,
        resource=_RESOURCE,
    )
    body = svc.exchange_authorization_code(exchange_req)
    access = str(body["access_token"])
    record = svc.validate_access_token(access)
    assert record is not None
    assert record.resource == _RESOURCE


def test_resource_absent_matches_prior_behavior() -> None:
    """No resource parameter: validation and issued tokens stay unbound."""
    svc = _service()
    verifier, challenge = _pkce_pair()
    auth_req = svc.validate_authorization_request(
        response_type="code",
        client_id="pub-client",
        redirect_uri="https://grok.com/cb",
        scope="mcp",
        state=None,
        code_challenge=challenge,
        code_challenge_method="S256",
    )
    assert auth_req.resource is None
    code = svc.issue_authorization_code(auth_req)
    exchange_req = svc.validate_token_exchange(
        grant_type="authorization_code",
        code=code,
        redirect_uri="https://grok.com/cb",
        client_id="pub-client",
        code_verifier=verifier,
        client_secret=None,
    )
    body = svc.exchange_authorization_code(exchange_req)
    record = svc.validate_access_token(str(body["access_token"]))
    assert record is not None
    assert record.resource is None


def test_token_endpoint_can_supply_resource_when_code_unbound() -> None:
    svc = _service()
    verifier, challenge = _pkce_pair()
    auth_req = svc.validate_authorization_request(
        response_type="code",
        client_id="pub-client",
        redirect_uri="https://grok.com/cb",
        scope="mcp",
        state=None,
        code_challenge=challenge,
        code_challenge_method="S256",
    )
    code = svc.issue_authorization_code(auth_req)
    exchange_req = svc.validate_token_exchange(
        grant_type="authorization_code",
        code=code,
        redirect_uri="https://grok.com/cb",
        client_id="pub-client",
        code_verifier=verifier,
        client_secret=None,
        resource=_RESOURCE,
    )
    body = svc.exchange_authorization_code(exchange_req)
    record = svc.validate_access_token(str(body["access_token"]))
    assert record is not None
    assert record.resource == _RESOURCE


def test_whitespace_resource_does_not_break_authorize() -> None:
    svc = _service()
    _, challenge = _pkce_pair()
    auth_req = svc.validate_authorization_request(
        response_type="code",
        client_id="pub-client",
        redirect_uri="https://grok.com/cb",
        scope="mcp",
        state=None,
        code_challenge=challenge,
        code_challenge_method="S256",
        resource="  ",
    )
    assert auth_req.resource is None


def test_malformed_resource_string_still_accepted() -> None:
    """R1 stores opaque strings; URL shape is not validated (mcp 2.3.0 authorize model)."""
    svc = _service()
    malformed = "not-a-url"
    _, challenge = _pkce_pair()
    auth_req = svc.validate_authorization_request(
        response_type="code",
        client_id="pub-client",
        redirect_uri="https://grok.com/cb",
        scope="mcp",
        state=None,
        code_challenge=challenge,
        code_challenge_method="S256",
        resource=malformed,
    )
    assert auth_req.resource == malformed


def test_sqlite_round_trip_resource() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "oauth.sqlite")
        svc = _service(db_path=db)
        verifier, challenge = _pkce_pair()
        auth_req = svc.validate_authorization_request(
            response_type="code",
            client_id="pub-client",
            redirect_uri="https://grok.com/cb",
            scope="mcp",
            state=None,
            code_challenge=challenge,
            code_challenge_method="S256",
            resource=_RESOURCE,
        )
        code = svc.issue_authorization_code(auth_req)
        exchange_req = svc.validate_token_exchange(
            grant_type="authorization_code",
            code=code,
            redirect_uri="https://grok.com/cb",
            client_id="pub-client",
            code_verifier=verifier,
            client_secret=None,
        )
        body = svc.exchange_authorization_code(exchange_req)
        access = str(body["access_token"])
        svc._store.close()  # noqa: SLF001

        reloaded = _service(db_path=db)
        record = reloaded.validate_access_token(access)
        assert record is not None
        assert record.resource == _RESOURCE


def test_unknown_client_still_fails_without_resource() -> None:
    with pytest.raises(OAuthError, match="Unknown client_id"):
        _service().validate_authorization_request(
            response_type="code",
            client_id="missing",
            redirect_uri="https://grok.com/cb",
            scope="mcp",
            state=None,
            code_challenge="x" * 32,
            code_challenge_method="S256",
            resource=_RESOURCE,
        )


def test_code_bound_resource_wins_over_token_mismatch() -> None:
    svc = _service()
    verifier, challenge = _pkce_pair()
    auth_req = svc.validate_authorization_request(
        response_type="code",
        client_id="pub-client",
        redirect_uri="https://grok.com/cb",
        scope="mcp",
        state=None,
        code_challenge=challenge,
        code_challenge_method="S256",
        resource=_RESOURCE,
    )
    code = svc.issue_authorization_code(auth_req)
    exchange_req = svc.validate_token_exchange(
        grant_type="authorization_code",
        code=code,
        redirect_uri="https://grok.com/cb",
        client_id="pub-client",
        code_verifier=verifier,
        client_secret=None,
        resource="https://example.invalid/other",
    )
    body = svc.exchange_authorization_code(exchange_req)
    record = svc.validate_access_token(str(body["access_token"]))
    assert record is not None
    assert record.resource == _RESOURCE


def test_refresh_preserves_code_bound_resource() -> None:
    svc = _service()
    verifier, challenge = _pkce_pair()
    auth_req = svc.validate_authorization_request(
        response_type="code",
        client_id="pub-client",
        redirect_uri="https://grok.com/cb",
        scope="mcp",
        state=None,
        code_challenge=challenge,
        code_challenge_method="S256",
        resource=_RESOURCE,
    )
    code = svc.issue_authorization_code(auth_req)
    exchange_req = svc.validate_token_exchange(
        grant_type="authorization_code",
        code=code,
        redirect_uri="https://grok.com/cb",
        client_id="pub-client",
        code_verifier=verifier,
        client_secret=None,
    )
    body = svc.exchange_authorization_code(exchange_req)
    refresh_req = svc.validate_refresh_exchange(
        grant_type="refresh_token",
        refresh_token=str(body["refresh_token"]),
        client_id="pub-client",
        client_secret=None,
        resource="https://example.invalid/other",
    )
    rotated = svc.exchange_refresh_token(refresh_req)
    record = svc.validate_access_token(str(rotated["access_token"]))
    assert record is not None
    assert record.resource == _RESOURCE
    second_req = svc.validate_refresh_exchange(
        grant_type="refresh_token",
        refresh_token=str(rotated["refresh_token"]),
        client_id="pub-client",
        client_secret=None,
    )
    rotated_again = svc.exchange_refresh_token(second_req)
    record_again = svc.validate_access_token(str(rotated_again["access_token"]))
    assert record_again is not None
    assert record_again.resource == _RESOURCE
