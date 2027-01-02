"""Tests for signed-in capture, recording, WACZ exchange, HTML export, and lesson text."""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen
from zipfile import ZipFile

from playwright.sync_api import BrowserType, sync_playwright
from playwright.sync_api import Error as BrowserError

from site_export import cli, crawl, engines, replay, terminal_sign_in
from site_export.engines import page_html
from site_export.tutorial_to_context import CONTENT_XPATH, export
from tests.test_capture import PNG, Fixture

EXECUTABLE = os.environ.get("SITE_EXPORT_TEST_BROWSER")
LESSON = """<!doctype html><html><head><title>Lesson</title><style id="rules"></style>
<link rel="stylesheet" href="/assets/site.css"></head><body><main><h1>Lesson</h1>
<img src="/assets/logo.png" srcset="/assets/logo.png 1x, /assets/background.png 2x" alt="Logo">
<label><input type="checkbox" id="agree"> Agree</label><input id="name"><canvas id="drawing" width="4" height="4"></canvas>
<div id="host"></div><button id="reveal">Reveal answer</button><p id="answer" hidden>Forty two</p>
<a id="next" href="/next">Next lesson</a><a href="/logout">Log out</a><a href="/partner">Partner</a></main><script>
document.querySelector('#rules').sheet.insertRule('h1 { color: rgb(1, 2, 3); }');
document.querySelector('#host').attachShadow({mode: 'open'}).innerHTML = '<p>Shadow note</p>';
document.querySelector('#drawing').getContext('2d').fillRect(0, 0, 4, 4);
document.querySelector('#reveal').onclick = () => { document.querySelector('#answer').hidden = false; };
</script></body></html>"""


# One section is open at a time, and a closed section has no text in the page.
SECTIONS = """<!doctype html><title>Steps</title><main><h1>Steps</h1>
<h3><button aria-expanded="false" aria-controls="one">Step one</button></h3><div id="one" hidden></div>
<h3><button aria-expanded="false" aria-controls="two">Step two</button></h3>
<button>Copy</button></main><nav><button aria-expanded="false" aria-controls="menu">Menu</button></nav><script>
const text = {one: 'First answer', two: 'Second <a href="/next">answer</a>', menu: 'Menu text'};
const buttons = [...document.querySelectorAll('[aria-expanded]')];
buttons.forEach(button => button.onclick = () => buttons.forEach(other => {
  const id = other.getAttribute('aria-controls'), open = other === button && other.ariaExpanded !== 'true';
  other.ariaExpanded = open;
  let region = document.getElementById(id);
  if (id !== 'one') region?.remove();
  if (id !== 'one' && open) { region = document.createElement('div'); region.id = id; other.parentElement.after(region); }
  if (region) { region.hidden = !open; region.innerHTML = open ? text[id] : ''; }
}));</script>"""


CODE_FORM = """<!doctype html><title>Log in</title><form><h1>Log in</h1><label>Email <input type="email" required></label>
<button>Continue</button></form><div hidden><p>Enter the code we sent</p>""" + '<input maxlength="1">' * 6 + """</div><script>
const form = document.querySelector('form'), boxes = [...document.querySelectorAll('[maxlength]')];
form.onsubmit = () => { form.hidden = true; document.querySelector('div').hidden = false; return false; };
boxes.forEach((box, index) => box.oninput = () => {
  boxes[index + 1]?.focus();
  if (boxes.map(item => item.value).join('') !== '123456') return;
  document.cookie = 'token=code-secret; path=/';
  location = '/';
});</script>"""


def sign_in_by_hand(page):
    """Do what a person does on the sign-in pages below. Return False on any other page."""
    page.wait_for_timeout(20)
    if not page.locator("button:text('Sign in')").count():
        return False
    if page.locator("input[type=password]").count():
        page.fill("input[type=password]", "Sesame 1")
    page.click("button")
    return True


def have_browser():
    if EXECUTABLE or os.environ.get("SITE_EXPORT_REQUIRE_BROWSER"):
        return True
    with sync_playwright() as playwright:
        return Path(playwright.chromium.executable_path).is_file()


class Members(Fixture):
    """A site that sends every signed-out request to a sign-in page on another origin."""

    def do_GET(self):
        path = urlsplit(self.path).path
        if self.server.form and path != "/refresh.js":
            return self.form_site(path)
        cookies = SimpleCookie(self.headers.get("Cookie", ""))
        token = cookies["token"].value if "token" in cookies else ""
        self.server.hits.append((path, token))
        if path == "/signin":
            return self.send_payload(302, "text/html", "", Location="/", Set_Cookie="token=first-secret; Path=/; HttpOnly")
        if token not in self.server.tokens:
            return self.send_payload(302, "text/html", "", Location=self.server.sign_in)
        if path == "/partner":
            return self.send_payload(302, "text/html", "", Location=self.server.sign_in.replace("/access", "/login"))
        if path == "/refresh.js":
            return self.send_payload(200, "application/javascript", "1", Set_Cookie="token=renewed-secret; Path=/; HttpOnly")
        pages = {"/": LESSON.replace("</head>", '<script src="/refresh.js"></script></head>'),
                 "/next": "<main><h1>Next lesson</h1><p>Members only text.</p></main>",
                 "/robots.txt": "<main>Not found</main>", "/logout": "signed out"}
        if path != "/robots.txt" and self.server.blocking and "/next" in [hit for hit, _ in self.server.hits]:
            return self.send_payload(403, "text/html", "blocked")
        if path in pages:
            return self.send_payload(200, "text/html", pages[path])
        if path == "/assets/site.css":
            return self.send_payload(200, "text/css", "main { background: url(logo.png); }")
        if path.endswith(".png"):
            return self.send_payload(200, "image/png", PNG)
        return self.send_payload(403, "text/plain", "no access")


    def form_site(self, path):
        """The same lessons behind a sign-in form on the same origin, reached in the way `form` names."""
        cookies = self.headers.get("Cookie", "")
        shared = self.server.form == "shared"
        token = f"token{self.server.server_port}" if shared else "token"  # cookies ignore ports
        signed_in = token + "=" in cookies
        self.server.hits.append((path, "signed in" if signed_in else ""))
        form = """<title>Welcome</title><form onsubmit="if (password.value === 'Sesame 1') {
            document.cookie = 'token=form-secret; path=/'; location = '/'; } return false">
            <input name="password" type="password" style="position: absolute; left: 0; top: 0; width: 200px; height: 60px">
            <button style="margin-top: 100px">Sign in</button></form>"""
        home = f"http://127.0.0.1:{self.server.server_port}/signin"
        elsewhere = f"http://localhost:{self.server.account_port}/access?back={home}"
        if path == "/access":
            home = parse_qs(urlsplit(self.path).query)["back"][0]
            if shared and "account=" in cookies:
                return self.send_payload(302, "text/html", "", Location=home)
            action = f"document.cookie = 'account=me; path=/'; location = '{home}'"
            return self.send_payload(200, "text/html", f'<button onclick="{action}">Sign in</button>')
        if path == "/signin":
            return self.send_payload(302, "text/html", "", Location="/", Set_Cookie=f"{token}=form-secret; Path=/; HttpOnly")
        if self.server.form in {"elsewhere", "shared"} and not signed_in:
            return self.send_payload(302, "text/html", "", Location=elsewhere)
        if path == "/robots.txt":
            return self.send_payload(404, "text/plain", "")
        if path == "/login":
            return self.send_payload(200, "text/html", CODE_FORM if self.server.form == "code" else form)
        if path == "/moved":
            return self.send_payload(302, "text/html", "", Location="/next")
        if self.server.form == "sections" and path == "/":
            return self.send_payload(200, "text/html", SECTIONS)
        if signed_in or self.server.form in {"public", "sections"}:
            link = "/login" if path == "/" else "/"
            return self.send_payload(200, "text/html", f'<h1>Lesson {path}</h1><a href="{link}">x</a><a href="/moved">y</a>')
        if self.server.form == "script elsewhere":
            return self.send_payload(200, "text/html", f"<script>location = '{elsewhere}'</script>")
        if self.server.form == "script":
            return self.send_payload(200, "text/html", "<script>location = '/login'</script>")
        if self.server.form == "in place":
            return self.send_payload(200, "text/html", form)
        return self.send_payload(302, "text/html", "", Location="/login" if path == "/my" else "/my")


@unittest.skipUnless(have_browser(), "Chromium is not installed")
class BrowserToolsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.server = self.start_site()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.session = self.root / "session.json"
        self.sign_in("first-secret")
        saved = patch.object(engines, "SESSIONS", self.root / "sessions")
        saved.start()
        self.addCleanup(saved.stop)

    def start_site(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Members)
        server.hits = []
        server.blocking = False
        server.form = ""
        server.account_port = server.server_port
        server.tokens = {"first-secret", "renewed-secret"}
        server.sign_in = "http://localhost:9/access?redirect=playbook"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def sign_in(self, token):
        self.session.write_text(json.dumps({"cookies": [{
            "name": "token", "value": token, "domain": "127.0.0.1", "path": "/", "expires": -1,
            "httpOnly": True, "secure": False, "sameSite": "Lax"}], "origins": []}), encoding="utf-8")

    def run_cli(self, *arguments):
        flags = ["--browser-executable", EXECUTABLE] if EXECUTABLE and arguments[0] in {
            "capture", "record", "import", "verify"} else []
        output = io.StringIO()
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1"}), redirect_stdout(output), redirect_stderr(output):
            code = cli.main([*map(str, arguments), *flags])
        return code, output.getvalue()

    def capture(self, name="bundle"):
        bundle = self.root / name
        code, output = self.run_cli("capture", self.base, "--out", bundle, "--engine", "browser",
                                    "--session", self.session, "--delay", 0, "--timeout", 5)
        self.assertEqual(code, 0, output)
        return bundle

    def pages(self, bundle):
        return [json.loads(line) for line in (bundle / "pages.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_signed_out_site_explains_login(self):
        code, output = self.run_cli("capture", self.base, "--out", self.root / "out", "--engine", "static", "--delay", 0)
        self.assertEqual(code, 1)
        self.assertIn("site-export login", output)
        self.assertEqual({token for _, token in self.server.hits}, {""})

    def login(self, person):
        flags = ["--browser-executable", EXECUTABLE] if EXECUTABLE else []
        with patch.object(engines, "idle", person), self.headless_only():
            return self.run_cli("login", self.base, "--session", self.session, *flags)

    def headless_only(self):
        launch = BrowserType.launch

        def checked(browser, **options):
            self.assertTrue(options["headless"], "opened a window")
            return launch(browser, **options)

        return patch.object(BrowserType, "launch", checked)

    def one_command(self, name, person, *arguments, command=(), answer=lambda prompt, secret=False: "", present=True):
        """Run the command a new user types, with `person` in the live view and `answer` at the terminal."""
        flags = ["--browser-executable", EXECUTABLE] if EXECUTABLE else []
        with (patch.object(engines, "idle", person), patch.object(crawl, "person_present", lambda: present),
              patch.object(engines, "person_present", lambda: present), patch.object(engines, "ask_line", answer),
              patch.object(terminal_sign_in, "ask_line", answer), self.headless_only()):
            return self.run_cli(*command, self.base, "--out", self.root / name, "--timeout", 5,
                                *(() if command else ("--delay", 0, *flags)), *arguments)

    def test_one_command_signs_in_and_remembers_the_site(self):
        for form in ("redirect", "script", "in place", "elsewhere", "script elsewhere"):
            with self.subTest(form=form):
                self.server.form = form
                engines.profile_file().unlink(missing_ok=True)
                code, output = self.one_command(form, sign_in_by_hand)
                self.assertEqual(code, 0, output)
                self.assertIn("This site needs an account", output)
                pages = self.pages(self.root / form)
                self.assertEqual({urlsplit(page["url"]).path for page in pages}, {"/", "/next"})
                for page in pages:
                    self.assertIn("<h1>Lesson", (self.root / form / page["snapshot"]).read_text(encoding="utf-8"))
                self.assertEqual(self.run_cli("verify", self.root / form)[0], 0)
        code, output = self.one_command("again", lambda page: self.fail("asked to sign in twice"))
        self.assertEqual(code, 0, output)
        self.assertIn("Using your saved sign-in", output)
        code, output = self.one_command("signed-out", lambda page: self.fail("asked to sign in"), "--signed-out")
        self.assertEqual(code, 1, output)

    def test_one_sign_in_covers_sites_that_share_an_account(self):
        self.server.form = "shared"
        code, output = self.one_command("first", sign_in_by_hand)
        self.assertEqual(code, 0, output)
        for name, present in (("second", True), ("script", False)):
            other = self.start_site()
            other.form = "shared"
            other.account_port = self.server.server_port
            self.base = f"http://127.0.0.1:{other.server_port}"
            code, output = self.one_command(name, lambda page: page.wait_for_timeout(20), present=present,
                                            answer=lambda prompt, secret=False: self.fail("asked to sign in again"))
            self.assertEqual(code, 0, output)
            self.assertEqual(len(self.pages(self.root / name)), 2)
        names = {cookie["name"] for cookie in json.loads(engines.profile_file().read_text())["cookies"]}
        self.assertEqual(len([name for name in names if name.startswith("token")]), 3, "a later site replaced an earlier one")

    def test_sign_in_from_the_terminal(self):
        self.server.form = "code"
        prompts = []
        answers = iter(["t", "", "", "me@example.org", "123456"])

        def answer(prompt, secret=False):
            prompts.append(prompt)
            return next(answers)

        code, output = self.one_command("terminal", lambda page: page.wait_for_timeout(20), answer=answer)
        self.assertEqual(code, 0, output)
        self.assertEqual(prompts[1:], ["Email: ", prompts[2], "Email: ", "Code: "])
        self.assertIn("--- 127.0.0.1 ---", output)
        self.assertIn("1. Continue", output)
        self.assertIn("/next", [urlsplit(page["url"]).path for page in self.pages(self.root / "terminal")])

    def test_terminal_sign_in_can_switch_to_the_link(self):
        self.server.form = "redirect"
        prompts = []
        answers = iter(["t", "", "link"])

        def answer(prompt, secret=False):
            prompts.append((prompt, secret))
            return next(answers)

        code, output = self.one_command(
            "switch", lambda page: sign_in_by_hand(page) if len(prompts) == 3 else page.wait_for_timeout(20), answer=answer)
        self.assertEqual(code, 0, output)
        self.assertEqual(prompts[1], ("password: ", True))
        self.assertIn("Open this link in your browser to sign in", output)

    def test_runs_side_by_side_keep_each_others_sign_ins(self):
        def cookie(name, value, expires=-1):
            return {"name": name, "value": value, "domain": "example.org", "path": "/", "expires": expires}

        def state(*cookies, **storage):
            return {"cookies": list(cookies), "origins": [
                {"origin": site, "localStorage": [{"name": "k", "value": value}]} for site, value in storage.items()]}

        path = self.root / "profile.json"
        start = state(cookie("a", "1"), cookie("b", "1"), cookie("gone", "1"), cookie("old", "1", 5), one="x")
        engines.save_session(path, state(), start)
        engines.save_session(path, start, state(cookie("a", "2"), cookie("b", "1"), cookie("gone", "1"), two="y", one="x"))
        engines.save_session(path, start, state(cookie("a", "1"), cookie("b", "2"), one="x"))
        saved = engines.load_session(path)
        self.assertEqual({item["name"]: item["value"] for item in saved["cookies"]}, {"a": "2", "b": "2"})
        self.assertEqual({item["origin"] for item in saved["origins"]}, {"one", "two"})
        self.assertEqual(engines.load_session(path, ["https://other.org"]), {"cookies": [], "origins": []})
        self.assertEqual(len(engines.load_session(path, ["https://docs.example.org"])["cookies"]), 2)

    def test_recording_asks_for_the_sign_in_first(self):
        arrived = []

        def person(page):
            if not sign_in_by_hand(page) and page.evaluate("Array.isArray(window.siteExportClicks)"):
                if urlsplit(page.url).path == "/next":
                    if page in arrived:
                        page.close()
                    arrived.append(page)
                elif page.locator("a[href='/moved']").count():
                    page.click("a[href='/moved']")

        for form in ("redirect", "elsewhere"):
            with self.subTest(form=form):
                self.server.form = form
                engines.profile_file().unlink(missing_ok=True)
                code, output = self.one_command("record " + form, person, command=["record"])
                self.assertEqual(code, 0, output)
                pages = self.pages(self.root / ("record " + form))
                self.assertEqual([urlsplit(page["url"]).path for page in pages], ["/", "/next"],
                                 "a link that redirects is saved once, at its final address")

    def test_live_view_passes_clicks_and_typing_to_the_site(self):
        self.server.form = "redirect"
        self.session.unlink()
        command = [sys.executable, "-m", "site_export", "login", self.base, "--session", str(self.session)]
        command += ["--browser-executable", EXECUTABLE] if EXECUTABLE else []
        with (subprocess.Popen(command, cwd=Path(__file__).parents[1], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True) as process, sync_playwright() as playwright):
            self.addCleanup(process.kill)
            stop = threading.Timer(60, process.kill)  # a failure below must not leave both sides waiting
            stop.start()
            self.addCleanup(stop.cancel)
            link = next(line.strip() for line in process.stdout if line.strip().startswith("http://127.0.0.1"))
            with self.assertRaises(HTTPError):
                urlopen(link[:-1], timeout=5)
            browser = playwright.chromium.launch(executable_path=engines.find_browser(EXECUTABLE))
            page = browser.new_page()
            page.goto(link)
            page.locator("#view[data-ready]").wait_for()
            page.locator("#view").click(position={"x": 100, "y": 30})
            page.keyboard.type("Sesame 1")
            page.keyboard.press("Enter")
            page.get_by_text("Finished. You can close this tab").wait_for(timeout=20000)
            self.assertNotIn("Sesame", process.stdout.read())
            self.assertEqual(process.wait(timeout=20), 0)
            browser.close()
        self.assertEqual(json.loads(self.session.read_text())["cookies"][0]["value"], "form-secret")
        self.assertNotIn("Sesame", self.session.read_text())

    def test_replay_runs_headless(self):
        bundle = self.capture()
        flags = ["--browser-executable", EXECUTABLE] if EXECUTABLE else []
        with patch.object(replay, "idle", lambda page: page.close()), self.headless_only():
            code, output = self.run_cli("replay", bundle, *flags)
        self.assertEqual(code, 0, output)
        self.assertIn("Open this link in your browser to view the page", output)

    def test_scripts_are_never_asked_to_sign_in(self):
        probe = "from site_export.engines import person_present; print(person_present())"
        result = subprocess.run([sys.executable, "-c", probe], stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), "False", result.stderr)

    def test_abandoned_sign_in_keeps_the_capture_resumable(self):
        self.server.form = "redirect"
        code, output = self.one_command("closed", lambda page: page.close())
        self.assertEqual(code, 1)
        self.assertIn("site-export resume", output)
        engines.profile_file().parent.mkdir()
        self.session.replace(engines.profile_file())
        code, output = self.run_cli("resume", self.root / "closed")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.pages(self.root / "closed")), 2)

    def test_public_site_with_a_login_page_is_captured(self):
        self.server.form = "public"
        code, output = self.one_command("public", lambda page: self.fail("asked to sign in"))
        self.assertEqual(code, 0, output)
        self.assertEqual({urlsplit(page["url"]).path for page in self.pages(self.root / "public")}, {"/", "/next"})
        code, output = self.one_command("typo", None, "--path-prefix", "/elsewhere")
        self.assertEqual((code, (self.root / "typo").exists()), (2, False), output)
        code, output = self.one_command("public", None)
        self.assertEqual(code, 2)
        self.assertIn("already exists", output)

    def test_collapsed_sections_are_saved(self):
        self.server.form = "sections"
        code, output = self.one_command("sections", None)
        self.assertEqual(code, 0, output)
        bundle = self.root / "sections"
        page = self.pages(bundle)[0]
        self.assertEqual(page["sections"], 2)
        self.assertEqual({urlsplit(item["url"]).path for item in self.pages(bundle)}, {"/", "/next"})
        text = next((bundle / "agent").rglob("page-0001*.md")).read_text(encoding="utf-8")
        self.assertRegex(text, r"(?s)### Step one\s+First answer\s+### Step two\s+Second \[answer\]")
        self.assertNotIn("Menu text", text)
        self.assertNotIn("Copy", text)
        self.assertEqual(self.run_cli("verify", bundle)[0], 0)
        result = json.loads((bundle / "verification.json").read_text(encoding="utf-8"))["pages"][0]
        self.assertEqual((result["status"], result["text_match"], result["screenshot_match"]), ("passed", 1.0, 1.0))

    def test_missing_chromium_is_downloaded_once(self):
        started = Mock(side_effect=[BrowserError("Executable doesn't exist at chrome"), "browser"])
        playwright = Mock(chromium=Mock(launch=started))
        with patch.object(engines.subprocess, "run") as install, redirect_stdout(io.StringIO()):
            self.assertEqual(engines.launch(playwright, headless=True), "browser")
        self.assertEqual(install.call_args.args[0][1:], ["-m", "playwright", "install", "chromium"])
        started.side_effect = BrowserError("Executable doesn't exist at chrome")
        with patch.object(engines.subprocess, "run") as install, self.assertRaises(BrowserError):
            engines.launch(playwright, executable_path="chosen-by-user")
        install.assert_not_called()

    def test_unfinished_login_saves_nothing(self):
        other = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        other.hits = []
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        self.server.sign_in = f"http://127.0.0.1:{other.server_port}/lessons/intro"
        self.session.unlink()
        visits = iter([lambda page: page.wait_for_timeout(300), lambda page: page.close()])
        code, output = self.login(lambda page: next(visits)(page))
        self.assertEqual(code, 2)
        self.assertIn("Nothing was saved", output)
        self.assertFalse(self.session.exists())

    def test_login_saves_a_session_that_capture_can_use(self):
        self.server.sign_in = self.base + "/signin"

        def person(page):
            page.wait_for_timeout(100)
            if page.locator("#reveal").count():
                if page.evaluate("localStorage.length"):
                    page.close()
                else:
                    page.evaluate("localStorage.setItem('theme', 'dark')")

        self.session.unlink()
        code, output = self.login(person)
        self.assertEqual(code, 0, output)
        self.assertNotIn("first-secret", output)
        self.assertEqual(json.loads(self.session.read_text())["cookies"][0]["name"], "token")
        self.server.sign_in = "http://localhost:9/access"
        self.assertEqual(len(self.pages(self.capture())), 2)

    def test_signed_in_capture_keeps_the_session_out_of_the_bundle(self):
        bundle = self.capture()
        self.assertEqual({urlsplit(page["url"]).path for page in self.pages(bundle)}, {"/", "/next"})
        paths = [path for path, _ in self.server.hits]
        self.assertNotIn("/logout", paths)
        self.assertIn("/partner", paths)
        report = json.loads((bundle / "report.json").read_text())
        self.assertTrue(report["signed_in"])
        self.assertEqual(report["queued_at_stop"], 0, "an off-site sign-in link is not an expired session")
        self.assertIn("renewed-secret", self.session.read_text())
        with ZipFile(bundle / "site.har.zip") as archive:
            contents = b"".join(archive.read(name) for name in archive.namelist())
        for path in bundle.rglob("*"):
            contents += path.read_bytes() if path.is_file() else b""
        self.assertNotIn(b"first-secret", contents)
        self.assertNotIn(b"renewed-secret", contents)

    def test_expired_session_resumes_after_a_new_login(self):
        self.server.tokens = {"second-secret"}
        bundle = self.root / "expired"
        code, output = self.run_cli("capture", self.base, "--out", bundle, "--engine", "browser",
                                    "--session", self.session, "--delay", 0, "--timeout", 5)
        self.assertEqual(code, 1)
        self.assertIn("no longer accepts the saved session", output)
        self.assertEqual(json.loads((bundle / "report.json").read_text())["queued_at_stop"], 1)
        self.server.tokens.add("renewed-secret")
        self.sign_in("second-secret")
        code, output = self.run_cli("resume", bundle)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.pages(bundle)), 2)

    def test_site_that_starts_refusing_is_left_alone(self):
        self.server.blocking = True
        bundle = self.capture()
        report = json.loads((bundle / "report.json").read_text())
        self.assertEqual((report["pages_captured"], report["queued_at_stop"]), (1, 2))
        self.assertNotIn("/partner", [path for path, _ in self.server.hits])

    def test_recorded_clicks_replay(self):
        steps = iter(["#reveal", "label", "#next", None])

        def person(page):
            page.wait_for_timeout(50)
            if page.url.endswith("/next") or page.locator("#reveal").count():
                step = next(steps)
                page.click(step) if step else page.close()
                if not page.is_closed():
                    page.wait_for_timeout(400)

        bundle = self.root / "recording"
        options = engines.browser_options
        with (patch.object(engines, "idle", person),
              patch.object(engines, "browser_options", lambda executable, **_: options(executable))):
            code, output = self.run_cli("record", self.base, "--out", bundle, "--session", self.session, "--timeout", 5)
        self.assertEqual(code, 0, output)
        first, second = self.pages(bundle)
        self.assertEqual([state["name"] for state in first["states"]], ["Reveal answer", "Agree"])
        self.assertEqual(urlsplit(second["url"]).path, "/next")
        self.assertIn(" checked", (bundle / first["states"][1]["snapshot"]).read_text(encoding="utf-8"))
        self.server.tokens = set()
        code, output = self.run_cli("verify", bundle, "--timeout", 5)
        verified = json.loads((bundle / "verification.json").read_text())["pages"]
        self.assertEqual([state["status"] for state in verified[0]["states"]], ["passed", "passed"], output)
        self.assertEqual(verified[0]["states"][0]["text_match"], 1)
        self.assertEqual(verified[0]["resources"]["replay"]["bad"], 0)

    def test_snapshot_keeps_live_page_state(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**engines.browser_options(EXECUTABLE))
            page = browser.new_page()
            lesson = self.root / "lesson.html"
            lesson.write_text(LESSON, encoding="utf-8")
            page.goto(lesson.as_uri())
            page.fill("#name", "Ada")
            page.check("#agree")
            saved = page_html(page)
            self.assertEqual(page.input_value("#name"), "Ada")
            self.assertEqual(page.locator("canvas").count(), 1, "the live page is untouched")
            browser.close()
        for expected in ("rgb(1, 2, 3)", 'value="Ada"', "checked", "Shadow note", 'src="data:image/png;base64,'):
            self.assertIn(expected, saved)

    def test_wacz_round_trip_and_tamper_check(self):
        bundle = self.capture()
        archive = self.root / "playbook.wacz"
        self.assertEqual(self.run_cli("wacz", bundle, "--out", archive)[0], 0)
        self.server.tokens = set()
        hits = len(self.server.hits)
        copy = self.root / "copy"
        code, output = self.run_cli("import", archive, "--out", copy, "--timeout", 5)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.server.hits), hits, "import never contacts the site")
        self.assertEqual({page["url"] for page in self.pages(copy)}, {page["url"] for page in self.pages(bundle)})
        self.assertEqual(self.run_cli("verify", copy, "--archive-only")[0], 0)
        broken = self.root / "broken.wacz"
        with ZipFile(archive) as source, ZipFile(broken, "w") as target:
            for name in source.namelist():
                target.writestr(name, source.read(name) + (b" " if name == "pages/pages.jsonl" else b""))
        code, output = self.run_cli("import", broken, "--out", self.root / "no")
        self.assertEqual(code, 2)
        self.assertIn("integrity", output)

    def test_html_export_opens_without_a_server(self):
        bundle = self.capture()
        mirror = self.root / "mirror"
        self.assertEqual(self.run_cli("html", bundle, "--out", mirror)[0], 0)
        code, output = self.run_cli("check-links", mirror)
        links = json.loads(output)
        self.assertEqual(links["broken"], [])
        self.assertEqual({urlsplit(row["link"]).path for row in links["unrewritten"]}, {"/logout", "/partner"})
        self.assertEqual(code, 1)
        (mirror / "index.html").write_text('<a href="gone.html">x</a>', encoding="utf-8")
        self.assertEqual(json.loads(self.run_cli("check-links", mirror)[1])["broken"],
                         [{"file": "index.html", "link": "gone.html"}])
        single = self.root / "single"
        self.assertEqual(self.run_cli("html", bundle, "--out", single, "--single-file")[0], 0)
        self.assertFalse((single / "assets").exists())
        self.server.shutdown()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**engines.browser_options(EXECUTABLE))
            for folder in (mirror, single):
                page = browser.new_page()
                page.goto((folder / "page-0001.html").as_uri())
                self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('h1')).color"), "rgb(1, 2, 3)")
                self.assertTrue(page.evaluate("document.querySelector('img').naturalWidth"))
                self.assertIn("url(", page.evaluate("getComputedStyle(document.querySelector('main')).backgroundImage"))
                page.click("#next")
                self.assertEqual(page.inner_text("h1"), "Next lesson")
            browser.close()


class LessonTextTest(unittest.TestCase):
    def convert(self, body):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "lesson.html"
            source.write_text(f"<html><body><main>{body}</main></body></html>", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                export(source, Path(temporary) / "out", CONTENT_XPATH, {"lesson.html": "https://example.org/a/lesson"})
            return next((Path(temporary) / "out" / "pages").iterdir()).read_text(encoding="utf-8")

    def test_page_furniture_is_removed(self):
        text = self.convert(
            '<h1>Setup<a class="headerlink" href="#setup" title="Permalink">#</a></h1>'
            '<div class="wrap"><div><p>Read <span class="x">this</span> first.</p></div></div>'
            '<span aria-hidden="true">decoration</span><button>Copy</button>'
            '<img src="data:image/png;base64,AAAA" alt="inline">')
        self.assertIn("# Setup\n", text)
        self.assertIn("Read this first.", text)
        for noise in ("<div", "<span", "decoration", "Copy", "base64", "[#]"):
            self.assertNotIn(noise, text)

    def test_code_and_tables_survive(self):
        text = self.convert(
            '<h1>Code</h1><div class="highlight"><pre><code class="language-python hljs"><span class="line">'
            '<span class="k">if</span> x:</span>\n<span class="line">    go()</span></code></pre></div>'
            '<pre class="prism-code language-js"><code><div class="token-line">one<br></div>'
            '<div class="token-line"><span></span><br></div><div class="token-line">two<br></div></code></pre>'
            '<p><svg><path/></svg>Note <svg><text>Client</text><text>Server</text></svg></p>'
            '<table><thead><tr><th>Name</th><th>Use</th></tr></thead><tbody><tr><td><p>a</p></td><td>b</td></tr></tbody></table>'
            '<p><a href="../other">Other</a></p>')
        self.assertIn("``` python\nif x:\n    go()\n```", text)
        self.assertIn("``` js\none\n\ntwo\n```", text)
        self.assertRegex(text, r"Note\s+Client Server")
        self.assertNotIn("svg", text)
        self.assertRegex(text, r"\|\s*Name\s*\|\s*Use\s*\|")
        self.assertIn("(https://example.org/other)", text)


if __name__ == "__main__":
    unittest.main()
