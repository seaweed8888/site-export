"""Show a headless page in the person's own browser tab and pass their input to it."""

import html
import json
import queue
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import Error as BrowserError

NAMED_KEYS = {
    "ArrowDown", "ArrowLeft", "ArrowRight", "ArrowUp", "Backspace", "Delete", "End", "Enter",
    "Escape", "Home", "PageDown", "PageUp", "Tab",
}
MODIFIERS = {"Alt", "Control", "Meta", "Shift"}
# shortcut: screenshots omit native <select> menus. Arrow keys still change the value. Use --window if that is not enough.
VIEWER = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Site Export</title>
<meta name="viewport" content="width=device-width"><style>
body { margin: 0; font: 16px/1.4 system-ui, sans-serif; background: #f3f3f3; color: #1b1b1b }
header { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; padding: 8px 16px }
p { margin: 0; flex: 1 1 320px } form { display: flex; gap: 8px } [hidden] { display: none }
input, button { font: inherit; padding: 6px 10px } input { width: 260px }
canvas { display: block; max-width: 100%; margin: auto; background: #fff } canvas:focus { outline: 3px solid #1a5fb4 }
</style></head><body><header><p id="status" role="status">PURPOSE</p>
<form id="open" OPEN_LINK><input id="link" type="url" required aria-label="Sign-in link from your email"
placeholder="Paste a link from your email"><button>Open link</button></form>
<button id="done">Done</button></header>
<canvas id="view" tabindex="0" role="application" aria-label="Live view of the site. Select it, then type or click."></canvas>
<script>
const find = id => document.getElementById(id);
const view = find('view'), base = location.pathname;
let sending = Promise.resolve(), lastMove = 0;
const send = event => {
  sending = sending.then(() => fetch(base + '/input', {method: 'POST', body: JSON.stringify(event)})).catch(() => {});
};
const mouse = (type, event, more) => {
  if (!view.dataset.ready) return;  // nothing to point at yet
  const box = view.getBoundingClientRect(), scale = view.width / box.width;
  send({type, x: (event.clientX - box.left) * scale, y: (event.clientY - box.top) * scale, ...more});
};
view.onmousedown = event => {
  event.preventDefault();
  mouse('down', event, {count: event.detail || 1});
  view.focus({preventScroll: true});  // a scroll here would move the picture under the pointer
};
view.onmouseup = event => mouse('up', event, {count: event.detail || 1});
view.onmousemove = event => {
  if (event.timeStamp - lastMove < 80) return;
  lastMove = event.timeStamp;
  mouse('move', event);
};
view.addEventListener('wheel', event => {
  event.preventDefault();
  mouse('wheel', event, {dx: event.deltaX, dy: event.deltaY});
}, {passive: false});
view.onkeydown = event => {
  const command = (event.ctrlKey || event.metaKey) && !event.getModifierState('AltGraph');
  if (command && event.key.toLowerCase() === 'v') return;  // the paste event carries the text
  const character = event.key.length === 1;
  if (!character && !NAMED_KEYS.includes(event.key)) return;
  event.preventDefault();
  const held = ['Control', 'Alt', 'Shift', 'Meta'].filter(name => event.getModifierState(name));
  send({type: 'key', key: event.key, held: character && !command ? [] : held});
};
document.addEventListener('paste', event => {
  if (document.activeElement === view) send({type: 'text', text: event.clipboardData.getData('text')});
});
find('open').onsubmit = event => {
  event.preventDefault();
  send({type: 'open', url: find('link').value});
  find('link').value = '';
  view.focus();
};
find('done').onclick = () => send({type: 'done'});
(async () => {
  for (;;) {
    try {
      const response = await fetch(base + '/frame');
      if (response.status === 200) {
        const image = await createImageBitmap(await response.blob());
        if (view.width !== image.width || view.height !== image.height) [view.width, view.height] = [image.width, image.height];
        view.getContext('2d').drawImage(image, 0, 0);
        view.dataset.ready = 'yes';
      }
    } catch {
      find('status').textContent = 'Finished. You can close this tab and go back to the terminal.';
      view.hidden = find('open').hidden = find('done').hidden = true;
      return;
    }
    await new Promise(next => setTimeout(next, 50));
  }
})();
</script></body></html>""".replace("NAMED_KEYS", json.dumps(sorted(NAMED_KEYS)))
HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; "
                               "style-src 'unsafe-inline'; frame-ancestors 'none'",
}


class LiveView:
    """Serve the newest page of `context` on a private loopback link.

    Playwright only works on its own thread, so the server queues requests and step() answers them.
    """

    def __init__(self, context, task, hint, *, open_links=False):
        self.context = context
        self.requests = requests = queue.Queue()
        address = "/" + secrets.token_urlsafe(24)  # other programs on this machine cannot guess the link
        viewer = VIEWER.replace("PURPOSE", html.escape(hint)).replace("OPEN_LINK", "" if open_links else "hidden")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, content_type="text/plain", body=b""):
                try:
                    self.send_response(status)
                    for name, value in {**HEADERS, "Content-Type": content_type, "Content-Length": len(body)}.items():
                        self.send_header(name, str(value))
                    self.end_headers()
                    self.wfile.write(body)
                except ConnectionError:
                    pass  # the tab was closed

            def do_GET(self):
                if self.path == address:
                    self.reply(200, "text/html; charset=utf-8", viewer.encode("utf-8"))
                elif self.path == address + "/frame":
                    answer = queue.Queue()
                    requests.put((answer, None))
                    try:
                        image = answer.get(timeout=10)
                    except queue.Empty:
                        image = b""
                    self.reply(200 if image else 204, "image/jpeg", image)
                else:
                    self.reply(404)

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                if self.path != address + "/input" or size > 64 * 1024:
                    return self.reply(404)
                try:
                    requests.put((None, json.loads(self.rfile.read(size))))
                except ValueError:
                    return self.reply(400)
                self.reply(204)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        print(f"Open this link in your browser to {task}:\n  http://127.0.0.1:{self.server.server_port}{address}", flush=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        while not self.requests.empty():
            answer, _ = self.requests.get()
            if answer:
                answer.put(b"")

    def step(self):
        """Show the current page and apply what the person did since the last call."""
        while self.context.pages and not self.requests.empty():
            answer, event = self.requests.get()
            image = b""
            try:
                page = self.context.pages[-1]
                if answer:
                    image = page.screenshot(type="jpeg", quality=70, timeout=5000)
                else:
                    self._apply(page, event)
            except (BrowserError, KeyError, TypeError, ValueError):
                pass  # the page is between documents, or the input made no sense
            if answer:
                answer.put(image)

    def _apply(self, page, event):
        kind = event["type"]
        if kind in {"down", "up", "move", "wheel"}:
            page.mouse.move(event["x"], event["y"])
        if kind == "down":
            page.mouse.down(click_count=event["count"])
        elif kind == "up":
            page.mouse.up(click_count=event["count"])
        elif kind == "wheel":
            page.mouse.wheel(event["dx"], event["dy"])
        elif kind == "text":
            page.keyboard.insert_text(event["text"])
        elif kind == "key":
            key = event["key"]
            held = [name for name in event["held"] if name in MODIFIERS]
            if len(key) == 1 and not held:
                page.keyboard.type(key)
            elif len(key) == 1 or key in NAMED_KEYS:
                page.keyboard.press("+".join([*held, key]))
        elif kind == "open" and re.match(r"https?://", event["url"], re.I):
            page.goto(event["url"], wait_until="commit")
        elif kind == "done":
            for page in self.context.pages:
                page.close()
