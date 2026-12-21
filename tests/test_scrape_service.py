"""Tests for the URL scraping service and the /api/parse/url endpoint."""

import contextlib
import datetime
import html
import http.server
import ipaddress
import json
import socket
import ssl
import threading
from collections.abc import Callable, Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app.services import scrape_service
from app.services.scrape_service import ScrapeError, scrape_url


def _store_html(
    content: str, song_name: str = "Test Song", artist_name: str = "Test Artist"
) -> str:
    """Build a minimal page carrying an escaped ``js-store`` chord blob."""
    store = {
        "store": {
            "page": {
                "data": {
                    "tab": {"song_name": song_name, "artist_name": artist_name},
                    "tab_view": {"wiki_tab": {"content": content}},
                }
            }
        }
    }
    escaped = html.escape(json.dumps(store), quote=True)
    return f'<html><body><div class="js-store" data-content="{escaped}"></div></body></html>'


STORE_CONTENT = "[tab][ch]G[/ch]      [ch]D[/ch]\nsample [ch]lyric[/ch] line[/tab]\nsecond line."


# --- Embedded js-store extraction ---


def test_extract_embedded_tab_store_strips_markup() -> None:
    result = scrape_service._extract_embedded_tab_store(_store_html(STORE_CONTENT))
    assert result is not None
    assert result.title == "Test Song"
    assert result.artist == "Test Artist"
    # [ch]/[tab] markers removed, chord-over-lyric layout preserved
    assert "[ch]" not in result.text
    assert "[tab]" not in result.text
    assert "G      D" in result.text
    assert "sample lyric line" in result.text


def test_extract_embedded_tab_store_returns_none_without_a_store() -> None:
    assert scrape_service._extract_embedded_tab_store("<html><body>nope</body></html>") is None


@pytest.mark.parametrize(
    "url",
    [
        "https://chords.example.com/some-song",
        "https://a-totally-different-host.example.org/tab/123",
    ],
)
def test_scrape_keys_on_structure_not_hostname(url: str) -> None:
    """Identical markup must extract identically whatever host served it.

    The store branch is selected purely by markup, so no host is special-cased.
    That is what lets this module carry no site names: there is no per-site branch
    to name, and adding or dropping a site requires no code change here.
    """
    html_text = _store_html(STORE_CONTENT)
    with (
        patch.object(scrape_service, "_validate_url"),
        patch.object(scrape_service, "_fetch", return_value=html_text),
    ):
        result = scrape_url(url)
    assert result.title == "Test Song"
    assert "sample lyric line" in result.text


def test_scrape_prepends_title_and_artist() -> None:
    html_text = _store_html(STORE_CONTENT)
    with (
        patch.object(scrape_service, "_validate_url"),
        patch.object(scrape_service, "_fetch", return_value=html_text),
    ):
        result = scrape_url("https://chords.example.com/song")
    assert result.text.startswith("Test Song - Test Artist")
    assert result.title == "Test Song"


# --- Generic extraction ---


def test_extract_generic_prefers_pre_blocks() -> None:
    html_text = (
        "<html><head><title>My Song</title></head><body><pre>C G Am\nlyrics</pre></body></html>"
    )
    result = scrape_service._extract_generic(html_text)
    assert "C G Am" in result.text
    assert "lyrics" in result.text
    assert result.title == "My Song"


def test_extract_generic_strips_scripts() -> None:
    html_text = "<html><body><script>alert(1)</script><p>hello chords</p></body></html>"
    result = scrape_service._extract_generic(html_text)
    assert "alert" not in result.text
    assert "hello chords" in result.text


# --- SSRF / URL validation ---


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "not-a-url",
    ],
)
def test_validate_url_rejects_bad_schemes(url: str) -> None:
    with pytest.raises(ScrapeError):
        scrape_service._validate_url(url)


def test_validate_url_rejects_localhost() -> None:
    with pytest.raises(ScrapeError) as exc:
        scrape_service._validate_url("http://localhost:8000/admin")
    assert exc.value.status_code == 400


def test_validate_url_rejects_private_ip() -> None:
    with pytest.raises(ScrapeError):
        scrape_service._validate_url("http://169.254.169.254/latest/meta-data/")


@pytest.mark.parametrize(
    "url",
    [
        "http://100.64.0.1/",  # carrier-grade NAT, also Tailscale
        "http://[fec0::1]/",  # deprecated IPv6 site-local
        "http://[::ffff:127.0.0.1]/",  # IPv4 loopback in IPv6 clothing
        "http://user:pass@8.8.8.8/",
        "http://8.8.8.8\\@127.0.0.1/",
        "http://8.8.8.8:notaport/",
        "http://8.8.8.8:80\t81/",
    ],
)
def test_validate_url_rejects_non_public_and_ambiguous_links(url: str) -> None:
    with pytest.raises(ScrapeError) as exc:
        scrape_service._validate_url(url)
    assert exc.value.status_code == 400


# --- SSRF through redirects and DNS, against real local servers ---
#
# 127.0.0.1 plays a public site and 127.0.0.2 an internal one. The guard's view of
# 127.0.0.1 is swapped for a public address; everything else is the real code path.

PUBLIC = "127.0.0.1"
INTERNAL = "127.0.0.2"
SECRET = "internal secret"

Fetcher = Callable[[str], str]


class _Site:
    """Two servers on one port: a public one with scripted redirects, and an internal one."""

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self.redirects: dict[str, str] = {}
        self.public_requests: list[tuple[str, str | None]] = []
        self.internal_requests: list[str] = []
        site = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                internal = self.connection.getsockname()[0] == INTERNAL
                if internal:
                    site.internal_requests.append(self.path)
                else:
                    site.public_requests.append((self.path, self.headers.get("Cookie")))
                target = None if internal else site.redirects.get(self.path)
                body = b"" if target else (SECRET if internal else "public song").encode()
                self.send_response(302 if target else 200)
                if target:
                    self.send_header("Location", target)
                    self.send_header("Set-Cookie", "seen=1; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self._servers = [http.server.ThreadingHTTPServer((PUBLIC, 0), _Handler)]
        self.port = self._servers[0].server_port
        # macOS only configures 127.0.0.1. The refusals under test happen before any
        # connection, so the assertions hold without this server.
        with contextlib.suppress(OSError):
            self._servers.append(http.server.ThreadingHTTPServer((INTERNAL, self.port), _Handler))
        for server in self._servers:
            if tls:
                server.socket = tls.wrap_socket(server.socket, server_side=True)
            threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()

    def url(self, path: str, host: str = PUBLIC, scheme: str = "http") -> str:
        return f"{scheme}://{host}:{self.port}{path}"

    def close(self) -> None:
        for server in self._servers:
            server.shutdown()
            server.server_close()


@pytest.fixture()
def _public_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    def _ip_address(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
        return ipaddress.ip_address("93.184.216.34" if value == PUBLIC else value)

    monkeypatch.setattr(scrape_service, "ipaddress", SimpleNamespace(ip_address=_ip_address))
    monkeypatch.setenv("NO_PROXY", "*")


@pytest.fixture()
def site(_public_loopback: None) -> Generator[_Site]:
    s = _Site()
    yield s
    s.close()


@pytest.fixture()
def dns(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, list[list[str]]], list[str]]:
    """Scripted DNS: each name maps to successive answers, the last one repeating."""
    answers: dict[str, list[list[str]]] = {}
    lookups: list[str] = []
    real = socket.getaddrinfo

    def _getaddrinfo(
        host: str, port: int, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> list[Any]:
        if host not in answers:
            return real(host, port, family, type, proto, flags)
        lookups.append(host)
        queue = answers[host]
        ips = queue.pop(0) if len(queue) > 1 else queue[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    return answers, lookups


@pytest.fixture(params=["requests", "impersonation"])
def fetcher(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Fetcher:
    """``scrape_url`` with the page served by one fetcher or the other."""
    if request.param == "impersonation":
        monkeypatch.setattr(scrape_service, "_fetch_with_requests", lambda url: (403, ""))
    return lambda url: scrape_url(url).text


def _assert_refused(fetcher: Fetcher, url: str, site: _Site) -> None:
    with pytest.raises(ScrapeError) as exc:
        fetcher(url)
    assert exc.value.status_code == 400
    assert site.internal_requests == []


def test_redirect_to_private_address_is_refused(site: _Site, fetcher: Fetcher) -> None:
    site.redirects["/song"] = site.url("/secret", INTERNAL)
    _assert_refused(fetcher, site.url("/song"), site)
    assert [path for path, _ in site.public_requests] == ["/song"]


def test_redirect_to_cloud_metadata_is_refused(site: _Site, fetcher: Fetcher) -> None:
    site.redirects["/song"] = "http://169.254.169.254/latest/meta-data/"
    _assert_refused(fetcher, site.url("/song"), site)


def test_redirect_chain_is_checked_at_every_hop(site: _Site, fetcher: Fetcher) -> None:
    site.redirects["/one"] = site.url("/two")
    site.redirects["/two"] = site.url("/secret", INTERNAL)
    _assert_refused(fetcher, site.url("/one"), site)
    assert [path for path, _ in site.public_requests] == ["/one", "/two"]


def test_redirect_to_name_resolving_to_private_address_is_refused(
    site: _Site, fetcher: Fetcher, dns: tuple[dict[str, list[list[str]]], list[str]]
) -> None:
    dns[0]["looks-public.test"] = [[INTERNAL]]
    site.redirects["/song"] = site.url("/secret", "looks-public.test")
    _assert_refused(fetcher, site.url("/song"), site)


def test_name_with_any_private_answer_is_refused(
    site: _Site, fetcher: Fetcher, dns: tuple[dict[str, list[list[str]]], list[str]]
) -> None:
    dns[0]["mixed.test"] = [[PUBLIC, INTERNAL]]
    _assert_refused(fetcher, site.url("/song", "mixed.test"), site)
    assert site.public_requests == []


def test_dns_rebinding_cannot_change_the_address_after_the_check(
    site: _Site, fetcher: Fetcher, dns: tuple[dict[str, list[list[str]]], list[str]]
) -> None:
    answers, lookups = dns
    answers["rebind.test"] = [[PUBLIC], [INTERNAL]]
    assert fetcher(site.url("/song", "rebind.test")) == "public song"
    assert lookups == ["rebind.test"]
    assert site.internal_requests == []


def test_dns_rebinding_between_hops_is_refused(
    site: _Site, fetcher: Fetcher, dns: tuple[dict[str, list[list[str]]], list[str]]
) -> None:
    answers, lookups = dns
    answers["rebind.test"] = [[PUBLIC], [INTERNAL]]
    site.redirects["/song"] = "/again"
    _assert_refused(fetcher, site.url("/song", "rebind.test"), site)
    assert lookups == ["rebind.test", "rebind.test"]


def test_redirect_to_other_scheme_is_refused(site: _Site, fetcher: Fetcher) -> None:
    site.redirects["/song"] = "file:///etc/passwd"
    _assert_refused(fetcher, site.url("/song"), site)


def test_redirect_loop_stops_at_the_limit(site: _Site, fetcher: Fetcher) -> None:
    site.redirects["/loop"] = "/loop"
    with pytest.raises(ScrapeError) as exc:
        fetcher(site.url("/loop"))
    assert exc.value.status_code == 422
    assert "redirect" in str(exc.value)
    assert len(site.public_requests) == 6  # the link itself plus five redirects


def test_ordinary_redirect_still_works_and_keeps_cookies(site: _Site, fetcher: Fetcher) -> None:
    site.redirects["/old"] = "/new"
    assert fetcher(site.url("/old")) == "public song"
    assert site.public_requests == [("/old", None), ("/new", "seen=1")]


def test_unreachable_address_falls_back_to_the_next_answer(
    site: _Site,
    fetcher: Fetcher,
    dns: tuple[dict[str, list[list[str]]], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dual-stack name still loads when its first address cannot be reached."""
    dead = "127.0.0.3"
    monkeypatch.setattr(
        scrape_service,
        "ipaddress",
        SimpleNamespace(ip_address=lambda _: ipaddress.ip_address("93.184.216.34")),
    )
    dns[0]["dual.test"] = [[dead, PUBLIC]]
    assert fetcher(site.url("/song", "dual.test")) == "public song"


@pytest.fixture()
def tls_site(
    _public_loopback: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[_Site]:
    """The public site over HTTPS, with a trusted certificate for right.test only."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "right.test")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("right.test")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "site.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pem))
    monkeypatch.setattr("curl_cffi.curl.DEFAULT_CACERT", str(pem))
    s = _Site(tls=context)
    yield s
    s.close()


def test_https_checks_the_certificate_against_the_name_not_the_address(
    tls_site: _Site, fetcher: Fetcher, dns: tuple[dict[str, list[list[str]]], list[str]]
) -> None:
    dns[0].update({"right.test": [[PUBLIC]], "wrong.test": [[PUBLIC]]})
    assert fetcher(tls_site.url("/song", "right.test", "https")) == "public song"

    with pytest.raises(ScrapeError):
        fetcher(tls_site.url("/song", "wrong.test", "https"))
    assert len(tls_site.public_requests) == 1


# --- Fetch escalation (requests -> curl_cffi impersonation) ---


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, "<html>real content</html>", False),
        (403, "", True),
        (429, "", True),
        (503, "", True),
        (200, "<html>Just a moment...</html>", True),
        (200, "<html>cf-browser-verification</html>", True),
    ],
)
def test_looks_blocked(status: int, body: str, expected: bool) -> None:
    assert scrape_service._looks_blocked(status, body) is expected


def test_fetch_escalates_to_impersonation_when_blocked() -> None:
    store_html = _store_html(STORE_CONTENT)
    with (
        patch.object(
            scrape_service, "_fetch_with_requests", return_value=(403, "blocked")
        ) as mock_requests,
        patch.object(
            scrape_service, "_fetch_with_impersonation", return_value=(200, store_html)
        ) as mock_imp,
    ):
        body = scrape_service._fetch("https://chords.example.com/song")
    mock_requests.assert_called_once()
    mock_imp.assert_called_once()
    assert "js-store" in body


def test_fetch_skips_impersonation_when_first_attempt_succeeds() -> None:
    with (
        patch.object(scrape_service, "_fetch_with_requests", return_value=(200, "<html>ok</html>")),
        patch.object(scrape_service, "_fetch_with_impersonation") as mock_imp,
    ):
        body = scrape_service._fetch("https://example.com")
    mock_imp.assert_not_called()
    assert "ok" in body


def test_fetch_raises_block_error_when_still_blocked_after_escalation() -> None:
    with (
        patch.object(scrape_service, "_fetch_with_requests", return_value=(403, "")),
        patch.object(scrape_service, "_fetch_with_impersonation", return_value=None),
    ):
        with pytest.raises(ScrapeError) as exc:
            scrape_service._fetch("https://chords.example.com/song")
    assert "blocked" in str(exc.value)


def test_fetch_raises_not_found_for_404() -> None:
    with patch.object(scrape_service, "_fetch_with_requests", return_value=(404, "nope")):
        with pytest.raises(ScrapeError) as exc:
            scrape_service._fetch("https://example.com/missing")
    assert "404" in str(exc.value)


def test_scrape_via_impersonation_end_to_end() -> None:
    """A CDN-blocked page is recovered via impersonation and parsed."""
    store_html = _store_html(STORE_CONTENT)
    with (
        patch.object(scrape_service, "_validate_url"),
        patch.object(scrape_service, "_fetch_with_requests", return_value=(403, "blocked")),
        patch.object(scrape_service, "_fetch_with_impersonation", return_value=(200, store_html)),
    ):
        result = scrape_url("https://chords.example.com/another-song")
    assert result.title == "Test Song"
    assert "sample lyric line" in result.text


# --- Endpoint: POST /api/parse/url ---


def _make_profile(client: TestClient) -> dict[str, Any]:
    return client.post("/api/profiles", json={"name": "Test"}).json()


def test_parse_url_endpoint_success(client: TestClient) -> None:
    profile = _make_profile(client)
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.is_redirect = False
    fake_resp.encoding = "utf-8"
    fake_resp.iter_content = MagicMock(return_value=[_store_html(STORE_CONTENT).encode()])

    with (
        patch.object(scrape_service, "_validate_url", return_value=["93.184.216.34"]),
        patch.object(scrape_service.requests.Session, "get", return_value=fake_resp),
    ):
        resp = client.post(
            "/api/parse/url",
            json={
                "profile_id": profile["id"],
                "url": "https://chords.example.com/some-song",
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["title"] == "Test Song"
    assert body["artist"] == "Test Artist"
    assert "[ch]" not in body["text"]
    assert body["source_url"].endswith("/some-song")


def test_parse_url_endpoint_profile_not_found(client: TestClient) -> None:
    resp = client.post(
        "/api/parse/url",
        json={"profile_id": 9999, "url": "https://example.com/song"},
    )
    assert resp.status_code == 404


def test_parse_url_endpoint_maps_scrape_error(client: TestClient) -> None:
    profile = _make_profile(client)
    with patch.object(
        scrape_service,
        "scrape_url",
        side_effect=ScrapeError("That site blocked the request.", status_code=422),
    ):
        resp = client.post(
            "/api/parse/url",
            json={"profile_id": profile["id"], "url": "https://example.com/song"},
        )
    assert resp.status_code == 422
    assert "blocked" in resp.json()["detail"]


def test_parse_url_endpoint_rejects_private_address(client: TestClient) -> None:
    profile = _make_profile(client)
    resp = client.post(
        "/api/parse/url",
        json={"profile_id": profile["id"], "url": "http://localhost:8000/admin"},
    )
    assert resp.status_code == 400


def test_parse_url_endpoint_rejects_redirect_to_private_address(
    client: TestClient, site: _Site
) -> None:
    profile = _make_profile(client)
    site.redirects["/song"] = site.url("/secret", INTERNAL)
    resp = client.post(
        "/api/parse/url", json={"profile_id": profile["id"], "url": site.url("/song")}
    )
    assert resp.status_code == 400
    assert SECRET not in resp.text
    assert site.internal_requests == []
