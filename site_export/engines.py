"""Discover documents and resources with a browser or a static HTML reader."""

import re
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from lxml import etree, html
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import Page, expect, sync_playwright

from .network import Network
from .policy import REDIRECT_CODES, crawl_url, mime_type, normalize_url, origin, path_matches

DOCUMENT_MIMES = {
    "application/xhtml+xml": ".html", "text/html": ".html", "application/pdf": ".pdf",
    "text/markdown": ".md", "text/plain": ".txt",
}
ACCEPT_HTML = "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8"
CSS_URL = re.compile(r"""url\(\s*(?:"([^"]+)"|'([^']+)'|([^\s)]+))\s*\)|@import\s+["']([^"']+)["']""", re.I)
CHALLENGE_TITLE = re.compile(
    r"^(?:just a moment\b|access denied\b|verify (?:that )?you are human\b|captcha\b)", re.I
)
BROWSER_NETWORK_ARGS = [
    "--proxy-server=http://127.0.0.1:9",
    "--proxy-bypass-list=<-loopback>",
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
    "--disable-quic",
]


@dataclass(frozen=True)
class Action:
    click: str
    expect: str | None
    name: str
    expect_text: str | None = None
    expect_number: int | float | None = None
    expect_selected: str | bool | None = None


@dataclass
class Snapshot:
    url: str
    title: str
    body: bytes
    suffix: str
    links: list[str]
    states: list[dict] = field(default_factory=list)
    status: int = 200


def looks_like_gate(title, password_input):
    return password_input or bool(CHALLENGE_TITLE.match(title.strip()))


def parse_html(body: bytes):
    return html.document_fromstring(body, parser=html.HTMLParser(no_network=True))


def css_links(content):
    return [next(group for group in match.groups() if group) for match in CSS_URL.finditer(content)]


def dom_assets(document):
    for element in document.xpath(
        "//img[@src] | //script[@src] | //iframe[@src] | //frame[@src] | "
        "//source[@src] | //embed[@src] | //video[@poster] | //object[@data] | "
        "//link[@href] | //*[@style] | //style | //*[@srcset]"
    ):
        for value in (element.get("src"), element.get("poster"), element.get("data")):
            if value:
                yield value
        if element.tag == "link" and set(element.get("rel", "").lower().split()) & {
            "stylesheet", "icon", "preload", "modulepreload", "manifest", "apple-touch-icon",
        }:
            yield element.get("href")
        srcset = element.get("srcset", "")
        if srcset and "data:" not in srcset.lower():
            for candidate in srcset.split(","):
                if candidate.split():
                    yield candidate.split()[0]
        for value in css_links(element.get("style", "") or (element.text or "" if element.tag == "style" else "")):
            yield value


def html_base(document, url):
    value = document.xpath("string((//head/base[@href])[1]/@href)")
    try:
        return normalize_url(value, url) if value else url
    except ValueError:
        return url


def document_links(document, url):
    base = html_base(document, url)
    result = []
    for value in document.xpath("//a[@href]/@href | //area[@href]/@href"):
        try:
            result.append(crawl_url(value, base))
        except ValueError:
            continue
    return result


def page_in_scope(url, page_origins, prefix):
    return origin(url) in page_origins and path_matches(prefix, url)


class StaticEngine:
    name = "static"

    def __init__(self, network: Network, page_origins: set[str], prefix: str):
        self.network = network
        self.page_origins = page_origins
        self.prefix = prefix

    def capture(self, url, actions=(), screenshot_dir=None, page_id=""):
        response = self.network.follow(
            url, headers={"accept": ACCEPT_HTML}, kind="document", allowed_url=self.page_allowed
        )
        if response is None or not 200 <= response.status < 300:
            return None
        if urlsplit(url).fragment:
            self.network.gap(url, "hash_route_requires_browser", kind="document")
            return None
        content_type = mime_type(response.content_type)
        suffix = DOCUMENT_MIMES.get(content_type)
        body = self.network.archive.read(response)
        if not suffix or not body:
            self.network.gap(response.url, "unsupported_document", content_type, response.status, "document")
            return None
        if suffix != ".html":
            return Snapshot(response.url, Path(urlsplit(response.url).path).name,
                            body, suffix, [], status=response.status)
        try:
            document = parse_html(body)
        except etree.LxmlError as error:
            self.network.gap(response.url, "invalid_html", str(error), kind="document")
            return None
        title = document.xpath("normalize-space(string((//title | //h1)[1]))")
        if looks_like_gate(title, document.xpath("boolean(//input[@type='password'])")):
            self.network.hold_access(origin(response.url), "login or challenge page")
            self.network.gap(response.url, "access_page", title, kind="document")
            return None
        self._capture_assets(document, response.url)
        return Snapshot(response.url, title, body, suffix, document_links(document, response.url),
                        status=response.status)

    def page_allowed(self, url):
        return page_in_scope(url, self.page_origins, self.prefix)

    def _capture_assets(self, document, url):
        pending = deque((value, html_base(document, url)) for value in dom_assets(document))
        visited = set()
        while pending and not self.network.budget_reason:
            value, base = pending.popleft()
            try:
                address = normalize_url(value, base)
            except ValueError:
                continue
            if address in visited:
                continue
            visited.add(address)
            response = self.network.follow(address, kind="asset")
            if response is None or response.status >= 400:
                continue
            content_type = mime_type(response.content_type)
            if content_type == "text/css":
                body = self.network.archive.read(response).decode("utf-8", errors="replace")
                pending.extend((target, response.url) for target in css_links(body))
            elif content_type in {"text/html", "application/xhtml+xml"} and response.size:
                try:
                    frame = parse_html(self.network.archive.read(response))
                except etree.LxmlError:
                    continue
                pending.extend((target, html_base(frame, response.url)) for target in dom_assets(frame))


def browser_options(executable=None, *, headless=True, offline=False):
    return {
        "headless": headless,
        "args": BROWSER_NETWORK_ARGS + (["--disable-background-networking"] if offline else []),
        **({"executable_path": executable} if executable else {}),
    }


def browser_context(browser, user_agent, timeout, *, viewport=None):
    context = browser.new_context(
        service_workers="block", accept_downloads=False, user_agent=user_agent,
        viewport=viewport or {"width": 1440, "height": 900},
    )
    context.set_default_navigation_timeout(timeout * 1000)
    context.set_default_timeout(timeout * 1000)
    return context


def settle(page: Page, *, scroll: int = 0):
    for _ in range(scroll):
        result = page.evaluate("""() => {
            const before = window.scrollY;
            window.scrollBy(0, Math.max(400, window.innerHeight - 120));
            const root = document.scrollingElement;
            return window.scrollY !== before
              && window.scrollY + window.innerHeight < root.scrollHeight;
        }""")
        page.wait_for_timeout(140)
        if not result:
            break
    if scroll:
        page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(350)


def assert_number(locator, expected, timeout_ms):
    # Read rendered text so decimal and scientific notation compare as numbers.
    deadline = time.monotonic() + timeout_ms / 1000
    expected_number = Decimal(str(expected))
    while True:
        text = locator.inner_text(timeout=max(1, (deadline - time.monotonic()) * 1000)).strip()
        try:
            if Decimal(text) == expected_number:
                return
        except InvalidOperation:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(f"expected numeric result {expected}, got {text!r}")
        locator.page.wait_for_timeout(min(50, remaining * 1000))


def perform_action(page: Page, action: Action, timeout=35):
    page.locator(action.click).click()
    if action.expect:
        target = page.locator(action.expect)
        target.wait_for(state="visible")
        timeout_ms = timeout * 1000
        assertion = expect(target)
        try:
            if action.expect_text is not None:
                assertion.to_have_text(action.expect_text, use_inner_text=True, timeout=timeout_ms)
            if action.expect_number is not None:
                assert_number(target, action.expect_number, timeout_ms)
            if isinstance(action.expect_selected, str):
                assertion.to_have_value(action.expect_selected, timeout=timeout_ms)
            elif action.expect_selected is not None:
                assertion.to_be_checked(checked=action.expect_selected, timeout=timeout_ms)
        except AssertionError as error:
            raise ValueError(str(error)) from error
    settle(page)


class BrowserEngine:
    name = "browser"

    def __init__(self, network: Network, page_origins, prefix, executable, scroll_steps):
        self.network = network
        self.page_origins = page_origins
        self.prefix = prefix
        self.executable = executable
        self.scroll_steps = scroll_steps
        self.playwright = None
        self.browser = None
        self.context = None

    def __enter__(self):
        try:
            self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.launch(**browser_options(self.executable))
            self.context = browser_context(self.browser, self.network.user_agent, self.network.limits.timeout)
            self.context.route("**/*", self._route)
            self.context.route_web_socket("**/*", self._websocket)
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        try:
            if self.context:
                self.context.close()
        finally:
            try:
                if self.browser:
                    self.browser.close()
            finally:
                if self.playwright:
                    self.playwright.stop()

    def _websocket(self, socket):
        self.network.gap(socket.url, "websocket_skipped", kind="websocket")
        socket.close(code=1008, reason="Capture supports HTTP exchanges")

    def page_allowed(self, url):
        return page_in_scope(url, self.page_origins, self.prefix)

    def _route(self, route):
        request = route.request
        kind = request.resource_type
        main_document = False
        if request.is_navigation_request():
            try:
                main_document = request.frame.parent_frame is None
            except BrowserError:
                main_document = True
        if main_document:
            if not self.page_allowed(request.url):
                self.network.gap(request.url, "document_out_of_scope", kind="document")
                route.abort("blockedbyclient")
                return
        headers = request.headers
        response = self.network.fetch(request.url, method=request.method, headers=headers, kind=kind)
        if response and response.status in REDIRECT_CODES and "location" in response.headers:
            # Chromium may skip a route handler for a redirected request. Resolve and
            # archive each allowed hop so replay has the whole chain.
            target = response.headers["location"]
            if main_document and not self.page_allowed(target):
                self.network.gap(target, "document_out_of_scope", kind="document")
                response = None
            elif not main_document:
                response = self.network.follow(target, method=request.method, headers=headers, kind=kind)
        if response is None:
            route.abort("blockedbyclient")
            return
        route.fulfill(status=response.status, headers=response.headers, body=self.network.archive.read(response))

    def capture(self, url, actions=(), screenshot_dir=None, page_id=""):
        before = self.network.deferred
        headers = {"accept": ACCEPT_HTML}
        target = self.network.follow(url, headers=headers, kind="document", allowed_url=self.page_allowed)
        if target is None or not 200 <= target.status < 300:
            return None
        content_type = mime_type(target.content_type)
        if content_type in DOCUMENT_MIMES and DOCUMENT_MIMES[content_type] != ".html":
            return Snapshot(target.url, Path(urlsplit(target.url).path).name,
                            self.network.archive.read(target), DOCUMENT_MIMES[content_type], [],
                            status=target.status)
        page = self.context.new_page()
        page.on("dialog", lambda dialog: dialog.dismiss())
        page.on("pageerror", lambda error: self.network.gap(page.url, "javascript_error", str(error), kind="page"))
        original_fragment = urlsplit(url).fragment
        final_navigation = target.url + ("#" + original_fragment if original_fragment else "")
        try:
            page.goto(final_navigation, wait_until="domcontentloaded")
            settle(page, scroll=self.scroll_steps)
            title = page.title()
            if looks_like_gate(title, page.locator("input[type='password']:visible").count()):
                self.network.hold_access(origin(page.url), "login or challenge page")
                self.network.gap(page.url, "access_page", title, kind="document")
                return None
            body = page.content()
            links = self._page_links(page)
            if screenshot_dir:
                self._screenshot(page, screenshot_dir / f"{page_id}.png")
            snapshot = Snapshot(page.url, title, body.encode("utf-8"), ".html", links, status=target.status)
            previous_failed = False
            for number, action in enumerate(actions, 1):
                state_id = f"{page_id}-{number:02}"
                state = {"id": state_id, **asdict(action)}
                if previous_failed:
                    state["status"] = "not_run"
                    state["detail"] = "a preceding step failed"
                else:
                    try:
                        perform_action(page, action, self.network.limits.timeout)
                        state.update({"status": "captured", "url": page.url, "body": page.content()})
                        snapshot.links.extend(self._page_links(page))
                        if screenshot_dir:
                            self._screenshot(page, screenshot_dir / f"{state_id}.png")
                    except (BrowserError, ValueError) as error:
                        state.update({"status": "failed", "detail": str(error)})
                        previous_failed = True
                snapshot.states.append(state)
            return snapshot
        except BrowserError as error:
            self.network.gap(
                final_navigation, "browser_navigation_failed", str(error), kind="document",
                retryable=self.network.deferred != before or bool(self.network.budget_reason),
            )
            return None
        finally:
            page.close()

    def _screenshot(self, page, path):
        try:
            page.screenshot(path=path, animations="disabled", timeout=10000)
        except BrowserError as error:
            self.network.gap(page.url, "screenshot_failed", str(error), kind="page")

    def _page_links(self, page):
        result = []
        for frame in page.frames:
            if origin(frame.url) not in self.page_origins:
                continue
            try:
                values = frame.locator("a[href], area[href]").evaluate_all(
                    "(elements) => elements.map(element => element.href)"
                )
            except BrowserError:
                continue
            for value in values:
                try:
                    result.append(crawl_url(value, page.url))
                except (ValueError, AttributeError):
                    continue
        return result
