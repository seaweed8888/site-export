"""Local tests for crawl scope, asset fidelity, and offline archive packaging."""

import asyncio
import gzip
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from zipfile import ZipFile

from site_export.crawl import load_actions
from site_export.policy import Robots, crawl_url
from site_export.network import retry_deadline
from site_export.progress import CrawlProgress

PROJECT = Path(__file__).resolve().parents[1]
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415408d763f8ffff3f030008fc02fe7229815d0000000049454e44ae426082"
)
OVERVIEW = """<!doctype html><html><head><title>Tutorial overview</title>
<link rel="stylesheet" href="/assets/site.css">
<script src="/assets/interactive.js" defer></script></head><body>
<nav><a href="/lessons/intro#section">Intro</a><a href="/private/secrets">Private</a>
<a href="/private/public">Public exception</a></nav><main><h1>Tutorial overview</h1>
<img src="/assets/logo.png" alt="Course logo"><img src="/not-an-image" alt="">
<video src="/assets/skip.mp4"></video><button id="example">Open example</button>
<output id="answer" hidden></output>
<h2>Prerequisites</h2><p>Install Python 3.11.</p>
<h2>Greeting example</h2><pre><code>print("hello")</code></pre>
</main></body></html>"""
BROWSER_PAGE = OVERVIEW.replace(
    '<img src="/not-an-image" alt="">\n<video src="/assets/skip.mp4"></video>', ''
).replace(
    '<output id="answer" hidden></output>',
    """<output id="answer" hidden></output>
<output id="quantity">0</output><button id="calculate" onclick="document.getElementById('quantity').value = '42'">Calculate</button>
<label>Mode <select id="mode"><option>Basic</option><option value="advanced">Advanced</option></select></label>
<button id="advance" onclick="document.getElementById('mode').value = 'advanced'">Advance</button>""",
)
INTERACTIVE_JS = """document.querySelector('#example').addEventListener('click', async () => {
  const response = await fetch('/api/example');
  const data = await response.json();
  const output = document.querySelector('#answer');
  output.hidden = false;
  output.textContent = data.result;
});"""


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_payload(self, code, mime, payload, **headers):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = urlsplit(self.path).path
        self.server.hits.append(path)
        if path == "/interrupted" and self.server.hits.count(path) == 1:
            self.server.waiting.set()
            self.server.unblock.wait(15)
        base = f"http://127.0.0.1:{self.server.server_port}"
        routes = {
            "/": (302, "text/plain", "", {"Location": "/guide/"}),
            "/robots.txt": (
                200, "text/plain",
                f"User-agent: *\nDisallow: /private*\nAllow: /private/public$\nSitemap: {base}/sitemap.xml\n",
                {},
            ),
            "/sitemap.xml": (
                200, "application/xml",
                f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                f'<sitemap><loc>{base}/nested.xml.gz</loc></sitemap></sitemapindex>', {},
            ),
            "/nested.xml.gz": (
                200, "application/gzip",
                gzip.compress(f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                              f'<url><loc>{base}/appendix</loc></url></urlset>'.encode()), {},
            ),
            "/guide/": (200, "text/html; charset=utf-8", OVERVIEW, {"Set_Cookie": "private-session=test"}),
            "/interactive/": (200, "text/html; charset=utf-8", BROWSER_PAGE, {}),
            "/cross-origin": (302, "text/plain", "", {"Location": getattr(self.server, "redirect_target", "/forbidden")}),
            "/lessons/intro": (200, "text/html", "<main><h1>Introduction</h1><p>Lesson one.</p></main>", {}),
            "/appendix": (200, "text/html", "<main><h1>Appendix</h1><p>Found through sitemap.</p></main>", {}),
            "/private/public": (200, "text/html", "<main><h1>Public exception</h1></main>", {}),
            "/private/secrets": (200, "text/html", "<main><h1>Excluded by robots</h1></main>", {}),
            "/assets/site.css": (200, "text/css", '@import "theme.css"; main {background-image:url("/assets/background.png")}', {}),
            "/assets/theme.css": (200, "text/css", 'main { color: black; }', {}),
            "/assets/interactive.js": (200, "application/javascript", INTERACTIVE_JS, {}),
            "/assets/logo.png": (200, "image/png", PNG, {}),
            "/assets/background.png": (200, "image/png", PNG, {}),
            "/assets/skip.mp4": (200, "video/mp4", b"unsupported fixture media", {}),
            "/not-an-image": (200, "audio/mpeg", b"unsupported fixture media", {}),
            "/api/example": (200, "application/json", '{"result":"Offline demonstration"}', {}),
            "/limited": (429, "text/plain", "wait", {"Retry_After": "120"}),
            "/forbidden": (403, "text/plain", "access denied", {}),
            "/interrupted": (200, "text/html", "<main><h1>Interrupted lesson</h1></main>", {}),
        }
        if path == "/limited-then-ready":
            if self.server.hits.count(path) == 1:
                routes[path] = (429, "text/plain", "wait", {"Retry_After": "0"})
            else:
                routes[path] = (200, "text/html", "<main><h1>Now available</h1></main>", {})
        if path == "/broken-then-ready":
            routes[path] = (200, "text/html", "<main><h1>Recovered</h1></main>", {})
            if self.server.hits.count(path) == 1:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", "10000")
                self.end_headers()
                self.wfile.write(b"partial")
                return
        status, mime, payload, headers = routes.get(path, (404, "text/plain", "missing", {}))
        self.send_payload(status, mime, payload, **headers)


class CaptureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        self.server.hits = []
        self.server.waiting = threading.Event()
        self.server.unblock = threading.Event()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def cli_env(self):
        env = os.environ.copy()
        env.update({"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
        for key in ("ALL_PROXY", "all_proxy"):
            env.pop(key, None)
        return env

    def cli(self, *arguments):
        return subprocess.run(
            [sys.executable, "-m", "site_export", *map(str, arguments)],
            cwd=PROJECT, capture_output=True, text=True, timeout=100, env=self.cli_env(),
        )

    def test_static_capture_and_archive(self):
        bundle = self.root / "capture"
        result = self.cli("capture", self.base, "--out", bundle, "--engine", "static", "--delay", 0)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        pages = [json.loads(line) for line in (bundle / "pages.jsonl").read_text().splitlines()]
        self.assertEqual({urlsplit(page["url"]).path for page in pages},
                         {"/guide/", "/lessons/intro", "/private/public", "/appendix"})
        self.assertNotIn("/private/secrets", self.server.hits)
        self.assertNotIn("/assets/skip.mp4", self.server.hits)
        with ZipFile(bundle / "site.har.zip") as archive:
            entries = json.loads(archive.read("site.har"))["log"]["entries"]
            by_path = {urlsplit(row["request"]["url"]).path: row["response"] for row in entries}
            self.assertEqual(by_path["/"]["status"], 302)
            self.assertNotIn("/not-an-image", by_path)
            self.assertNotIn("set-cookie", {header["name"] for header in by_path["/guide/"]["headers"]})
            self.assertIn("/assets/theme.css", by_path)
            self.assertIn("/assets/interactive.js", by_path)
            logo = by_path["/assets/logo.png"]["content"]["_file"]
            self.assertEqual(archive.read(logo), PNG)
            self.assertEqual(logo, by_path["/assets/background.png"]["content"]["_file"])
        index = (bundle / "agent" / "INDEX.md").read_text()
        self.assertIn("Tutorial overview", index)
        self.assertIn(self.base + "/appendix", index)
        report = json.loads((bundle / "report.json").read_text())
        self.assertEqual(report["status"], "partial")
        self.assertIn("robots_disallowed", report["gap_counts"])
        progress = json.loads((bundle / "progress.json").read_text())
        self.assertEqual(progress, report["progress"])
        self.assertEqual(progress["state"], "queue_drained")
        self.assertEqual(progress["remaining_seconds"], 0)
        self.assertGreater(progress["last_estimate"]["queued_pages"], 0)
        self.assertIn("ETA ~", result.stdout)
        self.assertIn("Writing the replay archive and agent bundle", result.stdout)
        offline = self.cli("verify", bundle, "--archive-only")
        self.assertEqual(offline.returncode, 0, (offline.stdout, offline.stderr))
        self.assertGreater(json.loads(offline.stdout)["unique_resources"], 5)

        markdown = self.root / "context.md"
        context = self.cli("context", bundle, "--question", "Greeting example", "--token-budget", 2000,
                           "--out", markdown)
        self.assertEqual(context.returncode, 0, (context.stdout, context.stderr))
        selected = markdown.read_text(encoding="utf-8")
        self.assertIn('print("hello")', selected)
        self.assertIn("Python 3.11", selected)
        self.assertIn(self.base + "/guide/", selected)
        self.assertLessEqual(len(selected.encode("utf-8")), 2000)
        hits = list(self.server.hits)
        self.assertEqual(self.cli("resume", bundle).returncode, 0)
        self.assertEqual(self.server.hits, hits)
        resumed = json.loads((bundle / "report.json").read_text())
        self.assertEqual(resumed["status"], "partial")
        self.assertIn("robots_disallowed", resumed["gap_counts"])

    def test_archive_survives_missing_pandoc(self):
        bundle = self.root / "no-pandoc"
        with patch.dict(os.environ, {"PATH": str(self.root), "PYPANDOC_PANDOC": str(self.root / "none")}):
            result = self.cli("capture", self.base + "/lessons/intro", "--out", bundle,
                              "--engine", "static", "--no-sitemap", "--delay", 0)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        report = json.loads((bundle / "report.json").read_text())
        self.assertFalse(report["agent_context_created"])
        self.assertTrue(report["agent_context_failures"])
        self.assertEqual(self.cli("verify", bundle, "--archive-only").returncode, 0)
        resumed = self.cli("resume", bundle)
        self.assertEqual(resumed.returncode, 0, (resumed.stdout, resumed.stderr))
        self.assertTrue((bundle / "agent" / "INDEX.md").is_file())
        self.assertEqual(self.server.hits.count("/lessons/intro"), 1)

    def test_truncated_http_response_can_resume(self):
        bundle = self.root / "truncated"
        result = self.cli("capture", self.base + "/broken-then-ready", "--out", bundle,
                          "--engine", "static", "--no-sitemap", "--delay", 0)
        self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
        report = json.loads((bundle / "report.json").read_text())
        self.assertEqual(report["queued_at_stop"], 1)
        self.assertEqual(report["progress"]["state"], "waiting_for_retry")
        self.assertEqual(self.cli("resume", bundle).returncode, 1)
        self.assertEqual(self.server.hits.count("/broken-then-ready"), 1)

    def test_cross_origin_access_hold_keeps_requested_page(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as target:
            target.hits = []
            thread = threading.Thread(target=target.serve_forever, daemon=True)
            thread.start()
            try:
                target_origin = f"http://127.0.0.1:{target.server_port}"
                self.server.redirect_target = target_origin + "/forbidden"
                bundle = self.root / "redirect-hold"
                result = self.cli("capture", self.base + "/cross-origin", "--page-origin", target_origin,
                                  "--out", bundle, "--engine", "static", "--no-sitemap", "--delay", 0)
                self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
                report = json.loads((bundle / "report.json").read_text())
                self.assertEqual(report["queued_at_stop"], 1)
                self.assertEqual(report["progress"]["state"], "access_blocked")
                self.assertEqual(self.cli("resume", bundle).returncode, 1)
                self.assertEqual(target.hits, ["/robots.txt", "/forbidden"])
            finally:
                target.shutdown()

    def test_respects_rate_limit_without_retry(self):
        bundle = self.root / "rate"
        result = self.cli("capture", self.base + "/limited", "--seed", "/guide/", "--out", bundle,
                          "--engine", "static", "--delay", 0)
        self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
        self.assertEqual(self.server.hits, ["/robots.txt", "/limited"])
        report = json.loads((bundle / "report.json").read_text())
        self.assertEqual(report["paused_origins"][self.base], "HTTP 429 (Retry-After: 120)")
        self.assertEqual(report["progress"]["state"], "waiting_for_retry")
        self.assertIsNotNone(report["progress"]["retry_at"])
        self.assertIsNone(report["progress"]["estimated_finish_at"])
        resumed = self.cli("resume", bundle)
        self.assertEqual(resumed.returncode, 1, (resumed.stdout, resumed.stderr))
        self.assertEqual(self.server.hits, ["/robots.txt", "/limited"])
        self.assertGreater(json.loads((bundle / "report.json").read_text())["retry_at_unix"][self.base], 0)

    def test_resume_reuses_saved_work_and_retries_expired_cooldown(self):
        bundle = self.root / "resume"
        original = self.cli("capture", self.base + "/guide/", "--seed", "/limited-then-ready",
                            "--out", bundle, "--engine", "static", "--no-sitemap", "--delay", 0)
        self.assertEqual(original.returncode, 0, (original.stdout, original.stderr))
        self.assertEqual(self.server.hits.count("/limited-then-ready"), 1)
        resumed = self.cli("resume", bundle)
        self.assertEqual(resumed.returncode, 0, (resumed.stdout, resumed.stderr))
        self.assertEqual(self.server.hits.count("/limited-then-ready"), 2)
        self.assertEqual(self.server.hits.count("/guide/"), 1)
        self.assertEqual(self.server.hits.count("/assets/logo.png"), 1)
        index = (bundle / "agent" / "INDEX.md").read_text()
        self.assertIn("Tutorial overview", index)
        self.assertIn("Now available", index)
        self.assertEqual(self.cli("verify", bundle, "--archive-only").returncode, 0)

    def test_resume_preserves_queue_at_page_budget(self):
        bundle = self.root / "budget"
        original = self.cli("capture", self.base + "/guide/", "--out", bundle, "--engine", "static",
                            "--no-sitemap", "--delay", 0, "--max-pages", 1)
        self.assertEqual(original.returncode, 0, (original.stdout, original.stderr))
        self.assertNotIn("/lessons/intro", self.server.hits)
        resumed = self.cli("resume", bundle, "--max-pages", 10)
        self.assertEqual(resumed.returncode, 0, (resumed.stdout, resumed.stderr))
        self.assertEqual(self.server.hits.count("/guide/"), 1)
        self.assertEqual(self.server.hits.count("/lessons/intro"), 1)
        self.assertNotIn("/private/secrets", self.server.hits)
        progress = json.loads((bundle / "progress.json").read_text())
        self.assertEqual(progress["sample_count"], progress["pages_saved"])

    def test_access_block_does_not_retry_on_resume(self):
        bundle = self.root / "forbidden"
        original = self.cli("capture", self.base + "/forbidden", "--out", bundle, "--engine", "static", "--delay", 0)
        self.assertEqual(original.returncode, 1, (original.stdout, original.stderr))
        resumed = self.cli("resume", bundle)
        self.assertEqual(resumed.returncode, 1, (resumed.stdout, resumed.stderr))
        self.assertEqual(self.server.hits, ["/robots.txt", "/forbidden"])
        progress = json.loads((bundle / "progress.json").read_text())
        self.assertEqual(progress["state"], "access_blocked")
        self.assertIsNone(progress["retry_at"])

    def test_completed_page_survives_process_kill(self):
        bundle = self.root / "killed"
        command = [sys.executable, "-m", "site_export", "capture", self.base + "/guide/",
                   "--seed", "/interrupted", "--out", str(bundle), "--engine", "static",
                   "--no-sitemap", "--delay", "0"]
        with subprocess.Popen(command, cwd=PROJECT, env=self.cli_env(),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            try:
                self.assertTrue(self.server.waiting.wait(15))
            finally:
                process.kill()
                process.wait(timeout=5)
                self.server.unblock.set()
        resumed = self.cli("resume", bundle)
        self.assertEqual(resumed.returncode, 0, (resumed.stdout, resumed.stderr))
        self.assertEqual(self.server.hits.count("/guide/"), 1)
        self.assertEqual(self.server.hits.count("/interrupted"), 2)
        index = (bundle / "agent" / "INDEX.md").read_text()
        self.assertIn("Tutorial overview", index)
        self.assertIn("Interrupted lesson", index)

    def test_reports_static_fallback_when_browser_missing(self):
        bundle = self.root / "fallback"
        result = self.cli("capture", self.base + "/guide/", "--out", bundle, "--no-sitemap",
                          "--max-pages", 1, "--delay", 0, "--browser-executable", self.root / "no-browser")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        report = json.loads((bundle / "report.json").read_text())
        self.assertEqual(report["engine"], "static")
        self.assertEqual(report["engine_requested"], "auto")
        self.assertTrue(report["browser_fallback"])
        self.assertEqual(report["queued_at_stop"], 3)
        self.assertEqual(self.cli("resume", bundle).returncode, 0)
        resumed = json.loads((bundle / "report.json").read_text())
        self.assertEqual(resumed["engine_requested"], "auto")
        self.assertEqual(resumed["browser_fallback"], report["browser_fallback"])

    def test_browser_interaction_replays_without_origin(self):
        from playwright.async_api import async_playwright

        executable = os.environ.get("SITE_EXPORT_TEST_BROWSER")
        if not executable and not os.environ.get("SITE_EXPORT_REQUIRE_BROWSER"):
            async def detected():
                async with async_playwright() as playwright:
                    actual = Path(playwright.chromium.executable_path)
                cache = actual.parents[2]
                installed = list(cache.glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell*"))
                return actual.is_file() or bool(installed)
            if not asyncio.run(detected()):
                self.skipTest("Playwright Chromium is not installed")
        scenario = self.root / "scenario.json"
        scenario.write_text(json.dumps({"/interactive/": [
            {"click": "#example", "expect": "#answer", "expect_text": "Offline demonstration"},
            {"click": "#calculate", "expect": "#quantity", "expect_number": 42},
            {"click": "#advance", "expect": "#mode", "expect_selected": "advanced"},
        ]}), encoding="utf-8")
        browser_flags = ["--browser-executable", executable] if executable else []
        bundle = self.root / "browser"
        capture = self.cli("capture", self.base + "/interactive/", "--out", bundle, "--engine", "browser",
                           "--scenario", scenario, "--no-sitemap", "--path-prefix", "/interactive",
                           "--timeout", 4, "--delay", 0, *browser_flags)
        self.assertEqual(capture.returncode, 0, (capture.stdout, capture.stderr))
        self.assertIn("/api/example", self.server.hits)
        self.assertIn("/assets/logo.png", self.server.hits)
        self.server.shutdown()
        self.server.server_close()
        replay = self.cli("verify", bundle, "--timeout", 4, *browser_flags)
        self.assertEqual(replay.returncode, 0, (replay.stdout, replay.stderr))
        verified = json.loads((bundle / "verification.json").read_text())
        self.assertEqual([state["status"] for state in verified["pages"][0]["states"]], ["passed"] * 3)

        archive_path = bundle / "site.har.zip"
        temporary = bundle / "without-api.zip"
        with ZipFile(archive_path) as source, ZipFile(temporary, "w") as target:
            content = json.loads(source.read("site.har"))
            content["log"]["entries"] = [entry for entry in content["log"]["entries"]
                                         if not entry["request"]["url"].endswith("/api/example")]
            for name in source.namelist():
                target.writestr(name, json.dumps(content) if name == "site.har" else source.read(name))
        temporary.replace(archive_path)
        missing = self.cli("verify", bundle, "--timeout", 2, *browser_flags)
        self.assertEqual(missing.returncode, 1, (missing.stdout, missing.stderr))
        verified = json.loads((bundle / "verification.json").read_text())
        states = verified["pages"][0]["states"]
        self.assertEqual([state["status"] for state in states], ["failed", "not_verified", "not_verified"])
        self.assertIn(self.base + "/api/example", states[0]["failed_requests"])


class RulesTest(unittest.TestCase):
    def test_scenario_outcome_schema(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "scenario.json"
            base = "https://example.org/"
            path.write_text('{"/": [{"click":"#button", "expect":"#result"}]}', encoding="utf-8")
            self.assertEqual(load_actions(path, base)[base][0].expect, "#result")
            for fields in ({"expect_text": "hello"}, {"expect_number": True, "expect": "#result"},
                           {"expect_number": float("inf"), "expect": "#result"},
                           {"expect_selected": 42, "expect": "#result"}):
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    path.write_text(json.dumps({"/": [{"click": "#button", **fields}]}), encoding="utf-8")
                    load_actions(path, base)

    def test_eta_uses_queue_length_and_recent_capture_times(self):
        tracker = CrawlProgress([4, 6])
        kwargs = {"phase": "crawling", "saved": 2, "discovery_pending": True, "holds": [], "now": 100}
        first = tracker.snapshot(pending=4, **kwargs)
        self.assertEqual(first["remaining_seconds"], 20)
        self.assertEqual(first["estimated_finish_at"], "1970-01-01T00:02:00+00:00")
        expanded = tracker.snapshot(pending=7, **kwargs)
        self.assertEqual(expanded["remaining_seconds"], 35)
        self.assertTrue(expanded["sitemap_pending"])
        self.assertEqual(expanded["last_estimate"]["queued_pages"], 7)

    def test_eta_requires_measurements_and_clears_when_stopped(self):
        tracker = CrawlProgress([4])
        value = tracker.snapshot(phase="crawling", saved=1, pending=9, discovery_pending=False,
                                 holds=[], now=100)
        self.assertEqual(value["state"], "measuring")
        self.assertIsNone(value["remaining_seconds"])
        tracker.samples.append(6)
        value = tracker.snapshot(phase="finished", saved=2, pending=8, discovery_pending=False,
                                 holds=[], now=106, stop_reason="page limit reached")
        self.assertEqual(value["state"], "awaiting_resume")
        self.assertIsNone(value["estimated_finish_at"])

    def test_retry_after_parses_http_date_and_delay(self):
        self.assertEqual(retry_deadline("120", 100, 1), 220)
        self.assertEqual(retry_deadline("Thu, 01 Jan 1970 00:02:00 GMT", 100, 1), 120)
        self.assertEqual(retry_deadline("invalid", 100, 2), 220)

    def test_robot_rules_precedence_and_crawl_delay(self):
        rules = Robots.parse(b"""
User-agent: *
Disallow: /
User-agent: SiteExport
Disallow: /private*
Allow: /private/demo$
Disallow: /account/%7eabc
Sitemap: https://example.org/sitemap.xml
User-agent: SiteExport
Disallow: /*?session=
Crawl-delay: 2
""")
        self.assertTrue(rules.allows("https://example.org/private/demo"))
        self.assertFalse(rules.allows("https://example.org/private/demo/more"))
        self.assertFalse(rules.allows("https://example.org/account/~abc"))
        self.assertFalse(rules.allows("https://example.org/demo?session=123"))
        self.assertTrue(rules.allows("https://example.org/guide"))
        self.assertEqual(rules.delay, 2)

    def test_legacy_robots_group_still_applies(self):
        rules = Robots.parse(b"User-agent: SiteCapsule\nDisallow: /private\n")
        self.assertFalse(rules.allows("https://example.org/private"))

    def test_only_hash_routes_are_distinct_pages(self):
        self.assertEqual(crawl_url("https://EXAMPLE.org:443/#section"), "https://example.org/")
        self.assertEqual(crawl_url("https://example.org/#/lesson"), "https://example.org/#/lesson")
        with self.assertRaises(ValueError):
            crawl_url("https://fake@example.org/")


if __name__ == "__main__":
    unittest.main()
