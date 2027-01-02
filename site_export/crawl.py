"""Schedule pages, run the selected capture engine, and write the agent bundle."""

import gzip
import io
import json
import re
import shutil
import sys
import time
import zlib
from argparse import Namespace
from collections import Counter, deque
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit

from lxml import etree
from playwright.sync_api import Error as BrowserError

from .archive import Archive
from .engines import Action, BrowserEngine, StaticEngine, login, session_file
from .network import TEMPORARY_STATUS, Limits, Network
from .policy import crawl_url, media_url, origin, path_matches
from .progress import CrawlProgress, progress_message, write_progress
from .tutorial_to_context import CONTENT_XPATH, export

SITEMAP_LIMIT = 16
SITEMAP_SIZE = 5 * 1024 * 1024
SIGN_OUT = re.compile(r"/(?:log|sign)[-_]?(?:out|off)/?$", re.I)


def read_sitemaps(network, page_origins, entry_limit):
    pending = deque()
    guessed = set()
    for site in sorted(page_origins):
        robots = network.robots(site)
        if robots.unavailable:
            continue
        if robots.sitemaps:
            pending.extend((site, value) for value in robots.sitemaps)
        else:
            location = site + "/sitemap.xml"
            pending.append((site, location))
            guessed.add(location)
    visited = set()
    candidates = 0
    while pending and len(visited) < SITEMAP_LIMIT and candidates < entry_limit:
        site, raw_url = pending.popleft()
        try:
            url = crawl_url(raw_url, site + "/")
        except ValueError:
            network.gap(raw_url, "invalid_sitemap_url", kind="sitemap")
            continue
        if origin(url) not in page_origins:
            network.gap(url, "sitemap_origin_out_of_scope", kind="sitemap")
            continue
        if url in visited:
            continue
        visited.add(url)
        response = network.follow(
            url, kind="sitemap", quiet_absent=url in guessed,
            allowed_url=lambda value: origin(value) in page_origins,
        )
        if not response or response.status != 200:
            continue
        body = network.archive.read(response)
        try:
            if body.startswith(b"\x1f\x8b"):
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as uncompressed:
                    body = uncompressed.read(SITEMAP_SIZE + 1)
            if len(body) > SITEMAP_SIZE:
                raise ValueError("sitemap exceeds decompressed byte limit")
            parser = etree.XMLParser(no_network=True, resolve_entities=False, load_dtd=False)
            document = etree.fromstring(body, parser=parser)
            tag = etree.QName(document).localname
            if tag not in {"sitemapindex", "urlset"}:
                raise ValueError("expected a sitemap index or URL set")
            locations = document.xpath("./*/*[local-name()='loc']/text()")
        except (etree.LxmlError, ValueError, OSError, EOFError, zlib.error) as error:
            network.gap(url, "invalid_sitemap", str(error), kind="sitemap")
            continue
        if tag == "sitemapindex":
            pending.extend((response.url, location) for location in locations[:entry_limit])
            continue
        for location in locations[:entry_limit - candidates]:
            candidates += 1
            try:
                yield crawl_url(location, response.url)
            except ValueError:
                network.gap(location, "invalid_sitemap_entry", kind="sitemap")
    if pending or candidates == entry_limit:
        network.gap("", "sitemap_discovery_limit", kind="sitemap")


def load_actions(path, base):
    if path is None:
        return {}
    contents = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(contents, dict):
        raise ValueError("scenario must map page URLs or paths to arrays of actions")
    result = {}
    for key, actions in contents.items():
        if not isinstance(actions, list):
            raise ValueError(f"scenario actions for {key} must be an array")
        prepared = []
        for index, action in enumerate(actions, 1):
            if not isinstance(action, dict) or not isinstance(action.get("click"), str) or not action["click"].strip():
                raise ValueError(f"scenario action {index} for {key} needs a 'click' selector")
            outcomes = {"expect_text", "expect_number", "expect_selected"}
            if set(action) - {"click", "expect", "name"} - outcomes:
                raise ValueError(f"scenario action {index} for {key} contains an unknown field")
            for field in ("expect", "name", "expect_text"):
                if field in action and (not isinstance(action[field], str) or not action[field].strip()):
                    raise ValueError(f"scenario action {index} for {key} needs a non-empty {field} string")
            if outcomes.intersection(action) and "expect" not in action:
                raise ValueError(f"scenario action {index} for {key} needs an 'expect' selector for outcome assertions")
            number = action.get("expect_number")
            if "expect_number" in action and (
                type(number) not in (int, float) or not -sys.float_info.max <= number <= sys.float_info.max
            ):
                raise ValueError(f"scenario action {index} for {key} needs a finite expect_number")
            selected = action.get("expect_selected")
            if "expect_selected" in action and not (
                isinstance(selected, bool) or isinstance(selected, str) and selected.strip()
            ):
                raise ValueError(f"scenario action {index} for {key} needs a boolean or non-empty expect_selected string")
            prepared.append(Action(
                click=action["click"], expect=action.get("expect"),
                name=action.get("name", f"Action {index}"), expect_text=action.get("expect_text"),
                expect_number=number, expect_selected=selected,
            ))
        result[crawl_url(key, base)] = prepared
    return result


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_jsonl(path):
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as destination:
        for row in rows:
            destination.write(json.dumps(row, ensure_ascii=False) + "\n")


def save_snapshot(snapshot, requested_url, root, page_id):
    directory = root / "snapshots"
    filename = page_id + snapshot.suffix
    (directory / filename).write_bytes(snapshot.body)
    saved_states = []
    for state in snapshot.states:
        state = dict(state)
        if state["status"] == "captured":
            state_filename = state["id"] + ".html"
            (directory / state_filename).write_text(state.pop("body"), encoding="utf-8")
            state["snapshot"] = "snapshots/" + state_filename
            screenshot = Path("screenshots") / (state["id"] + ".png")
            if (root / screenshot).is_file():
                state["screenshot"] = screenshot.as_posix()
        saved_states.append(state)
    record = {
        "requested_url": requested_url, "url": snapshot.url, "title": snapshot.title,
        "status": snapshot.status, "snapshot": "snapshots/" + filename,
        "links": list(dict.fromkeys(snapshot.links)), "states": saved_states,
    }
    if snapshot.resources:
        record["resources"] = snapshot.resources
    if snapshot.sections:
        record["sections"] = snapshot.sections
    screenshot = Path("screenshots") / (page_id + ".png")
    if (root / screenshot).is_file():
        record["screenshot"] = screenshot.as_posix()
    return record


def capture(args):
    # Check the options first, so that a typo does not leave an empty folder behind.
    seed = crawl_url(args.url)
    if not path_matches(args.path_prefix.rstrip("/") or "/", seed):
        raise ValueError("the starting URL falls outside --path-prefix")
    for value in [*args.page_origin, *args.asset_origin, *(urljoin(seed, page) for page in args.seed)]:
        crawl_url(value)
    if args.session:
        if args.engine == "static":
            raise ValueError("--session needs the browser engine")
        args.session = args.session.expanduser().resolve(strict=True)
    elif args.engine != "static" and not args.signed_out and session_file(seed).is_file():
        args.session = session_file(seed)
        print(f"Using your saved sign-in for {urlsplit(seed).netloc}. Pass --signed-out to capture without it.")
    actions = load_actions(args.scenario, seed)
    root = (args.out or Path("site-export-" + seed.split("/")[2].replace(":", "-"))).resolve()
    if root.exists():
        raise ValueError(f'{root} already exists. Run `site-export resume "{root}"` to continue a capture, '
                         "or choose a new folder with --out.")
    root.mkdir(parents=True, exist_ok=False)
    (root / "snapshots").mkdir()
    with Archive(root / "site.har.zip") as archive:
        options = {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()}
        archive.set("options", options)
        archive.set("actions", {url: [asdict(action) for action in steps] for url, steps in actions.items()})
        return capture_with_sign_in(args, root, archive, actions)


def person_present():
    """Only ask someone at a terminal to sign in. Windows calls the null device a terminal too."""
    return all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout))


def capture_with_sign_in(args, root, archive, actions):
    """Run the capture. If the site needs an account, let the person sign in once and carry on."""
    seed = crawl_url(args.url)
    session = Path(args.session) if getattr(args, "session", None) else session_file(seed)
    for attempt in range(2):
        code = run_capture(args, root, archive, actions)
        if not archive.get("sign_in_needed"):
            return code
        if attempt or not person_present() or args.engine == "static" or getattr(args, "signed_out", False):
            break
        print("This site needs you to sign in.", flush=True)
        try:
            login(seed, session, args.browser_executable, close_when_done=True,
                  window=getattr(args, "window", False))
        except (BrowserError, ValueError) as error:
            print(f"Site Export: {error}", file=sys.stderr)
            break
        args.session = str(session)
        archive.set("options", {**archive.get("options"), "session": args.session})
    option = "" if session == session_file(seed) else f' --session "{session}"'
    reason = ("The site no longer accepts the saved session" if getattr(args, "session", None)
              else "The site needs an account")
    print(f"{reason}. Run `site-export login {seed}{option}`, "
          f"then `site-export resume \"{root}\"{option}`.", file=sys.stderr)
    return code


def resume(args):
    root = args.bundle.resolve()
    if not (root / "capture.sqlite").is_file():
        raise ValueError("this bundle has no resume checkpoint. Start a new capture with this version.")
    with Archive(root / "site.har.zip") as archive:
        options = archive.get("options")
        if not options:
            raise ValueError("the bundle has no saved capture options")
        for key in ("max_pages", "max_requests", "max_size_mb", "time_limit", "session"):
            value = getattr(args, key)
            if value is not None:
                options[key] = str(value.expanduser().resolve(strict=True)) if key == "session" else value
        saved = session_file(crawl_url(options["url"]))
        if archive.get("sign_in_needed") and not options.get("session") and saved.is_file():
            options["session"] = str(saved)
        actions = {url: [Action(**step) for step in steps]
                   for url, steps in archive.get("actions", {}).items()}
        return capture_with_sign_in(Namespace(**options), root, archive, actions)


def export_context(root, source_map, xpath):
    with TemporaryDirectory(prefix=".agent-work-", dir=root) as temporary:
        work = Path(temporary)
        snapshots = work / "snapshots"
        snapshots.mkdir()
        for filename in source_map:
            shutil.copyfile(root / "snapshots" / filename, snapshots / filename)
        staged = work / "agent"
        status = export(snapshots, staged, xpath, source_map)
        destination = root / "agent"
        for item in sorted(staged.rglob("*"), key=lambda path: path.name == "INDEX.md"):
            if item.is_file():
                target = destination / item.relative_to(staged)
                target.parent.mkdir(parents=True, exist_ok=True)
                item.replace(target)
        return status


def run_capture(args, root, archive, actions):
    seed = crawl_url(args.url)
    # Bundles from version 0.3 have no session or offline option.
    session = getattr(args, "session", None)
    offline = getattr(args, "offline", False)
    page_origins = {origin(seed), *(origin(crawl_url(value)) for value in args.page_origin)}
    asset_origins = page_origins | {origin(crawl_url(value)) for value in args.asset_origin}
    prefix = args.path_prefix.rstrip("/") or "/"
    checkpoint = archive.get("crawl", {})
    recording = args.command == "record" and not checkpoint.get("pages")
    pages = checkpoint.get("pages", [])
    attempted = checkpoint.get("attempted", [])
    processed = set(checkpoint.get("processed", ()))
    discovered = set(checkpoint.get("discovered", ()))
    queue = deque(checkpoint.get("queue", ()))
    blocked = []
    sitemap_pending = checkpoint.get("sitemap_pending", not args.no_sitemap)
    denied_origins = set(checkpoint.get("denied_origins", ()))
    history = checkpoint.get("gaps")
    if history is None:
        history = archive.get("gaps", [])
    gap_keys = {(gap["url"], gap["reason"], gap["detail"], gap["kind"]) for gap in history}
    gaps_truncated = checkpoint.get("gaps_truncated", False)
    run_gaps_saved = 0
    progress = CrawlProgress(checkpoint.get("page_seconds", ()), archive.get("last_estimate"))
    limits = Limits(args.max_requests, args.max_size_mb * 1024 * 1024,
                    args.max_resource_mb * 1024 * 1024, args.timeout, args.time_limit, args.delay)
    saved_engine = archive.get("engine")
    fallback = archive.get("browser_fallback")
    if fallback is None and saved_engine == "static" and args.engine == "auto":
        fallback = "Chromium was unavailable during the original capture."
    interrupted = False
    progress_path = root / "progress.json"

    with ExitStack() as stack:
        network = stack.enter_context(Network(archive, asset_origins, limits, args.contact,
                                              home=seed, offline=offline))

        def current_progress(phase, stop_reason=None):
            pending = (set(queue) | set(blocked)) - processed
            pending_origins = {origin(url) for url in pending}
            pending_origins.update(denied_origins)
            if sitemap_pending:
                pending_origins.update(page_origins)
            holds = [
                network.holds[site]["until"] for site in network.paused_origins
                if site in pending_origins or network.holds[site]["until"] is not None
            ]
            return progress.snapshot(phase=phase, saved=len(pages), pending=len(pending),
                                     discovery_pending=sitemap_pending, holds=holds,
                                     now=time.time(), stop_reason=stop_reason)

        def show_progress(phase):
            value = current_progress(phase)
            if value["state"] == "estimated":
                archive.set("last_estimate", value["last_estimate"])
            write_progress(progress_path, value)
            print(progress_message(value), flush=True)

        engine = StaticEngine(network, page_origins, prefix)
        has_work = recording or not checkpoint or bool(queue) or sitemap_pending
        if has_work and args.engine != "static" and saved_engine != "static":
            try:
                engine = stack.enter_context(BrowserEngine(
                    network, page_origins, prefix, args.browser_executable, args.scroll_steps,
                    session=session, recording=recording, window=getattr(args, "window", False),
                ))
            except BrowserError as error:
                fallback = str(error).splitlines()[0]
                if args.engine == "browser" or saved_engine == "browser" or session:
                    raise ValueError(f"Chromium could not start. {fallback}") from error
                archive.set("browser_fallback", fallback)
                print(f"Chromium could not start. Continuing with static capture. {fallback}")
        engine_name = saved_engine if not has_work and saved_engine else engine.name
        archive.set("engine", engine_name)
        screenshots = None
        if engine.name == "browser":
            screenshots = root / "screenshots"
            screenshots.mkdir(exist_ok=True)
        elif engine_name == "static" and actions:
            network.gap(seed, "scenario_requires_browser", kind="scenario")

        def add(url):
            if (url in discovered or origin(url) not in page_origins
                or not path_matches(prefix, url) or media_url(url)):
                return
            if session and SIGN_OUT.search(urlsplit(url).path):
                network.gap(url, "sign_out_link_skipped", kind="crawl")
                return
            if len(discovered) >= max(2000, args.max_pages * 10):
                network.gap("", "page_discovery_limit", kind="crawl")
                return
            discovered.add(url)
            queue.append(url)

        def next_page_id():
            sequence = archive.get("sequence", 0) + 1
            archive.set("sequence", sequence)
            return f"page-{sequence:04}"

        def save_checkpoint():
            nonlocal run_gaps_saved, gaps_truncated
            for gap in network.gaps[run_gaps_saved:]:
                key = (gap["url"], gap["reason"], gap["detail"], gap["kind"])
                if key in gap_keys:
                    continue
                if len(history) >= 5000:
                    gaps_truncated = True
                    break
                history.append(gap)
                gap_keys.add(key)
            run_gaps_saved = len(network.gaps)
            gaps_truncated = gaps_truncated or network.gaps_truncated
            archive.set("crawl", {
                "pages": pages, "attempted": attempted,
                "processed": sorted(processed), "discovered": sorted(discovered),
                "queue": [*queue, *blocked], "sitemap_pending": sitemap_pending,
                "page_seconds": list(progress.samples), "denied_origins": sorted(denied_origins),
                "gaps": history, "gaps_truncated": gaps_truncated,
            })

        def discover_sitemaps():
            before = network.deferred
            network.denied_origins.clear()
            for url in read_sitemaps(network, page_origins, max(2000, args.max_pages * 10)):
                add(url)
            denied_origins.update(network.denied_origins)
            return bool(network.deferred != before or network.budget_reason or network.denied_origins)

        if not checkpoint and not recording:
            add(seed)
            for value in args.seed:
                add(crawl_url(value, seed))
            for url in actions:
                if origin(url) not in page_origins or not path_matches(prefix, url):
                    network.gap(url, "scenario_page_out_of_scope", kind="scenario")
                add(url)
        save_checkpoint()
        show_progress("crawling")
        session_attempts = 0
        tried_sitemap = False
        try:
            if recording:
                for page_id, snapshot in engine.record(seed, screenshots, next_page_id):
                    pages.append(save_snapshot(snapshot, snapshot.url, root, page_id))
                    attempted.append(snapshot.url)
                    processed.add(snapshot.url)
                    save_checkpoint()
                    print(f"Saved {snapshot.url} with {len(snapshot.states)} steps", flush=True)
            if checkpoint and sitemap_pending and not queue:
                sitemap_pending = discover_sitemaps()
                tried_sitemap = True
                save_checkpoint()
                show_progress("crawling")
            while queue and session_attempts < args.max_pages and not network.budget_reason:
                current = queue.popleft()
                if current in processed:
                    continue
                if origin(current) in network.paused_origins:
                    blocked.append(current)
                    continue
                before = network.deferred
                network.denied_origins.clear()
                attempted.append(current)
                session_attempts += 1
                page_id = next_page_id()
                last_response = archive.last_response()
                started = time.monotonic()
                snapshot = engine.capture(current, actions.get(current, ()), screenshots, page_id)
                if (network.deferred != before or network.budget_reason
                    or (snapshot is None and network.denied_origins)):
                    blocked.append(current)
                    denied_origins.update(network.denied_origins)
                elif snapshot:
                    pages.append(save_snapshot(snapshot, current, root, page_id))
                    processed.update((current, snapshot.url))
                    for link in () if offline else snapshot.links:
                        add(link)
                    progress.samples.append(time.monotonic() - started)
                    print(f"Saved {snapshot.url}", flush=True)
                else:
                    processed.add(current)
                if network.sign_in_needed:
                    archive.discard_after(last_response)
                save_checkpoint()
                if sitemap_pending and not tried_sitemap and not network.budget_reason:
                    tried_sitemap = True
                    sitemap_pending = discover_sitemaps()
                    save_checkpoint()
                if queue:
                    show_progress("crawling")
        except KeyboardInterrupt:
            # A page and its discovered links are committed together.
            saved = archive.get("crawl")
            pages = saved["pages"]
            attempted = saved["attempted"]
            processed = set(saved["processed"])
            discovered = set(saved["discovered"])
            sitemap_pending = saved["sitemap_pending"]
            denied_origins = set(saved["denied_origins"])
            history = saved["gaps"]
            gap_keys = {(gap["url"], gap["reason"], gap["detail"], gap["kind"]) for gap in history}
            gaps_truncated = saved["gaps_truncated"]
            run_gaps_saved = 0
            progress = CrawlProgress(saved["page_seconds"], archive.get("last_estimate"))
            queue = deque(saved["queue"])
            blocked.clear()
            interrupted = True
            network.gap("", "capture_interrupted", kind="crawl")
        if recording and network.sign_in_needed:
            archive.discard_after(0)
        queue.extend(blocked)
        blocked.clear()
        archive.set("sign_in_needed", network.sign_in_needed)
        save_checkpoint()
        show_progress("publishing")
    count = archive.response_count()
    archive.publish()
    write_jsonl(root / "pages.jsonl", pages)
    unresolved = len(set(queue) - processed)
    state_failures = sum(state["status"] == "failed" for page in pages for state in page["states"])
    state_skips = sum(state["status"] == "not_run" for page in pages for state in page["states"])
    run_actions = {page["requested_url"] for page in pages if page["states"]}
    missing_actions = sum(len(steps) for url, steps in actions.items() if url not in run_actions)
    text_result = None
    text_error = None
    if pages:
        source_map = {}
        for page in pages:
            source_map[Path(page["snapshot"]).name] = page["url"]
            for state in page["states"]:
                if "snapshot" in state:
                    source_map[Path(state["snapshot"]).name] = state["url"]
        try:
            text_result = export_context(root, source_map, args.content_xpath or CONTENT_XPATH)
        except (OSError, ValueError) as error:
            text_error = str(error)
            print(f"Agent Markdown export failed: {text_error}", file=sys.stderr)

    def gap_active(gap):
        reason = gap["reason"]
        if reason == "capture_interrupted":
            return interrupted
        retryable = gap.get("retryable")
        if retryable is None:
            retryable = gap["http_status"] in TEMPORARY_STATUS or (
                reason in {"origin_paused", "network_error", "robots_unavailable"}
                and network.holds.get(origin(gap["url"]), {}).get("until") is not None
            )
        if not retryable:
            return True
        key = (gap["url"], reason, gap["detail"], gap["kind"])
        return key in network.gap_keys or origin(gap["url"]) in network.paused_origins

    gaps = Counter(gap["reason"] for gap in history if gap_active(gap))
    status = "empty"
    if pages:
        status = "partial" if any((fallback, gaps, gaps_truncated, unresolved, state_failures, missing_actions,
                                    sitemap_pending, text_result, text_error, network.budget_reason,
                                    interrupted)) else "captured"
    stop_reason = network.budget_reason or (
        "interrupted" if interrupted else
        "page limit reached" if unresolved and session_attempts >= args.max_pages else
        "origin paused" if unresolved else
        "sitemap deferred" if sitemap_pending else "frontier exhausted"
    )
    final_progress = current_progress("finished", stop_reason)
    final_progress["capture_status"] = status
    report = {
        "status": status, "start_url": seed, "engine": engine_name, "engine_requested": args.engine,
        "browser_fallback": fallback or None, "signed_in": bool(session),
        "user_agent": network.user_agent, "scroll_steps": args.scroll_steps,
        "pages_captured": len(pages), "pages_attempted": len(attempted), "queued_at_stop": unresolved,
        "request_count": network.requests, "request_count_this_run": network.requests,
        "responses_archived": count,
        "body_bytes": network.bytes, "gap_counts": gaps, "gaps_truncated": gaps_truncated,
        "stop_reason": stop_reason,
        "progress": final_progress,
        "paused_origins": network.paused_origins,
        "retry_at_unix": {site: network.holds[site]["until"] for site in network.paused_origins},
        "sitemap_pending": sitemap_pending,
        "historical_gap_count": len(history),
        "scenario_failures": state_failures, "scenario_actions_on_unreached_pages": missing_actions,
        "scenario_actions_skipped_after_failure": state_skips,
        "agent_context_created": bool(pages) and text_error is None,
        "agent_context_failures": bool(text_result or text_error), "agent_context_error": text_error,
    }
    write_json(root / "report.json", report)
    write_jsonl(root / "gaps.jsonl", history)
    index = (
        f"# Site Export\n\nSource: <{seed}>\n\n"
        f"Captured {len(pages)} pages with the {engine_name} engine. Status: **{status}**.\n\n"
        "- [Capture report](report.json)\n- [Page and interaction manifest](pages.jsonl)\n"
        "- [Crawl progress and ETA](progress.json)\n"
        "- [Skipped requests and capture errors](gaps.jsonl)\n"
    )
    if report["agent_context_created"]:
        index += "- [Agent reading index](agent/INDEX.md)\n"
    index += "\nOpen the playable archive with `site-export replay BUNDLE`.\n"
    if session:
        index += "\nThis capture used a signed-in account. It may hold private content, so check it before sharing.\n"
    (root / "START_HERE.md").write_text(index, encoding="utf-8")
    write_progress(progress_path, final_progress)
    print(progress_message(final_progress), flush=True)
    print(f"{status}: {len(pages)} pages, {count} archived responses. {root}")
    if pages:
        print(f'Open it with `site-export replay "{root}"`.')
    if network.sign_in_url and not network.sign_in_needed and not session:
        print(f"Some pages need an account. To include them, run `site-export login {seed}` and capture again.",
              file=sys.stderr)
    return 0 if pages else 1
