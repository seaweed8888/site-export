"""Site Export command-line interface."""

import argparse
import math
import sqlite3
import sys
from pathlib import Path
from zipfile import BadZipFile

from playwright.sync_api import Error as BrowserError

from . import __version__
from .context import build_context
from .crawl import capture, resume
from .replay import replay, verify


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


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="site-export", description="Capture a website for offline replay and agent reference.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    download = commands.add_parser("capture", help="capture a URL and linked pages")
    download.add_argument("url")
    download.add_argument("--out", type=Path, help="new output directory, defaults to site-export-HOST")
    download.add_argument("--engine", choices=("auto", "browser", "static"), default="auto",
                          help="browser, static HTTP, or browser with a reported static fallback")
    download.add_argument("--seed", action="append", default=[], help="additional page URL or path")
    download.add_argument("--page-origin", action="append", default=[], help="additional permitted page origin")
    download.add_argument("--asset-origin", action="append", default=[], help="permitted CDN or API origin")
    download.add_argument("--path-prefix", type=path_prefix, default="/", help="limit page traversal to a subtree")
    download.add_argument("--no-sitemap", action="store_true", help="discover URLs from links and supplied seeds")
    download.add_argument("--scenario", type=Path, help="JSON file of ordered interaction selectors")
    download.add_argument("--content-xpath", help="main-content XPath override for the Markdown export")
    download.add_argument("--contact", default="", type=source_contact, help="contact address in User-Agent")
    download.add_argument("--delay", type=nonnegative_float, default=0.25,
                          help="minimum seconds between requests to one origin")
    download.add_argument("--max-pages", type=positive_int, default=50)
    download.add_argument("--max-requests", type=positive_int, default=2500)
    download.add_argument("--max-size-mb", type=positive_int, default=512)
    download.add_argument("--max-resource-mb", type=positive_int, default=24)
    download.add_argument("--time-limit", type=positive_int, default=1200, help="network time budget in seconds")
    download.add_argument("--scroll-steps", type=nonnegative_int, default=10, help="lazy-loading scroll steps per page")

    continuation = commands.add_parser("resume", help="continue a checkpointed capture")
    continuation.add_argument("bundle", type=Path)
    continuation.add_argument("--max-pages", type=positive_int, help="page attempts for this run")
    continuation.add_argument("--max-requests", type=positive_int, help="HTTP requests for this run")
    continuation.add_argument("--max-size-mb", type=positive_int, help="total archived response-body budget")
    continuation.add_argument("--time-limit", type=positive_int, help="network time budget for this run")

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

    for command in (download, viewer, check):
        command.add_argument("--browser-executable", help="path to an installed Chromium executable")
        command.add_argument("--timeout", type=positive_int, default=35, help="request or action timeout in seconds")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.command in {"capture", "resume"}:
            return capture(args) if args.command == "capture" else resume(args)
        if args.command == "replay":
            replay(args.bundle.resolve(), args.url, args.browser_executable, args.timeout, args.state)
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
