"""Fetch a web page and extract song lyrics/chords as plain text.

Two extraction strategies, tried in order. The first handles pages that embed
their chord content as an HTML-escaped JSON blob in a ``<div class="js-store">``
element, which is a common enough pattern to be worth reading directly: the blob
carries clean chord text plus structured title/artist, where the rendered HTML
carries neither. The second is a generic HTML-to-text fallback for everything
else.

Both are keyed on page structure alone, never on hostname, so neither is tied to
a particular site and nothing here needs updating when a site is added or
dropped. Sites are deliberately not named in this module: the user supplies the
link, and the product does not recommend anywhere in particular to get one.

The extracted text is meant to be fed through the normal parse pipeline
(``llm_service.parse_content``), which cleans formatting and identifies the
title/artist. Anything we can determine up front (such as structured metadata
found alongside the content) is prepended so the parser has a head start.
"""

import ipaddress
import json
import logging
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

# A browser-like User-Agent. Many lyric/chord sites reject the default
# python-requests UA outright.
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_REQUEST_HEADERS = {
    "User-Agent": _BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
_REQUEST_TIMEOUT = 15  # seconds
_MAX_REDIRECTS = 5
_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
_MAX_BYTES = 5 * 1024 * 1024  # cap downloaded HTML at 5 MB
_MAX_TEXT_CHARS = 100_000  # keep within ParseRequest.content limit

# Browser to impersonate when escalating to curl_cffi (latest Chrome profile).
_IMPERSONATE_BROWSER = "chrome"

# Signs that a response is a bot-challenge / block page rather than real content.
# Many chord sites sit behind a CDN that rejects plain datacenter requests; these
# markers let us detect that and escalate.
_BLOCK_STATUS = frozenset({401, 403, 429, 503})
_BLOCK_BODY_MARKERS = (
    "Just a moment",
    "cf-browser-verification",
    "Checking your browser",
    "Attention Required",
    "__cf_chl",
)


class ScrapeError(Exception):
    """Raised when a page can't be fetched or holds no usable song text.

    ``status_code`` is the HTTP status the API endpoint should surface.
    """

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ScrapeResult:
    text: str
    title: str | None = None
    artist: str | None = None


def _is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        # Deprecated IPv6 site-local range, which is_global still counts as public.
        or getattr(ip, "is_site_local", False)
    )


def _validate_url(url: str) -> list[str]:
    """Check a user-supplied URL and return the addresses it may be fetched from.

    This is the SSRF guard: the URL is fetched server-side, so it must not reach
    loopback, link-local, or private network ranges (e.g. cloud metadata
    endpoints). It covers one URL and one DNS lookup, so callers must run it on
    every redirect hop and connect only to the addresses it returns.
    """
    # URL parsers disagree on where the host ends in links like these, so the
    # host checked here might not be the host fetched.
    if "\\" in url or any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        raise ScrapeError("That doesn't look like a valid link.", status_code=400)
    try:
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise ScrapeError("That doesn't look like a valid link.", status_code=400) from None
    if parsed.scheme not in ("http", "https"):
        raise ScrapeError("Only http and https links are supported.", status_code=400)
    host = parsed.hostname
    if not host:
        raise ScrapeError("That doesn't look like a valid link.", status_code=400)
    if "@" in parsed.netloc:
        raise ScrapeError(
            "Links containing a username or password aren't supported.", status_code=400
        )

    try:
        addrinfos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        raise ScrapeError("Could not resolve that link's address.", status_code=400) from None

    addresses = [str(info[4][0]) for info in addrinfos]
    if not all(_is_public_address(address) for address in addresses):
        raise ScrapeError(
            "That link points to a private or internal address, which isn't allowed.",
            status_code=400,
        )
    return addresses


@dataclass
class _Hop:
    """One response. ``location`` is set only when it is a redirect."""

    status: int
    body: str = ""
    location: str | None = None


def _follow_redirects(url: str, fetch_hop: Callable[[str, list[str]], _Hop]) -> tuple[int, str]:
    """Fetch *url*, running the SSRF guard on it and on every redirect target.

    ``fetch_hop`` must not follow redirects or resolve names itself: it gets the
    addresses that passed the check and may connect only to those. A second
    lookup could return a different answer (DNS rebinding).
    """
    for _ in range(_MAX_REDIRECTS + 1):
        hop = fetch_hop(url, _validate_url(url))
        if hop.location is None:
            return hop.status, hop.body
        try:
            url = urljoin(url, hop.location)
        except ValueError:
            raise ScrapeError("That link redirects to an invalid address.") from None
    raise ScrapeError("That link redirected too many times.")


class _PinnedAdapter(HTTPAdapter):
    """Connect to a fixed address while keeping the URL's name for Host and TLS."""

    def __init__(self, address: str) -> None:
        self._address = address
        super().__init__()

    def build_connection_pool_key_attributes(
        self,
        request: requests.PreparedRequest,
        verify: bool | str | None,
        cert: str | tuple[str, str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(
            request, verify, cert
        )
        if host_params["scheme"] == "https":
            pool_kwargs["server_hostname"] = host_params["host"]
            pool_kwargs["assert_hostname"] = host_params["host"]
        host_params["host"] = self._address
        return host_params, pool_kwargs

    def add_headers(self, request: requests.PreparedRequest, **kwargs: object) -> None:
        request.headers["Host"] = urlsplit(str(request.url)).netloc  # type: ignore[index]


def _read_capped(resp: object) -> bytes:
    """Read a streaming response body up to ``_MAX_BYTES``."""
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(8192):  # type: ignore[attr-defined]
        chunks.append(chunk)
        total += len(chunk)
        if total > _MAX_BYTES:
            break
    return b"".join(chunks)


def _looks_blocked(status_code: int, body: str) -> bool:
    """Heuristic: did we get a bot-challenge / block page instead of content?"""
    if status_code in _BLOCK_STATUS:
        return True
    return any(marker in body for marker in _BLOCK_BODY_MARKERS)


def _fetch_with_requests(url: str) -> tuple[int, str]:
    """Plain fetch via requests. Raises ScrapeError on transport failures."""
    with requests.Session() as session:

        def _get(hop_url: str, address: str) -> requests.Response:
            adapter = _PinnedAdapter(address)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            return session.get(
                hop_url,
                headers=_REQUEST_HEADERS,
                timeout=_REQUEST_TIMEOUT,
                stream=True,
                allow_redirects=False,
            )

        def _hop(hop_url: str, addresses: list[str]) -> _Hop:
            # Try each checked address in turn, as a normal connect would.
            for address in addresses[:-1]:
                try:
                    resp = _get(hop_url, address)
                    break
                except requests.ConnectionError:
                    continue
            else:
                resp = _get(hop_url, addresses[-1])
            status: int = resp.status_code  # type: ignore[assignment]
            try:
                if resp.is_redirect:
                    location = session.get_redirect_target(resp)
                    return _Hop(status, location=location)
                body = _read_capped(resp).decode(resp.encoding or "utf-8", errors="replace")
            finally:
                resp.close()
            return _Hop(status, body)

        try:
            return _follow_redirects(url, _hop)
        except requests.Timeout:
            raise ScrapeError("That link took too long to respond. Try again.") from None
        except requests.RequestException:
            raise ScrapeError("Couldn't reach that link. Check the URL and try again.") from None


def _fetch_with_impersonation(url: str) -> tuple[int, str] | None:
    """Retry via curl_cffi, mimicking a real Chrome TLS/HTTP fingerprint.

    This gets past the passive CDN bot checks that reject the plain
    python-requests fingerprint. Returns ``None`` if curl_cffi is unavailable or
    the request itself fails, so callers fall back to the original (blocked)
    response. Raises ScrapeError if a redirect fails the SSRF guard.
    """
    try:
        from curl_cffi import CurlOpt
        from curl_cffi import requests as cffi_requests
    except ImportError:
        logger.warning("curl_cffi not installed; cannot retry with browser impersonation")
        return None

    cookies: Any = None

    def _hop(hop_url: str, addresses: list[str]) -> _Hop:
        nonlocal cookies
        parsed = urlsplit(hop_url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        # The wildcard makes curl use the checked addresses for any name on this port.
        pin = ",".join(f"[{a}]" if ":" in a else a for a in addresses)
        # A fresh session per hop, so an earlier hop's pin cannot linger in curl's DNS cache.
        with cffi_requests.Session(
            cookies=cookies, curl_options={CurlOpt.RESOLVE: [f"*:{port}:{pin}"]}
        ) as session:
            resp = session.get(
                hop_url,
                headers={"Accept-Language": "en-US,en;q=0.9"},
                timeout=_REQUEST_TIMEOUT,
                impersonate=_IMPERSONATE_BROWSER,
                stream=True,
                allow_redirects=False,
            )
            cookies = session.cookies
            try:
                location = resp.headers.get("location")
                if resp.status_code in _REDIRECT_STATUS and location:
                    return _Hop(resp.status_code, location=location)
                body = _read_capped(resp).decode(resp.encoding or "utf-8", errors="replace")
            finally:
                resp.close()
            return _Hop(resp.status_code, body)

    try:
        return _follow_redirects(url, _hop)
    except ScrapeError:
        raise
    except Exception:
        logger.exception("Browser-impersonation fetch failed for %s", url)
        return None


def _fetch(url: str) -> str:
    """Download a page as text, escalating to browser impersonation if blocked.

    Most sites succeed on the cheap requests path. When that looks like a bot
    block, we retry once with curl_cffi impersonating Chrome, which is enough for
    the common CDN checks.
    """
    status, body = _fetch_with_requests(url)

    if _looks_blocked(status, body):
        logger.info(
            "Fetch for %s looks blocked (HTTP %s); retrying with impersonation", url, status
        )
        escalated = _fetch_with_impersonation(url)
        if escalated is not None:
            status, body = escalated

    if _looks_blocked(status, body):
        raise ScrapeError(
            "That site blocked the request. Try copying the chords and pasting them instead."
        )
    if status == 404:
        raise ScrapeError("That link wasn't found (404). Check the URL.")
    if status >= 400:
        raise ScrapeError(f"That link returned an error (HTTP {status}).")

    return body


def _strip_bracket_markup(content: str) -> str:
    """Strip ``[ch]``/``[tab]`` markup from embedded chord text.

    Embedded chord blobs commonly wrap individual chords in ``[ch]...[/ch]`` and
    aligned chord/lyric blocks in ``[tab]...[/tab]``. Removing just the markers
    leaves the chord-over-lyric column alignment intact, which is what the parser
    expects.
    """
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    content = re.sub(r"\[/?tab\]", "", content)
    content = re.sub(r"\[/?ch\]", "", content)
    return content.strip()


def _extract_embedded_tab_store(html_text: str) -> ScrapeResult | None:
    """Pull chord content and metadata from an embedded ``js-store`` JSON blob.

    Returns ``None`` whenever the expected structure is absent, whether because
    the page never had it or because a site changed its markup, so callers fall
    back to generic extraction. Every step is a soft failure for that reason.
    """
    soup = BeautifulSoup(html_text, "html.parser")
    store_div = soup.find("div", class_="js-store")
    if store_div is None:
        return None
    raw = store_div.get("data-content")
    if not raw:
        return None

    try:
        # BeautifulSoup already HTML-unescapes attribute values, so this is JSON.
        store = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None

    data = store.get("store", {}).get("page", {}).get("data", {})
    content = data.get("tab_view", {}).get("wiki_tab", {}).get("content")
    if not content or not isinstance(content, str):
        return None

    tab = data.get("tab", {})
    title = tab.get("song_name") or None
    artist = tab.get("artist_name") or None

    return ScrapeResult(text=_strip_bracket_markup(content), title=title, artist=artist)


def _normalize_whitespace(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Collapse runs of 3+ blank lines down to a single blank line.
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_generic(html_text: str) -> ScrapeResult:
    """Best-effort plain-text extraction for pages with no embedded chord blob.

    Chord sites commonly wrap their content in ``<pre>`` tags, so those are
    preferred; otherwise the full body text is used. The parser does the heavy
    lifting of turning this into clean chords afterward.
    """
    soup = BeautifulSoup(html_text, "html.parser")

    page_title = soup.title.get_text().strip() if soup.title else None

    pres = soup.find_all("pre")
    if pres:
        text = "\n\n".join(p.get_text() for p in pres)
        text = _normalize_whitespace(text)
        if text:
            return ScrapeResult(text=text, title=page_title)

    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()

    text = _normalize_whitespace(soup.get_text("\n"))
    return ScrapeResult(text=text, title=page_title)


def scrape_url(url: str) -> ScrapeResult:
    """Fetch *url* and return extracted song text (and any metadata found).

    Raises :class:`ScrapeError` for invalid/blocked URLs or pages with no
    usable text. This function is blocking (uses ``requests``); call it via
    ``asyncio.to_thread`` from async code.
    """
    html_text = _fetch(url)

    result = _extract_embedded_tab_store(html_text)
    if result is None:
        result = _extract_generic(html_text)

    if not result.text.strip():
        raise ScrapeError("Couldn't find any song text on that page.")

    # Prepend any metadata we found so the parser can identify title/artist
    # even when the body text doesn't repeat them.
    header_parts = [p for p in (result.title, result.artist) if p]
    body = result.text
    if header_parts:
        body = " - ".join(header_parts) + "\n\n" + body

    if len(body) > _MAX_TEXT_CHARS:
        body = body[:_MAX_TEXT_CHARS]

    return ScrapeResult(text=body, title=result.title, artist=result.artist)
