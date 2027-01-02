"""Apply capture policy before fetching URLs and record allowed responses."""

import re
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Error as BrowserError

from . import __version__
from .archive import Archive, RecordedResponse
from .policy import (
    REDIRECT_CODES, USER_AGENT, Robots, allowed_mime, has_embedded_media,
    media_url, mime_type, normalize_url, origin,
)

FORWARDED_HEADERS = {
    "accept", "accept-language", "origin", "range",
    "access-control-request-headers", "access-control-request-method",
}
REMOVED_HEADERS = {
    "connection", "content-encoding", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "set-cookie", "set-cookie2", "transfer-encoding",
    "trailer", "upgrade", "alt-svc", "clear-site-data", "nel", "report-to",
}
ACCESS_STATUS = {401, 403, 429, 451}
TEMPORARY_STATUS = {429, 502, 503, 504}
SIGN_IN = re.compile(r"(?<![a-z])(?:log|sign)[-_]?in\b|/(?:auth|authorize|oauth2?|sso|saml2?|access)\b", re.I)


def retry_deadline(value, now, failures):
    fallback = now + min(3600, 60 * 2 ** min(failures - 1, 6))
    if value is None:
        return fallback
    value = value.strip()
    if value.isascii() and value.isdecimal():
        try:
            return now + int(value)
        except (OverflowError, ValueError):
            return fallback
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(now, parsed.timestamp())
    except (TypeError, ValueError, OSError, OverflowError):
        return fallback


@dataclass(frozen=True)
class Limits:
    max_requests: int
    max_bytes: int
    max_resource_bytes: int
    timeout: float
    seconds: float
    delay: float


class Refused(Exception):
    """A request could not be fetched under the current capture configuration."""


class ResponseTooLarge(Refused):
    """A response exceeded the available byte budget."""


class Network:
    def __init__(self, archive: Archive, allowed_origins: set[str], limits: Limits, contact: str,
                 *, home="", offline=False):
        self.archive = archive
        self.home = normalize_url(home) if home else ""
        self.offline = offline
        self.session = None  # the signed-in BrowserContext, set by BrowserEngine
        self.sign_in_needed = False
        self.sign_in_url = ""
        self.allowed_origins = allowed_origins
        self.limits = limits
        self.deadline = time.monotonic() + limits.seconds
        self.user_agent = f"{USER_AGENT}/{__version__}" + (f" (+{contact})" if contact else "")
        self.client = httpx.Client(timeout=limits.timeout, follow_redirects=False)
        self.robots_by_origin: dict[str, Robots] = {}
        self.holds = archive.get("holds", {})
        self.paused_origins = {site: hold["detail"] for site, hold in self.holds.items()
                               if hold["until"] is None or hold["until"] > time.time()}
        self.deferred = 0
        self.denied_origins: set[str] = set()
        self.request_after = archive.get("request_after", {})
        self.responses: dict[tuple, RecordedResponse] = {}
        self.gaps: list[dict] = []
        self.gaps_truncated = False
        self.gap_keys: set[tuple] = set()
        self.requests = 0
        self.bytes = 0
        self.budget_reason = ""
        for index, entry in enumerate(archive.entries()):
            request = entry["request"]
            response = entry["response"]
            content = response["content"]
            if index == 0:
                # Resume with the identity that negotiated the saved responses.
                self.user_agent = next((item["value"] for item in request["headers"]
                                        if item["name"] == "user-agent"), self.user_agent)
            variant = tuple(sorted((item["name"], item["value"]) for item in request["headers"]
                                   if item["name"] in FORWARDED_HEADERS and not offline))
            self.responses[(request["method"], request["url"], variant)] = RecordedResponse(
                request["url"], request["method"], response["status"],
                {item["name"]: item["value"] for item in response["headers"]},
                content.get("_file", ""), content["size"],
            )
            self.bytes += content["size"]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def gap(self, url, reason, detail="", status=None, kind="request", *, retryable=False):
        key = (url, reason, detail, kind)
        if key in self.gap_keys:
            return
        if len(self.gaps) >= 5000:
            self.gaps_truncated = True
            return
        self.gap_keys.add(key)
        self.gaps.append({"url": url, "reason": reason, "detail": detail,
                          "http_status": status, "kind": kind, "retryable": retryable})

    def _begin(self, site, crawl_delay=0):
        now = time.monotonic()
        wait = max(0, self.request_after.get(site, 0) - time.time())
        if self.requests >= self.limits.max_requests:
            self.budget_reason = "request limit reached"
        if now + wait >= self.deadline:
            self.budget_reason = "time limit reached"
        if self.budget_reason:
            raise Refused(self.budget_reason)
        time.sleep(wait)
        self.requests += 1
        self._schedule(site, max(self.limits.delay, crawl_delay))

    def _schedule(self, site, delay):
        if delay:
            self.request_after[site] = max(self.request_after.get(site, 0), time.time() + delay)
            self.archive.set("request_after", self.request_after)

    def _stream(self, method, url, headers):
        # A standalone Request omits the client's cookie jar. Session cookies go on the wire
        # only: callers archive the headers they passed in, never this copy.
        forward = {"user-agent": self.user_agent, "accept-encoding": "identity", **headers}
        if self.session:
            cookies = self.session.cookies(url)
            if cookies:
                forward["cookie"] = "; ".join(f"{item['name']}={item['value']}" for item in cookies)
        request = httpx.Request(method, url, headers=forward)
        try:
            response = self.client.send(request, stream=True)
            if self.session:
                self._keep_cookies(response)
            return response
        finally:
            self.client.cookies.clear()

    def _keep_cookies(self, response):
        """Apply refreshed session cookies so a long crawl stays signed in."""
        for item in response.cookies.jar:
            try:
                self.session.add_cookies([{
                    "name": item.name, "value": item.value or "", "path": item.path,
                    "domain": item.domain if item.domain_specified else response.url.host,
                    "expires": item.expires or -1, "secure": item.secure,
                    "httpOnly": item.has_nonstandard_attr("HttpOnly"),
                }])
            except BrowserError:
                continue  # Chromium rejected the cookie, as it would on a normal visit.

    def check_sign_in(self, url, target=""):
        """After a refusal or sign-in page at `url`, tell one closed page from a site that needs a sign-in.

        If the start page is closed too, pause the origin and keep its pages queued for resume.
        """
        if self.offline or self.sign_in_needed or (target and not SIGN_IN.search(target)):
            return
        known_open = self.sign_in_url and not self.session
        self.sign_in_url = target or self.home
        if normalize_url(url) != self.home and (known_open or self._start_page_open()):
            return
        self.sign_in_needed = True
        self._hold(origin(url), "the site no longer accepts the saved session" if self.session
                   else "the site asks for a sign-in", time.time(), 0)
        self.deferred += 1

    def _start_page_open(self):
        url = self.home
        try:
            for _ in range(5):
                self._begin(origin(url))
                with closing(self._stream("GET", url, {"accept": "text/html"})) as response:
                    location = response.headers.get("location", "")
                    if response.status_code in {401, 403} or SIGN_IN.search(location):
                        return False
                    if response.status_code not in REDIRECT_CODES or not location:
                        return True
                url = normalize_url(location, url)
                if origin(url) not in self.allowed_origins:
                    return True
        except (httpx.HTTPError, Refused, ValueError):
            if not self.budget_reason:
                self._temporary_hold(origin(url), "Network error checking the sign-in")
        return True

    def gate(self, url, landed, title, password):
        """Record a sign-in or challenge page found where `url` should have content."""
        if password:
            self.check_sign_in(url, "" if normalize_url(url) == self.home else landed)
        else:
            self.hold_access(origin(landed), "challenge page")
        self.gap(landed, "access_page", title, kind="document", retryable=self.sign_in_needed)

    def _read(self, response, limit):
        size = response.headers.get("content-length", "")
        if size.isdecimal() and int(size) > limit:
            raise ResponseTooLarge(f"response exceeds byte limit ({limit})")
        chunks = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > limit:
                raise ResponseTooLarge(f"response exceeds byte limit ({limit})")
            if time.monotonic() >= self.deadline:
                self.budget_reason = "time limit reached"
                raise Refused(self.budget_reason)
            chunks.append(chunk)
        return b"".join(chunks)

    def _pause(self, site, response):
        retry = response.headers.get("retry-after")
        detail = f"HTTP {response.status_code}"
        if retry:
            detail += f" (Retry-After: {retry})"
        if response.status_code in TEMPORARY_STATUS:
            self._temporary_hold(site, detail, retry)
        else:
            self.hold_access(site, detail)

    def _temporary_hold(self, site, detail, retry=None):
        failures = self.holds.get(site, {}).get("failures", 0) + 1
        self._hold(site, detail, retry_deadline(retry, time.time(), failures), failures)
        self.deferred += 1

    def _hold(self, site, detail, until, failures):
        self.holds[site] = {"detail": detail, "until": until, "failures": failures}
        self.paused_origins[site] = detail
        self.archive.set("holds", self.holds)

    def hold_access(self, site, detail):
        self._hold(site, detail, None, 0)
        self.denied_origins.add(site)

    def _held(self, site):
        if site not in self.paused_origins:
            return False
        if self.holds[site]["until"] is not None:
            self.deferred += 1
        else:
            self.denied_origins.add(site)
        return True

    def robots(self, site: str) -> Robots:
        if self._held(site):
            return Robots(unavailable=True)
        if site in self.robots_by_origin:
            return self.robots_by_origin[site]
        url = site + "/robots.txt"
        result = Robots(unavailable=True)
        try:
            for _ in range(6):
                self._begin(site)
                with closing(self._stream("GET", url, {"accept": "text/plain,*/*;q=0.1"})) as response:
                    code = response.status_code
                    if code in REDIRECT_CODES and response.headers.get("location"):
                        redirect = normalize_url(response.headers["location"], url)
                        if origin(redirect) != site:
                            self.check_sign_in(url, redirect)
                            raise Refused("robots.txt redirected outside its origin")
                        url = redirect
                        continue
                    if code in {404, 410}:
                        result = Robots()
                    elif code == 200:
                        content_type = mime_type(response.headers.get("content-type", ""))
                        if self.session and content_type == "text/html":
                            # Signed-in apps often answer unknown paths with their own page.
                            self.gap(url, "robots_not_published", kind="robots", status=code)
                            result = Robots()
                            break
                        if content_type and content_type != "text/plain":
                            raise Refused(f"unexpected robots.txt Content-Type: {content_type}")
                        result = Robots.parse(self._read(response, 1024 * 1024),
                                              self.user_agent.partition("/")[0])
                        self._schedule(site, result.delay)
                    else:
                        if code in ACCESS_STATUS or code in TEMPORARY_STATUS:
                            self._pause(site, response)
                        self.gap(url, "robots_unavailable", self.paused_origins.get(site, ""),
                                 status=code, kind="robots", retryable=code in TEMPORARY_STATUS)
                    break
            else:
                raise Refused("too many robots.txt redirects")
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as error:
            self._temporary_hold(site, "Network error checking robots.txt")
            self.gap(url, "robots_unavailable", str(error), kind="robots", retryable=True)
        except (httpx.HTTPError, Refused, ValueError) as error:
            self.gap(url, "robots_unavailable", str(error), kind="robots",
                     retryable=bool(self.budget_reason) or site in self.paused_origins)
        self.robots_by_origin[site] = result
        return result

    def fetch(self, value, *, method="GET", headers=None, kind="asset",
              quiet_absent=False) -> RecordedResponse | None:
        try:
            url = normalize_url(value)
        except ValueError:
            self.gap(value, "unsupported_url", kind=kind)
            return None
        site = origin(url)
        if site not in self.allowed_origins:
            self.gap(url, "origin_out_of_scope", kind=kind)
            return None
        if method not in {"GET", "HEAD", "OPTIONS"}:
            self.gap(url, "method_skipped", method, kind=kind)
            return None
        if media_url(url) or kind == "media":
            self.gap(url, "media_skipped", kind=kind)
            return None
        if self.offline:
            record = self.responses.get((method, url, ()))
            if record is None:
                self.gap(url, "not_in_archive", kind=kind)
            return record
        if self._held(site):
            self.gap(url, "origin_paused", self.paused_origins[site], kind=kind,
                     retryable=self.holds[site]["until"] is not None)
            return None
        robots = self.robots(site)
        if not robots.allows(url):
            cooling_down = site in self.paused_origins and self.holds[site]["until"] is not None
            self.gap(url, "robots_unavailable" if robots.unavailable else "robots_disallowed", kind=kind,
                     retryable=bool(self.budget_reason) or cooling_down)
            return None
        headers = {key.lower(): value for key, value in (headers or {}).items()
                   if key.lower() in FORWARDED_HEADERS}
        variant = tuple(sorted(headers.items()))
        key = (method, url, variant)
        if key in self.responses:
            return self.responses[key]
        try:
            return self._capture_response(site, key, method, url, headers, robots.delay, kind, quiet_absent)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as error:
            self._temporary_hold(site, "Network error during capture")
            self.gap(url, "network_error", str(error), kind=kind, retryable=True)
        except httpx.HTTPError as error:
            self.gap(url, "network_error", str(error), kind=kind)
        except Refused as error:
            self.gap(url, "budget_or_size", str(error), kind=kind, retryable=bool(self.budget_reason))
        except ValueError as error:
            self.gap(url, "invalid_response", str(error), kind=kind)
        return None

    def _capture_response(self, site, key, method, url, headers, crawl_delay, kind, quiet_absent):
        self._begin(site, crawl_delay)
        started = time.monotonic()
        with closing(self._stream(method, url, headers)) as response:
            code = response.status_code
            if self.session and code in {401, 403}:
                # A signed-in account can lack access to one page or API. Keep crawling the rest.
                if kind == "document":
                    self.check_sign_in(url)
                self.gap(url, "access_denied", status=code, kind=kind, retryable=self.sign_in_needed)
                return None
            if code in ACCESS_STATUS or code in TEMPORARY_STATUS:
                self._pause(site, response)
                self.gap(url, "access_or_rate_limit", self.paused_origins[site], code, kind,
                         retryable=code in TEMPORARY_STATUS)
                return None
            if code in {404, 410} and quiet_absent:
                return None
            if code >= 400:
                self.gap(url, "http_error", status=code, kind=kind)
            clean_headers = {name: value for name, value in response.headers.items()
                             if name not in REMOVED_HEADERS and (name != "content-length" or method == "HEAD")}
            body = b""
            if code in REDIRECT_CODES and clean_headers.get("location"):
                target = normalize_url(clean_headers["location"], url, keep_fragment=True)
                if origin(target) not in self.allowed_origins:
                    if kind == "document":
                        self.check_sign_in(url, target)
                    self.gap(target, "redirect_out_of_scope", kind=kind, retryable=self.sign_in_needed)
                    return None
                clean_headers["location"] = target
            if method == "GET" and 200 <= code < 300 and code not in {204, 205}:
                content_type = mime_type(response.headers.get("content-type", ""))
                is_sitemap_gzip = kind == "sitemap" and content_type in {"application/gzip", "application/x-gzip"}
                if not allowed_mime(content_type) and not is_sitemap_gzip:
                    self.gap(url, "media_or_unsupported_mime", content_type or "missing Content-Type",
                             status=code, kind=kind)
                    return None
                remaining = self.limits.max_bytes - self.bytes
                if remaining <= 0:
                    self.budget_reason = "total byte limit reached"
                    raise Refused(self.budget_reason)
                try:
                    body = self._read(response, min(self.limits.max_resource_bytes, remaining))
                except ResponseTooLarge:
                    if remaining < self.limits.max_resource_bytes:
                        self.budget_reason = "total byte limit reached"
                    raise
                if has_embedded_media(body, content_type):
                    self.gap(url, "embedded_media_skipped", status=code, kind=kind)
                    return None
            self.bytes += len(body)
            record = self.archive.add(method, url, {"user-agent": self.user_agent, **headers},
                                      code, clean_headers, body, time.monotonic() - started)
            self.responses[key] = record
            return record

    def follow(self, url, *, allowed_url=None, **options) -> RecordedResponse | None:
        visited = set()
        for _ in range(10):
            try:
                url = normalize_url(url)
            except ValueError:
                self.gap(url, "invalid_redirect", kind=options.get("kind", "request"))
                return None
            if url in visited:
                break
            visited.add(url)
            if allowed_url and not allowed_url(url):
                self.gap(url, "document_out_of_scope", kind=options.get("kind", "request"))
                return None
            record = self.fetch(url, **options)
            if record is None or record.status not in REDIRECT_CODES or "location" not in record.headers:
                return record
            url = record.headers["location"]
        self.gap(url, "redirect_loop_or_limit", kind=options.get("kind", "request"))
        return None
