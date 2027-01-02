"""Discover documents and resources with a browser or a static HTML reader."""

import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, deque
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

from lxml import etree, html
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import Page, expect, sync_playwright

from .live_view import LiveView
from .network import SIGN_IN, Network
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
SESSIONS = Path(os.path.expanduser("~/.site-export"))
BROWSER_NETWORK_ARGS = [
    "--proxy-server=http://127.0.0.1:9",
    "--proxy-bypass-list=<-loopback>",
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
    "--disable-quic",
]
# page.content() misses live state: typed values, canvases, shadow roots, and CSS-in-JS rules.
PAGE_HTML = r"""() => {
  const sections = new Map();
  for (const {button, id, content} of window.siteExportSections || []) {
    const region = document.getElementById(id);
    sections.set(region || button.closest('h1, h2, h3, h4, h5, h6, [role=heading]') || button, {region, content});
  }
  const copyState = (live, copy) => {
    const twins = copy.querySelectorAll('*');
    const changes = [];
    live.querySelectorAll('*').forEach((element, index) => {
      const twin = twins[index];
      const name = element.localName;
      const section = sections.get(element);
      if (section) {
        const content = section.content.cloneNode(true);
        changes.push(() => section.region ? twin.replaceWith(content) : twin.after(content));
      }
      if (name === 'input' && /^(checkbox|radio)$/.test(element.type)) {
        twin.toggleAttribute('checked', element.checked);
      } else if (name === 'input' && !/^(password|file|hidden)$/.test(element.type)) {
        twin.setAttribute('value', element.value);
      } else if (name === 'textarea') {
        twin.textContent = element.value;
      } else if (name === 'option') {
        twin.toggleAttribute('selected', element.selected);
      } else if (name === 'style' && element.sheet && !element.textContent.trim()) {
        twin.textContent = [...element.sheet.cssRules].map(rule => rule.cssText).join('\n');
      } else if (name === 'canvas') {
        try {
          const image = document.createElement('img');
          for (const attribute of twin.attributes) image.setAttribute(attribute.name, attribute.value);
          image.src = element.toDataURL();
          changes.push(() => twin.replaceWith(image));
        } catch { /* a cross-origin image taints the canvas */ }
      }
      if (element.shadowRoot) {
        const template = document.createElement('template');
        template.setAttribute('shadowrootmode', 'open');
        template.innerHTML = element.shadowRoot.innerHTML;
        copyState(element.shadowRoot, template.content);
        changes.push(() => twin.prepend(template));
      }
    });
    changes.forEach(change => change());
  };
  const copy = document.documentElement.cloneNode(true);
  copyState(document.documentElement, copy);
  for (const sheet of document.adoptedStyleSheets) {
    const style = document.createElement('style');
    style.textContent = [...sheet.cssRules].map(rule => rule.cssText).join('\n');
    copy.querySelector('head').append(style);
  }
  return (document.doctype ? '<!DOCTYPE html>\n' : '') + copy.outerHTML;
}"""
# Many sites add the text of an accordion section to the page only while it is open, and some keep one
# section open at a time. Open each in turn, keep a copy for PAGE_HTML, then restore the page.
# shortcut: sections nested inside another section stay closed. Recurse here if a site needs them.
OPEN_SECTIONS = r"""async () => {
  const wait = time => new Promise(next => setTimeout(next, time));
  const isOpen = button => button.getAttribute('aria-expanded') === 'true';
  const address = location.href;
  const buttons = [...document.querySelectorAll('button[aria-expanded]:not([aria-haspopup])')].filter(button =>
    !button.closest('nav, header, footer, aside, form, dialog, [role=navigation], [role=search], [role=dialog]')
  ).slice(0, 200);
  const before = buttons.map(isOpen);
  const sections = window.siteExportSections = [];
  for (const [index, button] of buttons.entries()) {
    if (before[index]) continue;
    if (!isOpen(button)) button.click();
    let region = null;
    for (let tries = 0; tries < 20 && !region?.textContent.trim(); tries++) {
      await wait(50);
      region = document.getElementById(button.getAttribute('aria-controls'));
      if (tries > 3 && !region) break;
    }
    if (region && isOpen(button)) sections.push({button, id: region.id, content: region.cloneNode(true)});
  }
  for (const [index, button] of buttons.entries()) {
    if (button.isConnected && isOpen(button) !== before[index]) {
      button.click();
      await wait(50);
    }
  }
  if (location.href !== address) history.replaceState(history.state, '', address);
  return sections.length;
}"""
# Queue each click a person makes, with a selector that finds the same element on replay.
# The recorder polls this queue because CloakBrowser does not deliver Playwright binding calls.
RECORD_CLICKS = r"""window.siteExportClicks = [];
window.addEventListener('click', event => {
  if (!event.isTrusted || !(event.target instanceof Element)) return;
  // A label click also clicks its control. Keep the label, since styled controls are often hidden.
  const echo = event.target === window.siteExportLabelled;
  const control = event.target.closest('label')?.control;
  window.siteExportLabelled = control === event.target ? null : control;
  setTimeout(() => { window.siteExportLabelled = null; });
  if (echo) return;
  const target = event.target.closest('a, button, input, select, option, label, summary, [role], [onclick]') || event.target;
  const unique = selector => document.querySelectorAll(selector).length === 1;
  const path = element => {
    for (const name of ['id', 'data-testid', 'name', 'aria-label']) {
      const value = element.getAttribute(name);
      const selector = value && `${element.localName}[${name}=${JSON.stringify(value)}]`;
      if (selector && unique(selector)) return selector;
    }
    if (!element.parentElement) return element.localName;
    const position = [...element.parentElement.children].indexOf(element) + 1;
    return `${path(element.parentElement)} > ${element.localName}:nth-child(${position})`;
  };
  const text = target.getAttribute('aria-label') || target.innerText || target.labels?.[0]?.innerText
    || target.value || target.localName;
  window.siteExportClicks.push(
    {click: path(target), name: text.trim().replace(/\s+/g, ' ').slice(0, 80) || target.localName});
}, true);"""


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
    resources: dict | None = None
    sections: int = 0


def looks_like_gate(title, password_input):
    return password_input or bool(CHALLENGE_TITLE.match(title.strip()))


def sent_to_sign_in(url, landed):
    """Many sign-in pages ask only for an email at first, so their address has to give them away."""
    return bool(SIGN_IN.search(landed)) and not SIGN_IN.search(url)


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
        password = document.xpath("boolean(//input[@type='password'])") or (
            sent_to_sign_in(url, response.url) and document.xpath("boolean(//input[@type='email' or @type='text'])"))
        if looks_like_gate(title, password):
            self.network.gate(url, response.url, title, password)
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


def find_browser(value):
    """Resolve a Chromium path, or the newest CloakBrowser build already on this machine."""
    value = value or os.environ.get("SITE_EXPORT_BROWSER")
    if value != "cloakbrowser":
        return value
    builds = [path for pattern in ("chrome.exe", "chrome", "Chromium.app/Contents/MacOS/Chromium")
              for path in Path.home().glob(f".cloakbrowser/chromium-*/{pattern}")]
    if not builds:
        raise ValueError("no CloakBrowser build found in ~/.cloakbrowser. Pass the path to its executable.")
    return str(max(builds, key=lambda path: [int(part) for part in re.findall(r"\d+", str(path))]))


def browser_options(executable=None, *, headless=True, offline=False):
    executable = find_browser(executable)
    return {
        "headless": headless,
        "args": BROWSER_NETWORK_ARGS + (["--disable-background-networking"] if offline else []),
        **({"executable_path": executable} if executable else {}),
    }


def launch(playwright, **options):
    """Start Chromium, downloading Playwright's build the first time it is needed."""
    try:
        return playwright.chromium.launch(**options)
    except BrowserError as error:
        if options.get("executable_path") or "Executable doesn't exist" not in str(error):
            raise
    print("Downloading Chromium. This happens once.", flush=True)
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"])
    return playwright.chromium.launch(**options)


def browser_context(browser, user_agent, timeout, *, session=None):
    context = browser.new_context(
        service_workers="block", accept_downloads=False, user_agent=user_agent,
        viewport={"width": 1440, "height": 900}, storage_state=session,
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


def open_sections(page: Page):
    """Copy the text of collapsed sections, so that page_html includes it. Return how many there were."""
    count = page.evaluate(OPEN_SECTIONS)
    if count:
        settle(page)
    return count


def page_html(page: Page):
    try:
        return page.evaluate(PAGE_HTML)
    except BrowserError:
        return page.content()  # a strict Trusted Types policy can refuse the full copy


def idle(page: Page):
    """Wait between checks while a person uses the page."""
    page.wait_for_timeout(100)


def write_private(path: Path, value):
    """Save session cookies so that only this account can read them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.unlink(missing_ok=True)
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump(value, file)
    temporary.replace(path)


def profile_file():
    """One file holds the sign-ins for every site, because sites often share one account page."""
    return SESSIONS / "profile.json"


def load_session(source, sites=None):
    """Read sign-ins from a file, or from memory if the person chose not to save them.

    With `sites`, return only what those sites would receive.
    """
    if isinstance(source, dict):
        state = source
    else:
        state = json.loads(source.read_text(encoding="utf-8")) if source.is_file() else {"cookies": [], "origins": []}
    if sites is None:
        return state
    hosts = {urlsplit(site).hostname for site in sites}
    return {
        "cookies": [cookie for cookie in state["cookies"] if any(
            ("." + host).endswith("." + cookie["domain"].lstrip(".")) for host in hosts)],
        "origins": [item for item in state["origins"] if item["origin"] in {origin(site) for site in sites}],
    }


def save_session(path, before, after):
    """Merge what changed since `before` into the saved sign-ins, so runs side by side keep each other's.

    shortcut: two runs that save within the same few milliseconds can still collide. Add a file lock if that happens.
    """
    def by_key(state):
        return {(item["name"], item["domain"], item["path"], item.get("partitionKey")): item for item in state["cookies"]}

    saved = load_session(path)
    cookies, old, new = by_key(saved), by_key(before), by_key(after)
    for key in old.keys() - new.keys():
        cookies.pop(key, None)
    cookies.update({key: item for key, item in new.items() if old.get(key) != item})
    origins = {item["origin"]: item for item in saved["origins"]}
    earlier = {item["origin"]: item["localStorage"] for item in before["origins"]}
    for item in after["origins"]:
        if item["localStorage"] != earlier.get(item["origin"], []):
            origins[item["origin"]] = item
    write_private(path, {
        "cookies": [item for item in cookies.values() if item["expires"] == -1 or item["expires"] > time.time()],
        "origins": [item for item in origins.values() if item["localStorage"]],
    })


def person_present():
    """Only ask someone at a terminal to sign in. Windows calls the null device a terminal too."""
    return all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout))


def wants_to_save(url):
    try:
        answer = input(f"Save this sign-in for {urlsplit(url).hostname}, so you don't have to sign in next time? [Y/n] ")
    except EOFError:
        answer = ""
    return not answer.strip().lower().startswith("n")


def signed_in(context, url):
    """Ask for the start page with the browser's cookies and see whether the site still wants a sign-in."""
    response = context.request.get(url)
    return response.ok and origin(response.url) == origin(url) and not SIGN_IN.search(response.url)


def login(url, session: Path, executable=None, *, close_when_done=False, window=False, ask=True):
    """Sign in to a site. Return the session file, or the session itself if the person chose not to save it.

    A sign-in saved for another site may be enough, so try that before asking a person.
    """
    saved = load_session(session)
    with sync_playwright() as playwright, ExitStack() as stack:
        window = window and ask
        browser = launch(playwright, headless=not window, executable_path=find_browser(executable),
                         ignore_default_args=["--enable-automation"])
        context = browser.new_context(storage_state=saved, **(
            {"no_viewport": True} if window else {"viewport": {"width": 1280, "height": 800}}))
        before = {"cookies": context.cookies(), "origins": saved["origins"]}
        cookies = []
        storage = {}
        quiet = 0
        previous = None
        landed = asked = challenged = False
        view = None
        started = time.monotonic()
        context.new_page().goto(url, wait_until="commit")
        close_when_done = close_when_done or not signed_in(context, url)

        # Poll instead of calling storage_state(), which opens a helper tab for each origin.
        while browser.is_connected() and context.pages:
            try:
                idle(context.pages[0])
                if view:
                    view.step()
                    if not challenged and CHALLENGE_TITLE.match(context.pages[-1].title()):
                        challenged = True
                        print("The site is checking for bots. If the page stays like this, run the command again "
                              "with --window.", flush=True)
                cookies = context.cookies()
                for page in context.pages:
                    storage[origin(page.url)] = page.evaluate(
                        "() => Object.entries(localStorage).map(([name, value]) => ({name, value}))")
                page = context.pages[0]
                landed = not (origin(page.url) != origin(url) or SIGN_IN.search(page.url)
                              or page.locator("input[type='password']:visible").count())
                quiet = quiet + 1 if previous == (page.url, landed) else 0
                previous = (page.url, landed)
                # Three quiet seconds, so a page that is about to redirect does not count.
                if close_when_done and landed and quiet == 30 and signed_in(context, url):
                    break
                renewing = (close_when_done and before["cookies"] and (landed or quiet < 30)
                            and time.monotonic() - started < 30)
                if asked or (renewing and not window):
                    continue
                if not ask:
                    raise ValueError(f"the saved sign-in does not work for {origin(url)}")
                asked = True
                if window:
                    print("Sign in in the browser window. "
                          + ("It closes by itself when you are in." if close_when_done else f"Close it after {url} loads."),
                          flush=True)
                else:
                    view = stack.enter_context(LiveView(
                        context, "sign in", "Sign in below. " + (
                            "This finishes by itself when you are in." if close_when_done else "Then choose Done."),
                        open_links=True))
            except (BrowserError, IndexError):
                continue  # a page is between documents, or the last one just closed
        browser.close()
    if not landed:
        raise ValueError(f"the sign-in ended before it reached {origin(url)}. Nothing was saved. "
                         "Run login again and wait for the site itself to load.")
    after = {"cookies": cookies, "origins": [
        {"origin": site, "localStorage": items} for site, items in storage.items()]}
    if asked and person_present() and not wants_to_save(url):
        print("Not saved.", flush=True)
        after["origins"] += [item for item in saved["origins"] if item["origin"] not in storage]
        return after
    save_session(session, before, after)
    print(f"Signed in to {urlsplit(url).hostname}. The sign-in is saved in {session}. "
          "Keep this file private: it can open your accounts.", flush=True)
    return session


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

    def __init__(self, network: Network, page_origins, prefix, executable, scroll_steps,
                 *, session=None, recording=False, window=False):
        self.network = network
        self.page_origins = page_origins
        self.prefix = prefix
        self.executable = executable
        self.scroll_steps = scroll_steps
        self.session = Path(session) if isinstance(session, str) else session
        self.recording = recording
        self.window = window  # show a recording in a normal window instead of a live view
        self.view = None
        self.url = ""  # the page being captured
        self.playwright = None
        self.browser = None
        self.context = None

    def __enter__(self):
        try:
            self.playwright = sync_playwright().start()
            self.browser = launch(self.playwright, **browser_options(self.executable, headless=not (self.recording and self.window)))
            saved = load_session(self.session, self.network.allowed_origins) if self.session else None
            self.context = browser_context(self.browser, self.network.user_agent, self.network.limits.timeout,
                                           session=saved)
            if saved:
                self.saved = {"cookies": self.context.cookies(), "origins": saved["origins"]}
                self.network.session = self.context
            self.context.route("**/*", self._route)
            self.context.route_web_socket("**/*", self._websocket)
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        if self.view:
            self.view.close()
        try:
            if self.network.session and not self.network.sign_in_needed and not isinstance(self.session, dict):
                save_session(self.session, self.saved, self.context.storage_state())
        except BrowserError:
            pass  # the browser is already gone, so the previous session file stands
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
                if self.url:
                    self.network.check_sign_in(self.url, request.url)
                # "aborted" keeps a person's recording on the current page.
                route.abort("aborted" if self.recording else "blockedbyclient")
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
            elif main_document:
                # A redirected page load would skip this handler, so the page moves itself to the target.
                address = json.dumps(target).replace("<", "\\u003c")
                route.fulfill(content_type="text/html", body=f"<script>location.replace({address})</script>")
                return
            else:
                response = self.network.follow(target, method=request.method, headers=headers, kind=kind)
        if response is None:
            route.abort("blockedbyclient")
            return
        route.fulfill(status=response.status, headers=response.headers, body=self.network.archive.read(response))

    def capture(self, url, actions=(), screenshot_dir=None, page_id=""):
        before = self.network.deferred
        self.url = url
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
        resources = self._watch(page)
        original_fragment = urlsplit(url).fragment
        final_navigation = target.url + ("#" + original_fragment if original_fragment else "")
        try:
            page.goto(final_navigation, wait_until="domcontentloaded")
            settle(page, scroll=self.scroll_steps)
            title = page.title()
            if self.network.sign_in_needed:
                return None  # a script on the page redirected to the sign-in page
            password = page.locator("input[type='password']:visible").count() or (
                sent_to_sign_in(url, page.url) and page.locator(
                    "input:visible:not([type=search], [type=checkbox], [type=radio], [type=submit], [type=button])").count())
            if looks_like_gate(title, password):
                self.network.gate(url, page.url, title, password)
                return None
            try:
                sections = open_sections(page)
            except BrowserError as error:
                # A control left the page. Load it again and keep the sections closed.
                self.network.gap(final_navigation, "sections_not_opened", str(error).splitlines()[0], kind="page")
                page.goto(final_navigation, wait_until="domcontentloaded")
                settle(page, scroll=self.scroll_steps)
                sections = 0
            snapshot = self._snapshot(page, title, screenshot_dir, page_id, target.status)
            snapshot.resources = dict(resources)
            snapshot.sections = sections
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
                        self._save_state(page, snapshot, state, screenshot_dir)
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

    def record(self, url, screenshot_dir, next_id):
        """Yield pages a person visits, with each click saved as a replayable state."""
        events = deque()
        current = {}

        def watch(page):
            resources = self._watch(page)
            page.on("request", lambda request: events.append(("leave", page, None))
                    if request.is_navigation_request() and request.frame == page.main_frame else None)
            page.on("domcontentloaded", lambda _: events.append(("load", page, resources)))

        self.context.on("page", watch)
        self.context.add_init_script(RECORD_CLICKS)
        self.url = url
        target = self.network.follow(url, headers={"accept": ACCEPT_HTML}, kind="document",
                                     allowed_url=self.page_allowed)
        if self.network.sign_in_needed:
            return
        page = self.context.new_page()
        page.goto(target.url if target and target.url != normalize_url(url) else url, wait_until="domcontentloaded")
        if SIGN_IN.search(page.url):
            self.network.gate(url, page.url, page.title(), password=True)
        if self.network.sign_in_needed:
            return
        self.url = ""
        if self.window:
            print("Work through the pages, then close the browser window to save the recording.", flush=True)
        else:
            self.view = LiveView(self.context, "record", "Work through the pages, then choose Done to save the recording.")
        while events or self.context.pages:
            if not events:
                try:
                    idle(self.context.pages[0])
                    if self.view:
                        self.view.step()
                    for page in self.context.pages:
                        for frame in page.frames:
                            kind = "click" if frame == page.main_frame else "frame click"
                            clicks = frame.evaluate("() => (window.siteExportClicks || []).splice(0)")
                            events.extend((kind, page, click) for click in clicks)
                except (BrowserError, IndexError):
                    pass  # a tab closed or changed document; the loop condition decides what is left
                continue
            kind, page, value = events.popleft()
            try:
                if kind == "load":
                    if page in current:
                        yield current.pop(page)
                    if not self.page_allowed(page.url):
                        continue
                    settle(page)
                    if any(later in {"leave", "load"} and other == page for later, other, _ in events):
                        continue  # this document redirected to another, which gets its own record
                    page_id = next_id()
                    snapshot = self._snapshot(page, page.title(), screenshot_dir, page_id, 200)
                    snapshot.resources = dict(value)
                    current[page] = page_id, snapshot
                elif kind == "frame click":
                    self.network.gap(page.url, "iframe_step_not_replayable", value["name"], kind="record")
                elif kind == "click" and page in current:
                    settle(page)
                    if any(later == "leave" and other == page for later, other, _ in events):
                        continue  # the click opened another document, which gets its own record
                    page_id, snapshot = current[page]
                    state = {"id": f"{page_id}-{len(snapshot.states) + 1:02}",
                             **asdict(Action(expect=None, **value))}
                    self._save_state(page, snapshot, state, screenshot_dir)
                    snapshot.states.append(state)
                    print(f"Recorded step: {state['name']}", flush=True)
            except BrowserError as error:
                if not page.is_closed():
                    self.network.gap(page.url, "recording_step_failed", str(error), kind="record")
        yield from current.values()

    def _watch(self, page):
        resources = Counter(good=0, bad=0)
        page.on("dialog", lambda dialog: dialog.dismiss())
        page.on("pageerror", lambda error: self.network.gap(page.url, "javascript_error", str(error), kind="page"))
        page.on("response", lambda response: resources.update(["good" if response.status < 400 else "bad"]))
        page.on("requestfailed", lambda _: resources.update(["bad"]))
        return resources

    def _snapshot(self, page, title, screenshot_dir, page_id, status):
        body = page_html(page).encode("utf-8")
        links = self._page_links(page)
        if screenshot_dir:
            self._screenshot(page, screenshot_dir / f"{page_id}.png")
        return Snapshot(page.url, title, body, ".html", links, status=status)

    def _save_state(self, page, snapshot, state, screenshot_dir):
        state.update({"status": "captured", "url": page.url, "body": page_html(page)})
        snapshot.links.extend(self._page_links(page))
        if screenshot_dir:
            self._screenshot(page, screenshot_dir / f"{state['id']}.png")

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
                    "(elements) => [...elements, ...(window.siteExportSections || []).flatMap("
                    "section => [...section.content.querySelectorAll('a[href]')])].map(element => element.href)"
                )
            except BrowserError:
                continue
            for value in values:
                try:
                    result.append(crawl_url(value, page.url))
                except (ValueError, AttributeError):
                    continue
        return result
