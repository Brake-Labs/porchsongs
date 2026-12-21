"""Tests for the CORS policy built from CORS_ORIGINS."""

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, settings
from app.main import create_app

EVIL = "https://evil.test"
ALLOW_ORIGIN = "access-control-allow-origin"
ALLOW_CREDENTIALS = "access-control-allow-credentials"


def _headers(
    monkeypatch: pytest.MonkeyPatch, cors_origins: str, origin: str
) -> list[dict[str, str]]:
    """CORS headers for a plain request, one with a cookie, and a preflight."""
    monkeypatch.setattr(settings, "cors_origins", cors_origins)
    client = TestClient(create_app())
    responses = [
        client.get("/api/web-build-id", headers={"Origin": origin}),
        client.get("/api/web-build-id", headers={"Origin": origin, "Cookie": "session=1"}),
        client.options(
            "/api/web-build-id",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        ),
    ]
    return [dict(r.headers) for r in responses]


def test_default_is_same_origin_only(monkeypatch: pytest.MonkeyPatch) -> None:
    default = Settings.model_fields["cors_origins"].default
    assert default == ""
    for headers in _headers(monkeypatch, default, EVIL):
        assert ALLOW_ORIGIN not in headers
        assert ALLOW_CREDENTIALS not in headers


@pytest.mark.parametrize("cors_origins", ["*", " * ", "https://app.test,*"])
def test_wildcard_never_allows_credentials(
    monkeypatch: pytest.MonkeyPatch, cors_origins: str
) -> None:
    for headers in _headers(monkeypatch, cors_origins, EVIL):
        assert headers[ALLOW_ORIGIN] in ("*", EVIL)
        assert ALLOW_CREDENTIALS not in headers


@pytest.mark.parametrize("origin", ["https://a.test", "https://b.test"])
def test_listed_origin_gets_credentials(monkeypatch: pytest.MonkeyPatch, origin: str) -> None:
    for headers in _headers(monkeypatch, "https://a.test, https://b.test,", origin):
        assert headers[ALLOW_ORIGIN] == origin
        assert headers[ALLOW_CREDENTIALS] == "true"


def test_unlisted_origin_is_not_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    for headers in _headers(monkeypatch, "https://a.test, https://b.test", EVIL):
        assert ALLOW_ORIGIN not in headers
