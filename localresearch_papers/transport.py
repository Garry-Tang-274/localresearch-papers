"""Bounded HTTPS requests to the bibliographic services in papers.py."""
from __future__ import annotations

import re
import threading
import time
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx


EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
CROSSREF = "https://api.crossref.org/works"
OPENALEX = "https://api.openalex.org/works"
SEMANTIC = "https://api.semanticscholar.org/graph/v1/paper"
ARXIV = "https://export.arxiv.org/api/query"


class APIError(Exception):
    """An error safe to show to the caller, without request URLs or response bodies."""

    def __init__(self, code: str, message: str, *, status: int | None = None,
                 retry_after: int | None = None):
        super().__init__(message)
        self.code, self.status, self.retry_after = code, status, retry_after

    def as_dict(self) -> dict:
        data = {"error": self.code, "message": str(self)}
        if self.status is not None:
            data["http_status"] = self.status
        if self.retry_after is not None:
            data["retry_after_seconds"] = self.retry_after
        return data


TRACKER = re.compile(r"^(utm_[^=]+|fbclid|gclid|dclid|msclkid|mc_cid|mc_eid|_hsenc|_hsmi)$", re.I)
SECRET = re.compile(r"^(?:access[_-]?token|auth(?:orization)?|(?:x-)?api[_-]?key|password|passwd|secret|"
                    r"token|x-amz-(?:signature|credential|security-token)|x-goog-signature|"
                    r"session[_-]?id|client[_-]?secret|signature|private[_-]?key|refresh[_-]?token|"
                    r"id[_-]?token|bearer|cookie|session|x-goog-credential)$", re.I)


def clean_link(raw: str) -> str:
    """Filter candidate links for display. Never send a request to these URLs."""
    if not isinstance(raw, str) or re.search(r"[\x00-\x1f\x7f\\]", raw):
        raise APIError("invalid_url", "Invalid link")
    try:
        p = urlsplit(raw.strip())
        port = p.port
    except ValueError as exc:
        raise APIError("invalid_url", "Invalid link") from exc
    default_port = {"https": 443, "http": 80}
    if (p.scheme not in default_port or port not in {None, default_port[p.scheme]}
            or p.username is not None or not p.hostname):
        raise APIError("invalid_url", "Expected a public HTTP(S) link")
    host = p.hostname.lower().rstrip(".")
    if (not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host)
            or host.endswith((".local", ".localdomain", ".localhost", ".internal", ".home.arpa"))):
        raise APIError("invalid_url", "Expected a DNS name")
    query = []
    for fragment in p.query.split("&"):
        name = unquote(fragment.partition("=")[0]).strip()
        if SECRET.fullmatch(name):
            raise APIError("sensitive_url", "Skipping a signed or authenticated link")
        if not TRACKER.fullmatch(name):
            query.append(fragment)
    try:
        return str(httpx.URL(urlunsplit((p.scheme, host, p.path, "&".join(query), ""))))
    except httpx.InvalidURL as exc:
        raise APIError("invalid_url", "Invalid link") from exc


# Minimum seconds between starts; do not overlap calls to the same service.
_INTERVAL = {EUTILS: 0.35, EPMC: 0.5, CROSSREF: 1, OPENALEX: 1, SEMANTIC: 1, ARXIV: 3}
_LOCKS = {base: threading.Lock() for base in _INTERVAL}
_NEXT = {base: 0.0 for base in _INTERVAL}
_MAX_BYTES = 8 * 1024 * 1024


def _endpoint(url):
    path = url.partition("?")[0]
    if "#" not in url and not re.search(r"[\x00-\x20\x7f\\]", url):
        for base in _INTERVAL:
            if path == base or path.startswith(base + "/"):
                if all(unquote(part) not in {".", ".."} for part in path.split("/")):
                    return base
    raise APIError("invalid_endpoint", "Not a supported metadata endpoint")


def _read(response, deadline):
    status = response.status_code
    if status != 200:
        retry = response.headers.get("Retry-After", "")
        seconds = int(retry) if re.fullmatch(r"[0-9]{1,9}", retry) else None
        code = "rate_limit" if status == 429 else "http_error"
        message = f"HTTP {status}"
        if 300 <= status < 400:
            message += " (redirect not followed)"
        raise APIError(code, message, status=status, retry_after=seconds)
    if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
        raise APIError("unexpected_encoding", "Expected an uncompressed response")
    body = bytearray()
    for part in response.iter_raw():
        if time.monotonic() > deadline:
            raise APIError("timeout", "Response deadline exceeded")
        if len(body) + len(part) > _MAX_BYTES:
            raise APIError("too_large", "Response exceeded 8 MiB; reduce the result limit")
        body.extend(part)
    return httpx.Response(200, content=bytes(body))


def fetch(url, *, headers, timeout):
    base = _endpoint(url)
    with _LOCKS[base]:
        delay = _NEXT[base] - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        start = time.monotonic()
        _NEXT[base] = start + _INTERVAL[base]
        try:
            with httpx.stream(
                "GET", url, headers={"Accept": headers["Accept"], "Accept-Encoding": "identity",
                                     "User-Agent": "localresearch-papers (metadata lookup)"},
                verify=True, follow_redirects=False, timeout=timeout,
            ) as response:
                return _read(response, start + timeout)
        except httpx.TimeoutException as exc:
            raise APIError("timeout", "The provider timed out") from exc
        except httpx.HTTPError as exc:
            raise APIError("network", "The connection to the provider failed") from exc
