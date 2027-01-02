"""Site Export command-line interface."""

import argparse
import math
import re
import sqlite3
import sys
from pathlib import Path
from zipfile import BadZipFile

from playwright.sync_api import Error as BrowserError

from . import __version__
from .context import build_context
from .crawl import capture, resume
from .engines import login, profile_file
from .html_export import check_links, write_html
from .policy import crawl_url
from .replay import replay, verify
from .wacz import import_wacz, write_wacz


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return number


def nonnegative_float(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("expected a finite, nonnegative number")
    return number


def source_contact(value):
    if not value.isascii() or any(ord(char) < 33 for char in value):
        raise argparse.ArgumentTypeError("use an ASCII contact URL or email without whitespace")
    return value


def path_prefix(value):
    if not value.startswith("/") or "?" in value or "#" in value or "\\" in value:
        raise argparse.ArgumentTypeError("expected a URL path prefix such as /docs")
    return value


def add_scope(command, *, time_limit):
    """Add the options that decide which requests a live capture may make."""
    command.add_argument("url")
    command.add_argument("--out", type=Path, help="new output directory, defaults to site-export-HOST")
    account = command.add_mutually_exclusive_group()
    account.add_argument("--session", type=Path, help="sign-in file to use instead of ~/.site-export/profile.json")
    account.add_argument("--signed-out", action="store_true", help="ignore the saved sign-in and never ask for one")
    command.add_argument("--page-origin", action="append", default=[], help="additional permitted page origin")
    command.add_argument("--asset-origin", action="append", default=[], help="permitted CDN or API origin")
    command.add_argument("--path-prefix", type=path_prefix, default="/", help="limit pages to a subtree")
    command.add_argument("--content-xpath", help="main-content XPath override for the Markdown export")
    command.add_argument("--contact", default="", type=source_contact, help="contact address in User-Agent")
    command.add_argument("--max-requests", type=positive_int, default=2500)
    command.add_argument("--max-size-mb", type=positive_int, default=512)
    command.add_argument("--max-resource-mb", type=positive_int, default=24)
    command.add_argument("--time-limit", type=positive_int, default=time_limit, help="network time budget in seconds")


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="site-export", description="Capture a website for offline replay and agent reference.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    download = commands.add_parser("capture", help="capture a URL and linked pages")
    add_scope(download, time_limit=1200)
    download.add_argument("--engine", choices=("auto", "browser", "static"), default="auto",
                          help="browser, static HTTP, or browser with a reported static fallback")
    download.add_argument("--seed", action="append", default=[], help="additional page URL or path")
    download.add_argument("--no-sitemap", action="store_true", help="discover URLs from links and supplied seeds")
    download.add_argument("--scenario", type=Path, help="JSON file of ordered interaction selectors")
    download.add_argument("--delay", type=nonnegative_float, default=0.25,
                          help="minimum seconds between requests to one origin")
    download.add_argument("--max-pages", type=positive_int, default=50)
    download.add_argument("--scroll-steps", type=nonnegative_int, default=10, help="lazy-loading scroll steps per page")

    sign_in = commands.add_parser("login", help="sign in by hand and save the session for capture")
    sign_in.add_argument("url")
    sign_in.add_argument("--session", type=Path, help="file for the saved session, kept private. "
                         "Defaults to ~/.site-export/profile.json, shared by every site")

    recorder = commands.add_parser("record", help="browse by hand and save each page and click")
    add_scope(recorder, time_limit=4 * 3600)
    recorder.set_defaults(engine="browser", seed=[], scenario=None, no_sitemap=True, delay=0,
                          max_pages=50, scroll_steps=0)

    importer = commands.add_parser("import", help="turn a WACZ web archive into a bundle")
    importer.add_argument("wacz", type=Path)
    importer.add_argument("--out", type=Path, required=True, help="new output directory")
    importer.add_argument("--engine", choices=("auto", "browser", "static"), default="auto")
    importer.add_argument("--content-xpath", help="main-content XPath override for the Markdown export")
    importer.add_argument("--max-size-mb", type=positive_int, default=512)
    importer.add_argument("--max-resource-mb", type=positive_int, default=24)
    importer.add_argument("--time-limit", type=positive_int, default=1200, help="rendering time budget in seconds")
    importer.add_argument("--scroll-steps", type=nonnegative_int, default=10)

    package = commands.add_parser("wacz", help="save a bundle as WACZ for ReplayWeb.page or Browsertrix")
    package.add_argument("bundle", type=Path)
    package.add_argument("--out", type=Path, required=True, help="new .wacz file")

    mirror = commands.add_parser("html", help="save a bundle as plain HTML files that open without a server")
    mirror.add_argument("bundle", type=Path)
    mirror.add_argument("--out", type=Path, required=True, help="new output directory")
    mirror.add_argument("--single-file", action="store_true", help="embed each page's resources in its HTML file")
    mirror.add_argument("--state", help="export one page or interaction state ID from pages.jsonl")

    links = commands.add_parser("check-links", help="find broken or leftover links in an HTML export")
    links.add_argument("folder", type=Path)
    links.add_argument("--site", action="append", default=[],
                       help="original site URL, if the pages have no canonical link")

    continuation = commands.add_parser("resume", help="continue a checkpointed capture")
    continuation.add_argument("bundle", type=Path)
    continuation.add_argument("--max-pages", type=positive_int, help="page attempts for this run")
    continuation.add_argument("--max-requests", type=positive_int, help="HTTP requests for this run")
    continuation.add_argument("--max-size-mb", type=positive_int, help="total archived response-body budget")
    continuation.add_argument("--time-limit", type=positive_int, help="network time budget for this run")
    continuation.add_argument("--session", type=Path, help="signed-in session file from the login command")

    viewer = commands.add_parser("replay", help="open a captured page in an offline Chromium session")
    viewer.add_argument("bundle", type=Path)
    target = viewer.add_mutually_exclusive_group()
    target.add_argument("--url", help="a captured page URL or relative path")
    target.add_argument("--state", help="a captured interaction state ID from pages.jsonl")

    context = commands.add_parser("context", help="select source-linked sections for an agent")
    context.add_argument("bundle", type=Path)
    context.add_argument("--question", required=True)
    context.add_argument("--token-budget", type=positive_int, required=True)
    context.add_argument("--out", type=Path, help="write Markdown to a new file instead of stdout")

    check = commands.add_parser("verify", help="check integrity and replay captured HTML pages")
    check.add_argument("bundle", type=Path)
    check.add_argument("--archive-only", action="store_true", help="check archive bytes without Chromium")
    check.add_argument("--max-pages", type=positive_int, default=50)

    for command in (download, recorder, importer, sign_in, viewer, check):
        command.add_argument("--browser-executable",
                             help="Chromium path, or 'cloakbrowser'. Defaults to SITE_EXPORT_BROWSER")
    for command in (download, recorder, importer, viewer, check):
        command.add_argument("--timeout", type=positive_int, default=35, help="request or action timeout in seconds")
    for command in (download, recorder, sign_in, viewer):
        command.add_argument("--window", action="store_true",
                             help="when a person is needed, open a browser window instead of printing a link")
    return parser.parse_args(argv)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and re.match(r"https?://", argv[0], re.I):
        argv.insert(0, "capture")
    args = parse_args(argv)
    try:
        if args.command in {"capture", "record"}:
            return capture(args)
        if args.command == "resume":
            return resume(args)
        if args.command == "login":
            url = crawl_url(args.url)
            login(url, (args.session or profile_file()).expanduser().resolve(), args.browser_executable,
                  window=args.window)
            return 0
        if args.command == "import":
            return import_wacz(args)
        if args.command == "wacz":
            return write_wacz(args.bundle.resolve(), args.out)
        if args.command == "html":
            return write_html(args.bundle.resolve(), args.out.resolve(), args.single_file, args.state)
        if args.command == "check-links":
            return check_links(args.folder.resolve(strict=True), args.site)
        if args.command == "replay":
            replay(args.bundle.resolve(), args.url, args.browser_executable, args.timeout, args.state, args.window)
            return 0
        if args.command == "context":
            output = args.out.resolve() if args.out else None
            markdown = build_context(args.bundle.resolve(), args.question, args.token_budget,
                                     link_base=output.parent if output else None)
            if output:
                with output.open("x", encoding="utf-8", newline="\n") as destination:
                    destination.write(markdown)
            elif hasattr(sys.stdout, "buffer"):
                sys.stdout.buffer.write(markdown.encode("utf-8"))
            else:
                sys.stdout.write(markdown)
            return 0
        return verify(args.bundle.resolve(), args.browser_executable, args.timeout, args.archive_only, args.max_pages)
    except (BrowserError, BadZipFile, ImportError, KeyError, OSError, ValueError, sqlite3.Error) as error:
        print(f"Site Export: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
