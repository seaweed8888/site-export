"""Replay recorded URLs offline and verify archive integrity or browser behavior."""

import base64
import hashlib
import json
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from zipfile import ZipFile

from lxml import etree
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright

from .crawl import read_jsonl, write_json
from .engines import (
    Action, browser_context, browser_options, idle, launch, open_sections, page_html, parse_html, perform_action, settle,
)
from .live_view import LiveView
from .policy import crawl_url

SCREENSHOT_REVIEW = 0.98
# Share of pixels that match within a small tolerance. Chromium decodes the PNGs, so no image library is needed.
PIXEL_MATCH = """async (images) => {
  const [a, b] = await Promise.all(images.map(async data => {
    const image = new Image();
    image.src = 'data:image/png;base64,' + data;
    await image.decode();
    const canvas = new OffscreenCanvas(image.width, image.height);
    const context = canvas.getContext('2d');
    context.drawImage(image, 0, 0);
    return context.getImageData(0, 0, image.width, image.height);
  }));
  if (a.width !== b.width || a.height !== b.height) return 0;
  let same = 0;
  for (let i = 0; i < a.data.length; i += 4) {
    same += [0, 1, 2].every(c => Math.abs(a.data[i + c] - b.data[i + c]) <= 16);
  }
  return same / (a.width * a.height);
}"""


def page_text(body):
    """Return the readable words of an HTML document, for search and comparison."""
    try:
        document = parse_html(body)
    except etree.LxmlError:
        return ""
    for template in document.xpath("//template[@shadowrootmode]"):
        template.drop_tag()
    etree.strip_elements(document, etree.Comment, "script", "style", "noscript", "template", with_tail=False)
    return " ".join(" ".join(document.itertext()).split())


def inspect_archive(root):
    with ZipFile(root / "site.har.zip") as archive:
        entries = json.loads(archive.read("site.har"))["log"]["entries"]
        seen = {}
        size = 0
        for entry in entries:
            content = entry["response"]["content"]
            name = content.get("_file")
            if not name:
                continue
            if name in seen:
                if seen[name] != content["size"]:
                    raise ValueError(f"archive attachment failed integrity check: {name}")
                continue
            if not name.startswith("resources/"):
                raise ValueError(f"unexpected attachment path: {name}")
            with archive.open(name) as attachment:
                digest = hashlib.file_digest(attachment, "sha256").hexdigest()
            if name != "resources/" + digest or archive.getinfo(name).file_size != content["size"]:
                raise ValueError(f"archive attachment failed integrity check: {name}")
            seen[name] = content["size"]
            size += content["size"]
        return {"recorded_responses": len(entries), "unique_resources": len(seen), "unique_bytes": size}


def load_bundle(root):
    report = json.loads((root / "report.json").read_text(encoding="utf-8"))
    pages = read_jsonl(root / "pages.jsonl")
    if not pages:
        raise ValueError("this bundle contains no captured pages")
    return report, pages


def offline_context(browser, root, report, timeout):
    context = browser_context(browser, report["user_agent"], timeout)
    context.route_from_har(root / "site.har.zip", not_found="abort")
    context.route_web_socket("**/*", lambda socket: socket.close(code=1008, reason="Offline replay"))
    context.on("dialog", lambda dialog: dialog.dismiss())
    return context


def play_state(page, state, timeout):
    action = Action(
        state["click"], state.get("expect"), state["name"],
        expect_text=state.get("expect_text"),
        expect_number=state.get("expect_number"),
        expect_selected=state.get("expect_selected"),
    )
    perform_action(page, action, timeout)
    saved_url = state.get("url")
    if saved_url and crawl_url(page.url) != crawl_url(saved_url):
        raise ValueError(f"expected {saved_url}, got {page.url}")


def replay(root, url, executable, timeout, state_id=None, window=False):
    report, pages = load_bundle(root)
    if state_id:
        record = next((page for page in pages if any(
            state.get("id") == state_id and state["status"] == "captured" for state in page["states"]
        )), None)
        if record is None:
            raise ValueError("choose a captured state from pages.jsonl")
    elif url:
        url = crawl_url(url, report["start_url"])
        record = next((page for page in pages if url in {page["url"], page["requested_url"]}), None)
        if record is None:
            raise ValueError("choose a captured page from pages.jsonl")
    else:
        record = next((page for page in pages if page["snapshot"].endswith(".html")), pages[0])
    if not record["snapshot"].endswith(".html"):
        print(f"Open the saved document at {root / record['snapshot']}")
        return
    url = record["url"]
    with sync_playwright() as playwright:
        browser = launch(playwright, **browser_options(executable, headless=not window, offline=True))
        try:
            context = offline_context(browser, root, report, timeout)
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded")
            if state_id:
                settle(page, scroll=report["scroll_steps"])
                for state in record["states"]:
                    play_state(page, state, timeout)
                    if state["id"] == state_id:
                        break
                url = page.url
            print(f"Replaying {url}.", flush=True)
            if window:
                page.wait_for_event("close", timeout=0)
                return
            with LiveView(context, "view the page", "Offline replay. Choose Done to stop.") as view:
                while context.pages:
                    try:
                        idle(context.pages[-1])
                        view.step()
                    except BrowserError:
                        continue  # a page closed itself
        finally:
            if browser.is_connected():
                browser.close()


def compare_screenshot(page, root, record, result):
    if record.get("screenshot"):
        baseline = (root / record["screenshot"]).read_bytes()
        observed = page.screenshot(animations="disabled", timeout=10000)
        result["viewport_screenshot_matches"] = baseline == observed
        result["screenshot_match"] = 1.0
        if baseline != observed:
            blank = page.context.new_page()  # the replayed page's own security policy could block this
            try:
                images = [base64.b64encode(image).decode() for image in (baseline, observed)]
                result["screenshot_match"] = round(blank.evaluate(PIXEL_MATCH, images), 4)
            finally:
                blank.close()


def compare_text(page, root, record, result):
    saved = page_text((root / record["snapshot"]).read_bytes()).split()
    replayed = page_text(page_html(page).encode("utf-8")).split()
    result["text_match"] = round(SequenceMatcher(None, saved, replayed, autojunk=False).ratio(), 4)


def check_page(context, root, record, scroll_steps, timeout=35, known_gaps=frozenset()):
    phase = 0
    request_phases = {}
    failed_requests = defaultdict(dict)
    js_errors = defaultdict(list)
    replayed = Counter(good=0, bad=0)
    page = context.new_page()

    def on_failed(request):
        failed_requests[request_phases.pop(request, phase)].setdefault(request.url, request.failure)
        replayed.update(["bad"] if phase == 0 else [])

    page.on("request", lambda request: request_phases.update({request: phase}))
    page.on("requestfinished", lambda request: request_phases.pop(request, None))
    page.on("requestfailed", on_failed)
    page.on("response", lambda response: replayed.update(
        ["good" if response.status < 400 else "bad"] if phase == 0 else []))
    page.on("pageerror", lambda error: js_errors[phase].append(str(error)))
    result = {"url": record["url"], "states": [], "status": "passed"}
    blocked = None
    try:
        try:
            response = page.goto(record["url"], wait_until="domcontentloaded")
            if not response or not response.ok:
                raise ValueError("offline navigation did not return a successful HTTP response")
            settle(page, scroll=scroll_steps)
            if record.get("sections"):
                open_sections(page)
            compare_screenshot(page, root, record, result)
            compare_text(page, root, record, result)
            result["resources"] = {"replay": dict(replayed)}
            if record.get("resources"):
                result["resources"]["capture"] = record["resources"]
            if result.get("screenshot_match", 1) < SCREENSHOT_REVIEW:
                result["status"] = "review"
        except (BrowserError, OSError, ValueError) as error:
            result.update(status="failed", error=str(error))
            blocked = "offline page did not load"

        for phase, state in enumerate(record.get("states", ()), 1):
            state_result = {"id": state.get("id"), "name": state["name"], "status": "passed"}
            result["states"].append(state_result)
            if blocked or state["status"] != "captured":
                blocked = blocked or "a preceding step was not verified"
                state_result.update(
                    status="not_verified",
                    detail=state.get("detail") or blocked,
                )
                continue
            try:
                play_state(page, state, timeout)
                compare_screenshot(page, root, state, state_result)
                compare_text(page, root, state, state_result)
            except (BrowserError, OSError, ValueError) as error:
                state_result.update(status="failed", detail=str(error))
                result["status"] = "failed"
                blocked = "a preceding step failed"
    finally:
        page.remove_listener("requestfailed", on_failed)
        page.close()

    for phase, evidence in enumerate([result, *result["states"]]):
        if phase in failed_requests:
            evidence["failed_requests"] = failed_requests[phase]
        if phase in js_errors:
            evidence["javascript_errors"] = js_errors[phase]
        # The capture already reported requests it skipped, such as analytics on another origin.
        unexpected = failed_requests[phase].keys() - known_gaps if phase in failed_requests else ()
        if (unexpected or phase in js_errors) and evidence["status"] == "passed":
            evidence["status"] = "review"
    if result["status"] == "passed" and any(state["status"] != "passed" for state in result["states"]):
        result["status"] = "review"
    return result


def verify(root, executable, timeout, archive_only, max_pages):
    result = inspect_archive(root)
    if archive_only:
        print(json.dumps(result, indent=2))
        return 0 if result["recorded_responses"] else 1
    report, pages = load_bundle(root)
    result["pages"] = []
    gaps = root / "gaps.jsonl"
    known_gaps = {gap["url"] for gap in read_jsonl(gaps)} if gaps.is_file() else set()
    html_pages = [page for page in pages if page["snapshot"].endswith(".html")]
    if html_pages:
        with sync_playwright() as playwright:
            browser = launch(playwright, **browser_options(executable, offline=True))
            try:
                context = offline_context(browser, root, report, timeout)
                for page in html_pages[:max_pages]:
                    result["pages"].append(check_page(context, root, page, report["scroll_steps"], timeout,
                                                      known_gaps))
            finally:
                browser.close()
    result["html_pages_not_checked"] = max(0, len(html_pages) - max_pages)
    write_json(root / "verification.json", result)
    needs_review = sum(page["status"] != "passed" for page in result["pages"])
    print(f"Verified {result['recorded_responses']} archived responses and "
          f"replayed {len(result['pages'])} pages. {needs_review} pages need review.")
    return int(needs_review > 0)
